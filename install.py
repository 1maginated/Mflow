"""
MFlow installer - python install.py
Works on Windows, macOS, Linux.
Never crashes - every error is caught, explained, and continues.
"""
import subprocess, sys, os, shutil, platform, glob, json, time, traceback

MFLOW_VERSION = "2.7.0-fork.2"
HERE   = os.path.dirname(os.path.abspath(__file__))
PLAT   = platform.system()
ARCH   = platform.machine()
PY_VER = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"

# -- Persistent install logging: tee stdout into a session file + mflow.log ---
_LOG_DIR = os.path.join(os.path.expanduser("~"), ".mflow")
_SESSIONS_DIR = os.path.join(_LOG_DIR, "sessions")
_MONOLITHIC_LOG = os.path.join(_LOG_DIR, "mflow.log")
_MAX_INSTALL_SESSIONS = 10

def _prune_old_files(directory, pattern, keep):
    try:
        found = sorted(glob.glob(os.path.join(directory, pattern)),
                        key=os.path.getmtime, reverse=True)
    except OSError:
        return
    for stale in found[keep:]:
        try:
            os.remove(stale)
        except OSError:
            pass

class _TeeStream:
    """Duplicates everything printed to stdout into the given file paths, in
    addition to the real console. Buffers partial writes (print(..., end=' '))
    until a full line is available so timestamps stay one-per-line."""
    def __init__(self, original, paths):
        self._original = original
        self._paths = [p for p in paths if p]
        self._buf = ""

    def write(self, s):
        self._original.write(s)
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self._append(line)
        return len(s)

    def flush(self):
        self._original.flush()
        if self._buf.strip():
            self._append(self._buf)
            self._buf = ""

    def _append(self, line):
        if not line.strip():
            return
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        text = f"{stamp} [PID:{os.getpid()}] [INSTALLER] {line}\n"
        for path in self._paths:
            try:
                with open(path, "a", encoding="utf-8") as f:
                    f.write(text)
            except OSError:
                pass

def _enable_install_logging():
    """Best-effort: installer must keep working even if logging setup fails."""
    try:
        os.makedirs(_SESSIONS_DIR, exist_ok=True)
        _prune_old_files(_SESSIONS_DIR, "install_*.log", _MAX_INSTALL_SESSIONS - 1)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        session_log = os.path.join(_SESSIONS_DIR, f"install_{stamp}_{os.getpid()}.log")
        sys.stdout = _TeeStream(sys.stdout, [session_log, _MONOLITHIC_LOG])
        return session_log
    except Exception:
        return None

_INSTALL_SESSION_LOG = _enable_install_logging()

# -- Resolve Scripts paths per platform ---------------------------------------
SCRIPTS_UTILITY = {
    "Windows": [
        os.path.expandvars(r"%APPDATA%\Blackmagic Design\DaVinci Resolve\Support\Fusion\Scripts\Utility"),
        r"C:\ProgramData\Blackmagic Design\DaVinci Resolve\Fusion\Scripts\Utility",
    ],
    "Darwin": [
        os.path.expanduser("~/Library/Application Support/Blackmagic Design/DaVinci Resolve/Fusion/Scripts/Utility"),
        "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Fusion/Scripts/Utility",
    ],
    "Linux": [
        os.path.expanduser("~/.local/share/DaVinciResolve/Fusion/Scripts/Utility"),
        "/opt/resolve/Fusion/Scripts/Utility",
        "/home/resolve/Fusion/Scripts/Utility",
    ],
}

SCRIPTS_COMP = {
    "Windows": [
        os.path.expandvars(r"%APPDATA%\Blackmagic Design\DaVinci Resolve\Support\Fusion\Scripts\Comp"),
        r"C:\ProgramData\Blackmagic Design\DaVinci Resolve\Fusion\Scripts\Comp",
    ],
    "Darwin": [
        os.path.expanduser("~/Library/Application Support/Blackmagic Design/DaVinci Resolve/Fusion/Scripts/Comp"),
    ],
    "Linux": [
        os.path.expanduser("~/.local/share/DaVinciResolve/Fusion/Scripts/Comp"),
        "/opt/resolve/Fusion/Scripts/Comp",
    ],
}

