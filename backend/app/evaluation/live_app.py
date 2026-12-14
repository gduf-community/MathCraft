"""Exercise MathCraft's real routes from the isolated evaluation process."""

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from time import monotonic
from typing import TextIO
from uuid import uuid4

import httpx
from pydantic import ValidationError
from sqlalchemy import select

from app.db import SessionLocal, engine
from app.deps import get_token
from app.evaluation.capture import capture_case
from app.evaluation.live_manifest import LiveCase, LiveManifest
from app.evaluation.schema import EvaluationCase
from app.main import app
from app.models import AuthSession, Document, User
from app.models.bank import DocumentChunk
from app.models.base import new_id
from app.schemas.api import ChatMessageResponse
from app.services import auth, banks, cache, run_events


class RunFailure(Exception):
    """A content-free failure suitable for inclusion in an evaluation artifact."""


def _check_response(response: httpx.Response, expected_status: int) -> None:
    if response.status_code == expected_status:
        return
    code = response.json().get("detail") if response.headers.get(
        "content-type", ""
    ).startswith("application/json") else None
    code = code.get("code") if isinstance(code, dict) else None
    if isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{1,80}", code):
        raise RunFailure(code)
    raise RunFailure(f"HTTP_{response.status_code}")


@contextmanager
def _teacher_bank() -> Iterator[str]:
    with SessionLocal() as db:
        teacher = User(
            id=new_id("user"), account="offline-eval", password_hash="",
            role="teacher", identity="教师", display_name="离线评估", email_verified=True,
            email="offline-eval@example.test", email_normalized="offline-eval@example.test",
        )
        db.add(teacher)
        db.flush()
        bank_id = banks.create_bank(db, teacher, "离线评估").id
        access, _, _ = auth.create_session(db, teacher, teacher.auth_version)
        login = db.get(AuthSession, auth.decode_access(access)["sid"])
        assert login is not None
        db.expunge(login)
        db.commit()

    def isolated_token() -> str:
        return auth.encode_access(login)

    app.dependency_overrides[get_token] = isolated_token
    try:
        yield bank_id
    finally:
        app.dependency_overrides.pop(get_token, None)


async def _ingest(client: httpx.AsyncClient, bank_id: str, path: Path) -> str:
    # ASGITransport awaits the upload route's background ingestion before returning.
    with path.open("rb") as source:
        response = await client.post(
            f"/api/banks/{bank_id}/documents", files={"file": (path.name, source)},
        )
    _check_response(response, 202)
    document_id = str(response.json()["document_id"])
    with SessionLocal() as db:
        doc = db.get(Document, document_id)
        if doc is None or doc.status != "ready" or not doc.original_version:
            raise RunFailure("INGEST_NOT_READY")
    return document_id


def _published_labels(spec: LiveCase, document_id: str) -> list[str] | None:
    with SessionLocal() as db:
        doc = db.get(Document, document_id)
        original = spec.source == "original"
        version = None if doc is None else (
            doc.original_version if original else doc.simplified_version
        )
        if version is None:
            raise RunFailure("SEARCH_SOURCE_UNAVAILABLE")
        if not spec.relevant_text:
            return None
        chunks = db.execute(
            select(DocumentChunk.id, DocumentChunk.text).where(
                DocumentChunk.document_id == document_id,
                DocumentChunk.source_version == version,
                DocumentChunk.has_original if original else DocumentChunk.has_simplified,
            ).order_by(DocumentChunk.chunk_index)
        ).all()
    normalized = [(key, " ".join(content.split())) for key, content in chunks]
    labels: set[str] = set()
    for anchor in spec.relevant_text:
        needle = " ".join(anchor.split())
        matches = [key for key, content in normalized if needle in content]
        if len(matches) != 1:
            raise RunFailure("RETRIEVAL_LABEL_MISSING" if not matches else "RETRIEVAL_LABEL_AMBIGUOUS")
        labels.update(matches)
    return [key for key, _ in normalized if key in labels]


