import os, sys, platform

_PLAT  = platform.system()
_FROZEN = getattr(sys, "frozen", False)


def win_subprocess_kwargs() -> dict:
    """Extra kwargs for subprocess.run()/Popen() that keep a console-subsystem
    child process (python.exe, py.exe launcher, etc.) from flashing open its
    own console window when spawned from a windowed/frozen GUI app on Windows.

    Two independent suppression mechanisms are combined on purpose:
      1. creationflags=CREATE_NO_WINDOW — tells the OS not to allocate a
         console for the child process at all.
      2. STARTUPINFO(STARTF_USESHOWWINDOW, wShowWindow=SW_HIDE) — a second,
         independent hint that keeps any window the child *does* create
         hidden.
    Belt-and-suspenders is intentional here: CREATE_NO_WINDOW alone is the
    documented approach, but DETACHED_PROCESS-style flags are known to still
    flash a console on some Windows builds (see CPython bpo-41619 / GH-85785).
    Pairing it with STARTUPINFO/SW_HIDE closes that gap without relying on a
    single mechanism.

    No-op (returns {}) on non-Windows platforms, and fails safe (returns {})
    if anything about the Windows-only subprocess APIs is unavailable —
    a console-hiding helper should never be the reason a subprocess call
    itself breaks.
    """
    if _PLAT != "Windows":
        return {}
    try:
        import subprocess
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = subprocess.SW_HIDE
        return {
            "startupinfo": si,
            "creationflags": subprocess.CREATE_NO_WINDOW,
        }
    except Exception:
        return {}


def app_data_dir() -> str:
    if _PLAT == "Windows":
        base = os.environ.get("APPDATA", os.path.expanduser("~"))
    elif _PLAT == "Darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
    p = os.path.join(base, "MFlow")
    os.makedirs(p, exist_ok=True)
    # Migrate data from old FusionFlow directory if it exists and MFlow is empty
    old = os.path.join(base, "FusionFlow")
    if os.path.isdir(old) and not any(
        f.endswith((".json",)) for f in os.listdir(p)
    ):
        import shutil
        for fname in os.listdir(old):
            src = os.path.join(old, fname)
            dst = os.path.join(p, fname)
            if not os.path.exists(dst):
                try:
                    shutil.copy2(src, dst)
                except Exception:
                    pass
    return p

def settings_file()       -> str: return os.path.join(app_data_dir(), "settings.json")
def profiles_state_file() -> str: return os.path.join(app_data_dir(), "profiles.json")
def profiles_index_file() -> str: return os.path.join(app_data_dir(), "profiles.json")
def profiles_dir()        -> str:
    p = os.path.join(app_data_dir(), "profiles")
    os.makedirs(p, exist_ok=True)
    return p
def themes_dir()          -> str:
    p = os.path.join(app_data_dir(), "themes")
    os.makedirs(p, exist_ok=True)
    return p

def bundled_themes_dir() -> str:
    """themes/ folder inside the MFlow install directory (next to main.py).
    Frozen case uses sys._MEIPASS, not the exe's own folder: since
    PyInstaller 6.0, onedir builds place bundled data inside an _internal/
    subfolder rather than flat next to the exe, and _MEIPASS always points
    to wherever that data actually landed (onedir's _internal, onefile's
    temp extraction dir, or the exe's own folder in older PyInstaller)."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable)) if _FROZEN else \
           os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "themes")

def language_dir() -> str:
    """language/ folder inside the MFlow install directory (next to main.py).
    See bundled_themes_dir() for why frozen mode uses sys._MEIPASS."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable)) if _FROZEN else \
           os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    p = os.path.join(base, "language")
    os.makedirs(p, exist_ok=True)
    return p
