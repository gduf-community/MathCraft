"""Planner references retain their authorized book, chapter and viewed-page identity."""

import json
from dataclasses import replace

import pytest
from agents.tool_context import ToolContext

from app.models.bank import DocumentChunk
from app.models.chat import ChatMessage, ChatSession
from app.services.rag import (
    chapter_material, chat_attachment_context, material_retrieval, pdf_context, pdf_pages, retrieval,
)
from app.services.rag.material_retrieval import MaterialHits, MaterialScope
from app.services.rag.planning_sources import PlanningSources
from app.services.rag.skills import ChatContext
from test_chat_modes import PNG, chat_context as chat_context
from test_rag_chat_attachments import _stored_document


@pytest.fixture
def planner(chat_context, db):
    bank, doc, session_id, owner = chat_context
    doc.format = "PDF"
    db.commit()
    ctx = ChatContext(db, owner, db.get(ChatSession, session_id), doc.name, "出题", [], {},
                      [], None, None, None, lambda *_: None, lambda: False)
    scope = MaterialScope(bank["id"], doc.id, "v1", "s1")
    return ctx, scope


async def invoke(tool, **kwargs):
    args = json.dumps(kwargs)
    return await tool.on_invoke_tool(ToolContext(context=None, tool_name=tool.name,
        tool_call_id="planning", tool_arguments=args), args)


def block(scope, n, **fields):
    return {"chunk_id": f"c{n}", "paragraph": n, "source": "original", "source_version": "v1",
            "document_id": scope.document_id, "text": f"chapter {n}", "page": None, **fields}


@pytest.mark.asyncio
async def test_native_pdf_continuation_preserves_physical_pages(planner, db, monkeypatch):
    ctx, scope = planner
    scope = replace(scope, simplified_version="v1")
    for index, page in enumerate([3, 3, 5]):
        db.add(DocumentChunk(
            id=f"native-{index}", bank_id=scope.bank_id, document_id=scope.document_id,
            source_version="v1", chunk_index=index, page=page, paragraph=None,
            has_original=True, has_simplified=True, text=f"slice {index}", tokens="", char_count=7,
        ))
    db.commit()
    hit = retrieval._fetch_chunks(
        ["native-1"], scope.bank_id, scope.document_id, source="simplified", version="v1",
    )["native-1"]
    monkeypatch.setattr(material_retrieval, "search_pinned", lambda *a, **k: MaterialHits("v1", [hit]))
    sources = PlanningSources(ctx, scope, {})
    search, read = sources.tools()
    root = sources.index()[0]["reference_id"]
    first = await invoke(read, reference_id=root, limit=1)
    assert first["paragraphs"][0]["text"] == "slice 0" and first["next_paragraph"] == 2
    match, = (await invoke(search, query="slice", source="simplified"))["hits"]
    second = await invoke(read, reference_id=match["reference_id"], limit=1)
    assert second["paragraphs"][0]["text"] == "slice 1"
    assert second["paragraphs"][0]["pdf_references"][0]["page"] == 3
    last = await invoke(read, reference_id=root, start_paragraph=second["next_paragraph"])
    assert last["status"] == "ok" and last["paragraphs"][0]["pages"] == [5]
    assert last["next_paragraph"] is None
    exhausted = await invoke(read, reference_id=root, start_paragraph=4)
    assert exhausted["status"] == "empty_range" and exhausted["last_paragraph"] == 3
    assert exhausted["next_paragraph"] is None and not exhausted["paragraphs"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("blocks", "reason"), [
    ([], "empty_material"),
    ([{"paragraph": 1, "text": "  "}], "empty_material"),
    ([{"paragraph": None, "text": "有正文但缺少定位"}], "original_mapping_unavailable"),
])
async def test_unreadable_book_is_not_end_of_pagination(planner, monkeypatch, blocks, reason):
    ctx, scope = planner
    monkeypatch.setattr(retrieval, "ordered_blocks", lambda *a, **k: blocks)
    sources = PlanningSources(ctx, scope, {})
    result = await invoke(sources.tools()[1], reference_id=sources.index()[0]["reference_id"])
    assert result["status"] == "unavailable" and result["reason"] == reason


