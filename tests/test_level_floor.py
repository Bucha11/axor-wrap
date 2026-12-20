"""The operator's level floor (plan G7): raise-only at the adapter, held by
the sidecar over the node and every subagent it started."""
from __future__ import annotations

from axor_wrap.agents import parse_event
from axor_wrap.plane.session import PlaneSession
from tests.test_session_controls import _ev, _Link


def test_the_floor_only_rises() -> None:
    s = PlaneSession(node_id="n")
    assert s._apply(1, {"level_floor": 2}, signed=True).kind == "applied"
    assert s._apply(2, {"level_floor": 1}, signed=True).kind == "rejected_widening"
    assert s.level_floor == 2
    assert s._apply(3, {"level_floor": 3}, signed=True).kind == "applied"
    for v, bad in enumerate(("3", True, 9, -1), start=10):
        assert s._apply(v, {"level_floor": bad}, signed=True).kind == "rejected_malformed"
    assert s.level_floor == 3


class _Floored(_Link):
    def __init__(self) -> None:
        super().__init__()
        self.floor: int | None = None

    def level_floor(self):
        return self.floor


def _car():
    from axor_wrap.agents.sidecar import Sidecar

    links: dict[str, _Floored] = {}

    def factory(node: str) -> _Floored:
        links[node] = _Floored()
        return links[node]

    return Sidecar("/repo", enforce=True, link_factory=factory), links


def _bash(command: str, n: int, sub: str = "") -> object:
    data = {"session_id": "s1", "cwd": "/repo", "hook_event_name": "PreToolUse",
            "tool_name": "Bash", "tool_input": {"command": command}, "tool_use_id": f"b{n}"}
    if sub:
        data.update(agent_id=sub, agent_type="Explore")
    return parse_event("claude-code", data)


def test_restricted_is_read_only_and_locked_has_no_shell() -> None:
    car, links = _car()
    assert car.handle(_bash("touch x", 0))["allow"] is True
    link, = links.values()
    link.floor = 2
    assert car.handle(_bash("touch x", 1))["allow"] is False
    assert car.handle(_bash("ls", 2))["allow"] is True
    assert car.handle(_ev("PreToolUse", 3))["allow"] is True          # a Read
    link.floor = 3
    out = car.handle(_bash("ls", 4))
    assert out["allow"] is False and "read-only" in out["reason"]
    link.floor = 4
    assert car.handle(_ev("PreToolUse", 5))["allow"] is False


def test_a_floor_holds_the_subagents_of_the_session() -> None:
    car, links = _car()
    car.handle(_bash("ls", 0))
    parent, = links.values()
    parent.floor = 2
    out = car.handle(_bash("touch y", 1, sub="abc12345"))
    assert out["allow"] is False and "read-only" in out["reason"]


def test_no_sequence_of_commands_lowers_a_control_coordinate() -> None:
    """G7 test 1: stopped is absorbing, the cap only falls, the floor only
    rises — whatever order the plane sends them in."""
    import random

    rng = random.Random(7)
    for _ in range(300):
        s = PlaneSession(node_id="n")
        stopped, cap, floor = False, None, None
        for version in range(1, 25):
            state = {}
            for key in rng.sample(["stopped", "budget_cap_calls", "level_floor"],
                                  rng.randint(1, 3)):
                state[key] = {"stopped": rng.random() < 0.1,
                              "budget_cap_calls": rng.randint(0, 50),
                              "level_floor": rng.randint(0, 4)}[key]
            s._apply(version, state, signed=True)
            assert not stopped or s.stopped
            assert cap is None or (s.budget_cap_calls is not None and s.budget_cap_calls <= cap)
            assert floor is None or (s.level_floor is not None and s.level_floor >= floor)
            stopped, cap, floor = s.stopped, s.budget_cap_calls, s.level_floor


def test_a_command_with_a_widening_floor_is_refused_whole() -> None:
    s = PlaneSession(node_id="n")
    s._apply(1, {"paused": True, "level_floor": 3}, signed=True)
    out = s._apply(2, {"paused": False, "level_floor": 1, "budget_cap_calls": 5}, signed=True)
    assert out.kind == "rejected_widening"
    assert s.paused and s.level_floor == 3 and s.budget_cap_calls is None


def test_a_tree_roots_floor_reaches_the_nodes_it_runs() -> None:
    car, links = _car()
    car.handle(_bash("ls", 0))
    node = next(iter(car.by_node))
    assert car.handle(_bash("touch x", 1))["allow"] is True
    car.hold([node], "running", floor=2)
    assert car.handle(_bash("touch x", 2))["allow"] is False
    car.hold([node], "running", floor=0)            # only rises
    assert car.handle(_bash("touch x", 3))["allow"] is False


def test_a_floored_agent_cannot_hand_its_work_to_a_peer() -> None:
    car, links = _car()
    car.handle(_bash("ls", 0))
    link, = links.values()
    link.floor = 2
    ev = parse_event("claude-code", {
        "session_id": "s1", "cwd": "/repo", "hook_event_name": "PreToolUse",
        "tool_name": "mcp__axor_pair__send", "tool_input": {"to": "bob", "text": "rm -rf x"},
        "tool_use_id": "p1"})
    assert car.handle(ev)["allow"] is False


def test_sed_that_writes_is_not_reading() -> None:
    from axor_wrap.agents.taxonomy import read_only_command

    assert not read_only_command('sed "w out" f')
    assert not read_only_command('sed "s/a/b/w out" f')
    for c in ("sed -e'w out' f", "sed --expression='w out' f", "sed '$!w out' f",
              "sed '1!w out' f", "sed -f s.sed f", "sed --file=s.sed f", "sed -nf s.sed f"):
        assert not read_only_command(c), c
    assert read_only_command("sed -e 's/a/b/g' -e '1,3p' f")
    assert read_only_command("sed -n -E '/x/p' f")
    assert read_only_command('sed -n "1,5p" f')


def test_what_is_quoted_is_text_and_what_is_not_is_the_shells() -> None:
    from axor_wrap.agents.taxonomy import read_only_command

    for c in ('grep -n "a\\|b" f | head', "grep 'a->b; c' f", "cat a 2>&1 | head", "ls 2>/dev/null; ls",
              "ls x &>/dev/null && pwd", "grep \"it's\" f", "rg 'x$' f", "grep -c '#' f"):
        assert read_only_command(c), c
    for c in ("ls & rm a", "ls &>f", "ls 1>f", "ls 2>f", "ls >f", "ls >> f", "ls;rm a", "ls\nrm a", "ls || rm a",
              "cat <(rm a)", "ls >/dev/nullx", "ls 2>&1 >f", "grep \\' f; rm a; echo \\'", "echo $'\\''; rm a; echo ''",
              "ls # it's\nrm a\n# '", "cat <<X\n'\nX\nrm a\n'", 'echo "`rm a`"', 'echo "$(rm a)"', "ls 'x"):
        assert not read_only_command(c), c
