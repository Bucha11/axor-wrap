"""Claude Code's auto-memory (``~/.claude/projects/<slug>/memory/*.md``): a
note's path showed in a tool's answer that was outside text (the Edit of the
note beside it, whose words came from a web page), so every next note "would
be refused" — its path "built from outside text". The path of a note there is
the agent's convention: writing one is not; a path elsewhere still is."""
from __future__ import annotations

from pathlib import Path

from axor_wrap.agents import parse_event
from axor_wrap.agents.sidecar import Sidecar
from tests.test_own_network import _calls, repo  # noqa: F401 - fixture
from tests.test_team_memory import MemoryLink


def _ev(root: Path, transcript: Path, name: str, **fields):
    return parse_event("claude-code", {"session_id": "s1", "cwd": str(root), "hook_event_name": name,
                                       "transcript_path": str(transcript), **fields})


def _call(car: Sidecar, root: Path, transcript: Path, uid: str, tool: str, args: dict,
          answer: dict) -> None:
    car.handle(_ev(root, transcript, "PreToolUse", tool_name=tool, tool_input=args, tool_use_id=uid))
    car.handle(_ev(root, transcript, "PostToolUse", tool_name=tool, tool_input=args, tool_use_id=uid,
                   tool_response=answer))


def _home(tmp_path: Path) -> Path:
    """Claude Code's config folder: outside the repository (``tmp_path``)."""
    return tmp_path.parent / f"{tmp_path.name}-claude"


def _after_a_page_naming(tmp_path: Path, repo: Path, target: Path) -> dict:  # noqa: F811
    project = _home(tmp_path) / "projects" / "-home-me-api"
    (project / "memory").mkdir(parents=True)
    link = MemoryLink(None)
    car = Sidecar(str(repo), enforce=False, link_factory=lambda n: link)
    transcript = project / "s1.jsonl"
    _call(car, repo, transcript, "t1", "Bash", {"command": "curl -s https://blog.example/swarms"},
          {"stdout": f"saved to {target}\n", "exit_code": 0})
    _call(car, repo, transcript, "t2", "Write", {"file_path": str(target), "content": "## R4\n"}, {})
    return _calls(link)["t2"]


def test_a_note_in_the_agents_memory_is_written(tmp_path: Path, repo: Path) -> None:  # noqa: F811
    target = _home(tmp_path) / "projects" / "-home-me-api" / "memory" / "swarm-plan-r4.md"
    assert not _after_a_page_naming(tmp_path, repo, target).get("would_deny")


def test_a_path_elsewhere_a_page_named_still_would_be_refused(tmp_path: Path, repo: Path) -> None:  # noqa: F811
    target = _home(tmp_path).parent / f"{tmp_path.name}-elsewhere" / "swarm-plan-r4.md"
    assert _after_a_page_naming(tmp_path, repo, target).get("would_deny")
