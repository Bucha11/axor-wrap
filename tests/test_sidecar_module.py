"""The sidecar runs as ``python -m axor_wrap.agents.sidecar``: there the module
is ``__main__`` and ``main()`` starts serving the moment its guard is reached,
so anything defined below the guard does not exist yet. 0.3.1 defined a helper
there; every tool result raised NameError and none reached the plane."""
from __future__ import annotations

import ast
from pathlib import Path

import axor_wrap.agents.sidecar as sidecar


def test_the_main_guard_is_the_last_statement() -> None:
    tree = ast.parse(Path(sidecar.__file__).read_text())
    last = tree.body[-1]
    assert isinstance(last, ast.If) and "__main__" in ast.unparse(last.test), \
        "nothing may follow `if __name__ == '__main__'` in the sidecar module"


def test_the_sidecar_ledger_and_every_session_engine_use_the_context_default() -> None:
    """G1: a model-generated value carries its node's context root unless it is a
    trusted value. The sidecar's shared ledger engine and each session's own
    engine are built without an explicit default, so this pins that they get the
    kernel's "context" — a kernel or a refactor that made them "clean" would
    let a session that read a web page act on what it wrote as if it were the
    user's."""
    from axor_wrap.agents.sidecar import Sidecar

    car = Sidecar("/repo", enforce=True, link_factory=lambda n: None)
    assert car.taint.integrity_default == "context"
    session_engine = car._session_taint()
    assert session_engine.integrity_default == "context"
    assert session_engine is not car.taint                  # its own context root
    assert session_engine._ledger is car.taint._ledger       # the shared value ledger
