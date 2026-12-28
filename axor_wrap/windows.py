"""What native Windows needs that macOS and Linux do not, in one place.

The hooks, the workspace sidecar, the job worker and the background service
run on Windows too (not only under WSL); every other module asks
``IS_WINDOWS`` and calls one of these, and on macOS and Linux nothing here
changes what they did before.

Remote terminal sessions from the phone run there too: ``axor-wrap session``
puts the agent on a ConPTY pseudo console (axor_wrap.remote.conpty) where
macOS and Linux use a pty, and the host reaches it as it reaches the sidecar.
Agents in WezTerm are typed into through ``wezterm.exe cli``; the shim is a
copy of the ``axor-wrap.exe`` launcher, its folder on the user's PATH.
"""
from __future__ import annotations

import contextlib
import getpass
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

IS_WINDOWS = os.name == "nt"

# CreateProcess flags (the subprocess module defines them on Windows only)
CREATE_NEW_CONSOLE = 0x00000010
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
CREATE_NO_WINDOW = 0x08000000


def host_name() -> str:
    """This machine's name for the console and its ids: the host name, and
    " (WSL)" inside Windows' Linux — WSL shares the Windows host name, and is
    a machine of its own (its own agents, folders and keys)."""
    import socket

    name = socket.gethostname()
    return f"{name} (WSL)" if in_wsl() else name


def host_slug() -> str:
    """``host_name()`` for an id: "KOMPUTER (WSL)" → "KOMPUTER-WSL"."""
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", host_name()).strip("-") or "host"


def in_wsl() -> bool:
    """Running in WSL: its kernel says so (the same for a service as for a
    terminal, unlike WSL_DISTRO_NAME)."""
    try:
        with open("/proc/sys/kernel/osrelease", encoding="utf-8") as f:
            return "microsoft" in f.read().lower()
    except OSError:
        return False


def ensure_wsl_interop(run_dir: str = "/run/WSL") -> str:
    """WSL: a working ``WSL_INTEROP`` for this process and what it starts, so
    Windows programs (wezterm.exe, cmd.exe) can be run. A terminal has it; a
    service systemd starts at boot (lingering) does not — every WezTerm pane
    went read-only and a resume fell back to a tmux nobody sees. Kept when
    the one set is a live socket; else init's (``1_interop``), else the newest
    there. Returns what is set ("" off WSL or with none to find)."""
    import stat

    if not in_wsl():
        return ""

    def live(path: str) -> bool:
        try:
            return stat.S_ISSOCK(os.stat(path).st_mode)
        except OSError:
            return False

    have = os.environ.get("WSL_INTEROP", "")
    if have and live(have):
        return have
    try:
        found = sorted((e for e in os.scandir(run_dir) if e.name.endswith("_interop")
                        and live(e.path)), key=lambda e: e.stat().st_mtime, reverse=True)
    except OSError:
        found = []
    init = os.path.join(run_dir, "1_interop")
    pick = init if live(init) else (found[0].path if found else "")
    if pick:
        os.environ["WSL_INTEROP"] = pick
    return pick


def machine_traits() -> dict[str, Any]:
    """What a machine's heartbeat says of it: its system, and what it offers
    beyond jobs — remote sessions, worktrees, a tree step on an account of
    its own, a job asked for on GitHub only for who may write there — on every system."""
    import platform

    return {"platform": platform.system().lower() or "unknown",
            "capabilities": ["remote_sessions", "tree_worktrees", "step_accounts",
                             "github_writers", "neighbours"]}


def runtime_dir() -> str:
    """Where this user's sockets go: ``XDG_RUNTIME_DIR`` when it is there and
    ours to write, else the temp folder. WSL (or a machine whose user manager
    has not started) sets the variable to /run/user/<uid> before — or without
    — that directory existing, and every hook failed on it."""
    import tempfile

    base = os.environ.get("XDG_RUNTIME_DIR")
    if base and os.path.isdir(base) and os.access(base, os.W_OK | os.X_OK):
        return base
    return tempfile.gettempdir()


def user_tag() -> str:
    """This user, for a per-user folder's name: the uid, or the account name
    where there is no uid."""
    if hasattr(os, "getuid"):
        return str(os.getuid())
    return re.sub(r"[^A-Za-z0-9_.-]", "_", getpass.getuser()) or "user"


