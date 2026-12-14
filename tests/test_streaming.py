"""SSE turn streaming (src.api.streaming) and the /api/chat controller: offline."""
from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import TypedDict

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage

from src.api.streaming import NODE_STATE_KEYS, SSE_CONTRACT_VERSION, TurnStreamer, sse

TAGGED = {"langgraph_node": "Tutor", "tags": ["tutor_answer"]}


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class ScriptedGraph:
    """``astream`` replays ``(t, mode, chunk)`` items, setting the clock to ``t`` before each one.
    An Exception item is raised at that point."""

    def __init__(self, items, clock=None):
        self.items, self.clock = items, clock or Clock()
        self.calls = []

    async def astream(self, state, config=None, stream_mode=None):
        self.calls.append({"state": state, "config": config, "stream_mode": stream_mode})
        for item in self.items:
            if isinstance(item, BaseException):
                raise item
            t, mode, chunk = item
            self.clock.now = t
            yield mode, chunk


def collect(streamer, **kw):
    async def go():
        return [(ev["event"], json.loads(ev["data"])) async for ev in streamer.events(**kw)]
    return asyncio.run(go())


def tutor_update(**extra):
    return {"Tutor": {"final_response": "Hello world", "retrieved_context": "ctx", "chat_history": [{"role": "user"}],
                      "crag": {"checked": True, "corrected": True, "error": None},
                      "mastery_write_errors": [{"agent": "Tutor", "concept_id": "x", "error": "no Concept"}],
                      "pipeline_warnings": [{"stage": "crag", "error": "verifier: TimeoutError"}], **extra}}


ROUTER_META = {"policy": "hybrid_v2", "tier": 2, "decided_by": "tier1_fallback", "confidence": float("nan"),
               "error": "router output is not JSON"}

SCRIPT = [
    (0.10, "updates", {"Router": {"route": "retrieve", "route_reason": "r", "route_meta": ROUTER_META}}),
    (0.15, "updates", {"MemoryRecall": {"long_term_memory": "private memory"}}),
    (0.20, "messages", (AIMessageChunk(content="router tokens"), {"langgraph_node": "Router", "tags": []})),
    (0.25, "messages", (AIMessageChunk(content="crag tokens"), {"langgraph_node": "Tutor", "tags": []})),
    (0.30, "messages", (AIMessageChunk(content="Hel"), TAGGED)),
    (0.35, "messages", (AIMessageChunk(content="", tool_call_chunks=[{"name": "t", "args": "{", "id": "1", "index": 0}]), TAGGED)),
    (0.40, "messages", (AIMessageChunk(content="lo"), TAGGED)),
    (0.50, "updates", {"Planner": {"learning_paths": ["a"], "pipeline_warnings": [{"stage": "planner", "error": "p"}]}}),
    (0.90, "updates", tutor_update()),
    (1.00, "updates", {"MemoryWriter": None}),
]


