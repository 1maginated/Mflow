"""
Finding and opening the scripting connection to DaVinci Resolve.

get_resolve() runs in the Fusion host process (core/fusion_host.py), never in
the UI process: fusionscript blocks the whole interpreter while it waits.
"""
import importlib, importlib.machinery, importlib.util, os, sys, time, logging
from core.platform_config import resolve_module_paths, fusionscript_path, resolve_running


def _diagnose_scriptapp_failure(log, dvr_module, fsp):
    """Gathers every piece of evidence that could explain why scriptapp()
    returned None, without guessing at a cause — just facts, one per line,
    so a real root cause can be read off the log instead of inferred.
    Every probe here is independently wrapped; a failure in one diagnostic
    must never prevent the rest from running or hide the real error.
    """
    log.warning("[get_resolve] ── Diagnostics start ──────────────────────")

    try:
        import struct
        bits = struct.calcsize("P") * 8
        log.warning("[get_resolve] Python: %s (%d-bit) at %s", sys.version.split()[0], bits, sys.executable)
    except Exception as e:
        log.warning("[get_resolve] Could not determine Python bitness: %s", e)

    try:
        if dvr_module is not None:
            log.warning("[get_resolve] DaVinciResolveScript module file: %s", getattr(dvr_module, "__file__", "(unknown)"))
        else:
            log.warning("[get_resolve] DaVinciResolveScript module: not imported")
    except Exception as e:
        log.warning("[get_resolve] Could not inspect DaVinciResolveScript module: %s", e)

    try:
        if fsp and os.path.isfile(fsp):
            st = os.stat(fsp)
            log.warning("[get_resolve] fusionscript.dll: %s (%d bytes, mtime %s)",
                        fsp, st.st_size, time.ctime(st.st_mtime))
        else:
            log.warning("[get_resolve] fusionscript.dll not found at expected path: %s", fsp)
    except Exception as e:
        log.warning("[get_resolve] Could not stat fusionscript.dll: %s", e)

    for var in ("RESOLVE_SCRIPT_API", "RESOLVE_SCRIPT_LIB", "PYTHONPATH"):
        log.warning("[get_resolve] env %s = %s", var, os.environ.get(var, "(unset)"))

    try:
        log.warning("[get_resolve] Resolve process running: %s", resolve_running())
    except Exception as e:
        log.warning("[get_resolve] Could not check for a Resolve process: %s", e)

    # NOTE: deliberately NOT retrying scriptapp() here. The very first call
    # already measured ~4s to return None (see the [get_resolve] duration
    # log right before this block) — a second call costs just as much and
    # would push this diagnostic pass past the probe's own timeout, getting
    # the whole process SIGTERM'd before any of this ever reaches the parent.
    # A ~4s delay-before-None is itself the most useful signal we have: an
    # instantly-rejected connection (preference truly off) returns near
    # immediately, so several seconds strongly suggests a real handshake
    # attempt (pipe/socket) that is timing out, not a clean "disabled"
    # rejection — consistent with the scripting preference having been
    # toggled without Resolve being restarted afterward.

    log.warning("[get_resolve] ── Diagnostics end ────────────────────────")


def _scriptapp(module, uuid):
    if uuid:
        return module.scriptapp("Resolve", "127.0.0.1", 5.0, uuid)
    return module.scriptapp("Resolve")


