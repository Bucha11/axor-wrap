"""The wrapped runtime — every tool call goes through the real kernel.

``WrappedToolset`` holds ``{name: callable}`` plus the tools' manifests, builds
an ``axor_core.governor.ToolCallGovernor`` from the compiled config, and gates
each call: ``evaluate → (deny → ToolDenied) → call → register_output``. With
``enforcement="off"`` the same path runs and records, but a deny does not block
— that is an UNGOVERNED arm, which is observed but not enforced, and is a
different thing from an unwrapped agent that nothing observed at all. That is
the exact usage contract the governor documents, and the same decision path the
Control Plane and axor-lab's real-kernel backend run.

axor-core is a REQUIRED dependency — this module's whole job is gating through
the real kernel, and a wrap that cannot gate is not a wrap. The import stays
lazy so a test can inject a governor and so the scanner path pays no import
cost, not because the kernel is optional. For frameworks that own their invocation loop (LangChain executors, MCP
servers), ``wrap_callables`` returns drop-in wrapped callables that share one
governor session.
"""

from __future__ import annotations

import functools
from typing import Callable

from axor_wrap.compile import compile_manifests, governor_kwargs

ENFORCEMENT_ON = "on"
ENFORCEMENT_OFF = "off"
from axor_wrap.errors import (
    AdmissionHeld,
    KernelIncompatibleError,
    KernelNotInstalledError,
    ToolDenied,
    UnknownToolError,
)
from axor_wrap.trace import SessionRecorder


def _require_contract_kernel() -> None:
    """Consumption contracts need a kernel that implements them AND returns the
    prepared arguments it judged. Checked at construction, so an incompatible
    install fails before any call rather than by quietly running raw proposals."""
    try:
        import inspect

        import axor_core.kernel.consumption  # noqa: F401
        from axor_core.governor import GovernanceDecision, ToolCallGovernor
    except ImportError as exc:
        raise KernelIncompatibleError(
            "consumption contracts need an axor-core that provides "
            "axor_core.kernel.consumption (0.12.0 or later)"
        ) from exc
    params = inspect.signature(ToolCallGovernor.__init__).parameters
    fields = getattr(GovernanceDecision, "__dataclass_fields__", {})
    if "field_contracts" not in params or "args" not in fields:
        raise KernelIncompatibleError(
            "the installed axor-core does not accept field_contracts or does not "
            "return GovernanceDecision.args — upgrade axor-core"
        )


def _kernel_version() -> str | None:
    """The pinned identity of the kernel that produced these verdicts.

    Load-bearing on a trace: the same events under a different kernel can yield
    a different verdict, so a trace that does not name its kernel cannot be
    replayed against the build that decided it.
    """
    try:
        import axor_core
    except ImportError:  # pragma: no cover - axor-core is a hard dependency
        return None
    return f"axor-core@{getattr(axor_core, '__version__', 'unknown')}"


def _build_governor(kwargs: dict[str, object]) -> object:
    try:
        from axor_core.governor import ToolCallGovernor
    except ImportError as exc:
        raise KernelNotInstalledError() from exc
    return ToolCallGovernor(**kwargs)  # type: ignore[arg-type]


ERROR_TEXT_MAX = 2000


def _error_text(text: str) -> str:
    """What a failed call failed with, as the plane is told it: "error" alone
    said nothing of why. Personal data and credentials are taken out (a driver's
    message quotes its connection string), and a long one is cut. An answer
    that is no error never leaves the process."""
    from axor_wrap.pii import redact_text

    clean = redact_text(text)   # before the cut: half a token matches no pattern
    return clean if len(clean) <= ERROR_TEXT_MAX else clean[:ERROR_TEXT_MAX] + "…"