@pytest.mark.asyncio
async def test_unmapped_hit_never_reads_next_available_paragraph(planner, monkeypatch):
    ctx, scope = planner
    hit = block(scope, 1, paragraph=None)
    monkeypatch.setattr(retrieval, "ordered_blocks", lambda *a, **k: [hit, block(scope, 2)])
    monkeypatch.setattr(material_retrieval, "search_pinned", lambda *a, **k: MaterialHits("v1", [hit]))
    sources = PlanningSources(ctx, scope, {})
    search, read = sources.tools()
    match, = (await invoke(search, query="chapter"))["hits"]
    for options in ({}, {"start_paragraph": 2}):
        result = await invoke(read, reference_id=match["reference_id"], **options)
        assert result == {"status": "unavailable", "reason": "original_mapping_unavailable"}
    book = await invoke(read, reference_id=sources.index()[0]["reference_id"])
    assert book["status"] == "ok" and book["paragraphs"][0]["paragraph"] == 2


@pytest.mark.asyncio
async def test_simplified_backlink_pagination_and_reset(planner, monkeypatch):
    ctx, scope = planner
    hit = block(scope, 2, source="simplified", source_version="s1",
                original_paragraph_start=8, original_paragraph_end=9, original_source_version="v1")
    monkeypatch.setattr(material_retrieval, "search_pinned", lambda *a, **k: MaterialHits("s1", [hit]))
    reads = []

    def ordered(*args, **kwargs):
        reads.append(kwargs["version"])
        return [block(scope, n) for n in range(1, 16)]

    monkeypatch.setattr(retrieval, "ordered_blocks", ordered)
    sources = PlanningSources(ctx, scope, {})
    search, read = sources.tools()
    old_root = sources.index()[0]["reference_id"]
    result = await invoke(search, query="chapter", source="simplified")
    handle = result["hits"][0]["reference_id"]
    page = await invoke(read, reference_id=handle)
    assert [p["paragraph"] for p in page["paragraphs"]] == list(range(8, 14))
    assert page["next_paragraph"] == 14
    page = await invoke(read, reference_id=handle, start_paragraph=14)
    assert page["next_paragraph"] is None and reads == ["v1"]
    new_root = sources.reset(replace(scope, original_version="v2"), {})[0]["reference_id"]
    for stale in (old_root, handle, "c2"):
        assert (await invoke(read, reference_id=stale))["reason"] == "unknown_reference"
    assert (await invoke(read, reference_id=new_root))["original_version"] == "v2"


@pytest.mark.asyncio
async def test_shared_chunk_scoped_search_reads_only_selected_slice(planner, monkeypatch):
    ctx, scope = planner
    chapters = {}
    for key in ("A", "B"):
        chapter = chapter_material.Chapter(key, key, 1, True, False)
        chapters[key] = chapter_material.ChapterMaterial(
            chapter, scope.document_id, "v1", "s1",
            [block(scope, 7, text=f"{key} slice", chapter_indexable=False)], [], (),
        )
    monkeypatch.setattr(chapter_material, "load_snapshot", lambda *a, **k: (None, chapters))

    def search(*args, allowed_chunk_ids, **kwargs):
        if allowed_chunk_ids is None:
            return MaterialHits("v1", [block(scope, 7, text="A slice B slice")])
        assert not allowed_chunk_ids
        return MaterialHits("v1", [])

    monkeypatch.setattr(material_retrieval, "search_pinned", search)
    sources = PlanningSources(ctx, scope, {"catalog": [{"id": "A"}, {"id": "B"}]})
    search_tool, read = sources.tools()
    global_hit, = (await invoke(search_tool, query="slice"))["hits"]
    assert global_hit["chapter_id"] is None
    scoped, = (await invoke(search_tool, query="slice", chapter_id="B"))["hits"]
    assert scoped["text"] == "B slice" and scoped["chapter_id"] == "B"
    result = await invoke(read, reference_id=scoped["reference_id"])
    assert [row["text"] for row in result["paragraphs"]] == ["B slice"]
    monkeypatch.setattr(pdf_pages, "read_pdf_pages", lambda scope, ref, start, *a, **k: {
        "status": "ok", "document_id": scope.document_id, "original_version": "v1",
        "pdf_sha256": "a" * 64, "original_text": "A slice B slice" if start == 3 else "",
        "start_page": start,
        "page_count": 1, "images": [PNG],
    })
    with pdf_context.use_material(scope, ctx.user.id, None):
        parts = await invoke(read, reference_id=scoped["reference_id"], mode="pdf", start_page=3)
        receipt = json.loads(parts[0].text)
        assert receipt["original_text"] == "B slice"
        neighbor = await invoke(read, reference_id=scoped["reference_id"], mode="pdf", start_page=4)
        assert json.loads(neighbor[0].text)["original_text"] == ""
        again = await invoke(read, reference_id=receipt["reference_id"])
        assert [row["text"] for row in again["paragraphs"]] == ["B slice"]
        with pytest.raises(ValueError, match="original_text_mismatch"):
            sources.apply_corrections([{"reference_id": receipt["reference_id"],
                                        "original_text": "A slice", "corrected_text": "A",
                                        "reason": "误指相邻章"}])


