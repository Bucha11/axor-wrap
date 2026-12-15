"""``axor-wrap daemon`` as this user's background service: on from login on.

Linux: a systemd user unit, ``~/.config/systemd/user/axor-wrap.service``.
macOS: a LaunchAgent, ``~/Library/LaunchAgents/net.useaxor.axor-wrap.plist``.
Either way the daemon's output goes to ``~/.axor/daemon.log``, and it runs with
this interpreter and the PATH of the shell that installed it (so it finds
``claude`` and ``codex`` where that shell does).

Windows: a Task Scheduler task, ``axor-wrap``, run at this user's logon with
this user's rights (no administrator), defined by ``~/.axor/axor-wrap-task.xml``.
The task runs :func:`supervise` under ``pythonw`` (no window), which runs the
daemon with a console no one sees — so neither it nor the agents and git it
starts open a window — writes its output to the same log, and starts it again
when it ends, as ``Restart=always`` does. The daemon ends when the supervisor
does, however the task stops (``schtasks /End``, Stop-ScheduledTask, logoff):
it watches the supervisor (:func:`follow_supervisor`); and a daemon a previous
supervisor left behind is ended before a new one starts — never two daemons. It runs with the PATH of the user's
logon, which is where PowerShell finds ``claude`` and ``codex`` too.

Installing again rewrites the file and restarts the service: never a second
one. Where neither is available (WSL without systemd, a container), nothing is
installed and the caller says to run ``axor-wrap daemon`` by hand.
"""
from __future__ import annotations

import contextlib
import getpass
import os
import plistlib
import platform
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from xml.sax.saxutils import escape

from axor_wrap.windows import CREATE_NO_WINDOW

UNIT = "axor-wrap.service"
LABEL = "net.useaxor.axor-wrap"
TASK = "axor-wrap"
RESTART_S = 10.0

Run = Callable[[Sequence[str]], tuple[int, str]]


def _run(argv: Sequence[str]) -> tuple[int, str]:
    if shutil.which(argv[0]) is None:
        return 127, f"{argv[0]}: not found"
    try:
        # schtasks answers in the console's code page ("oem"), not the ANSI one
        out = subprocess.run(list(argv), capture_output=True, text=True, timeout=30, check=False,
                             encoding="oem" if sys.platform == "win32" else None, errors="replace")
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)
    return out.returncode, (out.stdout + out.stderr).strip()


def command(*, windows: bool | None = None) -> list[str]:
    """What the service runs: this interpreter, this package. On Windows the
    supervisor under ``pythonw`` (:func:`supervise`): a plain ``python``
    started at logon would open a console window."""
    if windows if windows is not None else sys.platform == "win32":
        gui = Path(sys.executable).with_name("pythonw.exe")
        return [str(gui) if gui.exists() else sys.executable, "-P", "-m", "axor_wrap.service"]
    return [sys.executable, "-P", "-m", "axor_wrap.cli", "daemon"]


def log_path(home: Path) -> Path:
    return home / ".axor" / "daemon.log"


def pid_path(home: Path) -> Path:
    """Windows: the daemon the supervisor runs, for ``service stop``."""
    return home / ".axor" / "daemon.pid"