async def _chat(
    client: httpx.AsyncClient, spec: LiveCase, bank_id: str, document_id: str,
) -> list[str]:
    response = await client.post("/api/chat/sessions", json={
        "bank_id": bank_id, "document_id": document_id,
    })
    _check_response(response, 201)
    session_id = response.json()["session_id"]
    sent_messages: list[str] = []
    for index, message in enumerate([spec.message, *spec.followups]):
        response = await client.post(f"/api/chat/sessions/{session_id}/messages", json={
            "request_id": str(uuid4()), "message": message,
            "mode": "qa" if spec.kind == "qa" else "generate",
            "source_mode": spec.source_mode if index == 0 else None,
        })
        sent_messages.append(message)
        _check_response(response, 200)
        reply = ChatMessageResponse.model_validate_json(response.content)
        if reply.error is not None:
            raise RunFailure(reply.error.code)
        if spec.kind == "qa" or reply.batch_id:
            return sent_messages
        if reply.original_shortage is not None:
            raise RunFailure("ORIGINAL_SHORTAGE_CONFIRMATION")
    raise RunFailure("GENERATION_NOT_DELIVERED")


async def _capture(
    client: httpx.AsyncClient, manifest: LiveManifest, spec: LiveCase, bank_id: str,
    document_id: str,
) -> EvaluationCase:
    labels = _published_labels(spec, document_id) if spec.kind == "retrieval" else None
    sent_messages = [spec.message]
    with capture_case(approved_data=manifest.approved_data) as capture:
        if spec.kind == "retrieval":
            response = await client.post(f"/api/banks/{bank_id}/search", json={
                "query": spec.message, "source": spec.source, "document_id": document_id,
            })
            _check_response(response, 200)
        else:
            sent_messages = await _chat(client, spec, bank_id, document_id)
    try:
        return capture.case(
            spec.id, spec.kind, "\n".join(sent_messages),
            expected_output=spec.expected_output, relevant_chunk_ids=labels,
        )
    except (ValidationError, ValueError) as exc:
        raise RunFailure("CAPTURE_INCOMPLETE") from exc


async def replay(
    manifest: LiveManifest, documents: dict[str, Path], stages: TextIO,
    captures: list[EvaluationCase], runs: list[dict[str, object]],
) -> None:
    """Ingest approved files and record each independent search or chat workload."""
    redis = cache.get_redis()
    try:
        if not redis.ping():
            raise RunFailure("REDIS_UNAVAILABLE")
        with _teacher_bank() as bank_id, run_events_sink(stages) as events:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://mathcraft-eval.local",
            ) as client:
                ingested: dict[str, str] = {}
                ingest_errors: dict[str, str] = {}
                for key, path in documents.items():
                    try:
                        ingested[key] = await _ingest(client, bank_id, path)
                    except RunFailure as exc:
                        ingest_errors[key] = str(exc)
                    except (OSError, ValueError, RuntimeError):
                        ingest_errors[key] = "INGEST_ERROR"
                for spec in manifest.cases:
                    started = monotonic()
                    code = ingest_errors.get(spec.document, "CASE_EXECUTION_ERROR")
                    try:
                        if spec.document not in ingest_errors:
                            captures.append(await _capture(
                                client, manifest, spec, bank_id, ingested[spec.document],
                            ))
                            code = None
                    except RunFailure as exc:
                        code = str(exc)
                    except (ValueError, RuntimeError, httpx.HTTPError):
                        code = "CASE_EXECUTION_ERROR"
                    finally:
                        event_count = events(spec.id)
                        runs.append({
                            "id": spec.id, "kind": spec.kind,
                            "status": "captured" if code is None else "failed", "code": code,
                            "elapsed_ms": round((monotonic() - started) * 1000),
                            "stage_events": event_count,
                        })
    finally:
        redis.close()
        engine.dispose()


@contextmanager
def run_events_sink(stages: TextIO) -> Iterator[Callable[[str], int]]:
    """Flush the existing metadata-only stage writer at each case boundary."""
    lines: list[str] = []
    run_events.configure(sink=lines.append)

    def flush(case_id: str) -> int:
        run_events.shutdown()
        count = len(lines)
        for line in lines:
            stages.write(f'{{"case_id":"{case_id}","stage_event":{line}}}\n')
        stages.flush()
        lines.clear()
        run_events.configure(sink=lines.append)
        return count

    try:
        yield flush
    finally:
        run_events.shutdown()
