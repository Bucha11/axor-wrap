"""A Control-Plane link kept by a background thread.

For runtimes that cannot hand their loop to the plane client — a sync
LangChain ``agent.invoke``, or an async agent that should not share its loop
with an SSE subscription. :class:`PlaneLink` runs :class:`PlaneConnector`
(desired-state subscription + heartbeat) on a private event loop in a daemon
thread and works the same under sync and async callers.

Every mutation of the plane session — taking a queued excision, injection or
experiment, appending to the outbox — runs on the link's loop, so the SSE task
applying a desired-state delta and the agent consuming it never race. Reads of
posture (paused / stopped / cap) are plain attribute reads.

Configured from the environment when asked: ``AXOR_PLANE_URL``,
``AXOR_NODE_ID``, ``AXOR_INGEST_KEY``, ``AXOR_TEST_BENCH``.
"""
from __future__ import annotations

import asyncio
import atexit
import logging
import os
from axor_wrap.windows import host_slug
import threading
from collections.abc import Callable
from typing import Any

_log = logging.getLogger("axor.wrap.plane.link")

ENV_URL = "AXOR_PLANE_URL"
ENV_NODE = "AXOR_NODE_ID"
ENV_KEY = "AXOR_INGEST_KEY"
ENV_TEST_BENCH = "AXOR_TEST_BENCH"

_INSTALL_HINT = "pip install 'axor-wrap[plane]'"


def _saved_key(url: str) -> str | None:
    """The key for ``url``: the environment's, else the saved connection's —
    only when that connection is for this same plane."""
    from axor_wrap import connection

    if os.environ.get(ENV_KEY):
        return os.environ[ENV_KEY]
    saved = connection.load()
    if str(saved.get("url") or "").rstrip("/") == url.rstrip("/"):
        return str(saved.get("key") or "") or None
    return None


def default_node_id(prefix: str = "agent") -> str:
    return os.environ.get(ENV_NODE) or f"{prefix}-{host_slug()}"