def test_event_contract():
    graph = ScriptedGraph(SCRIPT)
    streamer = TurnStreamer(graph, {"x": 1}, clock=graph.clock, t_start=0.0)
    events = collect(streamer)
    assert [e for e, _ in events] == ["node_update", "warning", "node_update", "token", "token", "node_update",
                                      "warning", "node_update", "warning", "message", "node_update", "turn_meta", "done"]
    data = [d for _, d in events]
    assert data[0] == {"node": "Router", "state": {"route": "retrieve", "route_reason": "r",
                                                    "route_meta": {**ROUTER_META, "confidence": None}}}
    assert data[1] == {"stage": "router", "error": "router output is not JSON"}
    assert data[2] == {"node": "MemoryRecall", "state": {}}                      # memory is never sent
    assert [data[3], data[4]] == [{"delta": "Hel", "i": 0}, {"delta": "lo", "i": 1}]
    assert set(data[7]["state"]) == {"final_response", "mastery_write_errors", "pipeline_warnings"}
    assert set(data[7]["state"]) <= set(NODE_STATE_KEYS)
    assert data[9] == {"content": "Hello world", "replaces_draft": True, "crag_corrected": True}
    meta = data[11]
    assert meta["contract_version"] == SSE_CONTRACT_VERSION
    assert (meta["route"], meta["router_policy"], meta["route_meta"]["confidence"]) == ("retrieve", "hybrid_v2", None)
    assert [w["stage"] for w in meta["pipeline_warnings"]] == ["planner", "crag"]
    assert meta["mastery_write_errors"] == [{"agent": "Tutor", "concept_id": "x", "error": "no Concept"}]
    assert meta["crag"] == {"checked": True, "corrected": True, "error": None} and meta["abstained"] is None
    assert meta["timing"] == {"ttft_ms": pytest.approx(300), "final_message_ms": pytest.approx(900),
                              "total_ms": pytest.approx(1000)}
    assert meta["streamed_tokens"] == 2 and data[12] == {}
    assert streamer.completed and streamer.result["retrieved_context"] == "ctx"
    call = graph.calls[0]
    assert call["stream_mode"] == ["updates", "messages"] and call["config"]["recursion_limit"] == 10


def test_without_tokens_the_message_is_the_first_text():
    graph = ScriptedGraph([(0.2, "updates", {"Router": {"route": "retrieve"}}), (0.7, "updates", tutor_update())])
    streamer = TurnStreamer(graph, {}, clock=graph.clock, t_start=0.0)
    events = dict((e, d) for e, d in collect(streamer))
    assert events["message"]["replaces_draft"] is False
    assert events["turn_meta"]["timing"]["ttft_ms"] == pytest.approx(700) == events["turn_meta"]["timing"]["final_message_ms"]


def test_a_draft_equal_to_the_final_text_is_not_replaced():
    graph = ScriptedGraph([(0.1, "messages", (AIMessageChunk(content="Hello world"), TAGGED)),
                           (0.2, "updates", tutor_update(crag={"checked": True, "corrected": False, "error": None}))])
    events = dict(collect(TurnStreamer(graph, {}, clock=graph.clock, t_start=0.0)))
    assert events["message"] == {"content": "Hello world", "replaces_draft": False, "crag_corrected": False}


def test_a_failure_ends_with_an_error_event_and_no_done(caplog):
    graph = ScriptedGraph([SCRIPT[0], RuntimeError("neo4j unavailable")])
    streamer = TurnStreamer(graph, {}, clock=graph.clock, t_start=0.0)
    with caplog.at_level(logging.ERROR, logger="src.api.streaming"):
        events = collect(streamer)
    assert [e for e, _ in events] == ["node_update", "warning", "error"]
    assert events[-1][1] == {"detail": "neo4j unavailable", "type": "RuntimeError"}
    assert not streamer.completed and isinstance(streamer.error, RuntimeError) and streamer.turn_meta is None
    assert "chat turn failed" in caplog.text and "Traceback" in caplog.text


def test_a_client_disconnect_stops_the_stream():
    checks = []

    async def disconnected():
        checks.append(1)
        return len(checks) > 1

    graph = ScriptedGraph(SCRIPT)
    streamer = TurnStreamer(graph, {}, clock=graph.clock, t_start=0.0)
    events = collect(streamer, is_disconnected=disconnected)
    assert [e for e, _ in events] == ["node_update", "warning"]
    assert streamer.disconnected and not streamer.completed


def test_after_turn_hook_runs_before_turn_meta_and_its_failure_is_a_warning():
    seen = []

    async def hook(s):
        seen.append(dict(s.turn_meta))
        raise ConnectionError("mongo down")

    graph = ScriptedGraph(SCRIPT)
    streamer = TurnStreamer(graph, {}, clock=graph.clock, t_start=0.0, after_turn=hook)
    events = collect(streamer)
    names = [e for e, _ in events]
    assert names[-3:] == ["warning", "turn_meta", "done"]
    assert events[-3][1] == {"stage": "turn_log", "error": "ConnectionError: mongo down"}
    assert events[-2][1]["pipeline_warnings"][-1]["stage"] == "turn_log"
    assert seen and seen[0]["timing"]["total_ms"] == pytest.approx(1000)