def _get_install_dir():
    """Return platform-appropriate app data dir, using platformdirs if available."""
    try:
        from platformdirs import user_data_dir
        return user_data_dir("MFlow", appauthor=False)
    except ImportError:
        pass
    # Manual fallback
    if PLAT == "Windows":
        base = os.environ.get("LOCALAPPDATA") or os.path.join(
            os.environ.get("USERPROFILE", os.path.expanduser("~")), "AppData", "Local"
        )
        return os.path.join(base, "MFlow")
    elif PLAT == "Darwin":
        return os.path.expanduser("~/Library/Application Support/MFlow")
    else:
        xdg = os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share"))
        return os.path.join(xdg, "MFlow")

INSTALL_DIR = _get_install_dir()

def sep(c="-"): print(c * 54)

def log(msg, tag=""):
    prefix = f"[{tag}] " if tag else "  "
    print(f"{prefix}{msg}")

def safe(fn, *args, **kwargs):
    """Call fn, return (result, None) or (None, error_string)."""
    try:
        return fn(*args, **kwargs), None
    except Exception as e:
        return None, str(e)

# -- Detect all Python executables ---------------------------------------------
def probe_python(exe):
    try:
        r = subprocess.run(
            [exe, "-c", "import sys, platform; print(sys.version.split()[0]); "
                        "print(sys.executable); print(platform.machine())"],
            capture_output=True, text=True, timeout=8
        )
        if r.returncode == 0:
            lines = r.stdout.strip().splitlines()
            if len(lines) >= 2:
                ver, real_exe = lines[0], lines[1]
                arch = lines[2] if len(lines) >= 3 else "?"
                maj, minor = int(ver.split(".")[0]), int(ver.split(".")[1])
                if maj == 3 and minor >= 9:
                    return real_exe, ver, arch
    except Exception:
        pass
    return None, None, None

def find_all_pythons():
    seen = {}  # exe -> (version, arch)

    def add(exe):
        real, ver, arch = probe_python(exe)
        if real and real not in seen:
            seen[real] = (ver, arch)
            log(f"candidate: {real}  python={ver}  arch={arch}", "probe")

    # Current interpreter first — if the user launched install.py with a
    # specific interpreter on purpose (e.g. `python3-intel64 install.py` on
    # a Mac where the default `python3` is a different, non-working
    # architecture build), this guarantees that exact one is seen and wins
    # any version tie in pick_best() below, since dict insertion order is
    # preserved and sorted() is stable.
    add(sys.executable)

    if PLAT == "Windows":
        # Python.org installs
        lad = os.environ.get("LOCALAPPDATA", "")
        for d in glob.glob(os.path.join(lad, "Programs", "Python", "Python3*")):
            add(os.path.join(d, "python.exe"))
        # py launcher
        for ver in ("3.12", "3.11", "3.10", "3.9"):
            r, _ = safe(subprocess.run,
                ["py", f"-{ver}", "-c", "import sys;print(sys.executable)"],
                capture_output=True, text=True, timeout=6)
            if r and r.returncode == 0:
                add(r.stdout.strip())
        # PATH
        for name in ("python", "python3"):
            exe = shutil.which(name)
            if exe: add(exe)
    else:
        # Fixed common names first (fast path, catches the overwhelming majority)
        for name in ("python3", "python3.13", "python3.12", "python3.11", "python3.10", "python3.9", "python"):
            exe = shutil.which(name)
            if exe: add(exe)
        # Then widen the net: scan every directory on PATH for any OTHER
        # python3* executable. A fixed name list can never guess something
        # like `python3-intel64` — a real, non-standard interpreter name
        # seen in the wild on Apple Silicon Macs (an Intel-only build kept
        # alongside the native arm64 python3, e.g. for extensions that only
        # ship x86_64 wheels). probe_python() already rejects anything that
        # isn't actually a working Python 3.9+ interpreter (a script like
        # python3-config just fails the subprocess probe harmlessly), so
        # this can't pick up false positives — only names are widened, not
        # what counts as "valid."
        for pdir in os.environ.get("PATH", "").split(os.pathsep):
            if not pdir or not os.path.isdir(pdir):
                continue
            entries, err = safe(os.listdir, pdir)
            if err:
                continue
            for fname in entries:
                if fname.startswith("python3") and fname not in (
                        "python3", "python3.13", "python3.12", "python3.11",
                        "python3.10", "python3.9"):
                    add(os.path.join(pdir, fname))

    # Filter Microsoft Store stubs
    return {
        exe: va for exe, va in seen.items()
        if "WindowsApps" not in exe and "PythonSoftwareFoundation" not in exe
    }

