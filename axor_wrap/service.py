"""``axor-wrap daemon`` as this user's background service: on from login on.

Linux: a systemd user unit, ``~/.config/systemd/user/axor-wrap.service``.
macOS: a LaunchAgent, ``~/Library/LaunchAgents/net.useaxor.axor-wrap.plist``.
Either way the daemon's output goes to ``~/.axor/daemon.log``, and it runs with
this interpreter and the PATH of the shell that installed it (so it finds
``claude`` and ``codex`` where that shell does).

Installing again rewrites the file and restarts the service: never a second
one. Where neither is available (WSL without systemd, a container), nothing is
installed and the caller says to run ``axor-wrap daemon`` by hand.
"""
from __future__ import annotations

import os
import plistlib
import platform
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

UNIT = "axor-wrap.service"
LABEL = "net.useaxor.axor-wrap"

Run = Callable[[Sequence[str]], tuple[int, str]]


def _run(argv: Sequence[str]) -> tuple[int, str]:
    if shutil.which(argv[0]) is None:
        return 127, f"{argv[0]}: not found"
    try:
        out = subprocess.run(list(argv), capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)
    return out.returncode, (out.stdout + out.stderr).strip()


def command() -> list[str]:
    """What the service runs: this interpreter, this package."""
    return [sys.executable, "-m", "axor_wrap.cli", "daemon"]


def log_path(home: Path) -> Path:
    return home / ".axor" / "daemon.log"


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
        exec_start = " ".join(f'"{esc(a)}"' if " " in a else esc(a) for a in command())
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
            "Label": LABEL, "ProgramArguments": command(),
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


def manager(*, home: Path | None = None, system: str | None = None, run: Run | None = None,
            uid: int | None = None) -> Systemd | Launchd | None:
    """This machine's service manager, or None when it has none to use."""
    home = home or Path(os.environ.get("HOME") or Path.home())
    run = run or _run
    system = system or platform.system()
    if system == "Darwin":
        found: Systemd | Launchd = Launchd(home, run, os.getuid() if uid is None else uid)
    elif system == "Linux":
        found = Systemd(home, run)
    else:
        return None
    return found if found.available() else None


BY_HAND = "axor-wrap daemon"


def install_main(found: Systemd | Launchd | None, say: Callable[[str], None] = print) -> int:
    """Install (or update) and start the service; say what happened."""
    if found is None:
        say("no background service here (neither systemd user services nor launchd): "
            f"keep this running yourself — {BY_HAND}")
        return 1
    try:
        where = found.install()
    except RuntimeError as exc:
        say(f"the {found.name} was not started: {exc} — run it yourself: {BY_HAND}")
        return 1
    say(f"axor-wrap daemon runs in the background ({found.name}, {where}); "
        f"log: {log_path(found.home)}")
    return 0


def main(action: str, found: Systemd | Launchd | None,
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