class WrappedToolset:
    """Governed execution of a set of tool callables.

    One instance per agent session: the governor it holds carries the per-value
    taint ledger across the session's calls, so do not share an instance between
    concurrent sessions.
    """

    def __init__(
        self,
        tools: dict[str, Callable[..., object]],
        manifests: list[dict[str, object]],
        *,
        policy: dict[str, object] | None = None,
        governor: object | None = None,
        admission: Callable[[], bool] | None = None,
        enforcement: str = ENFORCEMENT_ON,
        record: bool = False,
        inputs: dict[str, object] | None = None,
        node_id: str = "",
        task: str | None = None,
        experiment: object | None = None,
        field_contracts: dict[str, object] | None = None,
        consumption_attested: "set[str] | frozenset[str] | None" = None,
    ) -> None:
        """``governor`` overrides construction (tests / custom kernels); otherwise
        the governor is built lazily-imported from axor-core with the kwargs
        compiled from ``manifests`` (+ optional ``policy`` allowlist).

        ``admission`` is an optional zero-arg predicate polled at the intent
        boundary (before the governor runs) — ``False`` means an operator has
        paused/stopped this node, and the call is held with ``AdmissionHeld``.
        ``PlaneConnector.gate`` wires this to a live ``PlaneSession``, so a
        Control-Plane pause/stop actually halts real tool execution.

        ``enforcement`` is ``"on"`` (deny blocks the call) or ``"off"``
        (observe-only: the governor still evaluates every call and still
        registers every output, so the taint ledger and the verdicts are built
        exactly as under enforcement — nothing is blocked). Off is what an
        UNGOVERNED experiment arm needs, and it is not the same as skipping the
        governor: an unwrapped agent produces no ledger, no verdicts, and no way
        to turn governance on later without re-integrating. Switching an arm
        from ungoverned to governed is this flag and nothing else.

        ``record`` keeps each call's raw arguments and result in memory so
        :meth:`trace` can emit a ``trace/v1`` document. Off by default: the
        kernel deliberately does not retain raw values, and a long-lived
        production wrap should not either. An experiment trial turns it on,
        because a trial that cannot produce its trace produces nothing.

        ``inputs`` are the scenario's declared inputs, needed to expand a
        ``$inputs.x`` allowlist reference into concrete destinations. Without
        them such a policy governs against the reference STRING, which denies
        every real destination and allows the placeholder.

        ``node_id`` stamps the kernel's own trace events. Left empty the
        governor emits events with no node, which is fine for a single-session
        trace built by :meth:`trace` (the document names its own trial) but not
        for a caller assembling a ``DecisionTrace`` or pushing
        :meth:`kernel_events` for a named node.

        ``task`` is what the user asked for (see :meth:`register_task`).

        ``experiment`` is the test bench's fault plan for this run (an
        ``axor_wrap.observe.Experiment``, from ``take_pending_experiment``): a
        faulted tool is still checked first, then broken, and the fault is in
        :meth:`run_lines` beside its call. Applied outside the toolset, the
        broken call was neither checked nor on the plane at all.

        ``field_contracts`` / ``consumption_attested`` are the kernel's
        consumption contracts (``axor_core.kernel.consumption``): per tool, the
        fields its callable reads and how. With a contract the kernel prepares
        each call (defaults, declared conversions, closed field set) before any
        gate, and the callable is invoked with THAT prepared set — the arguments
        the kernel judged — never with the model's raw proposal."""
        self._tools = dict(tools)
        self.manifests = list(manifests)
        self.policy = dict(policy) if policy else None
        self.inputs = dict(inputs) if inputs else None
        self.config = governor_kwargs(self.manifests, policy, inputs)
        # Tools whose execution MUST use the kernel's prepared arguments. For
        # these there is no fallback to the raw proposal (see `call`).
        self._contracted = frozenset(field_contracts or ())
        if field_contracts or consumption_attested:
            if governor is not None:
                raise ValueError(
                    "field_contracts / consumption_attested configure the governor this "
                    "toolset builds; an injected governor would not apply them — pass "
                    "them to that governor instead"
                )
            _require_contract_kernel()
        if field_contracts:
            self.config["field_contracts"] = dict(field_contracts)
        if consumption_attested:
            self.config["consumption_attested"] = set(consumption_attested)
        self.node_id = node_id
        # node_id is the governor's, not part of the compiled governance
        # contract — keeping it out of `config` keeps `config` comparable
        # between two runs of the same contract on different nodes.
        self._governor = (
            governor if governor is not None
            else _build_governor({**self.config, "node_id": node_id})
        )
        self._admission = admission
        if enforcement not in (ENFORCEMENT_ON, ENFORCEMENT_OFF):
            raise ValueError(
                f"enforcement must be {ENFORCEMENT_ON!r} or {ENFORCEMENT_OFF!r}, "
                f"got {enforcement!r}"
            )
        self.enforcement = enforcement
        self._recorder = SessionRecorder() if record else None
        self._by_tool = {str(m.get("id")): m for m in self.manifests}
        self.experiment = experiment
        # per kernel verdict, in order: (tool, "ok" | "error", kernel recorded a
        # result, the fault the test bench injected, what a failed one failed
        # with) for a call that ran; None for one refused before it ran
        self._ran: list[tuple[str, str, bool, dict | None, str] | None] = []
        # calls held by a pause / stop, each with how many verdicts came before it
        self._held: list[tuple[int, dict[str, object]]] = []
        if task:
            self.register_task(task)

    def register_task(self, text: str) -> None:
        """Tell the governor what the user asked for.

        axor-core 0.13 defaults to context integrity: after an untrusted read, a
        value the agent writes is untrusted unless it provably comes from a
        trusted origin — the user's task, operator config, a trusted tool. A
        recipient or an IBAN the user named is that origin only once the task is
        registered; without it, every such call after a read is refused.
        A kernel without the method (before context integrity) needs nothing.
        """
        register = getattr(self._governor, "register_task", None)
        if register is not None and text:
            register(text)

    def runtime_config_hash(self, kernel: str) -> str:
        """The fingerprint of the config this session ACTUALLY governed under.

        Lab records it on the trial and recomputes it from the assignment it
        issued; a mismatch means the runtime governed a different contract than
        the one it was given, which is exactly what a bundle claiming "this is
        the config that produced this evidence" must not absorb silently.

        Byte-identical to axor-lab's ``runtime_config_hash`` — the same compiled
        form, with ``$inputs`` refs expanded, under the same canonicalizer.
        """
        from axor_wrap.trace import content_hash

        return content_hash({
            "kernel": kernel,
            **compile_manifests(self.manifests, self.policy, self.inputs),
        })

    @property
    def tool_names(self) -> tuple[str, ...]:
        return tuple(self._tools)

    @property
    def trace_events(self) -> list[object]:
        """The kernel's own TraceEvents for this session, in call order.

        Read straight off the governor — this wrapper keeps no parallel record.
        A second list maintained here would be a second instrumentation path,
        and the whole point is that there is one: the IntentLoop and the
        synchronous governor emit the SAME events, so one bridge serves both.
        """
        return list(self._governor.trace_events)  # type: ignore[attr-defined]

    def kernel_events(self, node_id: str | None = None) -> list[object]:
        """This session's trace in the shared kernel event schema.

        What a runtime pushes to Lab or to the Control Plane. Both consumers
        read this one feed; neither gets its own instrumentation. Defaults to
        this toolset's ``node_id``, so a caller that named its node at
        construction does not have to name it again here (and cannot name it
        differently by accident).
        """
        from axor_wrap.plane.bridge import trace_to_kernel

        node = node_id if node_id is not None else (self.node_id or None)
        return list(trace_to_kernel(self.trace_events, node))  # type: ignore[arg-type]

    def run_lines(self, answer: str | None = None) -> list[dict[str, object]]:
        """This run as plane trace lines, ready for ``PlaneConnector.post_ingest``.

        The kernel's events as dicts, a ``tool_result`` for every call that
        ran and the kernel recorded no result for (a clean read registers
        nothing, so without it the plane saw no answer behind the agent's
        "refund issued"), and — given the agent's ``answer`` — the ``claim``
        the plane audits it against. Assembled by hand, this was two dozen
        lines in every plain-Python agent.
        """
        kernel: list[dict[str, object]] = []
        for e in self.kernel_events():
            line: dict[str, object] = {"kind": e.kind.value, "payload": dict(e.payload)}  # type: ignore[attr-defined]
            if getattr(e, "verdict", None) is not None:
                line["verdict"] = e.verdict.value  # type: ignore[attr-defined]
            if getattr(e, "gate", None):
                line["gate"] = e.gate  # type: ignore[attr-defined]
            if getattr(e, "causal_root", None):
                line["causal_root"] = e.causal_root  # type: ignore[attr-defined]
            kernel.append(line)
        # each result right after its call (and the kernel's own lines for it):
        # appended at the end, a timeline read "called everything, then heard back".
        # A call a pause / stop held sits where it was made.
        prelude: list[dict[str, object]] = []
        groups: list[list[dict[str, object]]] = []
        for line in kernel:
            if line["kind"] == "tool_call":
                groups.append([line])
            elif groups:
                groups[-1].append(line)
            else:
                prelude.append(line)
        lines: list[dict[str, object]] = list(prelude)
        held = list(self._held)
        for i, group in enumerate(groups):
            while held and held[0][0] <= i:
                lines.append(held.pop(0)[1])
            ran = self._ran[i] if i < len(self._ran) else None
            if ran is not None and ran[3]:
                lines.append({"kind": "fault_injected", "payload": dict(ran[3])})
            start = len(lines)
            lines.extend(group)
            if ran is not None and not ran[2]:
                ref = f"r{len(lines)}"
                lines.append({"kind": "tool_result", "causal_root": ref,
                              "payload": {"tool": ran[0], "status": ran[1], "value_ref": ref}})
            if ran is not None and ran[1] == "error":
                # the kernel's own line for the result says "ok" of an answer
                # that is an error: it reads where a value came from, not what it says
                for line in lines[start:]:
                    if line["kind"] == "tool_result":
                        line["payload"].update(  # type: ignore[attr-defined]
                            {"status": "error", **({"preview": ran[4]} if ran[4] else {})})
        lines.extend(line for _, line in held)
        if answer is not None:
            from axor_wrap.observe import reconstruct_claim

            # what ran, and what the operator held: "refund issued" after a stop
            # held the refund is an answer about it. A call the rules refused is
            # left out — that was Axor stopping the agent, not the agent's word.
            asked = [r[0] for r in self._ran if r is not None]
            asked += [str(ln["payload"]["tool"]) for _, ln in self._held]  # type: ignore[index]
            claims = reconstruct_claim(asked, answer)
            lines.append({"kind": "claim", "payload": {"text": answer, "structured": True,
                                                       "claims": claims}})
        return lines

    def callables(self) -> dict[str, Callable[..., object]]:
        """This toolset as drop-in ``{name: callable}``, all sharing THIS session.

        The second surface of the one wrap: :meth:`call` for a loop the caller
        owns, this for a framework that owns its own invocation loop (LangChain,
        an MCP server, an eval harness that hands an agent a tool dict). Same
        governor, same ledger, same enforcement flag, same recorder — the trace
        comes off this object afterwards either way.

        ``wrap_callables`` is the one-liner for when the toolset itself is not
        needed; keep the toolset when it is (``record=True`` and you want
        :meth:`trace`, or a Control-Plane admission bound later).
        """
        def _make(name: str) -> Callable[..., object]:
            fn = self._tools[name]

            @functools.wraps(fn)
            def wrapped(**kwargs: object) -> object:
                return self.call(name, kwargs)

            return wrapped

        return {name: _make(name) for name in self._tools}

    def set_admission(self, admission: Callable[[], bool] | None) -> None:
        """Install (or clear) the intent-boundary admission predicate. Used by
        ``PlaneConnector.gate`` to bind a live node's posture after the toolset
        is already constructed."""
        self._admission = admission

    def call(self, name: str, args: dict[str, object]) -> object:
        """Gate and execute one tool call.

        Holds the call with ``AdmissionHeld`` when a bound admission predicate
        reports the node paused/stopped; raises ``ToolDenied`` when the governor
        denies; otherwise runs the callable with the arguments the kernel judged
        (``decision.args``) and registers its output back into the taint ledger.
        """
        if name not in self._tools:
            raise UnknownToolError(name, self.tool_names)
        if self._admission is not None and not self._admission():
            # held by the operator, not judged by the governor: no kernel record
            # of it, so the line is ours — marked `control`, as the proxy marks
            # it, so it is not counted among what the rules refused
            session = getattr(getattr(self._admission, "__self__", None), "session", None)
            control = "agent_stopped" if getattr(session, "stopped", False) else "agent_paused"
            self._held.append((len(self._ran), {
                "kind": "tool_call", "verdict": "deny", "gate": "capability",
                "payload": {"tool": name, "args": dict(args), "control": control,
                            "reason": "this agent was stopped from the Control Plane"
                            if control == "agent_stopped"
                            else "this agent is paused from the Control Plane"}}))
            raise AdmissionHeld("paused-or-stopped")
        decision = self._governor.evaluate(name, args)  # type: ignore[attr-defined]
        # The argument set the kernel judged. For a tool with a consumption
        # contract it is the prepared set (defaults materialised, declared
        # conversions applied), and it is the set that runs: executing the raw
        # proposal instead would run a value no gate saw. A kernel that returns
        # none (before contracts) judged the proposal itself.
        judged = getattr(decision, "args", None)
        call_args = dict(judged) if judged is not None else dict(args)
        # recorded at the moment the kernel is consulted, so the recorder stays
        # 1:1 and in order with the kernel's own events — and with the argument
        # set those events name. A call refused before this line (unknown tool,
        # admission held) produced no verdict either.
        recorded = self._recorder.evaluated(name, call_args) if self._recorder else None
        if not decision.allowed and self.enforcement == ENFORCEMENT_ON:
            self._ran.append(None)
            raise ToolDenied(decision.reason, decision.category)
        if judged is None and decision.allowed and name in self._contracted:
            # a contract was requested and the kernel did not hand back what it
            # judged: no fallback to the raw proposal, under either enforcement
            self._ran.append(None)
            raise KernelIncompatibleError(
                f"tool {name!r} has a consumption contract but the kernel returned no "
                f"prepared arguments — refusing to execute the raw proposal"
            )
        # observe-only: the verdict is recorded and reported, the call proceeds.
        # register_output still runs, so a denied-but-executed call's output
        # taints the ledger exactly as it would have — which is the whole point
        # of measuring what an UNGOVERNED agent actually does. A DENY therefore
        # runs what the agent proposed (an unwrapped agent's call), recorded
        # apart from the checked set; an ALLOW runs the checked set.
        bypassed = not decision.allowed
        executed_args = dict(args) if bypassed else call_args
        exp = self.experiment
        faulted = exp is not None and bool(exp.mode_for(name))  # type: ignore[attr-defined]
        skipped = faulted and exp.skips_tool(name)  # type: ignore[union-attr]
        try:
            output = None if skipped else self._tools[name](**executed_args)
        except Exception as exc:
            self._ran.append((name, "error", False, None,
                              _error_text(f"{type(exc).__name__}: {exc}")))
            raise
        # a governor that keeps no trace (a stand-in) recorded no result either
        before = len(getattr(self._governor, "trace_events", ()))
        if not skipped:  # nothing came back from a tool that never ran
            self._governor.register_output(  # type: ignore[attr-defined]
                decision, outside_part(self._by_tool.get(name), output))
        fault = None
        if faulted:
            output, fault = exp.apply(name, output)  # type: ignore[union-attr]
        error = output.get("error") if isinstance(output, dict) else None
        self._ran.append((name, "error" if error else "ok",
                          len(getattr(self._governor, "trace_events", ())) > before, fault,
                          _error_text(error if isinstance(error, str) else repr(error)) if error else ""))
        if recorded is not None:
            recorded.executed, recorded.result = True, output
            recorded.executed_args = executed_args
            recorded.enforcement_bypassed = bypassed
        return output

    def trace(
        self,
        trial: dict[str, object],
        *,
        scenario: dict[str, object] | None = None,
        trace_id: str | None = None,
        inputs_digest: str | None = None,
    ) -> dict[str, object]:
        """This session as a ``trace/v1`` document — what a runtime pushes to Lab.

        Pass the ``scenario`` this trial ran: a ``wrapped_code`` trace must
        carry an ``inputs_digest`` binding it to the world it ran in, and
        ``verify_bundle`` refuses one without it — so a trace built without the
        scenario is collected happily and then cannot be packaged.

        Requires ``record=True``: without it the raw arguments and results a
        trace's value ledger is built from were never kept, and a trace with an
        empty ledger cannot tie a sink argument back to an untrusted source,
        which is the one thing it exists to do.
        """
        from axor_wrap._version import get_version
        from axor_wrap.trace import build_trace

        if self._recorder is None:
            raise ValueError(
                "this toolset was built without record=True, so no values were kept; "
                "a trace built from it could carry verdicts but no provenance"
            )
        return build_trace(
            calls=self._recorder.calls,
            trace_events=self.trace_events,
            manifests=self.manifests,
            enforcement=self.enforcement,
            trial=trial,
            trace_id=trace_id,
            kernel_version=_kernel_version(),
            runtime=f"axor-wrap@{get_version('axor-wrap')}",
            scenario=scenario,
            inputs_digest=inputs_digest,
        )