def pick_best(pythons):
    def key(item):
        try: return tuple(int(x) for x in item[1][0].split(".")[:3])
        except Exception: return (0, 0, 0)
    if not pythons:
        return sys.executable, PY_VER, platform.machine()
    exe, (ver, arch) = sorted(pythons.items(), key=key, reverse=True)[0]
    return exe, ver, arch

# -- pip install ----------------------------------------------------------------
def pip_install(python_exe, pkg, extra_args=None):
    cmd = [python_exe, "-m", "pip", "install", "--upgrade", pkg]
    if extra_args: cmd += extra_args
    print(f"    pip install {pkg} ...", end=" ", flush=True)
    r, err = safe(subprocess.run, cmd, capture_output=True, text=True, timeout=300)
    if err:
        print(f"ERROR ({err})"); return False
    if r.returncode == 0:
        print("OK"); return True
    errs = [l for l in r.stderr.strip().splitlines() if l.strip()]
    print(f"WARN  {errs[-1][:100] if errs else 'unknown'}")
    return False

# -- File operations -----------------------------------------------------------
def copy_tree(src, dst):
    """Copy src directory into dst, skipping __pycache__, .pyc, and PyInstaller
    / Inno Setup build artifacts that might exist alongside the source on a
    dev machine but should never be shipped into the user's install dir."""
    errors = []
    SKIP_DIRS = ("__pycache__", ".git", ".venv", "venv", "node_modules",
                 "dist", "build", "installer")
    for item in os.listdir(src):
        if item in SKIP_DIRS:
            continue
        s = os.path.join(src, item)
        d = os.path.join(dst, item)
        try:
            if os.path.isdir(s):
                if os.path.exists(d): shutil.rmtree(d)
                shutil.copytree(s, d, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            else:
                shutil.copy2(s, d)
        except Exception as e:
            errors.append(f"{item}: {e}")
    return errors

def find_scripts_dir():
    dirs = SCRIPTS_UTILITY.get(PLAT, [])
    for d in dirs:
        exists = os.path.isdir(d)
        log(f"Utility candidate: {d}  exists={exists}", "probe")
        if exists:
            return d
    first = dirs[0] if dirs else None
    if first:
        _, err = safe(os.makedirs, first, exist_ok=True)
        if not err:
            log(f"Created: {first}", "probe")
            return first
        log(f"Could not create {first}: {err}", "probe")
    return None

def find_scripts_comp():
    dirs = SCRIPTS_COMP.get(PLAT, [])
    for d in dirs:
        exists = os.path.isdir(d)
        log(f"Comp candidate: {d}  exists={exists}", "probe")
        if exists:
            return d
    first = dirs[0] if dirs else None
    if first:
        _, err = safe(os.makedirs, first, exist_ok=True)
        if not err:
            log(f"Created: {first}", "probe")
            return first
        log(f"Could not create {first}: {err}", "probe")
    return None

def _copy_verdict(dst, expected_size=None):
    """Copy2 raising nothing is not proof the file is actually usable on
    disk (AV quarantine, redirected/virtualized folders, sync-tool races).
    Re-stat the destination and say so plainly instead of trusting the lack
    of an exception."""
    if not os.path.isfile(dst):
        log(f"  VERIFY FAILED — {dst} does not exist after copy", "ERR")
        return "(missing after copy!)"
    size = os.path.getsize(dst)
    if size == 0:
        log(f"  VERIFY FAILED — {dst} is 0 bytes after copy", "ERR")
        return "(0 bytes!)"
    if expected_size is not None and size != expected_size:
        log(f"  VERIFY MISMATCH — {dst} is {size}B, source was {expected_size}B", "ERR")
        return f"({size}B, expected {expected_size}B)"
    return f"({size}B)"

def write_python_path(python_exe, location):
    try:
        path = os.path.join(location, "python_path.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(python_exe)
    except Exception as e:
        log(f"Could not write python_path.txt: {e}", "WARN")

def write_mflow_path(install_dir, location):
    """Write mflow_path.txt with the fully-expanded real path (no env vars)."""
    try:
        real = os.path.realpath(os.path.abspath(install_dir))
        path = os.path.join(location, "mflow_path.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(real)
        log(f"  mflow_path.txt -> {real}")
    except Exception as e:
        log(f"Could not write mflow_path.txt: {e}", "WARN")

# -- Main ----------------------------------------------------------------------
def main():
    print()
    sep("=")
    print(f"  MFlow {MFLOW_VERSION} - Installer")
    _plat_display = {"Windows": "Windows", "Darwin": "macOS", "Linux": "Linux"}.get(PLAT, PLAT)
    print(f"  Platform: {_plat_display} ({ARCH})   Python: {PY_VER}")
    print(f"  App code:  {INSTALL_DIR}")
    if _INSTALL_SESSION_LOG:
        print(f"  Log:       {_INSTALL_SESSION_LOG}")
    else:
        print("  Log:       (could not open install log — continuing without it)")
    try:
        sys.path.insert(0, HERE)
        from core.platform_config import app_data_dir as _adir
        print(f"  Your data: {_adir()}  (settings, profiles, themes)")
    except Exception:
        pass
    sep("=")

    # Block Microsoft Store Python
    if "WindowsApps" in sys.executable or "PythonSoftwareFoundation" in sys.executable:
        print("\n  [!] Microsoft Store Python detected - cannot install packages.")
        print("      Download Python from https://www.python.org/downloads/")
        print("      and run install.py with that version.\n")
        input("Press Enter to close...")
        return

    # -- Step 1: Detect Python ----------------------------------------------
    sep()
    print("\n[1/4] Detecting Python installations...\n")
    pythons = find_all_pythons()
    if not pythons:
        print("  No Python 3.9+ found. Install from https://www.python.org")
        input("\nPress Enter to close..."); return

    python_exe, python_ver, python_arch = pick_best(pythons)
    host_arch = platform.machine()
    print(f"  Found {len(pythons)} installation(s):  (host machine arch: {host_arch})")
    for exe, (ver, arch) in sorted(pythons.items(), key=lambda x: x[1][0], reverse=True):
        mark = " < selected" if exe == python_exe else ""
        arch_flag = "  [ARCH MISMATCH vs host]" if arch != host_arch else ""
        print(f"    {ver}  ({arch})  {exe}{mark}{arch_flag}")
    if python_arch != host_arch:
        log(f"Auto-selected interpreter arch ({python_arch}) differs from host arch "
            f"({host_arch}) — this is a common cause of import/runtime failures "
            f"(e.g. PySide6) on Apple Silicon Macs with more than one Python build "
            f"installed.", "WARN")

    # Manual override — a fixed name-based scan can miss an unusually-named
    # interpreter, or auto-pick one that's technically valid but doesn't
    # actually work for this specific app (observed on Mac: default python3
    # picked over a working python3-intel64, an Intel-only build). Letting
    # the user type a path here means they don't have to know to relaunch
    # install.py itself with a different interpreter to work around it.
    override = input("\n  Use a different Python? Enter a path, or press Enter to "
                      "keep the selection above: ").strip()
    if override:
        real, ver, arch = probe_python(override)
        if real:
            python_exe, python_ver, python_arch = real, ver, arch
            log(f"Using manually specified interpreter: {real}  python={ver}  arch={arch}")
        else:
            log(f"Could not use {override!r} as a Python 3.9+ interpreter — "
                f"keeping auto-selected {python_exe}", "WARN")

    # Write for Lua launcher
    write_python_path(python_exe, HERE)

    # -- Step 2: Install PySide6 --------------------------------------------
    sep()
    print("\n[2/4] Installing dependencies...\n")

    req_file = os.path.join(HERE, "requirements.txt")

    # Check if already installed
    r, _ = safe(subprocess.run,
        [python_exe, "-c", "import PySide6.QtWebEngineWidgets; print('ok')"],
        capture_output=True, text=True, timeout=15)
    if r and "ok" in r.stdout:
        print("    PySide6 already installed  OK")
    elif os.path.isfile(req_file):
        # Prefer requirements.txt so version pins stay in one place (the repo)
        # instead of duplicating "PySide6" here with no version constraint.
        print(f"    pip install -r requirements.txt ...", end=" ", flush=True)
        r3, err = safe(subprocess.run,
            [python_exe, "-m", "pip", "install", "--upgrade", "-r", req_file],
            capture_output=True, text=True, timeout=300)
        if err or not r3 or r3.returncode != 0:
            print("WARN  falling back to direct install")
            pip_install(python_exe, "PySide6")
        else:
            print("OK")
        # Verify WebEngine - some platforms need explicit install
        r2, _ = safe(subprocess.run,
            [python_exe, "-c", "import PySide6.QtWebEngineWidgets"],
            capture_output=True, text=True, timeout=15)
        if r2 and r2.returncode != 0:
            log("QtWebEngineWidgets not found - installing PySide6-Addons directly", "WARN")
            # BUG FIX: "PySide6[WebEngine]" is not a real extras marker on
            # PyPI — PySide6 doesn't define custom extras at all, so pip
            # either warns and no-ops or just reinstalls plain PySide6 with
            # no effect (a silent no-op wearing a success message). Qt
            # WebEngineWidgets actually ships in the separate PySide6-Addons
            # wheel, which the PySide6 metapackage normally pulls in
            # automatically as a dependency — installing it directly is the
            # real fix for when it didn't come along the first time (common
            # on macOS when no matching Addons wheel got resolved for the
            # exact Python version/architecture in use).
            pip_install(python_exe, "PySide6-Addons")
    else:
        pip_install(python_exe, "PySide6")
        # Verify WebEngine - some platforms need explicit install
        r2, _ = safe(subprocess.run,
            [python_exe, "-c", "import PySide6.QtWebEngineWidgets"],
            capture_output=True, text=True, timeout=15)
        if r2 and r2.returncode != 0:
            log("QtWebEngineWidgets not found - installing PySide6-Addons directly", "WARN")
            pip_install(python_exe, "PySide6-Addons")

    # platformdirs: clean cross-platform path resolution
    r_pd, _ = safe(subprocess.run,
        [python_exe, "-c", "import platformdirs"],
        capture_output=True, text=True, timeout=8)
    if r_pd and r_pd.returncode == 0:
        print("    platformdirs already installed  OK")
    else:
        pip_install(python_exe, "platformdirs")

    # Final verification, after all the fallbacks above — if this still
    # fails, retrying pip again won't help; the honest answer on macOS is
    # usually that no PySide6-Addons wheel exists for this exact Python
    # build/architecture combo, and the fix is switching Python versions,
    # not installing harder.
    r_final, _ = safe(subprocess.run,
        [python_exe, "-c", "import PySide6.QtWebEngineWidgets; print('ok')"],
        capture_output=True, text=True, timeout=15)
    if not (r_final and "ok" in r_final.stdout):
        print()
        log("PySide6's QtWebEngineWidgets still isn't importable after install attempts.", "!")
        if PLAT == "Darwin":
            log(f"  This Python is {ARCH} — {python_exe}", "")
            log("  On macOS this is almost always a missing wheel for this exact", "")
            log("  Python build + architecture combo, not a retry-able failure.", "")
            log("  Try installing the official universal2 build from", "")
            log("  https://www.python.org/downloads/macos/ (not Homebrew's Python,", "")
            log("  which can mismatch your Mac's architecture) and re-run this installer.", "")
        else:
            log("  Try: pip install --upgrade --force-reinstall PySide6 PySide6-Addons", "")
        print()

    # -- Step 3: Copy MFlow to install dir ---------------------------------
    sep()
    print(f"\n[3/4] Installing MFlow to: {INSTALL_DIR}\n")
    _, err = safe(os.makedirs, INSTALL_DIR, exist_ok=True)
    if err:
        log(f"Cannot create install dir: {err}", "ERR")
        log("Falling back to current directory", "WARN")
        install_dir = HERE
    else:
        install_dir = INSTALL_DIR

    # These are normally preserved across upgrades (user configs/presets/themes)
    KEEP_PATTERNS = {"settings.json", "profiles.json", "presets", "themes", "mflow_path.txt", "python_path.txt"}

    # -- Ask about a clean install if there's existing user data ------------
    clean_install = False
    if os.path.isdir(install_dir) and install_dir != HERE:
        has_existing_data = any(
            os.path.exists(os.path.join(install_dir, p)) for p in KEEP_PATTERNS
            if p not in ("mflow_path.txt", "python_path.txt")
        )
        if has_existing_data:
            print()
            log("Existing MFlow data found (settings, profiles, presets and/or themes).", "!")
            yn_clean = input(
                "  Perform a CLEAN install and erase your existing settings/presets/themes? [y/N]: "
            ).strip().lower()
            clean_install = yn_clean == 'y'
            print()

    # Preserve everything by default, or nothing if the user chose a clean install
    keep_patterns = set() if clean_install else KEEP_PATTERNS

    if clean_install:
        log("Clean install selected — wiping existing settings/profiles/presets/themes", "!")
        for item in KEEP_PATTERNS:
            if item in ("mflow_path.txt", "python_path.txt"):
                continue  # regenerated below regardless
            target = os.path.join(install_dir, item)
            if os.path.exists(target):
                try:
                    if os.path.isdir(target): shutil.rmtree(target)
                    else: os.remove(target)
                    log(f"  Erased: {item}")
                except Exception as e:
                    log(f"  Could not erase {item}: {e}", "WARN")

    # Clean stale files from previous versions (preserve configs and presets unless clean install)
    if os.path.isdir(install_dir) and install_dir != HERE:
        for item in os.listdir(install_dir):
            if item in keep_patterns or item.startswith("."):
                continue
            target = os.path.join(install_dir, item)
            src_equiv = os.path.join(HERE, item)
            # Only remove if NOT in current source (truly stale)
            if not os.path.exists(src_equiv):
                try:
                    if os.path.isdir(target): shutil.rmtree(target)
                    else: os.remove(target)
                    log(f"  Removed stale: {item}")
                except Exception as e:
                    log(f"  Could not remove {item}: {e}", "WARN")

    # Guard: if install.py is running FROM inside the install dir (e.g. user
    # navigated to %LOCALAPPDATA%\MFlow and ran install.py from there), skip the
    # file copy entirely.  copy_tree(src, dst) with src==dst calls shutil.rmtree
    # on each subdirectory before re-copying it — if the copy then fails (e.g.
    # a lock or permission error) the directory stays deleted, which is exactly
    # what caused the "No module named 'ui'" / "No module named 'core'" errors.
    _here_real = os.path.realpath(os.path.abspath(HERE))
    _inst_real  = os.path.realpath(os.path.abspath(install_dir))
    if _here_real == _inst_real:
        log("Source == install dir — skipping file copy (already in place)")
    else:
        errs = copy_tree(HERE, install_dir)
        if errs:
            for e in errs: log(e, "WARN")
        else:
            log(f"OK - copied to {install_dir}")

    # -- Copy bundled themes to AppData (non-destructive: never overwrite user edits)
    bundled_themes = os.path.join(install_dir, "themes")
    if os.path.isdir(bundled_themes):
        try:
            from core.platform_config import themes_dir as _themes_dir
            user_themes = _themes_dir()
        except Exception:
            user_themes = None
        if user_themes:
            for fname in os.listdir(bundled_themes):
                if not fname.endswith(".json"):
                    continue
                dst = os.path.join(user_themes, fname)
                if not os.path.exists(dst):  # never overwrite user's version
                    try:
                        shutil.copy2(os.path.join(bundled_themes, fname), dst)
                        log(f"  Theme: {fname}")
                    except Exception as e:
                        log(f"  Theme copy failed: {fname}: {e}", "WARN")

    # Write path files with fully expanded real paths
    write_python_path(python_exe, install_dir)
    write_mflow_path(install_dir, install_dir)

    # -- Step 4: Install Resolve launchers ---------------------------------
    sep()
    print("\n[4/4] DaVinci Resolve integration\n")
    print("  MFlow comes with two launchers:")
    print("  • MFlow Studio  — MFlow.lua → Scripts/Utility   (any Resolve page, requires Studio)")
    print("  • MFlow Free    — MFlow_Free.py → Scripts/Comp  (Fusion page only, free version)")
    print()

    yn_studio = input("  Install Studio launcher (MFlow.lua)? [Y/n]: ").strip().lower()
    install_studio = yn_studio != 'n'
    yn_free   = input("  Install Free launcher (MFlow_Free.py)? [Y/n]: ").strip().lower()
    install_free   = yn_free   != 'n'
    print()

    # 4a. Studio version — Scripts/Utility/ (any page, uses Lua + external process)
    if install_studio:
        scripts_utility = find_scripts_dir()
        if not scripts_utility:
            # Try to create the first candidate path
            candidates = SCRIPTS_UTILITY.get(PLAT, [])
            if candidates:
                _, err = safe(os.makedirs, candidates[0], exist_ok=True)
                scripts_utility = candidates[0] if not err else None
        if scripts_utility:
            log(f"Studio launcher → {scripts_utility}")
            for fname in ("MFlow.lua", "python_path.txt"):
                src = os.path.join(install_dir, fname)
                if not os.path.isfile(src):
                    src = os.path.join(HERE, fname)
                if os.path.isfile(src):
                    dst = os.path.join(scripts_utility, fname)
                    _, err = safe(shutil.copy2, src, dst)
                    if err: log(f"  Cannot copy {fname}: {err}", "WARN")
                    else:   log(f"  OK  {fname}  {_copy_verdict(dst)}")
            write_mflow_path(install_dir, scripts_utility)
        else:
            log("Could not find or create Scripts/Utility — copy MFlow.lua manually", "WARN")
            for d in SCRIPTS_UTILITY.get(PLAT, []):
                log(f"  {d}", "")
    else:
        log("Studio launcher skipped")

    # 4b. Free version — Scripts/Comp/ (Fusion page only, uses injected 'app')
    if install_free:
        scripts_comp = find_scripts_comp()
        if not scripts_comp:
            candidates = SCRIPTS_COMP.get(PLAT, [])
            if candidates:
                _, err = safe(os.makedirs, candidates[0], exist_ok=True)
                scripts_comp = candidates[0] if not err else None
        if scripts_comp:
            log(f"Free launcher   → {scripts_comp}")
            for fname in ("MFlow_Free.py",):
                src = os.path.join(install_dir, fname)
                if not os.path.isfile(src):
                    src = os.path.join(HERE, fname)
                if os.path.isfile(src):
                    dst = os.path.join(scripts_comp, fname)
                    _, err = safe(shutil.copy2, src, dst)
                    if err: log(f"  Cannot copy {fname}: {err}", "WARN")
                    else:   log(f"  OK  {fname}  {_copy_verdict(dst, os.path.getsize(src))}")
                else:
                    log(f"  Not found: {fname}", "WARN")
            write_mflow_path(install_dir, scripts_comp)
        else:
            log("Could not find or create Scripts/Comp — copy MFlow_Free.py manually", "WARN")
            for d in SCRIPTS_COMP.get(PLAT, []):
                log(f"  {d}", "")
    else:
        log("Free launcher skipped")

    # -- Summary ------------------------------------------------------------
    sep("=")
    print(f"\n  MFlow {MFLOW_VERSION} installed")
    print(f"  Python:    {python_exe}")
    print(f"  App code:  {install_dir}")
    try:
        from core.platform_config import app_data_dir as _adir2
        print(f"  Your data: {_adir2()}")
    except Exception:
        pass
    print()
    if install_studio:
        print("  Studio (any page):  Workspace > Scripts > MFlow")
    if install_free:
        print("  Free   (Fusion pg): Scripts > Comp > MFlow_Free")
    print()
    print(f"  Log:      {_MONOLITHIC_LOG}")
    if _INSTALL_SESSION_LOG:
        print(f"  Session:  {_INSTALL_SESSION_LOG}")
    print()
    print("  Run standalone:  python main.py")
    print()
    sep("=")
    sys.stdout.flush()
    input("Press Enter to close...")

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nCancelled.")
    except Exception as e:
        print(f"\n[FATAL] Unexpected error: {e}")
        print(traceback.format_exc())
        sys.stdout.flush()
        input("\nPress Enter to close...")
    finally:
        try:
            sys.stdout.flush()
        except Exception:
            pass