class PlaneLink:
    """A live node on the Control Plane, kept by a background thread.

    It is a complete plane handle for an adapter: axor-core's admission
    (``await_admission``) and directives (``take_excision``, ``take_injection``,
    ``budget_cap_calls``), a non-blocking ``posture`` for loops that cannot
    await, ``take_experiment`` for honesty experiments, and ``connector`` /
    :meth:`submit` to ship what the adapter records.
    """

    def __init__(
        self,
        url: str,
        node_id: str | None = None,
        *,
        ingest_key: str | None = None,
        operator_keys: dict[str, str] | None = None,
        require_signed: bool = False,
        test_bench: bool | None = None,
        local_budget_cap: int | None = None,
        heartbeat_period: float = 10.0,
        start: bool = True,
        node_prefix: str = "agent",
    ) -> None:
        try:
            from axor_wrap.connect import PlaneConnector
            from axor_wrap.plane.admission import PlaneAdmission
        except ImportError as exc:
            raise RuntimeError(
                f"connecting to the Control Plane needs axor-wrap[plane] — {_INSTALL_HINT}"
            ) from exc
        if test_bench is None:
            test_bench = os.environ.get(ENV_TEST_BENCH, "") not in ("", "0", "false")
        self.url = url.rstrip("/")
        self.node_id = node_id or default_node_id(node_prefix)
        self.connector = PlaneConnector(
            self.url, self.node_id,
            ingest_key=ingest_key or _saved_key(self.url),
            operator_keys=operator_keys,
            require_signed=require_signed,
            test_bench=test_bench,
            local_budget_cap=local_budget_cap,
            heartbeat_period=heartbeat_period,
        ).connect()
        self.session = self.connector.session
        self._admission = PlaneAdmission(self.session)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._closed = False
        self._poll = 0.05
        if start:
            self.start()

    @classmethod
    def from_env(cls, **kw: Any) -> PlaneLink | None:
        """From the environment, else the connection ``axor-wrap connect`` saved."""
        from axor_wrap import connection

        url = connection.plane_url()
        return cls(url, **kw) if url else None

    # ── lifecycle ─────────────────────────────────────────────────────────────

    def start(self) -> PlaneLink:
        if self._thread is not None:
            return self
        self._thread = threading.Thread(
            target=self._run, name=f"axor-plane-{self.node_id}", daemon=True,
        )
        self._thread.start()
        self._ready.wait(5.0)
        atexit.register(self.close)
        return self

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        self._ready.set()
        try:
            loop.run_until_complete(self.connector.run())
        except Exception:  # noqa: BLE001 - a dead link must not kill the agent
            _log.exception("axor: Control-Plane link stopped")
        finally:
            loop.close()

    def close(self, timeout: float = 5.0) -> None:
        """Deliver what is queued (operator acks, trace lines), then stop."""
        if self._closed:
            return
        self._closed = True
        loop = self._loop
        if loop is None or not loop.is_running():
            return
        try:
            asyncio.run_coroutine_threadsafe(
                self.connector.flush(), loop,
            ).result(timeout)
        except Exception:  # noqa: BLE001 - best effort on the way out
            _log.debug("axor: final flush failed", exc_info=True)
        loop.call_soon_threadsafe(self.connector.stop)
        if self._thread is not None:
            self._thread.join(timeout)

    # ── on the link's loop ────────────────────────────────────────────────────

    def _on_loop(self, fn: Callable[[], Any], timeout: float = 5.0) -> Any:
        loop = self._loop
        if loop is None or not loop.is_running() or threading.current_thread() is self._thread:
            return fn()

        async def call() -> Any:
            return fn()

        return asyncio.run_coroutine_threadsafe(call(), loop).result(timeout)

    def deliver(self, coro_fn: Callable[[], Any], timeout: float = 15.0) -> Any:
        """Run an async callable on the link's loop and WAIT for it — for the
        last things a caller sends before closing, which ``submit`` could
        lose to the close. Returns its result; None if the link is down or it
        failed (logged)."""
        loop = self._loop
        if loop is None or not loop.is_running():
            return None
        try:
            return asyncio.run_coroutine_threadsafe(coro_fn(), loop).result(timeout)
        except Exception as exc:  # noqa: BLE001 - best effort, said so
            _log.warning("axor: Control-Plane delivery failed: %s", exc)
            return None

    def submit(self, coro_fn: Callable[[], Any]) -> None:
        """Run an async callable on the link's loop, fire-and-forget."""
        loop = self._loop
        if loop is None or not loop.is_running():
            return
        fut = asyncio.run_coroutine_threadsafe(coro_fn(), loop)
        fut.add_done_callback(_log_failure)

    def emit(self, lines: list[dict]) -> None:
        """Queue kernel trace lines; they ride the next flush with a heartbeat."""
        if not lines:
            return
        self.submit(lambda: self.connector.flush(list(lines)))

    # ── the surface AxorMiddleware drives ─────────────────────────────────────

    def posture(self) -> str:
        return self._admission.posture()

    async def await_admission(self, node_id: str = "") -> bool:
        """axor-core's AdmissionController, on the CALLER's loop: polls the
        posture (plain reads), so it never touches an event bound to the
        link's loop. Holds while paused; False once stopped."""
        while True:
            state = self.posture()
            if state == "stopped":
                return False
            if state != "paused":
                return True
            await asyncio.sleep(self._poll)

    def budget_cap_calls(self) -> int | None:
        return self._admission.budget_cap_calls()

    def tool_refusal(self, tool: str) -> str | None:
        return self._admission.tool_refusal(tool)

    def org_log(self) -> list[dict]:
        org = getattr(self.session, "org", None)
        return list(getattr(org, "log", []) or [])

    def take_excision(self, provenance):  # noqa: ANN001, ANN201 - core types
        """Hand over the queued excision once every ref it names is in the
        current context. A LangChain invocation rebuilds its context, so a cut
        commanded between runs waits for the conversation (same thread_id) to
        carry its target again, instead of the kernel's guard refusing a ref it
        cannot see — an absent ref reads as operator config there."""
        def take():  # noqa: ANN202
            pending = getattr(self.session, "pending_excision", None)
            if pending is not None and any(r not in provenance for r in pending.target_refs):
                return None
            return self._admission.take_excision(provenance)
        return self._on_loop(take)

    def take_experiment(self) -> dict | None:
        """The operator's honesty experiment for the next run, at most once."""
        take = getattr(self.session, "take_pending_experiment", None)
        return self._on_loop(take) if take is not None else None

    def pending_experiment(self) -> dict | None:
        """The experiment waiting for the next run, not taken (QA-500)."""
        return self._on_loop(lambda: getattr(self.session, "pending_experiment", None))

    def refuse_experiment(self, reason: str) -> None:
        """Refuse the pending experiment, acked with why (QA-500)."""
        refuse = getattr(self.session, "refuse_pending_experiment", None)
        if refuse is not None:
            self._on_loop(lambda: refuse(reason))

    @property
    def test_bench(self) -> bool:
        return bool(getattr(self.session, "test_bench", False))

    def take_injection(self):  # noqa: ANN201 - core type
        return self._on_loop(self._admission.take_injection)


def _log_failure(fut: Any) -> None:
    if fut.cancelled():
        return
    exc = fut.exception()
    if exc is not None:
        _log.warning("axor: Control-Plane delivery failed: %s", exc)
