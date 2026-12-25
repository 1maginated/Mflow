"""Follows what the user is doing in Resolve: active tool, undo stack, comp.

Timers tick on the UI thread, but every Fusion call is a job on the
FusionWorker (see core/fusion_client.py). A tick never waits, and ticks that
arrive while Resolve is busy collapse into a single queued job.
"""
import logging
import re
import time

from PySide6.QtCore import QObject, QTimer, Signal

from core.fusion_client import FusionWorker, HostGone, run_op
from core.platform_config import resolve_running

log = logging.getLogger("mflow")

_SLOW_MS = 500


def comp_address(comp) -> str:
    """The comp's native address, e.g. "0x0000025BE3FB0100". Unique per open
    comp; Resolve 21 gives every timeline comp the same file name."""
    m = re.search(r"\((0x[0-9A-Fa-f]+)\)", str(comp))
    return m.group(1) if m else ""


class ResolveWatcher(QObject):
    tool_changed      = Signal(str, object)       # name, {inp_id: meta}
    disconnected      = Signal()
    comp_scan_updated = Signal(object)            # {tool_name: {inp_id: meta}}
    scan_progress     = Signal(int, int, bool)    # done, total, finished
    comp_changed      = Signal(object)            # the comp now open in Resolve
    _edited           = Signal()                  # undo stack moved

    POLL_MS = 500
    COMP_CHECK_MS = 1500
    RESCAN_DELAY_MS = 2500
    # A call this long with no Resolve process behind it will never return.
    STUCK_S = 5.0
    ALIVE_CHECK_S = 3.0

    def __init__(self, comp, fu, worker, client=None, pid=None, parent=None):
        """pid: the Resolve this comp belongs to. Without it a Resolve that was
        closed and reopened looks as if it had been running all along."""
        super().__init__(parent)
        self.lost = False
        self._pid = pid
        self._comp = comp
        self._fu = fu
        self._worker = worker
        self._client = client
        self._stopped = False
        self._interacting = False
        self._focused = True

        # Owned by the worker thread.
        self._last_name = ""
        self._last_undo = None
        self._input_cache = {}
        self._fails = 0
        self._comp_fp = None
        self._last_alive_check = 0.0

        self._cache_stale = False     # set by the UI thread, cleared by the worker

        self._interacting_timeout = QTimer(self, singleShot=True, interval=5000)
        self._interacting_timeout.timeout.connect(lambda: self.set_interacting(False))
        self._rescan = QTimer(self, singleShot=True, interval=self.RESCAN_DELAY_MS)
        self._rescan.timeout.connect(self.scan_all_tools)
        self._edited.connect(self._rescan.start)
        self._timer = QTimer(self, interval=self.POLL_MS)
        self._timer.timeout.connect(self._tick)
        self._comp_timer = QTimer(self, interval=self.COMP_CHECK_MS)
        self._comp_timer.timeout.connect(self._comp_tick)

    # ── UI thread ─────────────────────────────────────────────────────────────

    def start(self):
        self._timer.start()
        if self._fu:
            self._comp_timer.start()

    def stop(self):
        self._stopped = True
        for timer in (self._timer, self._comp_timer, self._rescan, self._interacting_timeout):
            timer.stop()

    def is_running(self):
        return self._timer.isActive()

    def set_interacting(self, active: bool):
        """Skip polling while the user drags in the canvas. Times out in case
        the mouse-up is never delivered."""
        self._interacting = bool(active)
        if active:
            self._interacting_timeout.start()
        else:
            self._interacting_timeout.stop()

    def set_focused(self, focused: bool):
        """Skip tool polling while MFlow is in the background, and catch up at
        once when it comes to the front."""
        came_back = focused and not self._focused
        self._focused = bool(focused)
        if came_back and not self._stopped:
            self._cache_stale = True
            self._comp_tick()
            self._tick()

    def scan_all_tools(self):
        if not self._stopped:
            self._worker.submit(self._scan_job, key="scan", priority=FusionWorker.BACKGROUND)

    def _tick(self):
        self._release_stuck_call()
        if self._focused and not self._interacting:
            self._worker.submit(self._poll_job, key="poll", priority=FusionWorker.BACKGROUND)

    def _comp_tick(self):
        if self._fu:
            self._worker.submit(self._comp_job, key="comp", priority=FusionWorker.BACKGROUND)

    def _release_stuck_call(self):
        """Resolve closed while a call was waiting for it: end the wait."""
        if self._client is None:
            return
        _, seconds = self._worker.running_for()
        if seconds > self.STUCK_S and resolve_running(self._pid) is False:
            log.warning("[Watcher] Resolve is gone with a call pending — stopping the host")
            self._client.kill()

    # ── worker thread ─────────────────────────────────────────────────────────

    def _check_alive(self):
        """Objects of a closed Resolve don't raise, they just answer None."""
        now = time.perf_counter()
        if now - self._last_alive_check > self.ALIVE_CHECK_S:
            self._last_alive_check = now
            if resolve_running(self._pid) is False:
                raise HostGone("Resolve was closed")

    def _poll_job(self):
        if self._stopped:
            return
        t0 = time.perf_counter()
        try:
            self._check_alive()
            active, name, undo = run_op("poll_state", self._comp)
            self._fails = 0
            edited = self._last_undo is not None and undo != self._last_undo
            if edited or self._cache_stale:
                self._cache_stale = False
                self._input_cache.clear()
            if edited:
                self._edited.emit()
            if edited or name != self._last_name or self._last_undo is None:
                if name and name not in self._input_cache:
                    self._input_cache[name] = run_op("tool_inputs", active)
                self.tool_changed.emit(name, self._input_cache.get(name, {}))
            self._last_name = name
            self._last_undo = undo
        except HostGone as e:
            self._lost(str(e))
        except Exception as e:
            self._fails += 1
            log.debug("[Watcher] Poll failed (%d/3 consecutive): %s", self._fails, e)
            if self._fails >= 3:
                self._lost("3 consecutive poll failures")
        finally:
            self._log_slow("poll", t0)

    def _comp_job(self):
        """Has the user opened a different comp in Resolve? Also runs while
        MFlow is in the background, so this is what notices a closed Resolve."""
        if self._stopped:
            return
        t0 = time.perf_counter()
        try:
            self._check_alive()
            if self._comp_fp is None:
                self._comp_fp = self._fingerprint(self._comp)
            current = self._fu.GetCurrentComp()
            fp = self._fingerprint(current) if current else ""
            if fp and fp != self._comp_fp:
                log.debug("[Watcher] Comp changed: '%s' → '%s'", self._comp_fp, fp)
                self._comp_fp = fp
                self.comp_changed.emit(current)
        except HostGone as e:
            self._lost(str(e))
        except Exception as e:
            log.debug("[Watcher] Comp check failed: %s", e)
        finally:
            self._log_slow("comp check", t0)

    def _scan_job(self):
        if self._stopped:
            return
        t0 = time.perf_counter()
        self.scan_progress.emit(0, 1, False)
        try:
            result = run_op("scan_animated", self._comp)
            if self._stopped:
                return
            self.comp_scan_updated.emit(result)
            log.info("[Scan] %d animated tool(s) in %.0fms",
                     len(result), (time.perf_counter() - t0) * 1000)
        except HostGone:
            pass
        except Exception:
            log.warning("[Scan] Scan failed", exc_info=True)
        finally:
            self.scan_progress.emit(1, 1, True)

    @staticmethod
    def _fingerprint(comp) -> str:
        attrs = comp.GetAttrs() or {}
        name = attrs.get("COMPS_FileName") or attrs.get("COMPS_Name") or ""
        address = comp_address(comp)
        return f"{address}:{name}" if address or name else ""

    def _lost(self, why):
        if self._stopped:
            return
        self._stopped = self.lost = True
        log.warning("[Watcher] Connection lost: %s", why)
        self.disconnected.emit()

    @staticmethod
    def _log_slow(what, t0):
        ms = (time.perf_counter() - t0) * 1000
        if ms > _SLOW_MS:
            log.info("[PERF] Resolve took %.0fms to answer a %s (UI not blocked)", ms, what)
