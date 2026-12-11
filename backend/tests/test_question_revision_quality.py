"""Exercise revision acceptance and source-aware deduplication."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.config import settings
from app.db import Base
from app.models.favorite import Favorite
from app.models.paper import Paper, PaperQuestion
from app.models.question import Question as QuestionRow
from app.schemas.question import Difficulty, Question, QuestionType
from app.services import question_review
from app.services.generation_cancellation import GenerationCanceled
from app.services.question_dedup import QuestionDeduper
from app.services.rag.question_revision import revise_question


@pytest.fixture
def revision_db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            yield db
    finally:
        engine.dispose()


@pytest.mark.parametrize("outcome", ["approved", "bad_analysis", "out_of_scope", "canceled"])
def test_revision_solves_blindly_and_judges_the_actual_patch(revision_db, monkeypatch, outcome, sdk_model):
    db = revision_db
    base = Question(
        id="revision-original", type=QuestionType.essay, difficulty=Difficulty.low, score=9,
        knowledgePoint="实数乘法", stem="证明任意实数的平方非负。",
        answer="成立", analysis="由已知结论可得。", difficultyScore=4.0,
        difficultyReview={"old": True},
    )
    original = base.model_dump()
    instruction = "只补充解析，说明负数乘负数为什么非负。"
    attachment = "附件引用了实数乘法的符号规则。"
    analysis = "非负数的平方非负，两个负因数的积为正，所以任意实数平方非负。"
    calls = []
    canceled = False

    def cancel_check():
        if canceled:
            raise GenerationCanceled

    def chat_json(messages, **_):
        nonlocal canceled
        assert not db.in_transaction()
        content = messages[-1]["content"]
        if not calls:
            calls.append("edit")
            assert json.loads(content)["attachmentContext"] == attachment
            return {"analysis": analysis}
        calls.append("solve")
        assert base.stem in content
        for value in (instruction, attachment, base.answer, base.analysis, analysis):
            assert value not in content
        canceled = outcome == "canceled"
        return {"status": "solved", "answer": "成立", "evidence": "同号实数相乘非负。"}

    def chat_text(messages, **_):
        assert not db.in_transaction()
        calls.append("judge")
        payload = json.loads(messages[-1]["content"])
        assert payload["analysis"] == analysis
        assert payload["previous"]["analysis"] == base.analysis
        assert payload["stem"] == base.stem
        assert payload["answer"] == base.answer
        assert payload["options"] == []
        assert payload["scope"] == base.knowledgePoint
        return json.dumps({
            "scores": {"knowledge": 5, "steps": 1, "abstraction": 1, "computation": 1,
                       "trap": 1, "unique": 5},
            "methods": ["按因数符号分情况"],
            "evidence": "已核验成品及其修改范围。",
            "passed": outcome == "approved",
            "verifiable": True,
            "stemValid": True,
            "scopeValid": True,
            "optionsValid": True,
            "answerValid": True,
            "analysisValid": outcome != "bad_analysis",
            "analysisChecks": [{
                "passage": 1, "basis": [1], "status": "missing_step" if outcome == "bad_analysis" else "supported",
                "reason": "缺少负因数相乘的依据。",
            }],
            "revisionValid": outcome != "out_of_scope",
        })

    sdk_model.on_reply("数学题修订助手", lambda call: json.dumps(chat_json(call.input)))
    monkeypatch.setattr(question_review.llm, "chat_json", chat_json)
    monkeypatch.setattr(question_review.llm, "chat_text", chat_text)
    args = dict(
        base=base, instruction=instruction, user_id="revision-owner", bank_id="revision-bank",
        document_id="revision-document", api_key="fake-api-key",
        cancel_check=cancel_check, attachment_context=attachment,
    )
    if outcome == "canceled":
        with pytest.raises(GenerationCanceled):
            revise_question(db, **args)
        assert calls == ["edit", "solve"]
    else:
        candidate, reason = revise_question(db, **args)
        assert calls == ["edit", "solve", "judge", "judge"], reason
        if outcome == "approved":
            assert candidate is not None and reason == ""
            assert candidate.model_dump(exclude={"analysis", "difficultyScore", "difficultyReview"}) == {
                key: value for key, value in original.items()
                if key not in {"analysis", "difficultyScore", "difficultyReview"}
            }
            assert candidate.analysis == analysis
            assert candidate.difficultyScore == 1.0
            assert candidate.difficultyReview["passed"] is True
        else:
            assert candidate is None
            assert reason == {"bad_analysis": "解析不成立", "out_of_scope": "修改不符合要求"}[outcome]
    assert base.model_dump() == original
    assert not db.in_transaction()
    assert not (db.new or db.dirty or db.deleted)


@pytest.mark.parametrize("source", ["history", "favorite", "paper"])
def test_revision_excludes_source_before_limit_and_keeps_same_stem_matches(
    revision_db, monkeypatch, source,
):
    monkeypatch.setattr(settings, "review_corpus_limit", 1)
    recent = datetime.now(timezone.utc)
    older = recent - timedelta(days=1)
    stem = "证明任意实数的平方非负。"

    db = revision_db
    with db.begin():
        db.add(QuestionRow(
            id="original", batch_id="batch", document_id="doc", bank_id="bank",
            type="essay", difficulty="低", stem=stem, answer="成立", analysis="",
            created_by="owner", created_at=recent,
        ))
        if source in ("history", "favorite"):
            db.add(QuestionRow(
                id="different", batch_id="batch", document_id="doc", bank_id="bank",
                type="essay", difficulty="低", stem=stem, answer="成立", analysis="",
                created_by="owner" if source == "history" else "other", created_at=older,
            ))
        if source == "favorite":
            db.add_all([
                Favorite(
                    id=f"favorite-{question_id}", user_id="owner", question_id=question_id,
                    group_id="group", created_at=created,
                )
                for question_id, created in (("original", recent), ("different", older))
            ])
        if source == "paper":
            for snapshot, provenance, created in (
                ("copy", "original", recent), ("different", None, older),
            ):
                paper_id = f"paper-{snapshot}"
                db.add(Paper(id=paper_id, name=paper_id, owner_id="owner", created_at=created))
                db.add(PaperQuestion(
                    id=snapshot, paper_id=paper_id, source_question_id=provenance, order_no=1,
                    module_type="essay", type="essay", score=5, difficulty="低", stem=stem,
                    answer="成立", analysis="",
                ))
    candidate = Question(id="original", type=QuestionType.essay, stem=stem, answer="成立")
    outcome = QuestionDeduper(db, "owner", "bank", exclude_question_id=candidate.id).check(
        candidate,
    )
    assert outcome.code == "exact_duplicate"
    assert outcome.matched_id == "different"
    assert not db.in_transaction()
