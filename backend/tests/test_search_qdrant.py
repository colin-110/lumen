"""Retrieval and the semantic cache against a real Qdrant with the real models.

Everything else fakes search; these tests are where indexing, hybrid fusion,
ColBERT ranking, tenant filters and cache invalidation meet the actual engine.
Skipped when no Qdrant is reachable. Point QDRANT_COLLECTION and
QDRANT_CACHE_COLLECTION at throwaway names: the collections are dropped after.
"""

from __future__ import annotations

import os
import uuid

import pytest

pytestmark = pytest.mark.search

ORG_A, ORG_B = str(uuid.uuid4()), str(uuid.uuid4())
OWNER = uuid.uuid4()

CONTRACT = [
    "1. FEES\nThe monthly service fee is 4,200 USD, fixed for the initial term.",
    "2. TERM\nThe agreement runs for twelve months from 1 March 2026.",
    "3. TERMINATION\nEither party may terminate for material breach with 30 days notice.",
]
POLICY = [
    "HOTELS\nThe nightly hotel cap is 180 USD, or 260 USD in New York, London and Tokyo.",
    "FLIGHTS\nEmployees book economy class for flights under six hours.",
]


@pytest.fixture(scope="module")
def qdrant():
    from app.core.config import settings
    from app.services import qdrant_client as store

    try:
        store.client.get_collections()
    except Exception:
        # CI provides Qdrant; there, a missing one is a broken setup, not a skip.
        if os.environ.get("REQUIRE_SEARCH_TESTS"):
            pytest.fail("REQUIRE_SEARCH_TESTS is set but Qdrant is unreachable")
        pytest.skip("no Qdrant reachable")
    for name in (store.COLLECTION_NAME, store.CACHE_COLLECTION_NAME):
        if store.client.collection_exists(name):
            store.client.delete_collection(name)
    store.init_qdrant()
    assert store.colbert_available == (settings.RERANK_METHOD == "colbert")
    yield store
    for name in (store.COLLECTION_NAME, store.CACHE_COLLECTION_NAME):
        store.client.delete_collection(name)


async def _index(doc_id, chunks, org):
    from app.services import retrieval

    return await retrieval.index_chunks(
        document_id=doc_id,
        filename=f"{doc_id}.txt",
        owner_id=OWNER,
        organization_id=uuid.UUID(org),
        chunks=chunks,
    )


def _count(store, doc_id) -> int:
    from qdrant_client.http import models

    flt = models.Filter(
        must=[models.FieldCondition(key="document_id", match=models.MatchValue(value=str(doc_id)))]
    )
    return store.client.count(store.COLLECTION_NAME, count_filter=flt, exact=True).count


async def test_the_relevant_passage_ranks_first(qdrant):
    from app.services import retrieval

    contract, policy = uuid.uuid4(), uuid.uuid4()
    await _index(contract, CONTRACT, ORG_A)
    await _index(policy, POLICY, ORG_A)

    hits = await retrieval.hybrid_search("How much is the monthly fee?", ORG_A, str(OWNER))
    assert hits and "4,200" in hits[0].text

    hits = await retrieval.hybrid_search("hotel limit in London", ORG_A, str(OWNER))
    assert hits and "260 USD" in hits[0].text


async def test_one_organization_never_sees_anothers_chunks(qdrant):
    from app.services import retrieval

    secret = uuid.uuid4()
    await _index(secret, ["CONFIDENTIAL\nProject Falcon budget is 9,999,999 USD."], ORG_B)

    hits = await retrieval.hybrid_search("Project Falcon budget", ORG_A, str(OWNER))
    assert all(h.document_id != str(secret) for h in hits)

    hits = await retrieval.hybrid_search("Project Falcon budget", ORG_B, str(OWNER))
    assert hits and hits[0].document_id == str(secret)


async def test_reindexing_a_document_overwrites_instead_of_duplicating(qdrant):
    doc = uuid.uuid4()
    await _index(doc, CONTRACT, ORG_A)
    await _index(doc, CONTRACT, ORG_A)  # e.g. a Celery retry after a partial upsert
    assert _count(qdrant, doc) == len(CONTRACT)


async def test_deleting_a_document_removes_all_its_chunks(qdrant):
    doc = uuid.uuid4()
    await _index(doc, CONTRACT, ORG_A)
    await qdrant.delete_document_points(str(doc))
    assert _count(qdrant, doc) == 0


async def test_a_scoped_search_only_returns_the_picked_documents(qdrant):
    from app.services import retrieval

    contract, policy = uuid.uuid4(), uuid.uuid4()
    await _index(contract, CONTRACT, ORG_A)
    await _index(policy, POLICY, ORG_A)

    hits = await retrieval.hybrid_search("fees and hotels", ORG_A, str(OWNER), [str(policy)])
    assert hits and {h.document_id for h in hits} == {str(policy)}


async def test_the_cache_answers_a_rephrased_question_within_the_tenant(qdrant, monkeypatch):
    from app.core.config import settings
    from app.services import semantic_cache

    monkeypatch.setattr(settings, "SEMANTIC_CACHE_ENABLED", True)
    monkeypatch.setattr(settings, "SEMANTIC_CACHE_THRESHOLD", 0.9)
    doc = str(uuid.uuid4())
    await semantic_cache.store(
        "What is the monthly service fee?",
        "4,200 USD per month.",
        [{"document_id": doc, "filename": "c.txt"}],
        ORG_A,
        str(OWNER),
        {"checked": 1, "verified": 1, "claims": []},
    )

    hit = await semantic_cache.lookup("what's the monthly service fee", ORG_A, str(OWNER))
    assert hit is not None and hit.answer == "4,200 USD per month."
    assert hit.verification == {"checked": 1, "verified": 1, "claims": []}
    assert await semantic_cache.lookup("what's the monthly service fee", ORG_B, str(OWNER)) is None

    await semantic_cache.invalidate_for_document(ORG_A, str(OWNER), doc)
    assert await semantic_cache.lookup("what's the monthly service fee", ORG_A, str(OWNER)) is None
