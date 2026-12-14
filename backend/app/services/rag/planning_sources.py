"""Pinned, turn-local material references used by the question planner."""
import asyncio
import json
from bisect import bisect_left
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cached_property
from threading import RLock
from typing import Literal
from uuid import uuid4

from agents import FunctionTool, ToolOutputImage, ToolOutputText, function_tool
from sqlalchemy.exc import SQLAlchemyError

from app.db import SessionLocal
from app.models.bank import RetrievalSource
from app.schemas.question import TemporaryChapterRange
from app.services.generation import validate_resources
from app.services.rag import chapter_material, material_retrieval, pdf_context, retrieval
from app.services.rag.chat_attachment_context import (
    AttachmentContext, authorized_attachment_titles, declines_all_attachments, read_authorized_excerpt,
)
from app.services.rag.chat_flow import ChatCanceled
from app.services.rag.material_retrieval import MaterialScope
from app.services.rag.skills import ChatContext
from app.services.rag.vectorstore import VectorStoreError


@dataclass
class _Source:
    kind: str
    attachment_id: str = ""
    hit: dict = field(default_factory=dict)
    viewed_page: dict = field(default_factory=dict)
    chapter_id: str | None = None


class _Paragraphs:
    def __init__(self, blocks: list[dict]) -> None:
        self.rows: dict[int, list[dict]] = {}
        self.has_text = False
        for block in blocks:
            if not (block.get("text") or "").strip():
                continue
            self.has_text = True
            n = block.get("paragraph")
            if type(n) is int and n > 0:
                self.rows.setdefault(n, []).append(block)
        self.positions = sorted(self.rows)


@dataclass
class _Book:
    scope: MaterialScope
    facts: dict
    check: Callable[[], None]

    @cached_property
    def chapters(self) -> dict[str, chapter_material.ChapterMaterial]:
        if not self.facts.get("catalog"):
            return {}
        ranges = [TemporaryChapterRange.model_validate(row)
                  for row in self.facts.get("temporary_chapters", [])]
        return chapter_material.load_snapshot(self.scope, self.check, temporary_chapters=ranges)[1]

    @cached_property
    def paragraphs(self) -> _Paragraphs:
        return _Paragraphs(retrieval.ordered_blocks(
            self.scope.bank_id, self.scope.document_id, source="original",
            version=self.scope.original_version,
        ))


