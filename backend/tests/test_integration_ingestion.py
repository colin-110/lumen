"""Document ingestion against the real database, with storage and indexing faked.

`_process_document` decides what a user sees on the documents page: completed
with a chunk count, or failed with a reason. Each outcome below used to be
checked only by uploading files by hand.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest

from tests.conftest import register_and_login

pytestmark = pytest.mark.integration


@pytest.fixture
def ingest(monkeypatch):
    """Fake the parts of ingestion that need files, models or Qdrant."""
    from app.services.document_parser import UnsupportedDocumentError
    from app.tasks import document_tasks as tasks

    state = {
        "download_ok": True,
        "text": "1. FEES\nThe monthly fee is 4,200 USD.\n\n2. TERM\nTwelve months.",
        "index_error": None,
        "cleared": [],
        "invalidated": 0,
        "active": 0,
        "max_active": 0,
        "Unsupported": UnsupportedDocumentError,
    }

    async def download_file(key, path):
        return state["download_ok"]

    def extract_text(path, filename):
        if isinstance(state["text"], Exception):
            raise state["text"]
        return state["text"]

    async def delete_points(doc_id):
        state["cleared"].append(doc_id)

    async def index_chunks(**kwargs):
        state["active"] += 1
        state["max_active"] = max(state["max_active"], state["active"])
        await asyncio.sleep(0.05)  # long enough for a second ingestion to overlap
        state["active"] -= 1
        if state["index_error"]:
            raise state["index_error"]
        return len(kwargs["chunks"])

    async def invalidate(org, owner):
        state["invalidated"] += 1

    monkeypatch.setattr(tasks.storage, "download_file", download_file)
    monkeypatch.setattr(tasks, "extract_text", extract_text)
    monkeypatch.setattr(tasks, "delete_document_points", delete_points)
    monkeypatch.setattr(tasks.retrieval, "index_chunks", index_chunks)
    monkeypatch.setattr(tasks.semantic_cache, "invalidate", invalidate)
    return state


async def _new_document(client, unique_email, db_session):
    from app.crud.crud_document import document as crud_document
    from app.schemas.document import DocumentCreate

    user, _ = await register_and_login(client, unique_email)
    return await crud_document.create(
        db_session,
        obj_in=DocumentCreate(
            id=uuid.uuid4(),
            filename="contract.txt",
            file_type="text/plain",
            file_size=100,
            storage_key=f"{user['id']}/x/contract.txt",
            owner_id=uuid.UUID(user["id"]),
        ),
    )


async def _reload(doc_id):
    from app.crud.crud_document import document as crud_document
    from app.db.session import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        return await crud_document.get(db, id=doc_id)


async def test_a_good_document_is_indexed_and_marked_completed(
    client, db_session, unique_email, ingest
):
    from app.models.document import DocumentStatus
    from app.tasks.document_tasks import _process_document

    doc = await _new_document(client, unique_email, db_session)
    await _process_document(str(doc.id))

    row = await _reload(doc.id)
    assert row.status == DocumentStatus.COMPLETED
    assert row.chunk_count >= 2
    assert ingest["cleared"] == [str(doc.id)]  # stale points cleared before indexing
    assert ingest["invalidated"] == 1  # a new document invalidates cached answers


async def test_a_missing_file_fails_with_a_reason(client, db_session, unique_email, ingest):
    from app.tasks.document_tasks import _process_document

    ingest["download_ok"] = False
    doc = await _new_document(client, unique_email, db_session)
    await _process_document(str(doc.id))

    row = await _reload(doc.id)
    assert row.status.value == "failed" and "storage" in row.error_message.lower()


async def test_a_document_with_no_text_fails_with_a_reason(
    client, db_session, unique_email, ingest
):
    from app.tasks.document_tasks import _process_document

    ingest["text"] = "   \n "
    doc = await _new_document(client, unique_email, db_session)
    await _process_document(str(doc.id))

    row = await _reload(doc.id)
    assert row.status.value == "failed" and "no extractable text" in row.error_message.lower()


async def test_an_unsupported_file_fails_permanently_without_retrying(
    client, db_session, unique_email, ingest
):
    from app.tasks.document_tasks import _process_document

    ingest["text"] = ingest["Unsupported"]("cannot read .xyz files")
    doc = await _new_document(client, unique_email, db_session)
    await _process_document(str(doc.id))  # returns instead of raising: no Celery retry

    row = await _reload(doc.id)
    assert row.status.value == "failed" and ".xyz" in row.error_message


async def test_an_infrastructure_error_is_raised_so_celery_retries(
    client, db_session, unique_email, ingest
):
    from app.tasks.document_tasks import _process_document

    ingest["index_error"] = ConnectionError("qdrant timed out")
    doc = await _new_document(client, unique_email, db_session)

    with pytest.raises(ConnectionError):
        await _process_document(str(doc.id))
    row = await _reload(doc.id)
    assert row.status.value == "failed"


async def test_inline_ingestion_processes_one_document_at_a_time(
    client, db_session, unique_email, ingest, monkeypatch
):
    from app.core.config import settings
    from app.tasks import document_tasks as tasks

    monkeypatch.setattr(settings, "INGEST_INLINE_CONCURRENCY", 1)
    monkeypatch.setattr(tasks, "_inline_semaphore", None)
    first = await _new_document(client, unique_email, db_session)
    second = await _new_document(client, f"two-{unique_email}", db_session)

    await asyncio.gather(
        tasks.ingest_document_inline(str(first.id)), tasks.ingest_document_inline(str(second.id))
    )

    assert ingest["max_active"] == 1
    assert (await _reload(first.id)).status.value == "completed"
    assert (await _reload(second.id)).status.value == "completed"


async def test_inline_ingestion_never_raises(client, db_session, unique_email, ingest):
    from app.tasks.document_tasks import ingest_document_inline

    ingest["index_error"] = RuntimeError("boom")
    doc = await _new_document(client, unique_email, db_session)
    await ingest_document_inline(str(doc.id))  # a background task must not crash the API

    assert (await _reload(doc.id)).status.value == "failed"