def protect(path: str | os.PathLike[str]) -> None:
    """On Windows, an ACL on ``path`` that lets this user alone in: the
    inherited entries go, this user gets full control. A file under the user
    profile is already closed to other users; this also shuts out what the
    folder lets in beyond them. Elsewhere the caller's 0600 / 0700 does it,
    and this is nothing. Best effort: a file icacls cannot change keeps the
    profile's ACL. Its output goes nowhere: where it is a pipe, ``run`` waits
    for the pipe without end after a timeout, and icacls that hung held the
    worker for good."""
    if not IS_WINDOWS:
        return
    user = getpass.getuser()
    domain = os.environ.get("USERDOMAIN", "")
    who = f"{domain}\\{user}" if domain else user
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{who}:F"],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=10, check=False,
                       creationflags=CREATE_NO_WINDOW)


def spawn_detached(argv: list[str], **kwargs: Any) -> subprocess.Popen:  # noqa: ANN401
    """Start a process that outlives this one (the hook that starts a
    sidecar). POSIX: a session of its own. Windows: a process group of its
    own, so Ctrl+C in the agent's terminal does not reach it, and a console
    no one sees, so it opens no window and neither do the git commands it
    runs; out of the agent's job object where that job allows it."""
    if not IS_WINDOWS:
        return subprocess.Popen(argv, start_new_session=True, **kwargs)
    flags = CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    try:
        return subprocess.Popen(argv, creationflags=flags | CREATE_BREAKAWAY_FROM_JOB, **kwargs)
    except OSError:
        return subprocess.Popen(argv, creationflags=flags, **kwargs)


# npm's .cmd shim ends in: "%_prog%"  "%dp0%\node_modules\…\cli.js" %*
_NPM_TARGET = re.compile(r'"%dp0%\\([^"%]+)"\s*%\*', re.IGNORECASE)


def cli_argv(argv: list[str]) -> list[str]:
    """The command line for an agent CLI named by its bare name (``claude``,
    ``codex``). Elsewhere as given. On Windows the name is looked up with the
    extensions PATH lookup tries (CreateProcess alone finds only an .exe), and
    npm's ``.cmd`` shim is run as the script it wraps: through cmd.exe, a
    prompt's quotes, ``&``, ``|`` and ``%`` would be read as cmd's own."""
    if not IS_WINDOWS or not argv:
        return argv
    found = shutil.which(argv[0])
    if found is None:
        return argv
    if found.lower().endswith((".cmd", ".bat")):
        try:
            match = _NPM_TARGET.search(Path(found).read_text(encoding="utf-8", errors="replace"))
        except OSError:
            match = None
        target = Path(found).parent / match.group(1).replace("\\", "/") if match else None
        if target is not None and target.is_file():
            if target.suffix.lower() == ".exe":
                return [str(target), *argv[1:]]
            local = Path(found).with_name("node.exe")
            node = str(local) if local.is_file() else shutil.which("node")
            if node:
                return [node, str(target), *argv[1:]]
    return [found, *argv[1:]]


def _short_path(path: str) -> str:
    """The 8.3 name of an existing path (no spaces), or the path where the
    volume keeps none."""
    import ctypes

    size = ctypes.windll.kernel32.GetShortPathNameW(path, None, 0)  # type: ignore[attr-defined]
    if not size:
        return path
    buf = ctypes.create_unicode_buffer(size)
    ctypes.windll.kernel32.GetShortPathNameW(path, buf, size)  # type: ignore[attr-defined]
    return buf.value or path


def command_word(path: str) -> str:
    """A Windows program path as the first word of a hook's command line,
    which Claude Code runs in Git Bash and other agents in cmd.exe or
    PowerShell: forward slashes (bash reads a backslash as an escape), the
    8.3 name when the path has a space, double quotes when it still has one
    (bash and cmd.exe read those; PowerShell would need ``&`` before them)."""
    if " " in path:
        with contextlib.suppress(OSError, AttributeError, ValueError):
            path = _short_path(path)
    path = path.replace("\\", "/")
    return f'"{path}"' if re.search(r"[\s&|<>^%()]", path) else path


