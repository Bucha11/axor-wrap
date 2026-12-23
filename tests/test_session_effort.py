"""A Claude Code session's effort, for the phone's picker: it showed none,
and its model was named wrong. The last /effort the session took, else Claude
Code's setting for its model, else its default one."""
from __future__ import annotations

import json
from pathlib import Path

from axor_wrap.remote.transcript import effort


def _lines(path: Path, *texts: str) -> str:
    path.write_text("".join(json.dumps({"type": "user", "message": {"role": "user", "content": t}}) + "\n"
                            for t in texts), encoding="utf-8")
    return str(path)


def test_the_last_effort_the_session_took(tmp_path: Path) -> None:
    t = _lines(tmp_path / "s.jsonl",
               "<local-command-stdout>Set effort level to high (saved as your default for new "
               "sessions): Comprehensive</local-command-stdout>",
               "<local-command-stdout>Set effort level to low (this session only)</local-command-stdout>")
    assert effort(t, "claude-opus-5-6", str(tmp_path / "none.json")) == "low"


def test_else_the_setting_for_its_model_else_the_default(tmp_path: Path) -> None:
    t = _lines(tmp_path / "s.jsonl", "hello")
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"effortLevel": "xhigh",
                                    "modelSettings": {"claude-sonnet-5-5": {"effortLevel": "medium"}}}))
    assert effort(t, "claude-sonnet-5-5", str(settings)) == "medium"
    assert effort(t, "claude-opus-5-6", str(settings)) == "xhigh"
    assert effort(t, "claude-opus-5-6", str(tmp_path / "none.json")) == ""
    settings.write_text(json.dumps({"effortLevel": "turbo"}))      # no level Claude Code has
    assert effort(t, "claude-opus-5-6", str(settings)) == ""