def test_sse_payloads_are_strict_json():
    ev = sse("x", {"a": float("inf"), "b": [float("nan"), 1.5], "c": {"d": float("-inf")}})
    assert json.loads(ev["data"]) == {"a": None, "b": [None, 1.5], "c": {"d": None}}


# --------------------------------------------------------------------------- #
# Real LangGraph: only the tagged Tutor answer streams, token by token
# --------------------------------------------------------------------------- #

class _S(TypedDict, total=False):
    x: str
    final_response: str


def test_real_langgraph_streams_only_the_tagged_tutor_answer():
    from langgraph.graph import END, START, StateGraph

    answer = GenericFakeChatModel(messages=iter([AIMessage(content="alpha beta gamma delta")]))
    verifier = GenericFakeChatModel(messages=iter([AIMessage(content="VERIFIER secret words")]))
    router_llm = GenericFakeChatModel(messages=iter([AIMessage(content="ROUTER secret words")]))

    def router(state):                                  # sync nodes, as in the app
        router_llm.invoke([HumanMessage(content="route")])
        return {"x": "r"}

    def tutor(state):
        a = answer.invoke([HumanMessage(content="q")], config={"tags": ["tutor_answer"]})
        verifier.invoke([HumanMessage(content="verify")])          # CRAG-like call: untagged
        return {"final_response": a.content}

    g = StateGraph(_S)
    g.add_node("Router", router)
    g.add_node("Tutor", tutor)
    g.add_edge(START, "Router")
    g.add_edge("Router", "Tutor")
    g.add_edge("Tutor", END)
    streamer = TurnStreamer(g.compile(), {"x": ""})
    events = collect(streamer)
    tokens = [d["delta"] for e, d in events if e == "token"]
    assert "".join(tokens) == "alpha beta gamma delta" and len(tokens) > 1
    assert not any("secret" in t for t in tokens)
    names = [e for e, _ in events]
    last_token = max(i for i, e in enumerate(names) if e == "token")
    tutor_update_at = next(i for i, (e, d) in enumerate(events) if e == "node_update" and d["node"] == "Tutor")
    assert last_token < tutor_update_at < names.index("message")
    assert names[-2:] == ["turn_meta", "done"] and events[-2][1]["streamed_tokens"] == len(tokens)


def test_the_src_graph_streams_and_writes_memory_after_the_message(monkeypatch):
    import src.agents.workflow as wf
    from src.agents.tutor_agent import ANSWER_CONFIG

    llm = GenericFakeChatModel(messages=iter([AIMessage(content="Paging maps pages to frames.")]))
    order = []

    def node(name, update):
        def fn(state):
            order.append(name)
            return update(state) if callable(update) else dict(update)
        return fn

    def tutor(state):
        order.append("Tutor")
        assert state["long_term_memory"] == "recalled"                  # the join delivered MemoryRecall's output
        return {"final_response": llm.invoke([HumanMessage(content=state["user_input"])], config=ANSWER_CONFIG).content}

    monkeypatch.setattr(wf, "router_node", node("Router", {"route": "retrieve", "route_reason": "r",
                                                          "route_meta": {"policy": "hybrid_v2", "tier": 1}}))
    monkeypatch.setattr(wf, "memory_recall_node", node("MemoryRecall", {"long_term_memory": "recalled"}))
    monkeypatch.setattr(wf, "planner_node", node("Planner", {"learning_paths": []}))
    monkeypatch.setattr(wf, "tutor_node", tutor)
    monkeypatch.setattr(wf, "memory_writer_node", node("MemoryWriter", {}))
    events = collect(TurnStreamer(wf.build_graph(), wf.initial_state("What is paging?", "stu")))
    names = [e for e, _ in events]
    assert "".join(d["delta"] for e, d in events if e == "token") == "Paging maps pages to frames."
    writer_at = next(i for i, (e, d) in enumerate(events) if e == "node_update" and d["node"] == "MemoryWriter")
    assert names.index("message") < writer_at < names.index("turn_meta")
    assert order[-1] == "MemoryWriter" and events[-2][1]["route_meta"]["tier"] == 1


