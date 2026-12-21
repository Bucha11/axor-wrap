import pytest

from axor_wrap.agents.rules import check_call


def _rule(cmd):
    r = check_call("bash", {"command": cmd}, "/work")
    return r.id if r else None


@pytest.mark.parametrize("cmd", [
    "git config alias.p 'push --force' && git p",
    "git config --global alias.p 'push --force' && git p origin main",
    "git config --local alias.p 'push -f' && git p",
    "git config alias.p '!git push --force' && git p",
])
def test_alias_force_refused(cmd):
    assert _rule(cmd) == "destructive"


@pytest.mark.parametrize("cmd", [
    "git config alias.st status && git st",
    "git config user.name x && git push",
    "git config alias.p 'push --force-with-lease' && git p",
    "git config --global alias.p 'push --force-with-lease' && git p",
])
def test_alias_ordinary_allowed(cmd):
    assert _rule(cmd) is None