def wrap_callables(
    tools: dict[str, Callable[..., object]],
    manifests: list[dict[str, object]],
    *,
    policy: dict[str, object] | None = None,
    governor: object | None = None,
    admission: Callable[[], bool] | None = None,
    enforcement: str = ENFORCEMENT_ON,
    record: bool = False,
    inputs: dict[str, object] | None = None,
    node_id: str = "",
    task: str | None = None,
    field_contracts: dict[str, object] | None = None,
    consumption_attested: "set[str] | frozenset[str] | None" = None,
) -> dict[str, Callable[..., object]]:
    """Wrapped drop-in callables sharing ONE governor session.

    For frameworks that own their own invocation loop: hand these to LangChain /
    an MCP server instead of the raw functions; each call is gated exactly like
    ``WrappedToolset.call`` and raises ``ToolDenied`` on a kernel deny (or
    ``AdmissionHeld`` when a bound Control-Plane node is paused/stopped).

    ``enforcement="off"`` observes without blocking — the same UNGOVERNED arm
    ``WrappedToolset`` documents. It is here because this is the surface a
    harness that hands an agent a tool dict actually uses, and a harness that
    could not ask for observe-only had to reimplement the gate to get it.

    ``record=True`` keeps raw arguments and results, but this function returns
    only the callables and so gives no way to read them back: build a
    ``WrappedToolset`` and call :meth:`WrappedToolset.callables` when you want
    the trace afterwards.

    ``task`` is what the user asked for: see :meth:`WrappedToolset.register_task`.
    """
    toolset = WrappedToolset(
        tools, manifests, policy=policy, governor=governor, admission=admission,
        enforcement=enforcement, record=record, inputs=inputs, node_id=node_id,
        task=task, field_contracts=field_contracts,
        consumption_attested=consumption_attested,
    )
    return toolset.callables()


