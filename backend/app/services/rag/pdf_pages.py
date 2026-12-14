"""Immutable PDF identities and authorized, bounded page rendering.

``read_pdf_pages`` is synchronous: asynchronous callers must use ``run_bounded``
and pass its worker check as ``cancel_check``. Page numbers are one based physical
PDF pages. Neither references nor returned results contain filesystem paths.
"""

import base64
import binascii
from collections.abc import Callable
from dataclasses import asdict, dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import sysconfig
from tempfile import NamedTemporaryFile
from threading import BoundedSemaphore, Lock
from time import monotonic
from typing import Literal, TypedDict

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select

from app.db import SessionLocal
from app.models.bank import DocumentChunk
from app.services.generation import validate_resources
from app.services.rag.material_retrieval import MaterialScope

_DPI = 150
_MAX_EDGE = 2400
_render_slots = BoundedSemaphore(2)
_cache_locks = tuple(Lock() for _ in range(64))
_logger = logging.getLogger(__name__)

# Isolate MuPDF from both these worker threads and other application PDF users.
# The child imports no application modules, settings or credentials.
_PDF_WORKER = r'''
import base64
import hashlib
import json
import math
import os
import sys

# Windows virtualenv launchers spawn another process; the parent starts the base
# interpreter directly and supplies only this environment's installed packages.
sys.path.insert(0, sys.argv[1])

def main():
    try:
        import pymupdf
    except ImportError:
        return {"page_count": 0, "reason": "renderer_unavailable"}
    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)
    request = json.load(sys.stdin)
    try:
        with pymupdf.open(request["path"], filetype="pdf") as pdf:
            if not pdf.is_pdf or pdf.needs_pass or pdf.page_count < 1:
                return {"page_count": 0, "reason": "pdf_unavailable"}
            result = {"page_count": pdf.page_count, "pid": os.getpid()}
            if request["page"] is not None:
                page = pdf.load_page(request["page"] - 1)
                longest = max(page.rect.width, page.rect.height)
                if not math.isfinite(longest) or longest <= 0:
                    return {"page_count": 0, "reason": "pdf_page_unavailable"}
                scale = min(request["dpi"] / 72, (request["max_edge"] - 1) / longest)
                pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
                if max(pixmap.width, pixmap.height) > request["max_edge"]:
                    return {"page_count": 0, "reason": "pdf_page_unavailable"}
                png = pixmap.tobytes("png")
                result["page"] = {
                    "image": "data:image/png;base64," + base64.b64encode(png).decode("ascii"),
                    "sha256": hashlib.sha256(png).hexdigest(),
                    "width": pixmap.width, "height": pixmap.height,
                }
            return result
    except (OSError, RuntimeError, ValueError, pymupdf.mupdf.FzErrorBase):
        return {"page_count": 0, "reason": "pdf_unavailable"}

print(json.dumps(main()))
'''


class PdfIdentityUnavailable(ValueError):
    """The PDF identity cannot be safely published or recovered."""


class PdfIdentityConflict(ValueError):
    """A document version was already bound to different PDF content."""


@dataclass(frozen=True)
class PdfIdentity:
    """An immutable binding; the PDF itself is stored by content digest."""

    document_id: str
    original_version: str
    sha256: str
    page_count: int
    schema_version: int = 1


class PdfPagesSuccess(TypedDict):
    """Tool-ready page evidence, without storage locations."""

    status: Literal["ok"]
    document_id: str
    original_version: str
    pdf_sha256: str
    start_page: int
    page_count: int
    images: list[str]
    original_text: str
    original_chunk_ids: list[str]


class PdfPagesUnavailable(TypedDict):
    """Safe machine-readable absence or invalidity of page evidence."""

    status: Literal["unavailable"]
    reason: str


PdfPagesResult = PdfPagesSuccess | PdfPagesUnavailable


@dataclass(frozen=True)
class _Page:
    image: str
    sha256: str
    width: int
    height: int


@dataclass(frozen=True)
class _WorkerResponse:
    page_count: int
    page: _Page | None = None
    pid: int = 0
    reason: Literal["renderer_unavailable", "pdf_unavailable", "pdf_page_unavailable"] | None = None