class PlanningSources:
    """Issue opaque references scoped to one authorized planner and pinned textbook."""

    def __init__(self, ctx: ChatContext, scope: MaterialScope, facts: dict) -> None:
        self.ctx = ctx
        self.lock = RLock()
        self._bind(scope, facts)
        pdf_context.set_scope(scope)

    def _bind(self, scope: MaterialScope, facts: dict) -> None:
        if (scope.bank_id, scope.document_id) != (self.ctx.session.bank_id or "",
                                                   self.ctx.session.document_id or ""):
            raise ValueError("教材不属于当前会话")
        self.scope = scope
        self.book = _Book(scope, dict(facts), self._check)
        self.refs: dict[str, _Source] = {}
        self.root = self._issue(_Source("textbook"))
        self.entries = [{"reference_id": self.root, "kind": "textbook", "title": self.ctx.doc_name,
                         "original_version": scope.original_version,
                         "simplified_version": scope.simplified_version}]
        if not scope.document_id:
            self.entries.clear()
            self.refs.clear()
        context = self.ctx.attachment_context
        if declines_all_attachments(self.ctx.message):
            return
        if isinstance(context, AttachmentContext):
            for identifier, title in authorized_attachment_titles(
                self.ctx.session.id, self.ctx.user.id, context,
            ).items():
                ref = self._issue(_Source("attachment", identifier))
                self.entries.append({"reference_id": ref, "kind": "attachment", "title": title})
            if context.fresh_reads or context.carried_reads or not context.text:
                return
        if context:
            self.entries.append({"reference_id": self._issue(_Source("attachment")),
                                 "kind": "attachment", "title": "本轮附件摘录"})

    def _issue(self, ref: _Source) -> str:
        identifier = uuid4().hex
        self.refs[identifier] = ref
        return identifier

    def index(self) -> list[dict]:
        """Return prompt-safe entry points without internal chunk or database handles."""
        with self.lock:
            return [dict(item) for item in self.entries]

    def reset(self, scope: MaterialScope, facts: dict) -> list[dict]:
        """Rotate all handles while retaining the object captured by the live tools."""
        with self.lock:
            self._bind(scope, facts)
            pdf_context.reset_evidence()
            pdf_context.set_scope(scope)
            return self.index()

    def _check(self) -> None:
        if self.ctx.cancel_check():
            raise ChatCanceled()
        if self.ctx.check_access:
            self.ctx.check_access()

    def _authorize(self, scope: MaterialScope) -> None:
        self._check()
        with SessionLocal() as db:
            validate_resources(db, self.ctx.user.id, scope.bank_id, scope.document_id)

    def search_material(
        self, query: str, source: RetrievalSource = "original", chapter_id: str | None = None,
    ) -> dict:
        """按词检索固定教材原文或简化稿，可限定已知章节；返回摘录和续读引用。"""
        with self.lock:
            book = self.book
        scope = book.scope
        self._authorize(scope)
        if not query.strip():
            return {"status": "unavailable", "reason": "empty_query"}

        try:
            chapters = book.chapters
            material = chapters.get(chapter_id) if chapter_id else None
            if chapter_id and material is None:
                return {"status": "unavailable", "reason": "unknown_chapter"}
            allowed = material.retrieval_kwargs(source)["chunk_ids"] if material else None

            def search(check: Callable[[], None]) -> material_retrieval.MaterialHits:
                return material_retrieval.search_pinned(
                    scope, query, source=source, cancel_check=check, allowed_chunk_ids=allowed,
                )

            result = material_retrieval.run_bounded_sync(search, timeout=30, cancel_check=self._check)
        except TimeoutError:
            return {"status": "temporarily_unavailable", "reason": "timeout"}
        except (SQLAlchemyError, VectorStoreError):
            return {"status": "temporarily_unavailable", "reason": "retrieval_error"}
        scoped: dict[str, dict] = {}
        cropped = []
        if material is not None:
            blocks = material.original_blocks if source == "original" else material.simplified_blocks
            scoped = {row["chunk_id"]: row for row in blocks if row["chapter_indexable"]}
            cropped = [row for row in blocks if not row["chapter_indexable"]
                       and any(term.casefold() in row["text"].casefold() for term in query.split())]
        if result.incomplete and not (result.chunks or cropped):
            return {"status": "temporarily_unavailable", "reason": "retrieval_error"}
        owners: dict[str, set[str]] = {}
        for mat in chapters.values():
            for row in (mat.original_blocks if source == "original" else mat.simplified_blocks):
                owners.setdefault(row["chunk_id"], set()).add(mat.chapter.id)
        with self.lock:
            if book is not self.book:
                return {"status": "unavailable", "reason": "scope_changed"}
            version = scope.original_version if source == "original" else scope.simplified_version
            hits = []
            ranked = ([scoped[row["chunk_id"]] for row in result.chunks
                       if row.get("chunk_id") in scoped] if material else result.chunks)
            for hit in [*ranked, *cropped][:8]:
                key = hit.get("chunk_id")
                if (not key or hit.get("document_id") != scope.document_id or not version
                        or hit.get("source_version") != version or hit.get("source") != source):
                    continue
                ids = owners.get(key, set())
                owner = material or (chapters[next(iter(ids))] if len(ids) == 1 else None)
                ref = self._issue(_Source("hit", hit=hit, chapter_id=chapter_id))
                hits.append({"reference_id": ref, "text": hit["text"][:1600], "source": source,
                             "chapter_id": owner.chapter.id if owner else None,
                             "chapter": owner.chapter.title if owner else None,
                             "original_paragraph_start": hit.get("original_paragraph_start"),
                             "original_paragraph_end": hit.get("original_paragraph_end"),
                             "section": hit.get("section"), "page": hit.get("page"),
                             "paragraph": hit.get("paragraph")})
            return {"status": "ok", "hits": hits, "incomplete": result.incomplete,
                    "source_version": result.version}

    def _text(self, book: _Book, ref: _Source, start: int | None, limit: int, offset: int) -> dict:
        if ref.kind == "attachment":
            context = self.ctx.attachment_context
            if ref.attachment_id and isinstance(context, AttachmentContext):
                return read_authorized_excerpt(
                    self.ctx.session.id, self.ctx.user.id, context, ref.attachment_id,
                    start if start is not None else 1, min(limit, 8), offset,
                )
            return {"status": "ok", "text": context.text if isinstance(context, AttachmentContext)
                    else context}
        if (ref.hit.get("source") == "simplified"
                and book.scope.simplified_version != book.scope.original_version):
            hit = ref.hit
            anchor = hit.get("original_paragraph_start")
            if (type(anchor) is not int or anchor < 1 or not book.scope.original_version
                    or hit.get("original_source_version") != book.scope.original_version):
                return {"status": "unavailable", "reason": "original_mapping_unavailable"}
        else:
            anchor = 1 if ref.kind == "textbook" else ref.hit.get("paragraph")
            if type(anchor) is not int or anchor < 1:
                return {"status": "unavailable", "reason": "original_mapping_unavailable"}
        if book.scope.original_version is None:
            return {"status": "unavailable", "reason": "original_version_unavailable"}
        paragraphs = (_Paragraphs(book.chapters[ref.chapter_id].original_blocks)
                      if ref.chapter_id else book.paragraphs)
        at = bisect_left(paragraphs.positions, start if start is not None else anchor)
        positions = paragraphs.positions[at:at + limit + 1]
        self._check()
        with self.lock:
            if book is not self.book:
                return {"status": "unavailable", "reason": "scope_changed"}
            if ref.kind != "textbook" and anchor not in paragraphs.rows:
                return {"status": "unavailable", "reason": "original_mapping_unavailable"}
            if not paragraphs.positions:
                reason = "original_mapping_unavailable" if paragraphs.has_text else "empty_material"
                return {"status": "unavailable", "reason": reason}
            if not positions:
                return {"status": "empty_range", "original_version": book.scope.original_version,
                        "paragraphs": [], "next_paragraph": None,
                        "last_paragraph": paragraphs.positions[-1]}
            excerpts = []
            for n in positions[:limit]:
                blocks = paragraphs.rows[n]
                refs = [{"reference_id": self._issue(_Source("hit", hit=row,
                                                             chapter_id=ref.chapter_id)),
                         "page": row.get("page")} for row in blocks]
                excerpts.append({"paragraph": n, "pages": list(dict.fromkeys(
                    row.get("page") for row in blocks)), "sections": list(dict.fromkeys(
                        row.get("section", "") for row in blocks)),
                    "text": "\n".join(row["text"] for row in blocks)[:6000], "pdf_references": refs})
            next_paragraph = positions[limit] if len(positions) > limit else None
            return {"status": "ok", "original_version": book.scope.original_version,
                    "paragraphs": excerpts, "next_paragraph": next_paragraph,
                    "last_paragraph": paragraphs.positions[-1]}

    async def read_source(
        self, reference_id: str, mode: Literal["text", "pdf"] = "text",
        start_paragraph: int | None = None, limit: int = 6, start_page: int | None = None,
        page_count: int = 1, start_offset: int = 0,
    ) -> dict | list[ToolOutputText | ToolOutputImage]:
        """凭本轮引用读取原文段落、附件片段或 PDF 物理页；附件用段号作片段号。"""
        def read_text() -> dict:
            with self.lock:
                book = self.book
                ref = self.refs.get(reference_id)
            if ref and ref.kind == "attachment":
                self._check()
            else:
                self._authorize(book.scope)
            if ref is None:
                return {"status": "unavailable", "reason": "unknown_reference"}
            if not 1 <= limit <= 80 or start_paragraph is not None and start_paragraph < 1:
                return {"status": "unavailable", "reason": "invalid_range"}
            result = self._text(book, ref, start_paragraph, limit, start_offset)
            if self.book is not book:
                return {"status": "unavailable", "reason": "scope_changed"}
            return result

        if mode == "text":
            return await asyncio.to_thread(read_text)
        if not self.scope.document_id:
            return {"status": "unavailable", "reason": "pdf_reference_unavailable"}
        with self.lock:
            scope, root = self.scope, self.root
            ref = self.refs.get(reference_id)
            state = pdf_context.current_material()
        await asyncio.to_thread(self._authorize, scope)
        if (ref is None or not ref.hit or state is None or not state.enabled
                or state.scope != scope or state.user_id != self.ctx.user.id):
            return {"status": "unavailable", "reason": "pdf_reference_unavailable"}
        hit = ref.hit
        page = start_page if start_page is not None else hit.get("original_page_start") or hit.get("page")
        if type(page) is not int or page < 1 or page_count not in (1, 2):
            return {"status": "unavailable", "reason": "invalid_page_range"}
        with self.lock:
            if root != self.root:
                return {"status": "unavailable", "reason": "scope_changed"}
            pdf_context.reference(hit)
        output = await pdf_context.read_pages(state, hit["chunk_id"], page, page_count)
        with self.lock:
            if root != self.root:
                return {"status": "unavailable", "reason": "scope_changed"}
            receipt = output[0]
            if isinstance(receipt, ToolOutputText) and len(output) > 1:
                data = json.loads(receipt.text)
                viewed = {key: data[key] for key in ("reference_id", "start_page", "page_count",
                                                      "pdf_sha256")}
                cropped = hit.get("chapter_indexable") is False and ref.chapter_id is not None
                if cropped:
                    excerpt = hit["text"]
                    data["original_text"] = (
                        excerpt if excerpt in data.get("original_text", "") else ""
                    )
                handle = self._issue(_Source("page", hit=hit, viewed_page=viewed,
                                             chapter_id=ref.chapter_id))
                data["reference_id"] = handle
                output[0] = ToolOutputText(text=json.dumps(data, ensure_ascii=False))
            return output

    def apply_corrections(self, corrections: list[dict]) -> None:
        """Commit one validated submission's proposals against its viewed-page receipts."""
        if not corrections:
            return
        with self.lock:
            self._authorize(self.scope)
            state = pdf_context.current_material()
            if state is None or not state.enabled or state.user_id != self.ctx.user.id:
                raise ValueError("pdf_reference_unavailable")
            staged = []
            for row in corrections:
                ref = self.refs.get(row.get("reference_id", ""))
                if ref is None or not ref.viewed_page:
                    raise ValueError("page_not_viewed")
                if ref.chapter_id is not None and ref.hit.get("chapter_indexable") is False:
                    original = row.get("original_text")
                    if (not isinstance(original, str) or " ".join(original.split())
                            not in " ".join(ref.hit["text"].split())):
                        raise ValueError("original_text_mismatch")
                staged.append({**row, **ref.viewed_page})
            pdf_context.apply_corrections(state, staged, expected_scope=self.scope)

    def tools(self) -> list[FunctionTool]:
        """Expose the planner's two evidence tools with stable bindings across reset."""
        if not self.scope.document_id:
            return [function_tool(self.read_source, failure_error_function=None)]
        return [function_tool(self.search_material, failure_error_function=None),
                function_tool(self.read_source, failure_error_function=None)]
