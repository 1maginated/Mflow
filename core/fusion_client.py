"""UI-side access to the Fusion host process.

FusionClient   starts/stops the host and sends it requests
RemoteObject   stands in for a native Fusion/Resolve object
FusionWorker   the one thread that is allowed to wait for the host

Rule: the UI thread never touches a RemoteObject. It hands a job to the
FusionWorker, and the job reports back through Qt signals.
"""
import heapq
import itertools
import logging
import os
import subprocess
import sys
import threading
import time

from core.fusion_host import HOST_FLAG, Handle, Method, read_msg, write_msg
from core.fusion_ops import OPS
from core.platform_config import win_subprocess_kwargs

log = logging.getLogger("mflow")

_MAIN_PY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "main.py")


class HostGone(ConnectionError):
    """The Fusion host process is not running (any more)."""


class FusionError(RuntimeError):
    """The host reported an exception for a request."""


def _host_command():
    if getattr(sys, "frozen", False):
        return [sys.executable, HOST_FLAG]
    return [sys.executable, _MAIN_PY, HOST_FLAG]


class FusionClient:
    def __init__(self, command=None):
        self._command = command or _host_command()
        self._proc = None
        self._lock = threading.Lock()
        self._released = []
        self._shut_down = False

    @property
    def alive(self):
        proc = self._proc
        return proc is not None and proc.poll() is None

    def start(self):
        if self._shut_down:
            raise HostGone("MFlow is closing")
        if self.alive:
            return
        self._released = []
        self._proc = subprocess.Popen(
            self._command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, **win_subprocess_kwargs())
        log.info("[Host] Fusion host started (pid %d)", self._proc.pid)

    def kill(self):
        """Stop the host now. Safe from any thread; a request that is waiting
        for a reply raises HostGone."""
        proc = self._proc
        if proc is not None and proc.poll() is None:
            log.info("[Host] Stopping Fusion host (pid %d)", proc.pid)
            proc.kill()

    def shut_down(self):
        """Never start a host again, whatever job is still running."""
        self._shut_down = True

    def close(self, timeout=2.0):
        """Let the host finish its current request and exit; kill it if it
        doesn't. The caller must make sure no request is in flight."""
        proc = self._proc
        if proc is None:
            return
        try:
            proc.stdin.close()
            proc.wait(timeout)
        except Exception:
            self.kill()

    def request(self, *request):
        if threading.current_thread() is threading.main_thread():
            log.error("[Host] BUG: %s requested on the UI thread", request[:3], stack_info=True)
        with self._lock:
            proc = self._proc
            if proc is None:
                raise HostGone("Fusion host is not running")
            released, self._released = self._released, []
            try:
                write_msg(proc.stdin, (released, request))
                ok, value = read_msg(proc.stdout)
            except (OSError, EOFError, ValueError) as e:
                raise HostGone(f"Fusion host stopped: {e}") from e
        if not ok:
            raise FusionError(value)
        return self._wrap(value, proc)

    def connect(self, custom_path="", uuid="", timeout=15.0):
        """The Resolve object, or None. `uuid` picks one Resolve, see
        core/script_server.py. Bounded: a host that is stuck in the handshake
        is killed after `timeout` seconds."""
        self.start()
        timer = threading.Timer(timeout, self.kill)
        timer.daemon = True
        timer.start()
        try:
            return self.request("connect", custom_path, uuid)
        except HostGone:
            log.warning("[Host] No answer from Resolve within %.0fs", timeout)
            return None
        finally:
            timer.cancel()

    def _wrap(self, value, proc):
        if isinstance(value, Handle):
            return RemoteObject(self, value.id, proc)
        if isinstance(value, dict):
            return {k: self._wrap(v, proc) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return type(value)(self._wrap(v, proc) for v in value)
        return value

    def _release(self, handle_id, proc):
        if proc is self._proc:
            self._released.append(handle_id)


class RemoteObject:
    """Attribute reads and method calls are forwarded to the host."""
    __slots__ = ("_client", "_id", "_proc")

    def __init__(self, client, handle_id, proc):
        self._client = client
        self._id = handle_id
        self._proc = proc

    def _request(self, kind, *args):
        if self._proc is not self._client._proc:
            raise HostGone("object belongs to an earlier connection")
        return self._client.request(kind, *args)

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        value = self._request("get", self._id, name)
        return _RemoteMethod(self, name) if isinstance(value, Method) else value

    def __str__(self):
        try:
            return self._request("str", self._id)
        except Exception as e:
            return f"<unavailable Fusion object: {e}>"

    def __repr__(self):
        return f"<RemoteObject {self._id}>"

    def __del__(self):
        try:
            self._client._release(self._id, self._proc)
        except Exception:
            pass


class _RemoteMethod:
    __slots__ = ("_obj", "_name")

    def __init__(self, obj, name):
        self._obj = obj
        self._name = name

    def __call__(self, *args, **kwargs):
        return self._obj._request("call", self._obj._id, self._name,
                                  _to_handles(args), _to_handles(kwargs))


def _to_handles(value):
    if isinstance(value, RemoteObject):
        return Handle(value._id)
    if isinstance(value, dict):
        return {k: _to_handles(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(_to_handles(v) for v in value)
    return value


def run_op(name, obj):
    """Run core.fusion_ops.<name>(obj) next to the native object."""
    if isinstance(obj, RemoteObject):
        return obj._request("op", name, obj._id)
    return OPS[name](obj)


class FusionWorker:
    """Runs jobs one at a time, in order, on a single background thread.

    USER jobs (Apply, Undo, ...) go before BACKGROUND ones (polling). A job
    submitted with a key replaces a job with the same key that has not
    started yet, so polls never pile up while Resolve is busy.

    inline=True runs jobs immediately on the calling thread. The Free
    launcher needs that: its objects belong to the script Resolve started.
    """
    USER = 0
    BACKGROUND = 1

    def __init__(self, inline=False):
        self._inline = inline
        self._cond = threading.Condition()
        self._heap = []
        self._seq = itertools.count()
        self._keyed = {}             # key -> [fn] of a queued job
        self._current = None         # (priority, started_at) while a job runs
        self._stopping = False
        if not inline:
            self._thread = threading.Thread(target=self._run, name="MFlow-Fusion", daemon=True)
            self._thread.start()

    def submit(self, fn, key=None, priority=USER):
        if self._inline:
            self._execute(fn)
            return
        with self._cond:
            if self._stopping:
                return
            if key is not None and key in self._keyed:
                self._keyed[key][0] = fn
                return
            cell = [fn]
            if key is not None:
                self._keyed[key] = cell
            heapq.heappush(self._heap, (priority, next(self._seq), key, cell))
            self._cond.notify()

    def user_wait(self):
        """Seconds the oldest unfinished USER job has been running or blocked
        by the running job; 0 when no user job is waiting."""
        with self._cond:
            if self._current is None:
                return 0.0
            priority, started = self._current
            waiting = priority == self.USER or any(p == self.USER for p, *_ in self._heap)
            return time.monotonic() - started if waiting else 0.0

    def running_for(self):
        """(priority, seconds) of the running job, or (None, 0)."""
        with self._cond:
            if self._current is None:
                return None, 0.0
            return self._current[0], time.monotonic() - self._current[1]

    def stop(self, timeout=2.0):
        """Drop queued jobs and wait for the running one. True if idle."""
        with self._cond:
            self._stopping = True
            self._heap.clear()
            self._keyed.clear()
            self._cond.notify()
        if self._inline:
            return True
        self._thread.join(timeout)
        return not self._thread.is_alive()

    def _run(self):
        while True:
            with self._cond:
                while not self._heap and not self._stopping:
                    self._cond.wait()
                if self._stopping:
                    return
                priority, _, key, cell = heapq.heappop(self._heap)
                self._keyed.pop(key, None)
                self._current = (priority, time.monotonic())
            try:
                self._execute(cell[0])
            finally:
                with self._cond:
                    self._current = None
                # Drop references to the job before waiting for the next one.
                cell = None

    @staticmethod
    def _execute(fn):
        try:
            fn()
        except HostGone as e:
            log.info("[Host] Job dropped, connection is gone: %s", e)
        except Exception:
            log.error("[Host] Job failed", exc_info=True)
