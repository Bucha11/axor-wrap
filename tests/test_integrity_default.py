"""Guard for C3 (axor-core plan G1): every engine this package builds reads an
untrusted fragment in the model's context as tainting the call it drives
(integrity_default="context"). A config change that hands any of them "clean"
would silently reopen context-root laundering; this fails first."""
from __future__ import annotations

from axor_wrap.agents.sidecar import Sidecar
from tests.test_tree import spec, workspace  # noqa: F401 - fixture
from axor_wrap.agents.tree import run_tree


def test_sidecar_engines_resolve_to_context(tmp_path) -> None:
    car = Sidecar(str(tmp_path), enforce=True, link_factory=lambda n: None)
    assert car.taint.integrity_default == "context"
    assert car._session_taint().integrity_default == "context"


async def test_a_tree_and_its_nodes_resolve_to_context(workspace) -> None:  # noqa: F811
    run = await run_tree(spec(), workspace)
    engine = run.session._taint_engine
    assert engine is not None and engine.integrity_default == "context"
    # children inherit the parent's mode (TaintEngine.inherit_value_ledger)
    from axor_core.taint.engine import TaintEngine

    child = TaintEngine(node_id="c", integrity_default="clean")
    child.inherit_value_ledger(engine)
    assert child.integrity_default == "context"
