"""The chat endpoints over HTTP, with the pipeline faked and the database real.

Covers what the browser depends on: SSE frame order, automatic comparison
scoping from named documents (and an explicit pick overriding it), and the
assistant turn being persisted for the conversation history.
"""

from __future__ import annotations

import json
import uuid

import pytest

from tests.conftest import register_and_login

pytestmark = pytest.mark.integration


@pytest.fixture
def fake_pipeline(monkeypatch):
    from app.api.v1.endpoints import chat
    from app.services.agent import PipelineEvent

    calls: list[list[str] | None] = []

    async def fake_run(query, history, organization_id, owner_id, document_ids=None):
        calls.append(document_ids)
        yield PipelineEvent(
            "sources", [{"filename": "agreement.txt", "score": 0.9, "snippet": "..."}]
        )
        yield PipelineEvent("token", "The fee is ")
        yield PipelineEvent("token", "4,200 USD [1].")
        yield PipelineEvent("verification", {"checked": 1, "verified": 1, "claims": []})
        yield PipelineEvent("done", {"cached": False, "latency_ms": 12})

    monkeypatch.setattr(chat.agent_service, "run", fake_run)
    return calls


async def _completed_doc(db, owner_id, organization_id, filename):
    from app.crud.crud_document import document as crud_document
    from app.models.document import DocumentStatus
    from app.schemas.document import DocumentCreate

    return await crud_document.create(
        db,
        obj_in=DocumentCreate(
            id=uuid.uuid4(),
            filename=filename,
            file_type="text/plain",
            file_size=10,
            storage_key=f"k/{uuid.uuid4()}",
            owner_id=uuid.UUID(owner_id),
            organization_id=uuid.UUID(organization_id) if organization_id else None,
            status=DocumentStatus.COMPLETED,
        ),
    )


def _frames(body: str) -> list:
    frames = []
    for line in body.splitlines():
        if line.startswith("data: "):
            payload = line[6:]
            frames.append(payload if payload == "[DONE]" else json.loads(payload))
    return frames


async def test_the_stream_sends_frames_in_order_and_persists_the_answer(
    client, db_session, unique_email, fake_pipeline
):
    from app.crud.crud_conversation import conversation as crud_conversation

    user, headers = await register_and_login(client, unique_email)
    res = await client.post(
        "/api/v1/chat/stream", json={"message": "What is the fee?"}, headers=headers
    )

    assert res.status_code == 200 and res.headers["content-type"].startswith("text/event-stream")
    frames = _frames(res.text)
    kinds = [f if f == "[DONE]" else f["type"] for f in frames]
    assert kinds == ["conversation", "sources", "token", "token", "verification", "done", "[DONE]"]

    convo_id = uuid.UUID(frames[0]["data"]["conversation_id"])
    convo = await crud_conversation.get_for_user(
        db_session, id=convo_id, user_id=uuid.UUID(user["id"]), with_messages=True
    )
    assert [m.role.value for m in convo.messages] == ["user", "assistant"]
    assert convo.messages[1].content == "The fee is 4,200 USD [1]."


async def test_naming_two_documents_scopes_the_question_to_them(
    client, db_session, unique_email, fake_pipeline
):
    user, headers = await register_and_login(client, unique_email, organization_name="Acme")
    msa = await _completed_doc(
        db_session, user["id"], user["organization_id"], "northwind-services-agreement.txt"
    )
    inv = await _completed_doc(
        db_session, user["id"], user["organization_id"], "northwind-invoice-0412.txt"
    )
    await _completed_doc(db_session, user["id"], user["organization_id"], "acme-travel-policy.txt")

    res = await client.post(
        "/api/v1/chat/stream",
        json={"message": "Does the Northwind invoice match the services agreement?"},
        headers=headers,
    )

    scope = next(f for f in _frames(res.text) if f != "[DONE]" and f["type"] == "scope")
    assert sorted(scope["data"]["filenames"]) == sorted([msa.filename, inv.filename])
    assert sorted(fake_pipeline[0]) == sorted([str(msa.id), str(inv.id)])


async def test_an_explicit_pick_overrides_name_detection(
    client, db_session, unique_email, fake_pipeline
):
    user, headers = await register_and_login(client, unique_email)
    msa = await _completed_doc(db_session, user["id"], None, "northwind-services-agreement.txt")
    await _completed_doc(db_session, user["id"], None, "northwind-invoice-0412.txt")

    res = await client.post(
        "/api/v1/chat/stream",
        json={
            "message": "Does the Northwind invoice match the services agreement?",
            "document_ids": [str(msa.id)],
        },
        headers=headers,
    )

    assert not any(f != "[DONE]" and f["type"] == "scope" for f in _frames(res.text))
    assert fake_pipeline == [[str(msa.id)]]


async def test_an_unnamed_question_is_not_scoped(client, db_session, unique_email, fake_pipeline):
    user, headers = await register_and_login(client, unique_email)
    await _completed_doc(db_session, user["id"], None, "northwind-services-agreement.txt")

    await client.post("/api/v1/chat/stream", json={"message": "What is the fee?"}, headers=headers)
    assert fake_pipeline == [None]


async def test_the_json_endpoint_returns_scope_and_verification(
    client, db_session, unique_email, fake_pipeline
):
    user, headers = await register_and_login(client, unique_email)
    await _completed_doc(db_session, user["id"], None, "northwind-services-agreement.txt")
    await _completed_doc(db_session, user["id"], None, "northwind-invoice-0412.txt")

    res = await client.post(
        "/api/v1/chat/",
        json={"message": "Compare the Northwind invoice with the services agreement"},
        headers=headers,
    )

    body = res.json()
    assert res.status_code == 200
    assert body["message"] == "The fee is 4,200 USD [1]."
    assert len(body["auto_scoped"]) == 2
    assert body["verification"]["verified"] == 1


async def test_chat_requires_a_login(client, fake_pipeline):
    res = await client.post("/api/v1/chat/stream", json={"message": "hi"})
    assert res.status_code == 401
    assert fake_pipeline == []