@dataclass(frozen=True)
class _OriginalPassage:
    start: int
    end: int
    chunk_id: str
    text: str


@dataclass(frozen=True)
class _Reference:
    start: int
    end: int
    passages: tuple[_OriginalPassage, ...] = ()


def _store_root(document_id: str) -> Path:
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", document_id) is None:
        raise PdfIdentityUnavailable("invalid_document_id")
    from app.config import settings

    return settings.ocr_path() / document_id / "pdf_pages"


def _manifest_path(document_id: str, original_version: str) -> Path:
    key = hashlib.sha256(json.dumps([document_id, original_version]).encode()).hexdigest()
    return _store_root(document_id) / "identities" / f"{key}.json"


def _blob_path(identity: PdfIdentity) -> Path:
    return _store_root(identity.document_id) / "pdf" / f"{identity.sha256}.pdf"


def _digest(path: Path, check: Callable[[], None]) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            check()
            digest.update(block)
    check()
    return digest.hexdigest()


def _write_json(path: Path, value: object, *, immutable: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        if immutable:
            try:
                os.link(temporary, path)
            except FileExistsError:
                pass
        else:
            os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _load_identity(document_id: str, original_version: str) -> PdfIdentity:
    try:
        identity = TypeAdapter(PdfIdentity).validate_json(
            _manifest_path(document_id, original_version).read_bytes(), strict=True,
        )
    except (OSError, ValidationError) as exc:
        raise PdfIdentityUnavailable("identity_unavailable") from exc
    if (identity.document_id != document_id or identity.original_version != original_version
            or identity.schema_version != 1 or identity.page_count < 1
            or re.fullmatch(r"[0-9a-f]{64}", identity.sha256) is None):
        raise PdfIdentityUnavailable("identity_unavailable")
    return identity


def _run_pdf_worker(
    path: Path, page: int | None, check: Callable[[], None],
) -> _WorkerResponse:
    check()
    deadline = monotonic() + 30
    payload: bytes | None = json.dumps({
        "path": str(path), "page": page, "dpi": _DPI, "max_edge": _MAX_EDGE,
    }).encode()
    with subprocess.Popen(
        [getattr(sys, "_base_executable", sys.executable), "-I", "-c", _PDF_WORKER,
         sysconfig.get_path("purelib")], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as process:
        try:
            while True:
                check()
                if monotonic() >= deadline:
                    raise PdfIdentityUnavailable("pdf_timeout")
                try:
                    stdout, _ = process.communicate(payload, timeout=0.05)
                    break
                except subprocess.TimeoutExpired:
                    payload = None
            check()
            if process.returncode != 0:
                raise PdfIdentityUnavailable("pdf_unavailable")
            try:
                result = TypeAdapter(_WorkerResponse).validate_json(stdout, strict=True)
            except ValidationError as exc:
                raise PdfIdentityUnavailable("pdf_unavailable") from exc
            if result.reason is not None:
                raise PdfIdentityUnavailable(result.reason)
            if result.page_count < 1 or result.pid != process.pid:
                raise PdfIdentityUnavailable("pdf_unavailable")
            return result
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()


def publish_pdf_identity(
    document_id: str, original_version: str, pdf_path: Path,
) -> PdfIdentity:
    """Snapshot and bind a PDF before publishing its original DB version.

    Identical publication is idempotent; conflicting bindings raise
    ``PdfIdentityConflict``. An aborted DB transaction may leave an inert identity:
    readers independently require a visible, authorized chunk of that version.
    """
    if not document_id or not original_version:
        raise PdfIdentityUnavailable("identity_unavailable")
    temporary: Path | None = None
    try:
        pdf_dir = _store_root(document_id) / "pdf"
        pdf_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        with pdf_path.open("rb") as source, NamedTemporaryFile(
            dir=pdf_dir, suffix=".tmp", delete=False,
        ) as target:
            temporary = Path(target.name)
            while block := source.read(1024 * 1024):
                target.write(block)
                digest.update(block)
            target.flush()
            os.fsync(target.fileno())
        info = _run_pdf_worker(temporary, None, lambda: None)
        identity = PdfIdentity(document_id, original_version, digest.hexdigest(), info.page_count)
        blob = _blob_path(identity)
        try:
            os.link(temporary, blob)
        except FileExistsError:
            if _digest(blob, lambda: None) != identity.sha256:
                raise PdfIdentityUnavailable("pdf_digest_mismatch")
        _write_json(_manifest_path(document_id, original_version), asdict(identity), immutable=True)
        if _load_identity(document_id, original_version) != identity:
            raise PdfIdentityConflict("pdf_identity_conflict")
        return identity
    except PdfIdentityConflict:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        if isinstance(exc, PdfIdentityUnavailable):
            raise
        raise PdfIdentityUnavailable("pdf_unavailable") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _page_range(chunk: DocumentChunk, *, original: bool) -> _Reference:
    start, end = chunk.original_page_start, chunk.original_page_end
    if start is None and end is None and original:
        start = end = chunk.page
    if start is None or end is None or start < 1 or end < start:
        raise PdfIdentityUnavailable("page_mapping_unavailable")
    return _Reference(start, end)


def _resolve_reference(scope: MaterialScope, reference_id: str, user_id: str) -> _Reference:
    with SessionLocal() as db:
        doc = validate_resources(db, user_id, scope.bank_id, scope.document_id)
        if scope.original_version is None:
            raise PdfIdentityUnavailable("original_version_unavailable")
        chunk = db.get(DocumentChunk, reference_id)
        if (chunk is None or chunk.bank_id != scope.bank_id
                or chunk.document_id != scope.document_id):
            raise PdfIdentityUnavailable("reference_unavailable")
        if chunk.has_original and chunk.source_version == scope.original_version:
            if (chunk.source_version == "legacy" and chunk.page is None
                    and chunk.paragraph is None and (doc.is_scanned or doc.text_source == "ocr")):
                raise PdfIdentityUnavailable("reference_unavailable")
            if chunk.original_source_version not in (None, scope.original_version):
                raise PdfIdentityUnavailable("original_version_mismatch")
            pages = _page_range(chunk, original=True)
            passage = _OriginalPassage(pages.start, pages.end, chunk.id, chunk.text[:12000])
            return _Reference(pages.start, pages.end, (passage,))
        if (not chunk.has_simplified or scope.simplified_version is None
                or chunk.source_version != scope.simplified_version):
            raise PdfIdentityUnavailable("reference_version_mismatch")
        if chunk.original_source_version != scope.original_version:
            raise PdfIdentityUnavailable("original_version_mismatch")
        start, end = chunk.original_paragraph_start, chunk.original_paragraph_end
        if start is None or end is None or start < 1 or end < start:
            raise PdfIdentityUnavailable("original_link_unavailable")
        originals = db.scalars(select(DocumentChunk).where(
            DocumentChunk.bank_id == scope.bank_id,
            DocumentChunk.document_id == scope.document_id,
            DocumentChunk.source_version == scope.original_version,
            DocumentChunk.has_original.is_(True),
            DocumentChunk.paragraph.between(start, end),
        ).order_by(DocumentChunk.paragraph)).all()
        if (len(originals) != end - start + 1
                or len({row.paragraph for row in originals}) != len(originals)):
            raise PdfIdentityUnavailable("original_link_unavailable")
        ranges = [_page_range(row, original=True) for row in originals]
        resolved = _Reference(min(row.start for row in ranges), max(row.end for row in ranges))
        if _page_range(chunk, original=False) != resolved:
            raise PdfIdentityUnavailable("page_mapping_mismatch")
        passages = tuple(
            _OriginalPassage(pages.start, pages.end, row.id, row.text[:12000])
            for pages, row in zip(ranges, originals, strict=True)
        )
        return _Reference(resolved.start, resolved.end, passages)


def _valid_cached_page(page: _Page) -> bool:
    if (not page.image.startswith("data:image/png;base64,")
            or not 1 <= page.width <= _MAX_EDGE or not 1 <= page.height <= _MAX_EDGE):
        return False
    try:
        png = base64.b64decode(page.image.split(",", 1)[1], validate=True)
    except (binascii.Error, ValueError):
        return False
    return (len(png) >= 33 and png[:8] == b"\x89PNG\r\n\x1a\n"
            and png[12:16] == b"IHDR"
            and struct.unpack(">II", png[16:24]) == (page.width, page.height)
            and hashlib.sha256(png).hexdigest() == page.sha256)


def _render_page(
    pdf: Path, identity: PdfIdentity, number: int, check: Callable[[], None],
) -> _Page:
    cache = (_store_root(identity.document_id) / "rendered" / identity.sha256
             / f"{number}-{_DPI}-{_MAX_EDGE}-v2.json")
    key = hashlib.sha256(str(cache).encode()).digest()[0] % len(_cache_locks)
    lock = _cache_locks[key]
    while not lock.acquire(timeout=0.05):
        check()
    try:
        check()
        return _cached_or_rendered_page(pdf, identity, number, cache, check)
    finally:
        lock.release()


def _cached_or_rendered_page(
    pdf: Path, identity: PdfIdentity, number: int, cache: Path, check: Callable[[], None],
) -> _Page:
    try:
        result = TypeAdapter(_Page).validate_json(cache.read_bytes(), strict=True)
        if _valid_cached_page(result):
            return result
    except (OSError, ValidationError):
        pass
    check()
    rendered = _run_pdf_worker(pdf, number, check)
    result = rendered.page
    if (rendered.page_count != identity.page_count or result is None
            or not _valid_cached_page(result)):
        raise PdfIdentityUnavailable("pdf_page_unavailable")
    check()
    try:
        _write_json(cache, asdict(result), immutable=False)
    except OSError as exc:
        # Cache persistence cannot invalidate verified, freshly rendered evidence.
        _logger.debug("PDF render cache write skipped: %s", type(exc).__name__)
    return result


def read_pdf_pages(
    scope: MaterialScope, reference_id: str, start_page: int | None = None,
    page_count: int = 1, *, user_id: str,
    cancel_check: Callable[[], None] | None = None,
) -> PdfPagesResult:
    """Read 1–2 pages within a trusted chunk range or one neighboring page.

    Run in a bounded worker, passing its deadline/cancellation check. Permission
    errors and cancellation propagate; absent or inconsistent evidence returns an
    unavailable code. Every call revalidates access, mapping and digest, including
    cache hits. A native render retains its concurrency slot until it finishes.
    """
    check = cancel_check or (lambda: None)
    check()
    if (type(page_count) is not int or not 1 <= page_count <= 2
            or (start_page is not None and type(start_page) is not int)):
        return {"status": "unavailable", "reason": "invalid_page_range"}
    try:
        reference = _resolve_reference(scope, reference_id, user_id)
        check()
        # _resolve_reference has checked that this pinned original version exists.
        if scope.original_version is None:
            raise PdfIdentityUnavailable("original_version_unavailable")
        identity = _load_identity(scope.document_id, scope.original_version)
        start = reference.start if start_page is None else start_page
        end = start + page_count - 1
        if (reference.end > identity.page_count or start < max(1, reference.start - 1)
                or end > min(identity.page_count, reference.end + 1)):
            raise PdfIdentityUnavailable("invalid_page_range")
        while not _render_slots.acquire(timeout=0.05):
            check()
        try:
            check()
            blob = _blob_path(identity)
            if _digest(blob, check) != identity.sha256:
                raise PdfIdentityUnavailable("pdf_digest_mismatch")
            pages = [_render_page(blob, identity, number, check)
                     for number in range(start, end + 1)]
            check()
            # A separate SQL session observes revocation during rendering.
            if _resolve_reference(scope, reference_id, user_id) != reference:
                raise PdfIdentityUnavailable("reference_changed")
            check()
            covered = [p for p in reference.passages if start <= p.start and p.end <= end]
            return {
                "status": "ok", "document_id": scope.document_id,
                "original_version": scope.original_version, "pdf_sha256": identity.sha256,
                "start_page": start, "page_count": page_count,
                "images": [page.image for page in pages],
                "original_text": "\n\n".join(p.text for p in covered)[:12000],
                "original_chunk_ids": [p.chunk_id for p in covered],
            }
        finally:
            _render_slots.release()
    except PdfIdentityUnavailable as exc:
        return {"status": "unavailable", "reason": str(exc)}
    except TimeoutError:
        raise
    except (OSError, RuntimeError, ValueError):
        return {"status": "unavailable", "reason": "pdf_unavailable"}