def wezterm_binary() -> str:
    """``wezterm`` on PATH, else where its installer puts it (it does not
    always add itself to PATH); the bare name when neither has it."""
    found = shutil.which("wezterm")
    if found:
        return found
    for root in (os.environ.get("ProgramFiles"), os.environ.get("LOCALAPPDATA")):
        exe = Path(root, "WezTerm", "wezterm.exe") if root else None
        if exe is not None and exe.is_file():
            return str(exe)
    return "wezterm"



def _alive(pid: int) -> bool:
    try:
        return _started(_kernel32(), pid) is not None
    except (OSError, AttributeError, ValueError):
        return False


def wezterm_socket(folder: Path | None = None, alive: Any = None) -> str:  # noqa: ANN401
    """The full path of the running WezTerm GUI's socket, "" when none runs.
    Outside a WezTerm pane, ``wezterm.exe cli`` finds the GUI through the
    folder's ``sock`` link, whose target is a bare name that it then connects
    to relative to its own working folder: from anywhere but that folder it
    fails ("failed to connect to Socket(gui-sock-…)"). A daemon started at
    logon is outside every pane, so it names the socket itself: the newest
    ``gui-sock-<pid>`` whose GUI still runs."""
    folder = folder or Path.home() / ".local" / "share" / "wezterm"
    alive = alive or _alive
    found: list[tuple[float, str]] = []
    with contextlib.suppress(OSError):
        for p in folder.iterdir():
            pid = p.name.removeprefix("gui-sock-")
            if pid != p.name and pid.isdigit() and alive(int(pid)):
                with contextlib.suppress(OSError):
                    found.append((p.stat().st_mtime, str(p)))
    return max(found)[1] if found else ""

def with_env(argv: list[str], env: dict[str, str]) -> list[str]:
    """``argv`` started with ``env`` added where there is no env(1) to do it
    (a program WezTerm opens takes no environment of its own): through this
    Python, which waits for it and leaves Ctrl+C to it."""
    code = ("import os,signal,subprocess,sys;signal.signal(signal.SIGINT,signal.SIG_IGN);"
            "a=sys.argv[1:];i=a.index('--');os.environ.update(x.split('=',1) for x in a[:i]);"
            "sys.exit(subprocess.call(a[i+1:]))")
    return [sys.executable, "-c", code, *(f"{k}={v}" for k, v in env.items()), "--", *argv]


# what runs between an agent and its hook: none of them is the agent
_NOT_AGENT = frozenset({"python", "pythonw", "py", "bash", "sh", "dash", "zsh", "cmd",
                        "powershell", "pwsh", "env", "uv", "uvx", "axor-wrap"})
_QUERY_LIMITED = 0x1000      # PROCESS_QUERY_LIMITED_INFORMATION
_STILL_ACTIVE = 259


def _kernel32() -> Any:  # noqa: ANN401
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    return k32


def _started(k32: Any, pid: int) -> int | None:  # noqa: ANN401
    """When process ``pid`` started (a FILETIME), while it runs; None once
    it has ended or cannot be looked at."""
    import ctypes
    from ctypes import wintypes

    handle = k32.OpenProcess(_QUERY_LIMITED, False, pid)
    if not handle:
        return None
    try:
        code = wintypes.DWORD()
        times = [wintypes.FILETIME() for _ in range(4)]
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != _STILL_ACTIVE:
            return None
        if not k32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return None
        return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
    finally:
        k32.CloseHandle(handle)


def _processes(k32: Any) -> dict[int, tuple[int, str]]:  # noqa: ANN401
    """pid -> (parent pid, image name) of every process, from a snapshot."""
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):   # PROCESSENTRY32W
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]

    snap = k32.CreateToolhelp32Snapshot(0x2, 0)       # TH32CS_SNAPPROCESS
    if not snap or snap == ctypes.c_void_p(-1).value:
        return {}
    out: dict[int, tuple[int, str]] = {}
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(Entry)
        more = k32.Process32FirstW(snap, ctypes.byref(entry))
        while more:
            out[entry.th32ProcessID] = (entry.th32ParentProcessID, entry.szExeFile)
            more = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return out


