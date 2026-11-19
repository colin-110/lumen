"""The chat pipeline end to end, with the LLM, search and cache replaced by fakes.

`agent.run` is the most important function in the backend and had no direct
tests: every path below (cache hit, scoped question, fallback, stall, partial
failure, retrieval outage) was only ever exercised by hand against a real
provider. The fakes make each path deterministic, fast and free.
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.services import agent
from app.services.retrieval import RetrievedChunk
from app.services.semantic_cache import CacheHit

OWNER = uuid.uuid4()
CONTRACT = RetrievedChunk(
    chunk_id="c1",
    document_id="msa",
    filename="agreement.txt",
    text="3. FEES\nThe monthly service fee is 4,200 USD.",
    score=0.9,
)


def _chunk(text: str):
    return SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=text))])


async def _stream(*texts: str, stall: bool = False, fail: Exception | None = None):
    for text in texts:
        yield _chunk(text)
    if fail is not None:
        raise fail
    if stall:
        await asyncio.sleep(3600)


class FakeModel:
    """Stands in for both the litellm Router (primary) and litellm (fallbacks)."""

    def __init__(self, *behaviours):
        self.behaviours = list(behaviours)
        self.calls: list[dict] = []

    async def acompletion(self, **kwargs):
        self.calls.append(kwargs)
        behaviour = self.behaviours.pop(0)
        if isinstance(behaviour, Exception):
            raise behaviour
        return behaviour


@pytest.fixture
def pipeline(monkeypatch):
    """Wire fakes into the pipeline and return handles to inspect them."""
    state = SimpleNamespace(chunks=[CONTRACT], searches=[], stored=[], cache_hit=None)

    async def fake_search(query, org, owner, document_ids=None):
        state.searches.append(document_ids)
        if isinstance(state.chunks, Exception):
            raise state.chunks
        return state.chunks

    async def fake_lookup(query, org, owner):
        return state.cache_hit

    async def fake_store(query, answer, sources, org, owner, verification=None):
        state.stored.append(answer)
        state.stored_verification = verification

    monkeypatch.setattr(agent, "hybrid_search", fake_search)
    monkeypatch.setattr(agent.semantic_cache, "lookup", fake_lookup)
    monkeypatch.setattr(agent.semantic_cache, "store", fake_store)
    monkeypatch.setattr(settings, "PRIMARY_MODEL", "gemini/primary")
    monkeypatch.setattr(settings, "FALLBACK_MODELS", ["gemini/fallback"])
    monkeypatch.setattr(settings, "LLM_STREAM_IDLE_TIMEOUT", 0.05)
    monkeypatch.setattr(settings, "WEB_SEARCH_ENABLED", False)

    def use(primary: FakeModel, fallback: FakeModel | None = None):
        monkeypatch.setattr(agent, "get_router", lambda: primary)
        # Fallbacks call litellm.acompletion directly; a stand-in module also
        # spares the test litellm's multi-second import.
        monkeypatch.setitem(sys.modules, "litellm", fallback or FakeModel())

    state.use = use
    return state


async def _run(question="What is the fee?", document_ids=None):
    events = [e async for e in agent.run(question, [], None, OWNER, document_ids)]
    text = "".join(e.data for e in events if e.type == "token")
    return events, text


def _types(events):
    return [e.type for e in events if e.type != "token"]


async def test_a_normal_answer_streams_verifies_and_is_cached(pipeline):
    pipeline.use(FakeModel(_stream("The fee is ", "4,200 USD [1].")))
    events, text = await _run()

    assert text == "The fee is 4,200 USD [1]."
    assert _types(events) == ["sources", "verification", "done"]
    report = next(e.data for e in events if e.type == "verification")
    assert report["verified"] == report["checked"] == 1
    assert pipeline.stored == [text]
    assert pipeline.stored_verification == report  # cached with the answer
    assert next(e.data for e in events if e.type == "done")["cached"] is False


async def test_a_cache_hit_skips_search_and_the_model(pipeline):
    model = FakeModel()
    pipeline.use(model)
    report = {"checked": 1, "verified": 1, "claims": []}
    pipeline.cache_hit = CacheHit(
        answer="Cached answer", sources=[{"filename": "a.txt"}], verification=report
    )

    events, text = await _run()

    assert text == "Cached answer"
    # Found by the production E2E run: cached answers used to drop the check.
    assert next(e.data for e in events if e.type == "verification") == report
    assert next(e.data for e in events if e.type == "done")["cached"] is True
    assert pipeline.searches == [] and model.calls == []


async def test_a_scoped_question_bypasses_the_cache_both_ways(pipeline):
    pipeline.cache_hit = CacheHit(answer="stale, from another scope", sources=[])
    pipeline.use(FakeModel(_stream("Scoped answer.")))

    _, text = await _run(document_ids=["msa", "inv"])

    assert text == "Scoped answer."  # the cache hit was not served
    assert pipeline.searches == [["msa", "inv"]]
    assert pipeline.stored == []  # and the scoped answer was not cached


async def test_falls_back_when_the_primary_model_errors(pipeline):
    pipeline.use(FakeModel(RuntimeError("503 overloaded")), FakeModel(_stream("From fallback.")))
    events, text = await _run()

    assert text == "From fallback."
    assert "error" not in _types(events)


async def test_falls_back_when_the_primary_model_goes_silent(pipeline):
    pipeline.use(FakeModel(_stream(stall=True)), FakeModel(_stream("From fallback.")))
    events, text = await _run()

    assert text == "From fallback."
    assert "error" not in _types(events)


async def test_a_failure_mid_answer_does_not_switch_models(pipeline):
    fallback = FakeModel(_stream("A second, unrelated answer."))
    pipeline.use(FakeModel(_stream("Half an ans", fail=RuntimeError("connection reset"))), fallback)

    events, text = await _run()

    assert fallback.calls == []
    assert text.startswith("Half an ans")
    assert "error" in _types(events)
    assert "verification" not in _types(events)
    assert pipeline.stored == []  # a broken answer is never cached


async def test_when_every_model_fails_the_user_gets_a_classified_error(pipeline):
    pipeline.use(
        FakeModel(RuntimeError("429 quota exceeded")),
        FakeModel(RuntimeError("429 quota exceeded")),
    )
    events, _ = await _run()

    error = next(e.data for e in events if e.type == "error")
    assert error["kind"] in {"quota", "rate_limit"}
    assert pipeline.stored == []


async def test_a_search_outage_still_answers_without_documents(pipeline):
    pipeline.chunks = ConnectionError("qdrant down")
    pipeline.use(FakeModel(_stream("I could not find that in your documents.")))

    events, text = await _run()

    assert text
    assert next(e.data for e in events if e.type == "sources") == []
    assert "verification" not in _types(events)  # nothing to verify against
    assert pipeline.stored == []  # an answer with no sources is not cached
