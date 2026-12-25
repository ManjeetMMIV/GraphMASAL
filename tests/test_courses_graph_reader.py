"""The teacher dashboard reads over one shared Neo4j connection (opening a driver took 3-5 s per request,
2026-12-25): it is opened once, never closed by a request, and a failed query reconnects once."""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from src.courses import graph


class Conn:
    def __init__(self, answers):
        self.answers, self.closed = list(answers), False

    def query(self, cypher, params=None):
        return self.answers.pop(0) if self.answers else []

    def close(self):
        self.closed = True


@pytest.fixture
def opened(monkeypatch):
    conns = []

    def connect():
        conns.append(Conn(scripts.pop(0)))
        return conns[-1]

    scripts = []
    monkeypatch.setattr(graph, "connect", connect)
    return graph._SharedReader(), conns, scripts


def test_the_connection_is_opened_once_and_a_request_never_closes_it(opened):
    reader, conns, scripts = opened
    scripts.append([[{"n": 1}], [{"n": 2}]])
    assert graph.query(reader, "q", {}, "x") == [{"n": 1}]
    reader.close()
    assert graph.query(reader, "q", {}, "x") == [{"n": 2}]
    assert len(conns) == 1 and not conns[0].closed


def test_a_failed_query_reconnects_once_then_fails_loud(opened):
    reader, conns, scripts = opened
    scripts += [[None], [[{"n": 1}]]]                 # stale connection, then a fresh one
    assert graph.query(reader, "q", {}, "x") == [{"n": 1}]
    assert len(conns) == 2 and conns[0].closed and not conns[1].closed

    scripts += [[None]]
    conns[1].answers = [None]                          # the fresh one fails too: a 503, never made-up zeros
    with pytest.raises(HTTPException) as exc:
        graph.query(reader, "q", {}, "x")
    assert exc.value.status_code == 503


def test_reader_is_one_shared_object():
    assert graph.reader() is graph.reader()
