"""Server-sent events for one tutoring turn (Phase 4, SSE contract v2).

``TurnStreamer`` runs the compiled LangGraph with ``astream(stream_mode=["updates", "messages"])``.
Sync nodes then run in worker threads, so a turn no longer blocks the event loop (v1 iterated the
sync ``graph.stream()`` inside the async handler). Tokens are forwarded only from the Tutor's
answer-generating LLM calls, which carry the ``tutor_answer`` callback tag. CRAG, compression,
Router and Diagnoser calls never stream.

Events, in order (the v1 events ``node_update``, ``message``, ``done`` and ``error`` are unchanged
apart from added fields):

========== ================================ ===========================================================
event      when                             data
========== ================================ ===========================================================
node_update a node finishes                 ``{node, state}``: whitelisted state keys (NODE_STATE_KEYS)
token      Tutor draft tokens, in order     ``{delta, i}``
message    the Tutor finishes               ``{content, replaces_draft, crag_corrected}``: the
                                            authoritative final text; it replaces the streamed draft
                                            (CRAG may have corrected it, video links are appended)
warning    a non-fatal degradation          ``{stage, error}``
turn_meta  once, before ``done``            see ``TurnStreamer.build_turn_meta``
done       the turn succeeded               ``{}``
error      the turn failed                  ``{detail, type}``; logged with traceback, no ``done``
========== ================================ ===========================================================

``timing.ttft_ms`` is server-side: request start to the first answer content (the first ``token``
event, else the ``message``). It excludes network and rendering time.
"""
from __future__ import annotations

import json
import logging
import math
import time
from typing import Any, AsyncIterator, Awaitable, Callable

from src.agents.tutor_agent import TUTOR_ANSWER_TAG
from src.agents.workflow import turn_run_config

logger = logging.getLogger(__name__)

SSE_CONTRACT_VERSION = 2
TOKEN_NODE = "Tutor"
NODE_STATE_KEYS = (
    "route", "route_reason", "route_meta", "misconception_detected", "affected_concepts",
    "learning_paths", "final_response", "mastery_write_errors", "pipeline_warnings",
)
# State keys with an operator.add reducer: node updates append instead of replacing.
APPEND_KEYS = ("mastery_write_errors", "pipeline_warnings")


def client_crag_view(crag: dict | None) -> dict | None:
    """The CRAG record as sent to the client: structured fields and counts only.

    The verifier's raw output (``verification``) and the quoted claim spans/evidence
    (``claims_kept`` / ``claims_dropped``) are verifier prose and stay server-side (graph state, the
    turn log's ``crag_trace``, the eval JSONL). A v1 record has none of those keys and is passed
    through unchanged (Phase 4 parity).
    """
    if not crag:
        return crag or None
    view = {k: v for k, v in crag.items() if k not in ("verification", "claims_kept", "claims_dropped")}
    if "claims_kept" in crag or "claims_dropped" in crag:
        kept = crag.get("claims_kept") or []
        dropped = crag.get("claims_dropped") or []
        reasons: dict[str, int] = {}
        for c in dropped:
            reasons[str(c.get("reason"))] = reasons.get(str(c.get("reason")), 0) + 1
        view["claim_counts"] = {
            "kept": len(kept),
            "contradicted": sum(c.get("status") == "contradicted" for c in kept),
            "unsupported": sum(c.get("status") == "unsupported" for c in kept),
            "endorses_student": sum(bool(c.get("endorses_student")) for c in kept),
            "dropped": len(dropped),
            "dropped_by_reason": dict(sorted(reasons.items())),
        }
    return view


def _sanitize(value: Any) -> Any:
    """JSON-safe copy: non-finite floats become null (JS ``JSON.parse`` rejects NaN/Infinity)."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _sanitize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(v) for v in value]
    return value


def sse(event: str, data: Any) -> dict:
    """One event in the dict form ``EventSourceResponse`` sends."""
    return {"event": event, "data": json.dumps(_sanitize(data), default=str, allow_nan=False)}


def _text(content: Any) -> str:
    """Text of a message chunk (a plain string, or OpenAI-style content blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in content)
    return ""


