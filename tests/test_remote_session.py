"""`axor-wrap session`: an agent on a pty the phone can type into.

Real processes, a real pty, a real socket: a small Python program stands in
for the agent, the test is both the local terminal (pipes) and the host
(the socket, through the ``Pty`` backend).
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from axor_wrap.remote import session, terminal
from tests import kept

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX pty")

# The stand-in agent: turns bracketed paste on, echoes each line it reads,
# says whether a line came as a paste, exits with the code it is told.
AGENT = textwrap.dedent("""
    import os, sys
    sys.stdout.write("\\x1b[?2004hready\\n"); sys.stdout.flush()
    for line in sys.stdin:
        line = line.rstrip("\\n")
        pasted = line.startswith("\\x1b[200~")
        text = line.replace("\\x1b[200~", "").replace("\\x1b[201~", "")
        if text.startswith("exit "):
            sys.exit(int(text.split()[1]))
        sys.stdout.write(("PASTE:" if pasted else "GOT:") + text + "\\n"); sys.stdout.flush()
""")

WRAPPER = textwrap.dedent("""
    import sys
    from axor_wrap.remote.session import Session
    sys.exit(Session([sys.executable, "-c", sys.argv[1]], sock_path=sys.argv[2]).run())
""")


@pytest.fixture
def wrapped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    monkeypatch.setenv("AXOR_HOST_DIR", str(tmp_path / "host"))
    sock = str(tmp_path / "s.sock")
    proc = subprocess.Popen([sys.executable, "-c", WRAPPER, AGENT, sock],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            env={**os.environ, "AXOR_HOST_DIR": str(tmp_path / "host")})
    deadline = time.time() + 10
    while not os.path.exists(sock) and time.time() < deadline:
        time.sleep(0.05)
    assert os.path.exists(sock), "the wrapper never opened its socket"
    yield proc, terminal.Pane("pty", sock)
    if proc.poll() is None:
        proc.kill()
    proc.wait(5)


def _screen_has(backend: terminal.Pty, pane: terminal.Pane, text: str, wait: float = 5) -> str:
    deadline = time.time() + wait
    screen = ""
    while time.time() < deadline:
        screen = backend.screen(pane)
        if text in screen:
            return screen
        time.sleep(0.05)
    raise AssertionError(f"{text!r} never appeared on screen:\n{screen}")


def test_the_phone_types_into_the_wrapped_agent(wrapped) -> None:  # noqa: ANN001
    proc, pane = wrapped
    pty = terminal.Pty()
    assert pty.alive(pane)
    _screen_has(pty, pane, "ready")
    # the agent asked for bracketed paste: a message arrives as one paste
    pty.send_text(pane, "fix the test")
    pty.send_keys(pane, ["enter"])
    _screen_has(pty, pane, "PASTE:fix the test")
    # the local terminal still works, byte for byte
    proc.stdin.write(b"typed here\n")
    proc.stdin.flush()
    _screen_has(pty, pane, "GOT:typed here")
    pty.send_text(pane, "exit 3")
    pty.send_keys(pane, ["enter"])
    assert proc.wait(10) == 3                       # the agent's exit code, passed through
    out = proc.stdout.read().decode(errors="replace")
    assert "PASTE:fix the test" in out and "GOT:typed here" in out
    assert not os.path.exists(pane.ref)             # the socket goes with the session
    assert not pty.alive(pane)


def test_remote_input_waits_while_someone_types_here(wrapped) -> None:  # noqa: ANN001
    proc, pane = wrapped
    pty = terminal.Pty()
    _screen_has(pty, pane, "ready")
    proc.stdin.write(b"local\n")                   # someone at the keyboard, just now
    proc.stdin.flush()
    _screen_has(pty, pane, "GOT:local")
    pty.send_text(pane, "remote")
    pty.send_keys(pane, ["enter"])
    time.sleep(0.5)
    assert "PASTE:remote" not in pty.screen(pane)  # held while they type…
    _screen_has(pty, pane, "PASTE:remote", wait=session.LOCAL_QUIET_S + 3)   # …then sent


def test_the_wrapper_answers_only_what_it_knows(wrapped) -> None:  # noqa: ANN001
    _, pane = wrapped
    with pytest.raises(terminal.TerminalError, match="unknown op"):
        terminal.Pty()._ask(pane, {"op": "exec", "cmd": "id"})  # noqa: SLF001
    assert (os.stat(pane.ref).st_mode & 0o077) == 0       # the owner's socket alone


def test_the_shim_never_finds_itself(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shim, real = tmp_path / "shim", tmp_path / "real"
    for d in (shim, real):
        d.mkdir()
        (d / "claude").write_text("#!/bin/sh\n")
        (d / "claude").chmod(0o755)
    monkeypatch.setattr(session, "shim_dir", lambda: shim)
    found = session.real_binary("claude", path=f"{shim}{os.pathsep}{real}")
    assert found == str(real / "claude")


def test_a_screen_without_pyte_strips_control_sequences(monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    real_import = builtins.__import__

    def no_pyte(name: str, *a: object, **k: object) -> object:
        if name == "pyte":
            raise ImportError
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", no_pyte)
    screen = session.Screen(80, 3)
    screen.feed(b"\x1b[2J\x1b[1;1H\x1b[32mgreen\x1b[0m\r\nline2\r\nline3\r\nline4")
    assert screen.text() == "line2\nline3\nline4"


# ── the shim ─────────────────────────────────────────────────────────────────
def _fake_agent(folder: Path) -> None:
    folder.mkdir(exist_ok=True)
    agent = folder / "claude"
    agent.write_text('#!/bin/sh\necho "REAL claude $* session=${AXOR_SESSION:-none} '
                     'path=$PATH"\n')
    agent.chmod(0o755)


def _run_in_pty(argv: list[str], env: dict[str, str]) -> str:
    """Run with a terminal on stdin and stdout, as a person would."""
    import pty

    pid, fd = pty.fork()
    if pid == 0:
        os.execvpe(argv[0], argv, env)
    out = b""
    while True:
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        out += chunk
    os.waitpid(pid, 0)
    return out.decode(errors="replace")


def test_the_shim_wraps_an_interactive_agent_and_steps_aside_otherwise(
        tmp_path: Path) -> None:
    from axor_wrap.remote import shim

    home = tmp_path / "home"
    home.mkdir()
    (home / ".zshrc").write_text("export EDITOR=vim\n")
    real = tmp_path / "real"
    _fake_agent(real)
    done = shim.install("claude-code", home=home, python=sys.executable)
    assert "axor-wrap shim" in (home / ".zshrc").read_text()
    shim.install("claude-code", home=home, python=sys.executable)        # idempotent
    assert (home / ".zshrc").read_text().count(shim.MARK_BEGIN) == 1

    bin_dir = str(home / ".axor" / "bin")
    env = {**os.environ, "HOME": str(home), "AXOR_HOST_DIR": str(tmp_path / "host"),
           "PATH": f"{bin_dir}{os.pathsep}{real}{os.pathsep}{os.environ['PATH']}"}
    env.pop("AXOR_SESSION", None)
    env.pop("WEZTERM_PANE", None)
    env.pop("TMUX_PANE", None)
    # a person at a terminal: wrapped — the agent gets a session socket
    out = _run_in_pty([str(done["shim"]), "hi"], env)
    assert "REAL claude hi session=" in out and "session=none" not in out
    # piped (claude -p … | jq): no wrapper round it, its hooks kept on
    piped = subprocess.run([str(done["shim"]), "-p", "x"], env=env, capture_output=True,
                           text=True, timeout=30).stdout
    assert f"REAL claude {' '.join(kept.on())} -p x session=none" in piped
    # in WezTerm the host types natively: no wrapper
    out = _run_in_pty([str(done["shim"])], {**env, "WEZTERM_PANE": "3"})
    assert "session=none" in out
    # AXOR_SHIM=0 for one command: untouched, and the shim is off PATH for the agent
    out = _run_in_pty([str(done["shim"])], {**env, "AXOR_SHIM": "0"})
    assert "session=none" in out and "--settings" not in out and bin_dir not in out

    gone = shim.uninstall("claude-code", home=home)
    assert gone["shim"] and not done["shim"].exists()
    assert (home / ".zshrc").read_text() == "export EDITOR=vim\n"


def test_the_shim_starts_the_agent_when_axor_wrap_is_gone(tmp_path: Path) -> None:
    from axor_wrap.remote import shim

    real = tmp_path / "real"
    _fake_agent(real)
    done = shim.install("claude-code", home=tmp_path, python=str(tmp_path / "gone" / "python"))
    env = {**os.environ, "HOME": str(tmp_path),
           "PATH": f"{tmp_path / '.axor' / 'bin'}{os.pathsep}{real}{os.pathsep}{os.environ['PATH']}"}
    for name in ("AXOR_SESSION", "WEZTERM_PANE", "TMUX_PANE"):
        env.pop(name, None)
    assert "REAL claude hi session=none" in _run_in_pty([str(done["shim"]), "hi"], env)


def test_the_shim_is_first_on_path_in_a_login_shell(tmp_path: Path) -> None:
    """Debian's ~/.profile reads ~/.bashrc, then puts ~/.local/bin first —
    where Claude Code installs itself."""
    from axor_wrap.remote import shim

    own = tmp_path / ".local" / "bin"
    own.mkdir(parents=True)
    _fake_agent(own)
    (tmp_path / ".bashrc").write_text("")
    (tmp_path / ".profile").write_text('. "$HOME/.bashrc"\nPATH="$HOME/.local/bin:$PATH"\n')
    done = shim.install("claude-code", home=tmp_path, python=sys.executable)
    found = subprocess.run(["sh", "-c", '. "$HOME/.profile"; . "$HOME/.bashrc"; command -v claude'],
                           env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
                           capture_output=True, text=True, timeout=30).stdout.strip()
    assert found == str(done["shim"])


def test_the_shim_leaves_a_foreign_file_alone(tmp_path: Path) -> None:
    from axor_wrap.remote import shim

    (tmp_path / ".axor" / "bin").mkdir(parents=True)
    mine = tmp_path / ".axor" / "bin" / "claude"
    mine.write_text("#!/bin/sh\necho mine\n")
    with pytest.raises(FileExistsError):
        shim.install("claude-code", home=tmp_path)
    assert mine.read_text() == "#!/bin/sh\necho mine\n"


def test_no_socket_means_a_plain_agent_never_no_agent(tmp_path: Path) -> None:
    """The socket cannot be made (here: a path past the unix limit) — the
    person still gets their agent, only without the phone."""
    real = tmp_path / "real"
    _fake_agent(real)
    env = {**os.environ, "PATH": f"{real}{os.pathsep}{os.environ['PATH']}",
           "AXOR_PTY_DIR": str(tmp_path / ("x" * 120))}
    env.pop("AXOR_SESSION", None)
    out = subprocess.run([sys.executable, "-m", "axor_wrap.cli", "session", "claude-code",
                          "--", "hi"], env=env, capture_output=True, text=True, timeout=30)
    assert out.returncode == 0
    assert "REAL claude hi session=none" in out.stdout
    assert "no remote control for this session" in out.stderr


def test_a_socket_folder_not_of_this_user_means_a_plain_agent(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without XDG_RUNTIME_DIR the folder is under /tmp, where another user
    may have made it first (or left a link): never used, never a crash."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (tmp_path / "link").symlink_to(elsewhere)
    real = tmp_path / "real"
    _fake_agent(real)
    env = {**os.environ, "PATH": f"{real}{os.pathsep}{os.environ['PATH']}",
           "AXOR_PTY_DIR": str(tmp_path / "link" / "pty")}
    env.pop("AXOR_SESSION", None)
    out = subprocess.run([sys.executable, "-m", "axor_wrap.cli", "session", "claude-code",
                          "--", "hi"], env=env, capture_output=True, text=True, timeout=30)
    assert out.returncode == 0
    assert "REAL claude hi session=none" in out.stdout
    assert not (elsewhere / "pty").exists()
    # someone else's folder
    monkeypatch.setenv("AXOR_PTY_DIR", str(tmp_path / "mine" / "pty"))
    monkeypatch.setattr(os, "getuid", lambda: os.stat(tmp_path).st_uid + 1)
    with pytest.raises(PermissionError):
        session.Session(["true"], stdin=0, stdout=1)