class Systemd:
    name = "systemd user service"

    def __init__(self, home: Path, run: Run) -> None:
        self.home, self.run = home, run
        self.path = home / ".config" / "systemd" / "user" / UNIT

    def available(self) -> bool:
        # systemctl alone is not enough: WSL and containers have it without
        # a user manager to talk to
        return self.run(["systemctl", "--user", "show-environment"])[0] == 0

    def unit(self) -> str:
        def esc(text: str) -> str:
            return text.replace("%", "%%")

        log = esc(str(log_path(self.home)))
        exec_start = " ".join(f'"{esc(a)}"' if " " in a else esc(a)
                              for a in command(windows=False))
        return (
            "[Unit]\n"
            "Description=axor-wrap daemon: this machine's sessions and jobs for the "
            "Control Plane\n"
            "After=network-online.target\n\n"
            "[Service]\n"
            f"ExecStart={exec_start}\n"
            f'Environment="PATH={esc(os.environ.get("PATH", ""))}"\n'
            "Restart=always\n"
            "RestartSec=10\n"
            f"StandardOutput=append:{log}\n"
            f"StandardError=append:{log}\n\n"
            "[Install]\n"
            "WantedBy=default.target\n")

    def install(self) -> str:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        log_path(self.home).parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(self.unit(), encoding="utf-8")
        for argv in (["systemctl", "--user", "daemon-reload"],
                     ["systemctl", "--user", "enable", UNIT],
                     ["systemctl", "--user", "restart", UNIT]):
            code, out = self.run(argv)
            if code != 0:
                raise RuntimeError(f"{' '.join(argv)}: {out or code}")
        return str(self.path)

    def linger(self, *, enable: bool = True) -> tuple[bool, str]:
        """Whether systemd keeps this user's services running without a login
        (``loginctl ... Linger``) — without it, after a reboot or a WSL restart
        the user manager does not start, and neither does the daemon (nor
        /run/user/<uid>). Off, it is turned on when ``enable`` and this user
        may (no sudo); else ``(False, what to run)``."""
        user = getpass.getuser()
        code, out = self.run(["loginctl", "show-user", user, "-p", "Linger"])
        if code == 0 and out.strip() == "Linger=yes":
            return True, "on"
        if enable and self.run(["loginctl", "enable-linger", user])[0] == 0:
            return True, "turned on"
        return False, f"sudo loginctl enable-linger {user}"

    def status(self) -> tuple[bool, str]:
        code, out = self.run(["systemctl", "--user", "is-active", UNIT])
        return code == 0, out or ("active" if code == 0 else "inactive")

    def stop(self) -> None:
        self.run(["systemctl", "--user", "stop", UNIT])

    def uninstall(self) -> bool:
        if not self.path.exists():
            return False
        self.run(["systemctl", "--user", "disable", "--now", UNIT])
        self.path.unlink()
        self.run(["systemctl", "--user", "daemon-reload"])
        return True


class Launchd:
    name = "launchd agent"

    def __init__(self, home: Path, run: Run, uid: int) -> None:
        self.home, self.run = home, run
        self.path = home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
        self.domain = f"gui/{uid}"

    def available(self) -> bool:
        # the logged-in user's domain: not there over a bare ssh session
        return self.run(["launchctl", "print", self.domain])[0] == 0

    def plist(self) -> bytes:
        log = str(log_path(self.home))
        return plistlib.dumps({
            "Label": LABEL, "ProgramArguments": command(windows=False),
            "EnvironmentVariables": {"PATH": os.environ.get("PATH", "")},
            "RunAtLoad": True, "KeepAlive": True,
            "StandardOutPath": log, "StandardErrorPath": log})

    def install(self) -> str:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        log_path(self.home).parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(self.plist())
        # bootstrap refuses a label already loaded: out first, then in again
        self.run(["launchctl", "bootout", f"{self.domain}/{LABEL}"])
        code, out = self.run(["launchctl", "bootstrap", self.domain, str(self.path)])
        if code != 0:
            raise RuntimeError(f"launchctl bootstrap: {out or code}")
        return str(self.path)

    def status(self) -> tuple[bool, str]:
        code, out = self.run(["launchctl", "print", f"{self.domain}/{LABEL}"])
        state = next((line.split("=", 1)[1].strip() for line in out.splitlines()
                      if line.strip().startswith("state =")), "")
        return code == 0 and state == "running", state or ("loaded" if code == 0 else "not loaded")

    def stop(self) -> None:
        # unloaded until the next login (or `axor-wrap connect` again): with
        # KeepAlive a plain kill would start it at once
        self.run(["launchctl", "bootout", f"{self.domain}/{LABEL}"])

    def uninstall(self) -> bool:
        if not self.path.exists():
            return False
        self.stop()
        self.path.unlink()
        return True


def _windows_user() -> str:
    domain = os.environ.get("USERDOMAIN", "")
    return f"{domain}\\{getpass.getuser()}" if domain else getpass.getuser()


def _pid_alive(pid: int) -> bool:
    """Whether the process ``pid`` still runs (Windows)."""
    import ctypes

    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    handle = kernel32.OpenProcess(0x1000, False, pid)    # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
    finally:
        kernel32.CloseHandle(handle)


