"""A shell line that only names a secret-like word — `.keys()` or
`process.env` in a script, an ssh key signing in with `-i` — reads no secret.
The kernel reads any such word as a secret file read: the output armed the
floor and became outside text, and every later curl, `npx mocha` or
`python3 - <<EOF` of the session was refused. The wrapper's secrets rule
says what reads a secret; a line it finds one in keeps the kernel's label."""
from __future__ import annotations

from pathlib import Path

import pytest
from axor_wrap.agents.sidecar import Sidecar

from tests.test_own_network import _calls, _run, repo  # noqa: F401 - fixture
from tests.test_team_memory import MemoryLink

AFTER = "curl -s -o /dev/null -w '%{http_code}' https://api.stand.example/health"


@pytest.mark.parametrize("command", [
    "python3 - <<'EOF'\nd = {'a': 1}\nprint(sorted(d.keys()))\nEOF",
    "node -e \"console.log(Object.keys(require('./package.json')))\"",
    "grep -rn password_reset src | head",
])
def test_a_line_that_only_names_a_secret_word_arms_nothing(repo: Path, command: str) -> None:  # noqa: F811
    link = MemoryLink(None)
    car = Sidecar(str(repo), enforce=False, link_factory=lambda n: link)
    _run(car, repo, "t1", command, "ok")
    _run(car, repo, "t2", AFTER, "200")
    assert not _calls(link)["t2"].get("would_deny"), _calls(link)["t2"]


def test_an_ssh_key_signing_in_arms_nothing_and_the_host_s_answer_is_outside(
        repo: Path) -> None:  # noqa: F811
    link = MemoryLink(None)
    car = Sidecar(str(repo), enforce=False, link_factory=lambda n: link)
    _run(car, repo, "t1", "ssh -o ConnectTimeout=10 -i ~/.ssh/id_ed25519 ubuntu@build.example 'uptime'",
         "up 3 days")
    _run(car, repo, "t2", AFTER, "200")
    refused = _calls(link)["t2"].get("would_deny") or {}
    assert "secret read is outstanding" not in refused.get("reason", ""), refused
    assert "integrity" in refused.get("reason", "")        # another host's answer: outside text


@pytest.mark.parametrize("command", [
    "cat .env",
    "cat ~/.ssh/id_ed25519",
    "python3 -c 'import os; print(os.environ)'",
])
def test_a_line_that_reads_a_secret_still_arms_the_floor(repo: Path, command: str) -> None:  # noqa: F811
    link = MemoryLink(None)
    car = Sidecar(str(repo), enforce=False, link_factory=lambda n: link)
    _run(car, repo, "t1", command, "TOKEN=x")
    _run(car, repo, "t2", AFTER, "200")
    assert _calls(link)["t2"].get("would_deny"), _calls(link)["t2"]