# --------------------------------------------------------------------------- #
# Controller (/api/chat)
# --------------------------------------------------------------------------- #

def parse_sse(text: str) -> list[tuple[str, dict]]:
    out = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        event, data = "message", []
        for line in block.split("\n"):
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].lstrip(" "))
        if data:
            out.append((event, json.loads("\n".join(data))))
    return out


@pytest.fixture
def client(monkeypatch):
    from fastapi.testclient import TestClient

    import src.api.controllers.chat_controller as cc
    import src.storage.qa_store as qa
    from src.api.dependencies import get_current_user
    from src.api.server import app

    box = SimpleNamespace(graph=ScriptedGraph(SCRIPT), logged=[])
    monkeypatch.setattr(cc, "_get_graph", lambda: box.graph)
    monkeypatch.setattr(cc, "_find_session", lambda sid: {"session_id": sid, "student_id": "alice",
                                                          "active_plan": ["dl-backpropagation"], "learning_pace": "slow"})
    monkeypatch.setattr(qa, "log_qa_turn", lambda **kw: box.logged.append(kw) or "id-1")
    app.dependency_overrides[get_current_user] = lambda: {"user_id": "alice", "role": "student"}
    box.client = TestClient(app)
    yield box
    app.dependency_overrides.pop(get_current_user, None)


def test_chat_streams_the_contract_and_logs_the_turn(client):
    r = client.client.post("/api/chat", json={"student_id": "alice", "session_id": "s-1", "topic": "dl",
                                               "message": "explain backprop",
                                               "chat_history": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(r.text)
    assert [e for e, _ in events][-2:] == ["turn_meta", "done"]
    assert [d["delta"] for e, d in events if e == "token"] == ["Hel", "lo"]
    call = client.graph.calls[0]
    assert call["state"]["active_plan"] == ["dl-backpropagation"] and call["state"]["learning_pace"] == "slow"
    assert call["state"]["chat_history"] == [{"role": "user", "content": "hi"}]
    assert call["config"]["recursion_limit"] == 10 and call["config"]["metadata"]["student_id"] == "alice"
    [log] = client.logged
    assert log["session_id"] == "s-1" and log["final_response"] == "Hello world" and log["route"] == "retrieve"
    assert isinstance(log["response_time_ms"], int) and log["turn_meta"]["streamed_tokens"] == 2


def test_a_failed_turn_is_not_logged(client):
    client.graph = ScriptedGraph([SCRIPT[0], RuntimeError("boom")])
    r = client.client.post("/api/chat", json={"student_id": "alice", "session_id": "s-1", "message": "hi"})
    events = parse_sse(r.text)
    assert events[-1] == ("error", {"detail": "boom", "type": "RuntimeError"})
    assert "done" not in [e for e, _ in events] and client.logged == []


def test_a_turn_log_failure_is_reported_not_swallowed(client, monkeypatch):
    import src.storage.qa_store as qa

    def broken(**kw):
        raise ConnectionError("mongo write failed")

    monkeypatch.setattr(qa, "log_qa_turn", broken)
    events = parse_sse(client.client.post("/api/chat", json={"student_id": "alice", "session_id": "s-1",
                                                              "message": "hi"}).text)
    assert ("warning", {"stage": "turn_log", "error": "ConnectionError: mongo write failed"}) in events
    assert events[-1][0] == "done"