class TaskScheduler:
    """Windows: a task run at this user's logon. Defined in XML rather than
    with ``/SC ONLOGON`` flags: those make a trigger for any user's logon
    (administrators only), stop the task after three days and keep it from
    starting on battery; the XML's trigger is this user's alone, at
    ``LeastPrivilege`` (``/RL LIMITED``), without either limit."""

    name = "scheduled task"

    def __init__(self, home: Path, run: Run, *, user: str | None = None,
                 alive: Callable[[int], bool] | None = None) -> None:
        self.home, self.run = home, run
        self.user = user or _windows_user()
        self._alive = alive or _pid_alive
        self.path = home / ".axor" / f"{TASK}-task.xml"

    def available(self) -> bool:
        return self.run(["schtasks", "/Query", "/TN", TASK])[0] != 127

    def xml(self) -> str:
        program, *args = command(windows=True)
        user = escape(self.user)
        return (
            '<?xml version="1.0" encoding="UTF-16"?>\n'
            '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
            "  <RegistrationInfo><Description>axor-wrap daemon: this machine's jobs for the "
            "Control Plane</Description></RegistrationInfo>\n"
            f"  <Triggers><LogonTrigger><Enabled>true</Enabled><UserId>{user}</UserId>"
            "</LogonTrigger></Triggers>\n"
            f'  <Principals><Principal id="Author"><UserId>{user}</UserId>'
            "<LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel>"
            "</Principal></Principals>\n"
            "  <Settings>\n"
            "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
            "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
            "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
            "    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\n"
            "    <RestartOnFailure><Interval>PT1M</Interval><Count>999</Count></RestartOnFailure>\n"
            "  </Settings>\n"
            f'  <Actions Context="Author"><Exec><Command>{escape(program)}</Command>'
            f"<Arguments>{escape(subprocess.list2cmdline(args))}</Arguments></Exec></Actions>\n"
            "</Task>\n")

    def install(self) -> str:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(self.xml(), encoding="utf-16")
        code, out = self.run(["schtasks", "/Create", "/TN", TASK, "/XML", str(self.path), "/F"])
        if code != 0:
            raise RuntimeError(f"schtasks /Create: {out or code}")
        self.stop()            # the one running now, if any: never a second daemon
        code, out = self.run(["schtasks", "/Run", "/TN", TASK])
        if code != 0:
            raise RuntimeError(f"schtasks /Run: {out or code}")
        return str(self.path)

    def _daemon_pid(self) -> int | None:
        try:
            return int(pid_path(self.home).read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None

    def status(self) -> tuple[bool, str]:
        code, _ = self.run(["schtasks", "/Query", "/TN", TASK])
        if code != 0:
            return False, "no task"
        pid = self._daemon_pid()
        if pid is not None and self._alive(pid):
            return True, f"pid {pid}"
        return False, "the task is there, the daemon is not running"

    def stop(self) -> None:
        # the task's process is the supervisor; the daemon it runs is its own
        self.run(["schtasks", "/End", "/TN", TASK])
        pid = self._daemon_pid()
        if pid is not None:
            self.run(["taskkill", "/PID", str(pid), "/T", "/F"])
            with contextlib.suppress(OSError):
                pid_path(self.home).unlink()

    def uninstall(self) -> bool:
        if not self.path.exists():
            return False
        self.stop()
        self.run(["schtasks", "/Delete", "/TN", TASK, "/F"])
        self.path.unlink()
        return True


Manager = Systemd | Launchd | TaskScheduler


def manager(*, home: Path | None = None, system: str | None = None, run: Run | None = None,
            uid: int | None = None) -> Manager | None:
    """This machine's service manager, or None when it has none to use."""
    home = home or Path(os.environ.get("HOME") or Path.home())
    run = run or _run
    system = system or platform.system()
    if system == "Darwin":
        found: Manager = Launchd(home, run, os.getuid() if uid is None else uid)
    elif system == "Linux":
        found = Systemd(home, run)
    elif system == "Windows":
        found = TaskScheduler(home, run)
    else:
        return None
    return found if found.available() else None


BY_HAND = "axor-wrap daemon"


def install_main(found: Manager | None, say: Callable[[str], None] = print) -> int:
    """Install (or update) and start the service; say what happened."""
    if found is None:
        say("no background service here (neither systemd user services, launchd nor "
            f"Task Scheduler): keep this running yourself — {BY_HAND}")
        return 1
    try:
        where = found.install()
    except RuntimeError as exc:
        say(f"the {found.name} was not started: {exc} — run it yourself: {BY_HAND}")
        return 1
    say(f"axor-wrap daemon runs in the background ({found.name}, {where}); "
        f"log: {log_path(found.home)}")
    if isinstance(found, Systemd):
        on, what = found.linger()
        if not on:
            say("without lingering, systemd starts the daemon only once you log in — after a "
                "reboot or a WSL restart your phone would not reach this machine. Run, once: "
                f"{what}")
        elif what == "turned on":
            say("lingering turned on: the daemon starts after a reboot without a login")
    return 0


def main(action: str, found: Manager | None,
         say: Callable[[str], None] = print) -> int:
    """``axor-wrap service status|stop|uninstall``."""
    if found is None:
        say(f"no background service here — run it yourself: {BY_HAND}")
        return 1
    if action == "status":
        if not found.path.exists():
            say(f"not installed — axor-wrap connect installs it ({found.name})")
            return 1
        running, state = found.status()
        say(f"{'running' if running else 'not running'} ({state}) · {found.path} · "
            f"log: {log_path(found.home)}")
        return 0 if running else 1
    if action == "stop":
        found.stop()
        say("stopped; it starts again at the next login (or axor-wrap connect) — "
            "axor-wrap service uninstall removes it")
        return 0
    say(f"removed {found.path}" if found.uninstall() else "not installed")
    return 0


SUPERVISOR_ENV = "AXOR_SUPERVISOR_PID"


def follow_supervisor(*, environ: dict[str, str] | None = None,
                      wait: Callable[[int], bool] | None = None,
                      leave: Callable[[], None] | None = None) -> bool:
    """In the daemon (Windows): end when the supervisor that started it ends.
    Stop-ScheduledTask, ``schtasks /End`` and logoff end only the supervisor, and
    the venv's python.exe lets its children break away from any job, so nothing
    else takes the daemon with it. Holds a handle to the supervisor (so a pid
    used again later is not mistaken for it) and waits on it in a thread.
    Returns whether it is following one."""
    raw = (environ if environ is not None else os.environ).get(SUPERVISOR_ENV, "")
    if not raw.isdigit():
        return False
    pid = int(raw)
    wait = wait or _wait_for_exit
    leave = leave or (lambda: os._exit(0))

    def watch() -> None:
        if wait(pid):
            leave()
    import threading

    threading.Thread(target=watch, name="axor-supervisor", daemon=True).start()
    return True


def _wait_for_exit(pid: int) -> bool:
    """Windows: block until process ``pid`` ends. True when it ended (or was
    already gone); False when it cannot be watched."""
    import ctypes

    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return True                     # gone already: its daemon is left behind
    try:
        return kernel32.WaitForSingleObject(handle, 0xFFFFFFFF) == 0
    finally:
        kernel32.CloseHandle(handle)


def _end_left_behind(home: Path, run: Run, alive: Callable[[int], bool]) -> None:
    """A daemon a previous supervisor started and did not take with it."""
    try:
        pid = int(pid_path(home).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return
    if pid != os.getpid() and alive(pid):
        run(["taskkill", "/PID", str(pid), "/T", "/F"])


def supervise(*, home: Path | None = None, popen: Callable[..., subprocess.Popen] = subprocess.Popen,
              rest: Callable[[float], None] = time.sleep, rounds: int | None = None,
              run: Run | None = None,
              alive: Callable[[int], bool] | None = None) -> int:
    """Windows: what the scheduled task runs (``pythonw -m axor_wrap.service``).
    Runs ``axor-wrap daemon`` with a console of its own that no one sees, its
    output to the log, and again ``RESTART_S`` after it ends."""
    home = home or Path(os.environ.get("HOME") or Path.home())
    log_path(home).parent.mkdir(parents=True, exist_ok=True)
    python = Path(sys.executable).with_name("python.exe")
    argv = [str(python) if python.exists() else sys.executable,
            "-X", "utf8", "-P", "-m", "axor_wrap.cli", "daemon"]
    _end_left_behind(home, run or _run, alive or _pid_alive)
    done = 0
    while rounds is None or done < rounds:
        with open(log_path(home), "ab") as log:
            child = popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                          creationflags=CREATE_NO_WINDOW,
                          env={**os.environ, SUPERVISOR_ENV: str(os.getpid())})
            with contextlib.suppress(OSError):
                pid_path(home).write_text(str(child.pid), encoding="utf-8")
            child.wait()
        done += 1
        rest(RESTART_S)
    return 0


if __name__ == "__main__":
    raise SystemExit(supervise())