class TurnStreamer:
    """Streams one turn as SSE event dicts; afterwards holds the merged turn state and ``turn_meta``.

    ``completed`` is True only when the graph finished (``done`` was sent). After a client
    disconnect the stream stops without ``turn_meta``/``done``; after a failure it ends with
    ``error`` and ``self.error`` holds the exception.
    """

    def __init__(self, graph, state: dict, *, config: dict | None = None,
                 clock: Callable[[], float] = time.perf_counter, t_start: float | None = None,
                 after_turn: Callable[["TurnStreamer"], Awaitable[None]] | None = None):
        self.graph = graph
        self.after_turn = after_turn  # e.g. persist the turn; a failure becomes a warning
        self.state = state
        self.config = turn_run_config(config)
        self.clock = clock
        self.t_start = t_start
        self.result: dict = {k: [] for k in APPEND_KEYS}
        self.turn_meta: dict | None = None
        self.completed = False
        self.disconnected = False
        self.error: BaseException | None = None
        self.streamed_tokens = 0
        self.ttft_ms: float | None = None
        self.final_message_ms: float | None = None
        self.total_ms: float | None = None

    def _ms(self) -> float:
        return (self.clock() - self.t_start) * 1000.0

    def _merge(self, payload: dict) -> None:
        for key, value in payload.items():
            if key in APPEND_KEYS:
                self.result[key].extend(value or [])
            else:
                self.result[key] = value

    def build_turn_meta(self) -> dict:
        route_meta = self.result.get("route_meta") or {}
        return {
            "contract_version": SSE_CONTRACT_VERSION,
            "route": self.result.get("route"),
            "route_meta": route_meta,
            "router_policy": route_meta.get("policy"),
            "misconception_detected": bool(self.result.get("misconception_detected", False)),
            "affected_concepts": list(self.result.get("affected_concepts") or []),
            "mastery_write_errors": list(self.result["mastery_write_errors"]),
            "pipeline_warnings": list(self.result["pipeline_warnings"]),
            # Structured verdict and counts only; the full CRAG trace stays in self.result["crag"].
            "crag": client_crag_view(self.result.get("crag")),
            # Phase 5: True when the retrieval gate (GRAPHMASAL_RETRIEVAL_GATE=v2) sent the fixed
            # out-of-curriculum message; None when the Tutor did not report it.
            "abstained": self.result.get("abstained"),
            "retrieval": self.result.get("retrieval_trace") or None,
            # Quick Check grader: did it run, its verdict, and whether it recorded evidence.
            "check_grade": self.result.get("check_grade") or None,
            # The Tutor's on-track check: known concept taught / checked concept left, and any rewrite.
            "on_track": self.result.get("on_track") or None,
            "timing": {"ttft_ms": self.ttft_ms, "final_message_ms": self.final_message_ms,
                       "total_ms": self.total_ms},
            "streamed_tokens": self.streamed_tokens,
        }

    async def events(self, is_disconnected: Callable[[], Awaitable[bool]] | None = None) -> AsyncIterator[dict]:
        if self.t_start is None:
            self.t_start = self.clock()
        draft: list[str] = []
        try:
            async for mode, chunk in self.graph.astream(self.state, config=self.config,
                                                        stream_mode=["updates", "messages"]):
                if is_disconnected is not None and await is_disconnected():
                    self.disconnected = True
                    logger.info("chat turn: client disconnected; stream stopped")
                    return

                if mode == "messages":
                    message, meta = chunk
                    meta = meta or {}
                    if meta.get("langgraph_node") != TOKEN_NODE or TUTOR_ANSWER_TAG not in (meta.get("tags") or []):
                        continue
                    delta = _text(getattr(message, "content", ""))
                    if not delta:
                        continue  # tool-call chunks carry no text
                    if self.ttft_ms is None:
                        self.ttft_ms = self._ms()
                    draft.append(delta)
                    yield sse("token", {"delta": delta, "i": self.streamed_tokens})
                    self.streamed_tokens += 1
                    continue

                if mode != "updates" or not isinstance(chunk, dict):
                    continue
                for node, payload in chunk.items():
                    payload = payload if isinstance(payload, dict) else {}
                    self._merge(payload)
                    yield sse("node_update", {"node": node,
                                              "state": {k: payload[k] for k in NODE_STATE_KEYS if k in payload}})
                    route_error = (payload.get("route_meta") or {}).get("error")
                    if route_error:
                        yield sse("warning", {"stage": "router", "error": route_error})
                    for warning in payload.get("pipeline_warnings") or []:
                        yield sse("warning", {"stage": warning.get("stage"), "error": warning.get("error")})
                    if payload.get("final_response"):
                        content = payload["final_response"]
                        self.final_message_ms = self._ms()
                        if self.ttft_ms is None:
                            self.ttft_ms = self.final_message_ms
                        yield sse("message", {
                            "content": content,
                            "replaces_draft": bool(draft) and content != "".join(draft),
                            "crag_corrected": bool((payload.get("crag") or {}).get("corrected")),
                        })

            self.total_ms = self._ms()
            self.turn_meta = self.build_turn_meta()
            if self.after_turn is not None:
                try:
                    await self.after_turn(self)
                except Exception as exc:
                    logger.exception("chat turn: after-turn hook failed")
                    warning = {"stage": "turn_log", "error": f"{type(exc).__name__}: {exc}"}
                    self.result["pipeline_warnings"].append(warning)
                    yield sse("warning", warning)
                    self.turn_meta = self.build_turn_meta()
            self.completed = True
            yield sse("turn_meta", self.turn_meta)
            yield sse("done", {})
        except Exception as exc:  # the turn failed: report it, never swallow it
            self.error = exc
            logger.exception("chat turn failed")
            yield sse("error", {"detail": str(exc), "type": type(exc).__name__})