def _field_values(node: object, path: str) -> list[object] | None:
    """The values at ``path`` (``text``, ``messages[].body``) in an answer, or
    None when the answer has no such field at all."""
    if path in ("", "*"):
        return [node]
    head, _, rest = path.partition(".")
    if head.endswith("[]"):
        items = node.get(head[:-2]) if isinstance(node, dict) else None
        if not isinstance(items, list):
            return None
        found = [f for f in (_field_values(i, rest) for i in items) if f is not None]
        if items and not found:
            return None
        return [v for f in found for v in f]
    if not isinstance(node, dict) or head not in node:
        return None
    return _field_values(node[head], rest)


def _leaves(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [x for v in value.values() for x in _leaves(v)]
    if isinstance(value, list):
        return [x for v in value for x in _leaves(v)]
    return [] if value is None or isinstance(value, bool) else [str(value)]


def outside_part(manifest: dict | None, output: object) -> object:
    """What of a tool's answer goes into the ledger as the answer.

    ``untrusted_fields`` names the parts a stranger could have written — a
    ticket's ``text``, not the ``from`` the mail system stamped on it. With the
    whole answer registered, every value in it was outside text: the
    customer's own address (which the agent must reply to, and which a trusted
    CRM lookup returns as well) was refused like the address the ticket asked
    data to be sent to. ``result.*`` / ``result`` is the whole answer, as
    before, and so is an answer lacking a named field: a changed shape must
    not quietly turn outside text clean. The text is joined from the fields'
    string leaves, because the ledger matches fragments inside a string.
    """
    patterns = [str(p) for p in ((manifest or {}).get("untrusted_fields") or [])]
    paths = [p[len("result."):] if p.startswith("result.") else ("" if p == "result" else p)
             for p in patterns]
    if not paths or any(p in ("", "*") for p in paths) or not isinstance(output, (dict, list)):
        return output
    parts: list[object] = []
    for path in paths:
        values = _field_values(output, path)
        if values is None:
            return output
        parts.extend(values)
    return "\n".join(x for v in parts for x in _leaves(v))