@pytest.mark.asyncio
async def test_attachment_handles_require_current_authorized_selection(planner, db, monkeypatch):
    ctx, scope = planner
    db.add(ChatMessage(id="attachment-turn", session_id=ctx.session.id, role="user", content=""))
    db.flush()
    for n, name in enumerate(("keep.pdf", "omit.pdf")):
        _stored_document(db, ctx.session.id, "attachment-turn", name, [{"text": name, "page": 1}], n)
    db.commit()
    monkeypatch.setattr(chat_attachment_context, "_run_selector", lambda *a, **k: {})
    context = chat_attachment_context.resolve_attachment_context(
        ctx.session.id, ctx.user.id, "attachment-turn", "不要使用 omit.pdf", None,
    )
    sources = PlanningSources(replace(ctx, attachment_context=context), scope, {})
    attachment, = [row for row in sources.index() if row["kind"] == "attachment"]
    assert attachment["title"] == "keep.pdf"
    read = sources.tools()[1]
    assert "keep.pdf" in (await invoke(read, reference_id=attachment["reference_id"]))["text"]
    assert (await invoke(read, reference_id="omit.pdf"))["reason"] == "unknown_reference"
    other = PlanningSources(ctx, scope, {})
    assert (await invoke(other.tools()[1], reference_id=attachment["reference_id"]))[
        "reason"] == "unknown_reference"
    assert chat_attachment_context.authorized_attachment_titles(
        ctx.session.id, "other-user", context,
    ) == {}


@pytest.mark.asyncio
async def test_page_handle_transactional_corrections(planner, monkeypatch):
    ctx, scope = planner
    monkeypatch.setattr(retrieval, "ordered_blocks",
                        lambda *a, **k: [block(scope, 1, page=3), block(scope, 2, page=4)])

    def render(scope, ref, start, count, **kwargs):
        return {"status": "ok", "document_id": scope.document_id, "original_version": "v1",
                "pdf_sha256": "a" * 64, "original_text": "x2", "start_page": start,
                "page_count": count, "images": [PNG]}

    monkeypatch.setattr(pdf_pages, "read_pdf_pages", render)
    checkpoints = []
    with pdf_context.use_material(scope, ctx.user.id, None, on_change=checkpoints.append) as state:
        sources = PlanningSources(ctx, scope, {})
        tools = sources.tools()
        assert pdf_context.prepare_agent("generate", "", "", tools)[2] == tools
        rows = (await invoke(tools[1], reference_id=sources.index()[0]["reference_id"]))["paragraphs"]
        corrections = []
        for row in rows:
            ref = row["pdf_references"][0]["reference_id"]
            parts = await invoke(tools[1], reference_id=ref, mode="pdf")
            assert parts[1].image_url == PNG
            corrections.append({"reference_id": json.loads(parts[0].text)["reference_id"],
                                "original_text": "x2", "corrected_text": "x²", "reason": "上标"})
        before = state.snapshot()
        with pytest.raises(ValueError, match="original_text_mismatch"):
            sources.apply_corrections([corrections[0], {**corrections[1], "original_text": "wrong"}])
        assert len(checkpoints) == 2 and state.snapshot() == before
        sources.apply_corrections(corrections)
        assert len(checkpoints) == 3
        assert [row["corrected_text"] for row in checkpoints[-1]] == ["x²", "x²"]