def builtin_presets_dir() -> str:
    """presets/ folder inside the MFlow install directory (next to main.py).
    See bundled_themes_dir() for why frozen mode uses sys._MEIPASS."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable)) if _FROZEN else \
           os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "presets")

# Exact paths Resolve uses on each platform
RESOLVE_MODULE_PATHS = {
    "Windows": [
        r"C:\ProgramData\Blackmagic Design\DaVinci Resolve\Support\Developer\Scripting\Modules",
    ],
    "Darwin": [
        "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/Modules",
    ],
    "Linux": [
        "/opt/resolve/Developer/Scripting/Modules",
        "/home/resolve/Developer/Scripting/Modules",
    ],
}

FUSIONSCRIPT_PATHS = {
    "Windows": [
        r"C:\Program Files\Blackmagic Design\DaVinci Resolve\fusionscript.dll",
    ],
    "Darwin": [
        "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so",
    ],
    "Linux": [
        "/opt/resolve/libs/Fusion/fusionscript.so",
    ],
}

def resolve_module_paths(custom: str = "") -> list:
    paths = list(RESOLVE_MODULE_PATHS.get(_PLAT, []))
    if custom and os.path.isdir(custom) and custom not in paths:
        paths.insert(0, custom)
    return paths

def _resolve_pids_win() -> list:
    """PIDs of running Resolve.exe processes (Windows). Uses only kernel32 via
    ctypes: no psutil, no wmic, no subprocess, so it takes a few milliseconds
    and works from pythonw without flashing a console."""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", wintypes.WCHAR * 260)]

    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.Process32FirstW.argtypes = k32.Process32NextW.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    if not snap or snap == wintypes.HANDLE(-1).value:
        raise OSError("could not list processes")
    pids = []
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            if pe.szExeFile.lower() == "resolve.exe":
                pids.append(pe.th32ProcessID)
            ok = k32.Process32NextW(snap, ctypes.byref(pe))
    finally:
        k32.CloseHandle(snap)
    return pids


def resolve_running(pid=None):
    """True/False, or None when it can't be determined. With a pid: is that
    particular Resolve still there, as opposed to one opened since?"""
    try:
        if _PLAT == "Windows":
            pids = _resolve_pids_win()
            return bool(pids) if pid is None else pid in pids
        if pid is not None:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False
            except PermissionError:
                pass
            return True
        import subprocess
        pattern = ["-f", "DaVinci Resolve"] if _PLAT == "Darwin" else ["-if", "resolve"]
        return subprocess.run(["pgrep", *pattern], capture_output=True, timeout=1.5).returncode == 0
    except Exception:
        return None


def _running_resolve_exe_win() -> str:
    """Full path of a running Resolve.exe (Windows), or "" if none / not readable."""
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        for pid in _resolve_pids_win():
            h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                continue
            try:
                buf = ctypes.create_unicode_buffer(32768)
                size = wintypes.DWORD(len(buf))
                if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                    return buf.value
            finally:
                k32.CloseHandle(h)
    except Exception:
        pass
    return ""


def _win_resolve_dir_candidates() -> list:
    """Likely Resolve install folders on Windows, best guess first.
    Resolve can be installed on any drive / folder (e.g. D:\\Davinci Resolve),
    so the hard-coded Program Files path is only one of several candidates."""
    cands = []
    # 1. Explicit override: Blackmagic's documented RESOLVE_SCRIPT_LIB variable
    lib = os.environ.get("RESOLVE_SCRIPT_LIB", "").strip().strip('"')
    if lib:
        cands.append(os.path.dirname(lib))
    # 2. The Resolve that is actually running right now (the one we must talk to)
    exe = _running_resolve_exe_win()
    if exe:
        cands.append(os.path.dirname(exe))
    # 3. Standard and common custom locations on every fixed drive
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    cands += [os.path.join(pf, "Blackmagic Design", "DaVinci Resolve"),
              r"C:\Program Files (x86)\Blackmagic Design\DaVinci Resolve"]
    for d in "CDEFGH":
        root = f"{d}:\\"
        if not os.path.isdir(root):
            continue
        for sub in ("Program Files\\Blackmagic Design\\DaVinci Resolve",
                    "Blackmagic Design\\DaVinci Resolve",
                    "DaVinci Resolve", "DaVinci Resolve Studio", "Resolve"):
            cands.append(root + sub)
    out, seen = [], set()
    for c in cands:
        k = os.path.normcase(os.path.normpath(c))
        if k not in seen:
            seen.add(k)
            out.append(c)
    return out


_RESOLVE_DIR_CACHE = None


def resolve_install_dir() -> str:
    """Folder that holds Resolve.exe + fusionscript.dll, or "" if not found."""
    global _RESOLVE_DIR_CACHE
    if _RESOLVE_DIR_CACHE and os.path.isfile(os.path.join(_RESOLVE_DIR_CACHE, "fusionscript.dll")):
        return _RESOLVE_DIR_CACHE
    if _PLAT != "Windows":
        return ""
    for c in _win_resolve_dir_candidates():
        if os.path.isfile(os.path.join(c, "fusionscript.dll")) and \
           os.path.isfile(os.path.join(c, "Resolve.exe")):
            _RESOLVE_DIR_CACHE = c
            return c
    return ""


def ensure_resolve_env() -> str:
    """Point DaVinciResolveScript at the real Resolve install and make its DLLs
    loadable. Blackmagic's DaVinciResolveScript.py only falls back to
    C:\\Program Files when RESOLVE_SCRIPT_LIB is unset, which breaks any install
    on another drive. Safe to call repeatedly. Returns the install dir or ""."""
    if _PLAT != "Windows":
        return ""
    rdir = resolve_install_dir()
    if not rdir:
        return ""
    lib = os.path.join(rdir, "fusionscript.dll")
    cur = os.environ.get("RESOLVE_SCRIPT_LIB", "").strip().strip('"')
    if not cur or not os.path.isfile(cur):
        os.environ["RESOLVE_SCRIPT_LIB"] = lib
    api = os.environ.get("RESOLVE_SCRIPT_API", "").strip()
    if not api or not os.path.isdir(api):
        os.environ["RESOLVE_SCRIPT_API"] = os.path.join(
            os.environ.get("PROGRAMDATA", r"C:\ProgramData"),
            "Blackmagic Design", "DaVinci Resolve", "Support", "Developer", "Scripting")
    if rdir.lower() not in os.environ.get("PATH", "").lower():
        os.environ["PATH"] = rdir + os.pathsep + os.environ.get("PATH", "")
    try:
        os.add_dll_directory(rdir)
    except (AttributeError, OSError):
        pass
    return rdir


def fusionscript_path() -> str:
    if _PLAT == "Windows":
        rdir = resolve_install_dir()
        if rdir:
            return os.path.join(rdir, "fusionscript.dll")
    for p in FUSIONSCRIPT_PATHS.get(_PLAT, []):
        if os.path.exists(p):
            return p
    return ""