def get_resolve(custom_path: str = "", uuid: str = ""):
    """
    Obtain the Resolve scripting object, handling multiple-Python-version conflicts.
    uuid selects one Resolve (core/script_server.py); without it fusionscript
    takes the first one it is told about, which may be long gone.
    Strips Microsoft Store App Execution Aliases from PATH, clears stale imports,
    adds Resolve DLL directory before importing.
    """
    import logging
    log = logging.getLogger("mflow")

    if sys.platform == "win32":
        parts = os.environ.get("PATH", "").split(os.pathsep)
        os.environ["PATH"] = os.pathsep.join(
            p for p in parts if
            "WindowsApps" not in p and
            "windowsapps" not in p.lower()
        )
        from core.platform_config import ensure_resolve_env
        rdir = ensure_resolve_env()
        if rdir:
            log.info("[get_resolve] Found Resolve dir: %s (RESOLVE_SCRIPT_LIB=%s)",
                     rdir, os.environ.get("RESOLVE_SCRIPT_LIB"))
        else:
            log.warning("[get_resolve] Resolve install dir not found (is Resolve running?)")

    import builtins
    from collections import OrderedDict as _OD
    if not hasattr(builtins, "OrderedDict"):
        builtins.OrderedDict = _OD

    # Force-remove cached module so Python re-imports fresh on each attempt
    for _k in ("DaVinciResolveScript", "fusionscript"):
        if _k in sys.modules:
            log.debug("[get_resolve] Removing stale sys.modules['%s']", _k)
        sys.modules.pop(_k, None)

    search_paths = resolve_module_paths(custom_path)
    log.info("[get_resolve] Module search paths: %s", search_paths)
    for p in search_paths:
        if os.path.isdir(p):
            log.debug("[get_resolve] Adding to sys.path: %s", p)
            if p not in sys.path:
                sys.path.insert(0, p)
        else:
            log.debug("[get_resolve] Path does not exist: %s", p)

    # Method 1: DaVinciResolveScript module (preferred)
    _dvr_ref = None
    try:
        import DaVinciResolveScript as _dvr  # noqa
        _dvr_ref = _dvr
        log.info("[get_resolve] DaVinciResolveScript imported OK")
        _t0 = time.monotonic()
        r = _scriptapp(_dvr, uuid)
        _elapsed = time.monotonic() - _t0
        if r:
            log.info("[get_resolve] scriptapp('Resolve') returned object in %.2fs — connected", _elapsed)
            return r
        log.warning("[get_resolve] scriptapp('Resolve') returned None after %.2fs — "
                    "Resolve is not running OR External Scripting is not set to Local.\n"
                    "  Fix: DaVinci Resolve > Preferences > System > General > "
                    "External scripting using = Local", _elapsed)
    except ImportError as e:
        log.warning("[get_resolve] DaVinciResolveScript import failed: %s", e)
        log.warning("[get_resolve] Searched paths: %s", search_paths)
    except Exception as e:
        log.error("[get_resolve] Unexpected error importing DaVinciResolveScript: %s", e,
                  exc_info=True)

    # Method 2: load fusionscript directly. Only when the module above is
    # missing: it does the same thing, so it would only fail again, slowly.
    fsp = fusionscript_path()
    log.info("[get_resolve] fusionscript path: %s", fsp or "(not found)")
    if fsp and _dvr_ref is None:
        try:
            # Python doesn't recognise .dll as an extension module by itself.
            loader = importlib.machinery.ExtensionFileLoader("fusionscript", fsp)
            spec = importlib.util.spec_from_file_location("fusionscript", fsp, loader=loader)
            mod = importlib.util.module_from_spec(spec)
            loader.exec_module(mod)
            r = _scriptapp(mod, uuid)
            if r:
                log.info("[get_resolve] fusionscript fallback succeeded")
                return r
            log.warning("[get_resolve] fusionscript.scriptapp('Resolve') returned None")
        except Exception as e:
            log.warning("[get_resolve] fusionscript fallback failed: %s", e)

    _diagnose_scriptapp_failure(log, _dvr_ref, fsp)
    log.warning("[get_resolve] All methods failed — returning None")
    return None



def get_comp(resolve):
    try:
        f = resolve.Fusion()
        if not f:
            return None
        # CurrentComp works in both Free and Studio
        # GetCurrentComp() fails silently in Free
        comp = getattr(f, "CurrentComp", None)
        if comp is None:
            comp = f.GetCurrentComp()
        return comp
    except Exception:
        return None


def warmup_fusion_api(comp) -> None:
    """Best-effort warm-up of the Python<->Fusion scripting bridge.

    The first *write*-side call Fusion's scripting API makes in a session
    (SetKeyFrames, SetData, ...) can behave differently from later ones —
    e.g. a call that doesn't raise an exception can still silently drop
    part of what it was asked to write (this is what caused the "first
    Apply only updates one handle" bug in the curve engine). Rather than
    let the user's first real Apply click be that first write, this sends
    one harmless, side-effect-free write-side call — comp.Lock()/Unlock() —
    right after connecting, so the bridge is already warm by the time the
    curve engine touches a real spline.

    Lock()/Unlock() is Fusion's own documented pattern for bracketing batch
    node edits; called on its own with no edits in between, it changes
    nothing about the comp — it only exercises the same write-capable API
    path. This is intentionally silent and non-fatal: if it fails for any
    reason (older API surface, unusual node graph, etc.) that's fine, it
    was only ever a defensive optimization, never a requirement.
    """
    if comp is None:
        return
    locked = False
    try:
        comp.Lock()
        locked = True
    except Exception:
        pass
    if locked:
        try:
            comp.Unlock()
        except Exception:
            pass
