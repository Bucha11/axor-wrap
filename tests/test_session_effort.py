"""A Claude Code session's effort, for the phone's picker: it showed none,
and its model was named wrong. The last /effort the session took, else Claude
Code's setting for its model, else its default one."""
from __future__ import annotations

import json
from pathlib import Path

from axor_wrap.remote.transcript import effort, model, set_model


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


def _said(text: str) -> dict:
    return {"type": "user", "message": {"role": "user",
                                        "content": f"<local-command-stdout>{text}</local-command-stdout>"}}


def _answer(name: str, level: str) -> dict:
    return {"type": "assistant", "effort": level, "message": {"role": "assistant", "model": name, "content": []}}


def _write(path: Path, *lines: dict) -> str:
    path.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
    return str(path)


def test_a_model_just_picked_shows_before_its_first_answer(tmp_path: Path) -> None:
    t = tmp_path / "s.jsonl"
    old, new = _answer("claude-opus-5-5", "high"), _answer("claude-opus-5-6", "high")
    picked = _said("Set model to `Sonnet 5.6` and saved as your default for new sessions")
    assert model(_write(t, old, picked)) == "claude-sonnet-5-6"
    assert model(_write(t, old, picked, new)) == "claude-opus-5-6"             # what answers, wins
    assert model(_write(t, old, _said("Kept model as `Opus 5.5`"))) == "claude-opus-5-5"
    assert model(_write(t, old, _said("Set model to `kimi-k3` for this session only"))) == "kimi-k3"


def test_the_effort_is_the_answers_and_not_a_quote_of_the_words(tmp_path: Path) -> None:
    t = tmp_path / "s.jsonl"
    quote = {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "content": "<local-command-stdout>Set effort level to max</local-command-stdout>"}]}}
    assert effort(_write(t, _answer("claude-opus-5-6", "medium"), quote)) == "medium"
    assert effort(_write(t, _answer("claude-opus-5-6", "medium"),
                         _said("Set effort level to low (this session only)"), quote)) == "low"


def test_a_new_session_shows_the_model_its_settings_start_it_on(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"model": "opus", "effortLevel": "xhigh"}))
    assert model(_lines(tmp_path / "s.jsonl", "hello")) == ""        # no answer yet
    assert set_model(str(settings)) == "opus"
    for held in ({}, {"model": ""}, {"model": 5}, []):
        settings.write_text(json.dumps(held))
        assert set_model(str(settings)) == ""
    assert set_model(str(tmp_path / "none.json")) == ""


def test_the_phone_is_told_the_settings_model_of_a_session_with_no_answer(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from axor_wrap.remote.host import Host

    base = tmp_path / "claude"
    base.mkdir()
    (base / "settings.json").write_text(json.dumps({"model": "opus", "effortLevel": "xhigh"}))
    t = _lines(tmp_path / "s.jsonl", "hello")
    host = SimpleNamespace(_clock=lambda: 0.0, _models={}, _efforts={},
                           _just_commanded=lambda sid: False, _claude_settings=Host._claude_settings)
    host._model = lambda *a, **k: Host._model(host, *a, **k)
    ins = {"claude_config_dir": str(base)}
    assert Host._model(host, "s1", t, ins) == "opus"
    assert Host._effort(host, "s1", t, ins) == "xhigh"
    # what the environment asks for comes first, as Claude Code takes it
    assert Host._model(host, "s2", t, {**ins, "model": "claude-sonnet-5-6"}) == "claude-sonnet-5-6"
    # another agent's settings are not Claude Code's
    assert Host._model(host, "s3", t, ins, "codex") == ""