def agent_process() -> str:
    """The agent this hook runs under, as ``pid:start:image``: the nearest
    ancestor that is not a shell, Python or a launcher. A terminal that
    cannot say what runs in its pane (WezTerm on Windows has no tty to ask
    ``ps`` about) is asked instead whether this process still runs. "" when
    there is none to name."""
    if not IS_WINDOWS:
        return _agent_process_proc() if in_wsl() else ""
    try:
        k32 = _kernel32()
        procs = _processes(k32)
        pid, child_start = os.getpid(), _started(k32, os.getpid())
        for _ in range(16):
            parent = procs.get(pid, (0, ""))[0]
            if not parent or parent not in procs or child_start is None:
                return ""
            start = _started(k32, parent)
            if start is None or start > child_start:
                return ""        # gone, or its pid already went to a younger process
            image = procs[parent][1]
            stem = image.lower().removesuffix(".exe")
            if stem not in _NOT_AGENT and not stem.startswith("python"):
                return f"{parent}:{start}:{image}"
            pid, child_start = parent, start
    except (OSError, AttributeError, ValueError):
        return ""
    return ""


def _proc_started(pid: int) -> int | None:
    """Linux: when ``pid`` started (clock ticks since boot, /proc/<pid>/stat)."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
            stat = f.read()
        return int(stat.rpartition(")")[2].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def _agent_process_proc() -> str:
    """``agent_process`` in WSL: a pane of the Windows WezTerm has no tty
    there to ask ``ps`` about either, so the agent is named the same way."""
    try:
        pid, child_start = os.getpid(), _proc_started(os.getpid())
        for _ in range(16):
            with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
                parent = int(f.read().rpartition(")")[2].split()[1])
            start = _proc_started(parent)
            if parent <= 1 or start is None or child_start is None or start > child_start:
                return ""
            with open(f"/proc/{parent}/comm", encoding="utf-8") as f:
                image = f.read().strip()
            if image.lower() not in _NOT_AGENT and not image.lower().startswith("python"):
                return f"{parent}:{start}:{image}"
            pid, child_start = parent, start
    except (OSError, ValueError, IndexError):
        return ""
    return ""


def wsl_wezterm() -> str:
    """WSL: the Windows WezTerm's own ``wezterm.exe`` (its CLI reaches the
    GUI's panes, a WSL tab's too); "" when it is not installed."""
    found = shutil.which("wezterm.exe")
    if found:
        return found
    for exe in (Path("/mnt/c/Program Files/WezTerm/wezterm.exe"),):
        if exe.is_file():
            return str(exe)
    return ""


def wsl_distro() -> str:
    """WSL: this distro's name, for ``wsl.exe -d``. A session a hook recorded
    here names it first: WSL itself set that in the session's terminal. A
    service started by systemd has none of its own, so one in its environment
    was written by hand, and a wrong one ("Ubuntu" for "Ubuntu-24.04") made
    every session started from the phone fail; it counts only when no session
    says. "" (the user's default distro) when nothing does."""
    from axor_wrap.remote import registry

    for rec in registry.load_all():   # newest first
        name = str((rec.get("terminal") or {}).get("WSL_DISTRO_NAME") or "")
        if name:
            return name
    return os.environ.get("WSL_DISTRO_NAME", "")


def process_running(tag: str) -> str:
    """The image name of the process ``agent_process`` named, while that very
    process (not a later one given its pid) runs; "" otherwise."""
    pid, _, rest = tag.partition(":")
    start, _, image = rest.partition(":")
    if not pid.isdigit() or not start.isdigit():
        return ""
    if not IS_WINDOWS:
        return image if _proc_started(int(pid)) == int(start) else ""
    try:
        return image if _started(_kernel32(), int(pid)) == int(start) else ""
    except (OSError, AttributeError, ValueError):
        return ""


def process_started(pid: int) -> int | None:
    """Windows: when ``pid`` started (a FILETIME), while it runs; None once
    it has ended or cannot be looked at."""
    try:
        return _started(_kernel32(), pid)
    except (OSError, AttributeError, ValueError):
        return None


def process_tree(pid: int, started: int | None = None) -> list[int]:
    """Windows: ``pid`` and every process it started, and they started, that
    still run. Windows has no process groups and ends no tree with its root:
    the tree is told by each process's parent in a snapshot, a child counting
    only when it started after its parent (a number given again to a younger
    process is not of it). ``started``: when ``pid`` started, as noted while
    it ran: a root that ended still leads to what it left running, and a
    root whose number went to another process leads to nothing."""
    try:
        k32 = _kernel32()
        procs = _processes(k32)
        now = _started(k32, pid)
        if started is not None and now is not None and now != started:
            return []
        root = started if started is not None else now
        if pid <= 0 or root is None:
            return []
        out, todo, seen = ([pid] if now is not None else []), [(pid, root)], {pid}
        while todo:
            parent, at = todo.pop()
            for child, (ppid, _image) in procs.items():
                if ppid != parent or child in seen:
                    continue
                began = _started(k32, child)
                if began is not None and began >= at:
                    seen.add(child)
                    out.append(child)
                    todo.append((child, began))
        return out
    except (OSError, AttributeError, ValueError):
        return []


def kill_tree(pid: int, started: int | None = None) -> bool:
    """Windows: end :func:`process_tree` at once, the way Stop ends the
    daemon (``taskkill /T /F``): a console process has no SIGTERM to take.
    Whether there was anything to end."""
    pids = process_tree(pid, started)
    if not pids:
        return False
    try:
        subprocess.run(["taskkill", "/T", "/F", *(w for p in pids for w in ("/PID", str(p)))],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=30, check=False, creationflags=CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


# the user's own environment; the machine's (HKLM) is never written
USER_ENV_KEY = "Environment"


def _same_dir(a: str, b: str) -> bool:
    import ntpath

    return ntpath.normcase(ntpath.normpath(a.strip())) == ntpath.normcase(ntpath.normpath(b.strip()))


def _read_user_path(key: str) -> tuple[str | None, int]:
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
        try:
            value, kind = winreg.QueryValueEx(k, "Path")
        except FileNotFoundError:
            return None, winreg.REG_EXPAND_SZ
    return str(value), kind


def _write_user_path(key: str, value: str | None, kind: int) -> None:
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_SET_VALUE) as k:
        if value is None:
            winreg.DeleteValue(k, "Path")
        else:
            winreg.SetValueEx(k, "Path", 0, kind, value)


def _broadcast() -> None:
    """Tell running programs (Explorer, so what it starts next) that the
    environment changed."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32")  # type: ignore[attr-defined]
    user32.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                                           wintypes.LPCWSTR, wintypes.UINT, wintypes.UINT,
                                           ctypes.POINTER(ctypes.c_size_t)]
    result = ctypes.c_size_t()
    # HWND_BROADCAST, WM_SETTINGCHANGE, SMTO_ABORTIFHUNG
    user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000,
                               ctypes.byref(result))


def user_path_prepend(folder: str, key: str = USER_ENV_KEY) -> bool:
    """``folder`` first on this user's PATH (HKCU), every other entry kept as
    it was; True when that changed anything. New programs see it, not the
    ones already running."""
    value, kind = _read_user_path(key)
    parts = value.split(";") if value else []
    if parts and _same_dir(parts[0], folder):
        return False
    rest = [p for p in parts if not (p.strip() and _same_dir(p, folder))]
    _write_user_path(key, ";".join([folder, *rest]), kind)
    _broadcast()
    return True


def user_path_remove(folder: str, key: str = USER_ENV_KEY) -> bool:
    """``folder`` off this user's PATH, every other entry left as it is;
    True when it was there."""
    value, kind = _read_user_path(key)
    if not value:
        return False
    parts = value.split(";")
    kept = [p for p in parts if not (p.strip() and _same_dir(p, folder))]
    if len(kept) == len(parts):
        return False
    rest = ";".join(kept)
    _write_user_path(key, rest if rest.strip(";") else None, kind)
    _broadcast()
    return True


def write_private(path: Path, data: Any) -> None:  # noqa: ANN401 - JSON
    """``data`` as JSON at ``path``, whole or not at all, readable by this
    user only (0600; on Windows, this user's ACL)."""
    import json
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.chmod(tmp, 0o600)
        protect(tmp)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def read_list(path: Path) -> list:
    """The JSON list at ``path``; [] when there is none or it is not one."""
    import json

    try:
        got = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return got if isinstance(got, list) else []
