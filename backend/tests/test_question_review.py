"""出题中间件测试：查重、盲评映射与否决、双评仲裁、缺陷修补、解析覆盖。"""
import hashlib
import json
import threading
from types import SimpleNamespace

import httpx
import pytest

from app.db import SessionLocal, Base, engine
from app.schemas.question import Difficulty, GenerateParams, OptionItem, Question, QuestionType, TypeCount
from app.services.generation_cancellation import GenerationCanceled
from app.services import latex_utils, question_review
from app.services.rag import question_gen, sdk_validation_tools
from app.services.question_review import review_questions as real_review

_REAL_EMBED_TEXTS = question_review.embeddings.embed_texts


@pytest.mark.parametrize(("source", "constraints", "expected_count"), [
    ("new", ["每题设置 A、B、C、D 四个选项，并给出答案与解析。"], 4),
    ("new", [], 4),
    ("new", ["单选题四个选项，多选题五个选项"], 5),
    ("new", ["多选题有三个选项正确"], 4),
    ("new", ["多选题五个选项，其中有三个选项是正确的"], 5),
    ("original", ["每题四个选项"], None),
])
def test_five_option_repair_reenters_choice_count_gate(monkeypatch, source, constraints, expected_count):
    options = [OptionItem(label=k, text=f"命题{k}") for k in "ABCDE"]
    question = Question(type="multiple", stem="判断给定命题", difficulty="高",
                        options=options if source == "original" else [], answer="ABE", analysis="逐项核验")
    fixed = question.model_copy(update={"options": options})
    params = _candidate_params((question.type, question.difficulty), source_mode=source)
    params.constraints = constraints
    failure = {"status": "insufficient_conditions", "evidence": "没有给出待判断的命题"}
    calls = _model_replies(monkeypatch, solve=failure, repair=fixed.model_dump())
    result = question_review._review_candidate(question, params, None, None)
    assert [kind for kind, _ in calls] == ["judge", "solve", "repair", "final_repair"]
    assert failure["evidence"] in calls[-2][1]
    if expected_count == 4:
        assert result.question is None and result.reason == "选项不合格"
    else:
        assert result.question.options == options and result.question.answer == "ABE"


@pytest.fixture
def seat_problem():
    stem = "各排座位数构成等差数列，第3排有26个座位，第8排有51个座位。第几排有71个座位？"
    question = Question(
        type=QuestionType.single, stem=stem, answer="A", analysis="生成器声称选 A",
        blueprint={"预期答案": "A"}, options=[
            OptionItem(label=k, text=v) for k, v in zip("ABCD", ("11", "10", "12", "13"))
        ],
    )
    conditions = {
        "conditions": [
            {"kind": "progression", "quote": "各排座位数构成等差数列"},
            {"kind": "term", "index": 3, "value": 26, "quote": "第3排有26个座位"},
            {"kind": "term", "index": 8, "value": 51, "quote": "第8排有51个座位"},
        ],
        "target": {"kind": "index_of_term", "value": 71, "quote": "第几排有71个座位"},
    }

    return question, conditions


def test_condition_reader_sees_only_final_stem_and_rechecks_published_label(monkeypatch, seat_problem):
    question, conditions = seat_problem
    stem = question.stem

    def extract(messages, **kwargs):
        assert json.loads(messages[-1]["content"]) == {"stem": stem}
        return conditions

    monkeypatch.setattr(question_review, "_review_json", extract)
    result, finding = question_review._read_and_solve_conditions(
        question, None, None, question_review._trace_fields(question, 0),
    )
    assert finding is None and result is not None and result.answer == "12"
    rejected = question_review._accept_candidate(question, result, "", None, None)
    assert rejected is not None and rejected.reason == "答案不成立"
    question.answer = "C"
    question.options[3].text = "12.0"
    rejected = question_review._accept_candidate(question, result, "", None, None)
    assert rejected is not None and rejected.reason == "选项不合格"


@pytest.mark.parametrize("repair_answer, changed_stem, expected_method", [
    ("C", False, "tool_verified"), ("A", False, None), ("A", True, "ai_solved"),
])
def test_seat_problem_checks_repaired_answer_against_same_stem(
    monkeypatch, seat_problem, repair_answer, changed_stem, expected_method,
):
    question, conditions = seat_problem
    repaired = question.model_copy(update={"answer": repair_answer, "analysis": "按等差关系计算。"})
    if changed_stem:
        repaired.stem = question.stem.replace("有71个座位", "有66个座位")
    calls = _model_replies(monkeypatch, conditions=conditions, solve=_solution("A", "选第11排。"),
                           repair=repaired.model_dump())
    result = question_review._review_candidate(question, _candidate_params(
        (question.type, question.difficulty)), None, None)
    assert [kind for kind, _ in calls] == ["judge", "conditions", "solve", "repair", "final_repair"]
    assert calls[1][1] == {"stem": question.stem} and calls[2][1]["toolAnswer"] == "12"
    assert "答案不成立" in calls[-2][1]
    if expected_method is None:
        assert result.question is None and result.reason == "答案不成立"
    else:
        assert result.question.answer == repair_answer
        assert result.question.selfCheck["verificationMethod"] == expected_method


def test_unknown_final_comparison_keeps_ai_verification_label(monkeypatch):
    question = _q("计算 $1+2$。", QuestionType.compute)
    compared = []
    monkeypatch.setattr(question_review, "solve_candidate_symbolically",
                        lambda *a, **kw: question_review.SymbolicResult("solved", answer="3"))

    def verify(symbolic, answer, options, cancel_check):
        compared.append(answer)
        return question_review.SymbolicResult("unsupported", answer_matches=None)

    monkeypatch.setattr(question_review, "verify_symbolic", verify)
    calls = _model_replies(monkeypatch, solve=_solution("三", "一加二得三。"))
    result = question_review._review_candidate(question, _candidate_params(
        (question.type, question.difficulty)), None, None)
    assert [kind for kind, _ in calls] == ["judge", "solve", "final_repair"]
    assert set(compared) == {"三"}
    assert result.question.answer == "三"
    assert result.question.selfCheck["verificationMethod"] == "ai_solved"


def _vec(text: str) -> list[float]:
    """按文本哈希生成确定性单位向量：相同文本完全一致，不同文本正交。"""
    vec = [0.0] * 256
    digest = hashlib.md5(text.encode("utf-8")).digest()
    vec[int.from_bytes(digest[:2], "big") % 256] = 1.0
    return vec


def _q(stem: str, qtype: QuestionType = QuestionType.single) -> Question:
    options = []
    if qtype in (QuestionType.single, QuestionType.multiple):
        options = [OptionItem(label="A", text="1"), OptionItem(label="B", text="2")]
    return Question(
        id=stem[:6], type=qtype, score=5, difficulty=Difficulty.high,
        stem=stem, options=options, answer="A", analysis="旧解析",
    )


def _passing_analysis_checks(messages):
    prompt = next(m["content"] for m in messages if '"analysisPassages":' in m["content"])
    payload = json.loads(prompt[prompt.rfind('{"type":'):])
    return [
        {"passage": int(number), "basis": [int(number)], "reason": "已经核验推导。", "status": "supported"}
        for number in payload["analysisPassages"]
    ]


def _review_json(scores: dict, passed: bool = True, defects=None, suggestion="", *, messages=None) -> str:
    return json.dumps({
        "independentAnswer": "B",
        "scores": scores,
        "total": 0,
        "tier": "中",
        "defectCodes": defects or [],
        "primarySuggestion": suggestion,
        "methods": ["解法一", "解法二"],
        "passed": passed,
        **dict.fromkeys(question_review._JOINT_FIELDS, True),
        "verifiable": True,
        "analysisChecks": _passing_analysis_checks(messages) if messages else [],
        "evidence": "对多项式直接求导并代入验证。",
    }, ensure_ascii=False)


GOOD_SCORES = {"knowledge": 4, "steps": 4, "abstraction": 4, "computation": 3, "trap": 3, "unique": 5}
LOW_SCORES = {"knowledge": 3, "steps": 2, "abstraction": 2, "computation": 2, "trap": 1, "unique": 5}


def _model_replies(monkeypatch, *, solve, repair=None, judgment=None, conditions=None,
                   final_repair=None):
    """Drive only the JSON model boundary and retain the ordered business inputs."""
    calls = []

    def reply(messages, api_key=None, **kwargs):
        system = messages[0]["content"]
        if system.startswith("你负责数学题终稿检查修复"):
            calls.append(("final_repair", json.loads(messages[-1]["content"])))
            assert kwargs["retries"] == kwargs["budget_escalations"] == 0
            return final_repair if final_repair is not None else {"passed": True, "evidence": "已核对成品"}
        if conditions is not None and system == question_review.CONDITIONS_PROMPT:
            calls.append(("conditions", json.loads(messages[-1]["content"])))
            return conditions
        if system.startswith("你是数学审题人"):
            payload = json.loads(messages[-1]["content"])
            calls.append(("judge", payload))
            return judgment if judgment is not None else {"passed": True, "evidence": "条件充分"}
        if system.startswith("独立求解学生看到的最终数学题"):
            payload = json.loads(messages[-1]["content"])
            calls.append(("solve", payload))
            return solve(payload) if callable(solve) else solve
        if question_review.REPAIR_PROMPT.splitlines()[0] in system:
            calls.append(("repair", system))
            if repair is None:
                pytest.fail("意外的题目修复调用")
            return repair
        pytest.fail(f"意外的评审调用 {system[:24]}")

    monkeypatch.setattr(question_review, "_review_json", reply)
    return calls


@pytest.mark.parametrize("constraint,labels,changed", [
    ("多选题五个选项，其中有两个选项正确", "ABCDE", False),
    ("多选题有两个选项是对的", "ABCD", False),
    ("多选题有两个正确选项", "ABCD", True),
    ("正确项数为2", "ABCD", True),
])
def test_correct_count_checked_after_solve_and_final_repair(monkeypatch, constraint, labels, changed):
    options = [OptionItem(label=k, text=f"命题{k}") for k in labels]
    q = Question(type="multiple", stem="判断给定命题", options=options, classification="innovative")
    params = _candidate_params((q.type, q.difficulty))
    params.constraints = [constraint]
    fixed = q.model_copy(update={"answer": "AB", "analysis": "仅前两项正确"})
    calls = _model_replies(
        monkeypatch, solve=_solution("ABC", "三项正确"), repair=fixed.model_dump(),
        final_repair=({"passed": False, "question": {"answer": "ABC", "analysis": "三项正确"}}
                      if changed else {"passed": True}),
    )
    result = question_review._review_candidate(q, params, None, None)
    assert [kind for kind, _ in calls] == ["judge", "solve", "repair", "final_repair"]
    assert calls[-1][1]["question"]["answer"] == "AB"
    if changed:
        assert result.question is None and result.reason == "选项不合格"
    else:
        assert result.question is not None and result.question.answer == "AB"


@pytest.mark.parametrize("constraint,answer", [
    ("两到三个正确选项", "AB"),
    ("正确项数为2至3个", "ABC"),
    ("有2～3个选项是对的", "AB"),
    ("至少两个正确选项", "ABC"),
    ("至多三个正确选项", "AB"),
    ("多选题四到五个选项，其中两个选项正确", "AB"),
])
def test_choice_ranges_reach_final_review_without_forcing_endpoint(monkeypatch, constraint, answer):
    options = [OptionItem(label=k, text=f"命题{k}") for k in "ABCD"]
    q = Question(type="multiple", stem="判断给定命题", options=options, classification="innovative")
    params = _candidate_params((q.type, q.difficulty))
    params.constraints = [constraint]
    calls = _model_replies(monkeypatch, solve=_solution(answer, "逐项核验"))
    result = question_review._review_candidate(q, params, None, None)
    assert result.question is not None and result.question.answer == answer
    assert [kind for kind, _ in calls] == ["judge", "solve", "final_repair"]
    assert calls[-1][1]["countConstraints"] == [constraint]


def _solution(answer, analysis, options=()):
    return {"status": "solved", "answer": answer, "analysis": analysis,
            "options": list(options), "evidence": analysis}


@pytest.fixture
def db():
    # 本文件不经过 client fixture：单文件运行时显式建表（幂等），避免依赖其他测试先建库
    Base.metadata.create_all(bind=engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture(autouse=True)
def _stub_embeddings(monkeypatch):
    monkeypatch.setattr(question_review.embeddings, "embed_texts", lambda texts: [_vec(t) for t in texts])
    monkeypatch.setattr(question_review, "load_corpus", lambda *_a, **_k: [])


def test_exact_tier_boundaries():
    assert question_review.in_target(1.0, Difficulty.low)
    for lower, higher, cutoff in [
        (Difficulty.low, Difficulty.mid, 2.0),
        (Difficulty.mid, Difficulty.high, 3.0),
    ]:
        assert question_review.in_target(cutoff - 0.01, lower)
        assert not question_review.in_target(cutoff, lower)
        assert question_review.in_target(cutoff, higher)
        assert not question_review.in_target(cutoff - 0.01, higher)
    assert question_review.in_target(4.0, Difficulty.high)
    assert question_review.in_target(5.0, Difficulty.high)
    assert not question_review.in_target(5.01, Difficulty.high)


def test_parse_review_veto_on_unsolvable():
    data = {
        "scores": {**GOOD_SCORES, "unique": 1},
        "passed": True,
        "primarySuggestion": "答案不唯一",
    }
    review = question_review.parse_review(data, Difficulty.high)
    assert review["veto"] is True
    assert review["qualityPassed"] is False
    assert review["tier"] == Difficulty.high.value
    assert review["passed"] is False


def test_parse_review_recomputes_total():
    data = {"scores": GOOD_SCORES, "total": 5.0, "passed": True}
    review = question_review.parse_review(data, Difficulty.high)
    assert review["total"] == 3.57
    assert review["passed"] is True


def test_direct_low_difficulty_question_with_full_quality_scores_passes():
    scores = dict.fromkeys(GOOD_SCORES, 1) | {"knowledge": 5, "unique": 5}
    review = question_review.parse_review({"scores": scores, "passed": True}, Difficulty.low)

    assert review["total"] == 1.0
    assert review["passed"] is True


def test_duplicate_stem_is_dropped(db):
    questions = [_q("求函数 $y=x^2$ 的导数。"), _q("计算定积分 $\\int_0^1 x^2\\,\\mathrm{d}x$。")]
    kept, dropped = question_review._drop_duplicates(questions, ["求函数 $y=x^2$ 的导数。"])

    assert len(kept) == 1
    assert dropped[0].stem == "求函数 $y=x^2$ 的导数。"
    assert "定积分" in kept[0].stem


@pytest.mark.parametrize("third_score, expected, passed", [
    (3.07, "高", True),
    (2.93, "中", False),
    (1.00, "", False),
    (None, "", False),
])
def test_cross_tier_reviews_require_a_majority(monkeypatch, third_score, expected, passed):
    below = {**GOOD_SCORES, "steps": 2, "abstraction": 3, "computation": 3, "trap": 4}
    above = {**below, "steps": 4, "trap": 2}
    lowest = {**dict.fromkeys(GOOD_SCORES, 1), "unique": 5}
    results = {
        score: question_review.parse_review({"scores": scores, "passed": True}, Difficulty.high)
        for score, scores in [(2.93, below), (3.07, above), (1.00, lowest)]
    }
    sequence = iter([results[2.93], results[3.07], results.get(third_score)])
    monkeypatch.setattr(question_review, "_judge_once", lambda *_a, **_k: next(sequence))

    review = question_review.evaluate(_q("题目"), Difficulty.high, "导数", None)

    assert review["arbitrated"] is True
    assert sorted(review["judgeTotals"][:2]) == [2.93, 3.07]
    assert review["judgeTotals"][2:] == ([] if third_score is None else [third_score])
    assert review["tier"] == expected
    assert review["passed"] is passed
    assert bool(review.get("needsReview")) is (not expected)


@pytest.mark.parametrize("shadow_tier", ["低", "不可用"])
def test_trial_difficulty_only_sees_exam_content_and_cannot_reject(db, monkeypatch, shadow_tier):
    question = _q("说明导数的定义。", QuestionType.essay)
    question.analysis = "成品解析。"
    independent = question_review._SolveResult(
        question_review.SolveStatus.SOLVED, evidence="独立求解证据。", answer="A",
    )
    old = question_review.parse_review({"scores": GOOD_SCORES, "passed": True}, Difficulty.high)
    monkeypatch.setattr(question_review, "evaluate", lambda *_a, **_k: {
        **old, "unknown": False, "judgeTotals": [3.57, 3.57],
    })
    inputs = []

    def blind_reply(messages, *_a, **_k):
        inputs.append(json.loads(messages[1]["content"]))
        if shadow_tier == "不可用":
            raise question_review.llm.LLMError("模拟试行评审不可用")
        return {"tier": shadow_tier, "evidence": "直接应用求导公式。"}

    monkeypatch.setattr(question_review, "_chat_json_low", blind_reply)

    finding = question_review._accept_candidate(
        question, independent, "导数", None, None, difficulty_shadow=True,
    )
    assert finding is None
    assert inputs == [{"type": "essay", "stem": question.stem, "options": [], "scope": "导数"}]
    assert question.difficultyScore == 3.57
    assert question.difficultyReview["shadow"]["tier"] == shadow_tier


def test_judgment_optimization_solves_only_the_revised_stem(monkeypatch):
    q = _q("说明该集合的基数。", QuestionType.essay)
    revised = "说明空集的基数。"
    calls = _model_replies(
        monkeypatch, judgment={"passed": False, "evidence": "原题没有指定集合"},
        repair=q.model_copy(update={"stem": revised}).model_dump(),
        solve=_solution("零", "空集没有元素，所以基数为零。"),
    )
    result = question_review._review_candidate(q, _candidate_params((q.type, q.difficulty)), None, None)
    assert [kind for kind, _ in calls] == ["judge", "repair", "solve", "final_repair"]
    assert "原题没有指定集合" in calls[1][1] and calls[2][1]["stem"] == revised
    assert result.repaired and result.question.stem == revised and result.question.answer == "零"
    assert q.stem != revised


def test_duplicate_shortfall_is_left_for_caller(db, monkeypatch):
    _model_replies(monkeypatch, solve=_solution("A", "代入得 3。"))
    monkeypatch.setattr(question_review, "load_corpus", lambda *_a, **_k: ["求 $y=x^2$ 的导数。"])

    def unexpected_regen(*args, **kwargs):
        pytest.fail("候选审核不得生成补题")

    monkeypatch.setattr(question_gen, "generate_questions", unexpected_regen)

    params = GenerateParams(
        kb_id="bank_test", doc_id="doc_test",
        types=[TypeCount(type=QuestionType.single, count=2)],
        difficulty=Difficulty.high, scope="导数",
    )
    candidate = _q("求 $y=x^3$ 在 $x=1$ 处的导数。")
    candidate.options[0].text = "3"
    candidate.analysis = "求导得 $3x^2$，代入得 3。"
    result, stats = real_review(
        db, "u_test", [_q("求 $y=x^2$ 的导数。"), candidate], params, "doc.md", "sk-test",
    )

    assert stats.duplicates == 1
    assert stats.regenerated == 0
    assert stats.rejections == {(QuestionType.single, Difficulty.high): {"重复题目": 1}}
    assert len(result) == 1


def test_solver_failure_drops_question(db, monkeypatch):
    """解题输出无效时题目无答案，审核链路将其剔除（宁可少给不出半成品）。"""
    calls = _model_replies(monkeypatch, solve={"status": "solved"}, repair={})

    params = GenerateParams(
        kb_id="bank_test", doc_id="doc_test",
        types=[TypeCount(type=QuestionType.single, count=1)],
        difficulty=Difficulty.high, scope="导数",
    )
    # 新流程下出题模型不产答案，题目的 answer/analysis 为空
    bare = Question(id="b1", type=QuestionType.single, score=5, difficulty=Difficulty.high,
                    stem="求 $y=x^2$ 的导数。", options=[], answer="", analysis="")
    result, stats = real_review(db, "u_test", [bare], params, "doc.md", "sk-test")

    assert result == []
    assert stats.solved == 0
    assert [kind for kind, _ in calls][:3] == ["judge", "solve", "repair"]


@pytest.mark.parametrize("failure", ["invalid_status", "model_error"])
def test_solver_failure_diagnostics_reach_the_single_repair(monkeypatch, failure):
    q = _q("说明空集为何是有限集。", QuestionType.essay)
    diagnostic = question_review.llm.ModelDiagnostic(kind="http", http_status=503)

    def solve(payload):
        assert payload["toolAnswer"] is None
        if failure == "model_error":
            raise question_review.llm.LLMError("测试服务暂不可用", diagnostic=diagnostic)
        return {"status": ["unverifiable"], "evidence": "无法辨认集合条件"}

    fixed = q.model_copy(update={"answer": "空集是有限集。", "analysis": "它的基数为零。"})
    calls = _model_replies(monkeypatch, solve=solve, repair=fixed.model_dump())
    result = question_review._review_candidate(q, _candidate_params((q.type, q.difficulty)), None, None)
    assert [kind for kind, _ in calls] == ["judge", "solve", "repair", "final_repair"]
    expected = "503" if failure == "model_error" else "无法辨认集合条件"
    assert expected in calls[-2][1]
    assert result.repaired and result.question.analysis == fixed.analysis


def test_math_delimiters_are_normalized():
    text = question_review._normalize_math(r"由 \(f(0)=0\) 可得 \[M=\max|f|\]")
    assert r"\(" not in text and r"\[" not in text
    assert "$f(0)=0$" in text


def test_latex_issue_and_repair():
    # \( \) 定界在净化阶段统一转为 $，校验只报无法机械修复的问题
    repaired = latex_utils.fix_delimiters(r"由 \(x=2\) 可得 $$y$$ 与 $z$")
    assert repaired == "由 $x=2$ 可得 $$y$$ 与 $z$"
    assert question_review._latex_issue(repaired) is None
    assert question_review._latex_issue("奇数个 $ 符号") == "$ 定界不配对"
    assert question_review._latex_issue(r"裸的 \frac{1}{2} 命令") == "存在未用 $ 包裹的数学命令"


@pytest.mark.parametrize("count", [4, 5])
def test_independent_solver_assigns_random_options(monkeypatch, count):
    """选择题先由解题模型解出答案，再依该答案生成干扰项，代码随机分配选项位。"""
    calls = []

    def solve(messages, **kwargs):
        calls.append(messages)
        system = messages[0]["content"]
        if system == question_review.SOLVE_ANSWER_SYSTEM:
            assert kwargs.get("thinking") is True  # 求解显式开启思考模式
            return {"answer": "$18$", "confidence": "low"}
        assert system == question_review.SOLVE_EXPLAIN_SYSTEM
        return {"analysis": r"由 \(x=2\) 可得答案 $18$。",
                "distractors": ["$-18$", "$81$", "$8.1$", "$1.8$"][:count - 1], "confidence": "low"}

    monkeypatch.setattr(question_review.llm, "chat_json", solve)
    question = _q("独立求解 JSON 回归题目")
    result = question_review._solve_one(question, "fake-model-key", option_count=count)
    assert result is True
    assert len(calls) == 2  # 先求解、再讲解，两步分开
    labels = {o.label: o.text for o in question.options}
    assert set(labels) == set("ABCDE"[:count])
    assert len(set(labels.values())) == count
    correct = [lbl for lbl, txt in labels.items() if txt == "$18$"]
    assert len(correct) == 1  # 正确答案恰好占一个选项位
    assert question.answer == correct[0]
    # 解析经 LaTeX 机械修复：反斜杠括号已转为美元定界
    assert r"\(" not in question.analysis and "$x=2$" in question.analysis
    assert "置信度低" in question.selfCheck["note"]


def test_solver_rejects_analysis_with_draft_trace(monkeypatch):
    """解析里混入自我怀疑或重算草稿时判为不合格，不让它进题库。"""
    def solve(messages, **kwargs):
        system = messages[0]["content"]
        if system == question_review.SOLVE_ANSWER_SYSTEM:
            return {"answer": "$18$", "confidence": "high"}
        return {"analysis": "计算得到 $18$，不对，好像有误，应该是 $81$。",
                "distractors": ["$-18$", "$81$", "$8.1$"], "confidence": "high"}

    monkeypatch.setattr(question_review.llm, "chat_json", solve)
    question = _q("草稿泄漏回归题目")
    assert question_review._solve_one(question, "fake-key") is False
    assert question.answer == "A" and question.analysis == "旧解析"


def test_solver_invalid_output_leaves_question_unsolved(monkeypatch):
    """求解缺答案、干扰项数量不符、解析缺失或 LaTeX 违规时，题目保持无答案状态。"""
    good_answer = {"answer": "$18$", "confidence": "high"}
    good_explain = {"analysis": "新的独立解析",
                    "distractors": ["$-18$", "$81$", "$8.1$"], "confidence": "high"}
    cases = [
        ({"answer": "", "confidence": "high"}, good_explain),                 # 答案为空
        ({"confidence": "high"}, good_explain),                               # 没有 answer 字段
        (good_answer, {"analysis": "新的独立解析", "distractors": ["$-18$"]}),   # 干扰项不足三个
        (good_answer, {"analysis": "", "distractors": ["$-18$", "$81$", "$8.1$"]}),  # 缺解析
        (good_answer, {"analysis": "奇数个 $ 符号未闭合",
                       "distractors": ["$-18$", "$81$", "$8.1$"]}),           # 解析 LaTeX 违规
    ]
    for answer_payload, explain_payload in cases:
        def solve(messages, _answer=answer_payload, _explain=explain_payload, **kwargs):
            system = messages[0]["content"]
            return _answer if system == question_review.SOLVE_ANSWER_SYSTEM else _explain

        monkeypatch.setattr(question_review.llm, "chat_json", solve)
        question = _q("无效解题输出回归")
        stats = question_review.ReviewStats()
        question_review._solve_all([question], "fake-key", stats)
        # 求解失败保留旧题；新题独立求解门禁由审核外层负责。
        assert question.answer == "A" and question.analysis == "旧解析"
        assert stats.solved == 0

def test_answer_normalization():
    single = _q("题干", QuestionType.single)
    assert question_review._normalize_answer(single, "答案是 B") == "B"
    assert question_review._normalize_answer(single, "C") == "A"  # 无此选项，回退原答案

    judge = Question(
        id="j1", type=QuestionType.judge, score=3, difficulty=Difficulty.mid,
        stem="判断", options=[OptionItem(label="A", text="正确"), OptionItem(label="B", text="错误")],
        answer="A", analysis="",
    )
    assert question_review._normalize_answer(judge, "错误") == "错误"
    assert question_review._normalize_answer(judge, "正确") == "正确"


@pytest.mark.parametrize("qtype,payload", [
    (QuestionType.single, {"answer": "1", "distractors": ["$1$", "2", "3"]}),
    (QuestionType.single, {"answer": "1", "distractors": ["2", "2", "3"]}),
    (QuestionType.single, {"answer": {}, "distractors": ["2", "3", "4"]}),
    (QuestionType.multiple, {"answer": ["1", "1"], "distractors": ["2", "3"]}),
    (QuestionType.multiple, {"answer": ["1", "2"], "distractors": ["2", "3"]}),
    (QuestionType.blank, {"answer": ""}),
    (QuestionType.blank, {"answer": {"unexpected": "shape"}}),
    (QuestionType.blank, {"answer": "$$未闭合"}),
    (QuestionType.judge, {"answer": "无法判断"}),
])
def test_invalid_solver_output_preserves_entire_existing_question(monkeypatch, qtype, payload):
    question = _q("已有答案的保护回归", qtype)
    question.selfCheck = {"note": "旧备注"}
    before = question.model_dump()
    def solve(messages, **kwargs):
        if messages[0]["content"] == question_review.SOLVE_ANSWER_SYSTEM:
            return {"answer": payload.get("answer"), "confidence": "low"}
        return {**payload, "analysis": "关键步骤"}

    monkeypatch.setattr(question_review.llm, "chat_json", solve)
    stats = question_review.ReviewStats()
    question_review._solve_all([question], None, stats)
    assert question.model_dump() == before
    assert stats.solved == 0


def test_solver_transport_failure_rejects_even_with_existing_answer(db, monkeypatch):
    question = _q("已有完整答案")
    before = question.model_dump()

    def fail(*args, **kwargs):
        raise question_review.llm.LLMError("模型调用失败，请稍后重试")

    _model_replies(monkeypatch, solve=fail, repair={})
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-document",
        types=[TypeCount(type=QuestionType.single, count=1)], difficulty=Difficulty.high,
    )
    result, stats = real_review(db, "fake-user", [question], params, "fake.pdf", None)
    assert result == []
    assert stats.rejections == {(QuestionType.single, Difficulty.high): {"无法验证": 1}}
    assert question.answer == before["answer"]
    assert question.options == [OptionItem.model_validate(item) for item in before["options"]]
    assert question.analysis == before["analysis"]
    assert stats.solved == 0


@pytest.mark.parametrize("source_mode", ["new", "variant_data", "variant_context", "original"])
@pytest.mark.parametrize("qtype", list(QuestionType))
def test_real_gen_batch_cannot_deliver_fast_model_answer_without_solving(
    db, monkeypatch, source_mode, qtype,
):
    """命题模型答案和材料答案都必须经过独立解题与审核。"""
    task = {
        QuestionType.single: "选出得到红色的概率。",
        QuestionType.multiple: "关于得到红色的概率，下列说法哪些正确？",
        QuestionType.judge: "判断得到红色的概率是否大于一半。",
        QuestionType.blank: "得到红色的概率为____。",
        QuestionType.compute: "计算得到红色的概率。",
        QuestionType.proof: "证明得到红色的概率大于得到白色的概率。",
        QuestionType.essay: "说明得到红色与得到白色的概率为何不同。",
    }[qtype]
    bag = "袋中有两个红球和一个白球，等可能地取出一球。"
    source_stem = bag + task
    candidate_stem = (
        "转盘等分为两个红区和一个白区，各区被指到的机会相同。"
        if source_mode == "variant_context" else bag.replace("两个红球", "三个红球")
    ) + task
    choice = qtype in (QuestionType.single, QuestionType.multiple)
    texts = (
        ["三分之二", "四分之三", "三分之一", "四分之一"] if qtype == QuestionType.single
        else ["大于零", "小于一", "等于一", "等于零"]
    )
    model_options = [OptionItem(label=label, text=text) for label, text in zip("ABCD", texts)]
    source_options = [model_options[i] for i in (1, 0, 2, 3)] if choice else []
    source = [f"# {question_gen.TYPE_LABELS[qtype]}", f"1. {source_stem}"]
    source.extend(f"{option.label}. {option.text}" for option in source_options)
    source.append("答案：材料原有答案")
    blocks = [{
        "text": "\n".join(source), "source": "original", "page": 2, "document_id": "fake-doc",
        "chunk_id": "fake-chunk", "chunk_index": 0, "source_version": "fake-version",
    }]
    payload = {
        "type": qtype.value, "stem": candidate_stem, "answer": "A", "analysis": "快速模型解析",
        "options": [option.model_dump() for option in model_options],
    }
    stream_calls, solve_calls, relation_calls = [], [], []

    def stream(*args, **kwargs):
        stream_calls.append(1)
        yield json.dumps({"questions": [payload]}, ensure_ascii=False)

    def chat_json(messages, **kwargs):
        prompt = messages[0]["content"]
        if prompt.startswith((question_review.SOLVE_ANSWER_SYSTEM, "你是固定多选题的独立审题人")):
            solve_calls.append(messages[-1]["content"])
            return {}
        relation = json.loads(messages[-1]["content"])
        relation_calls.append(relation)
        assert relation["requested_transformation"].startswith(source_mode)
        assert relation["original"]["stem"] == source_stem
        assert relation["candidate"]["stem"] == candidate_stem
        if choice:
            assert relation["original"]["options"] == [o.model_dump() for o in source_options]
            assert relation["candidate"]["options"] == payload["options"]
        return {"is_variant": True}

    monkeypatch.setattr(question_gen.llm, "chat_stream", stream)
    monkeypatch.setattr(question_review.llm, "chat_json", chat_json)
    calls = _model_replies(monkeypatch, solve={"status": "unverifiable",
                                               "evidence": "无法独立求解"}, repair={})
    tc = TypeCount(type=qtype, count=1)
    params = GenerateParams(kb_id="fake-bank", doc_id="fake-doc", types=[tc],
                            source_mode=source_mode)
    if source_mode == "original":
        monkeypatch.setattr(question_gen.retrieval, "ordered_blocks", lambda *a, **k: blocks)
        generated = question_gen.generate_questions(params, "fake.pdf")
    else:
        generated = question_gen._gen_batch(tc, params, "fake.pdf", None, 1, [], False, None,
                                            blocks, "")
    assert len(generated) == 1
    candidate, = generated
    variant = source_mode in ("variant_data", "variant_context")
    assert len(relation_calls) == int(variant)
    if variant:
        assert candidate.classification == "variant"
        assert candidate.provenance and candidate.provenance.chunk_ids == ["fake-chunk"]
    elif source_mode == "original":
        assert candidate.classification == "original"
    expected = []
    if qtype == QuestionType.judge:
        expected = [OptionItem(label="A", text="正确"), OptionItem(label="B", text="错误")]
    elif choice and (source_mode != "new" or qtype == QuestionType.multiple):
        expected = source_options if source_mode == "original" else model_options
    assert candidate.answer == candidate.analysis == ""
    assert candidate.options == expected
    result, stats = real_review(db, "fake-user", generated, params, "fake.pdf", None)
    assert result == []
    assert stats.solved == 0
    assert stats.rejections == {(qtype, params.difficulty): {"无法验证": 1}}
    assert stream_calls == ([] if source_mode == "original" else [1])
    assert [kind for kind, _ in calls][:3] == ["judge", "solve", "repair"]
    solve_input = calls[1][1]
    assert solve_input["stem"] == candidate.stem
    assert solve_input["options"] == [o.model_dump() for o in expected]
    assert "材料原有答案" not in str(solve_input) and "快速模型解析" not in str(solve_input)
    assert candidate.answer == candidate.analysis == ""
    assert candidate.options == expected


def test_original_existing_question_is_rejected_after_failed_solve(db, monkeypatch):
    """原题需要通过独立求解，审核失败时原始内容也不能被改写。"""
    question = _q("题库直接提取的有效原题：求函数的导数。")
    before = question.model_dump()
    _model_replies(monkeypatch, solve={"status": "unverifiable", "evidence": "无法独立求解"}, repair={})
    params = GenerateParams(kb_id="fake-bank", doc_id="fake-doc", source_mode="original",
                            types=[TypeCount(type=QuestionType.single, count=1)],
                            difficulty=Difficulty.high)
    result, stats = real_review(db, "fake-user", [question], params, "fake.pdf", None)
    assert result == [] and stats.solved == 0
    assert stats.rejections == {(QuestionType.single, Difficulty.high): {"无法验证": 1}}
    assert question.answer == before["answer"]
    assert question.analysis == before["analysis"]
    assert [item.model_dump() for item in question.options] == before["options"]


def test_cross_round_stems_share_normalized_review_corpus(db, monkeypatch):
    stem = "求函数 $y=x^2$ 在原点的导数"
    monkeypatch.setattr(question_review, "load_corpus", lambda *a: [stem + "."])
    monkeypatch.setattr(question_review, "evaluate", lambda *a, **k: {"unknown": True})
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc",
        types=[TypeCount(type=QuestionType.single, count=1)],
        difficulty=Difficulty.high,
        existing_stems=[stem + "?", "证明数列的极限等于给定常数."],
    )
    result, stats = real_review(
        db, "fake-user", [_q("证明数列的极限等于给定常数?")], params, "fake.pdf", None,
    )
    assert result == []
    assert stats.duplicates == 1
    assert stats.rejections == {(QuestionType.single, Difficulty.high): {"重复题目": 1}}


def test_multiple_solver_maps_all_correct_answers_to_shuffled_labels(monkeypatch):
    question = Question(type=QuestionType.multiple, stem="多选题回归")
    def solve(messages, **kwargs):
        if messages[0]["content"] == question_review.SOLVE_ANSWER_SYSTEM:
            return {"answer": ["1", "2"]}
        return {"distractors": ["3", "4"], "analysis": "逐项判断正确项为 1、2。"}

    monkeypatch.setattr(question_review.llm, "chat_json", solve)
    assert question_review._solve_one(question, None)
    assert len(question.answer) == 2
    assert {item.text for item in question.options if item.label in question.answer} == {"1", "2"}


def test_canceled_solver_batch_does_not_apply_already_solved_candidates(monkeypatch):
    questions = [_q("第一题"), _q("第二题")]
    snapshots = [question.model_dump() for question in questions]
    calls = []

    def solve(messages, **kwargs):
        calls.append(messages)
        if len(calls) == 3:
            raise GenerationCanceled("fixture canceled")
        if messages[0]["content"] == question_review.SOLVE_ANSWER_SYSTEM:
            return {"answer": "18", "confidence": "low"}
        return {"distractors": ["-18", "81", "8.1"], "analysis": "关键步骤得 18。"}

    monkeypatch.setattr(question_review, "_THINK_WORKERS", 1)
    monkeypatch.setattr(question_review.llm, "chat_json", solve)
    stats = question_review.ReviewStats()
    with pytest.raises(GenerationCanceled):
        question_review._solve_all(questions, None, stats)
    assert len(calls) == 3  # 第一题两步已完成，第二题取消时仍不得回写第一题。
    assert [question.model_dump() for question in questions] == snapshots
    assert stats.solved == 0


def test_review_releases_read_transaction_before_models_and_progress(db, monkeypatch):
    checks = []
    phases = []

    def model(messages, **kwargs):
        checks.append(not db.in_transaction())
        return {
            "answer": "1", "analysis": "关键步骤得 1。",
            "status": "solved", "evidence": "导数恒为 1。",
        }

    def progress(percent, stage):
        checks.append(not db.in_transaction())
        phases.append(percent)

    monkeypatch.setattr(question_review.llm, "chat_json", model)
    _model_replies(monkeypatch, solve=lambda payload: model(payload))
    question = Question(type=QuestionType.blank, stem="求导")
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-document",
        types=[TypeCount(type=QuestionType.blank, count=1)],
    )
    result, stats = real_review(db, "fake-user", [question], params, "fake.pdf", None,
                                progress=progress)
    assert result[0].answer == "1" and stats.solved == 1
    assert checks and all(checks)
    assert phases[-1] == 100
    assert not db.in_transaction()


@pytest.mark.parametrize("conclusion,answer,agrees", [
    ("", "5", True),
    ("5", "25", False),
    ("$5$", "5", True),
    ("结果为 5", "5", True),
])
def test_optional_conclusion_keeps_agent_comparison(conclusion, answer, agrees):
    assert question_review._answers_agree(conclusion, answer) is agrees


@pytest.mark.parametrize("recovers", [True, False])
def test_contradictory_explanation_restarts_solving_without_partial_updates(monkeypatch, recovers):
    calls = []
    answers = iter(["17", "5" if recovers else "17"])

    def solve(messages, **kwargs):
        system = messages[0]["content"]
        calls.append(system)
        if system == question_review.SOLVE_ANSWER_SYSTEM:
            return {"answer": next(answers)}
        assert "thinking_off" not in kwargs
        return {
            "analysis": "按题干计算得到 5。", "conclusion": "5",
            "distractors": ["1", "2", "3"],
        }

    monkeypatch.setattr(question_review.llm, "chat_json", solve)
    question = _q("答案与解析矛盾")
    before = question.model_dump()
    stats = question_review.ReviewStats()
    solved = question_review._solve_all([question], None, stats)
    assert len(calls) == 4
    assert solved == ({id(question)} if recovers else set())
    assert stats.solved == int(recovers)
    if recovers:
        assert next(item.text for item in question.options if item.label == question.answer) == "5"
    else:
        assert question.model_dump() == before


@pytest.mark.parametrize("phase", ["answer", "explain"])
@pytest.mark.parametrize("transport_error", [False, True])
def test_two_solver_phases_retry_independently(monkeypatch, phase, transport_error):
    calls = {"answer": 0, "explain": 0}

    def solve(messages, **kwargs):
        step = "answer" if messages[0]["content"] == question_review.SOLVE_ANSWER_SYSTEM else "explain"
        calls[step] += 1
        if step == phase and calls[step] == 1:
            if transport_error:
                raise question_review.llm.LLMError("fixture unavailable")
            return {}
        if step == "answer":
            assert kwargs["thinking"] is True
            return {"answer": "18"}
        assert "thinking_off" not in kwargs
        return {"analysis": "结果为 18。", "distractors": ["1", "2", "3"]}

    monkeypatch.setattr(question_review.llm, "chat_json", solve)
    assert question_review._solve_one(_q("分阶段重试"), None)
    assert calls == {"answer": 1 + int(phase == "answer"), "explain": 1 + int(phase == "explain")}


@pytest.mark.parametrize("phase", ["answer", "explain"])
@pytest.mark.parametrize("transport_error", [False, True])
def test_two_step_cancellation_propagates_without_retry(monkeypatch, phase, transport_error):
    canceled = threading.Event()
    calls = []

    def check():
        if canceled.is_set():
            raise GenerationCanceled("fixture canceled")

    def solve(messages, **kwargs):
        assert kwargs["cancel_check"] is check
        step = "answer" if messages[0]["content"] == question_review.SOLVE_ANSWER_SYSTEM else "explain"
        calls.append(step)
        if step == phase:
            canceled.set()
            if transport_error:
                raise question_review.llm.LLMError("fixture unavailable")
            return {}
        return {"answer": "18"}

    monkeypatch.setattr(question_review.llm, "chat_json", solve)
    question = _q("取消保护")
    before = question.model_dump()
    with pytest.raises(GenerationCanceled):
        question_review._solve_one(question, None, cancel_check=check)
    assert calls == (["answer"] if phase == "answer" else ["answer", "explain"])
    assert question.model_dump() == before


@pytest.mark.parametrize("answer_payload,explain_payload", [
    ({"answer": ["1"]}, {}),
    ({"answer": 1}, {}),
    ({"answer": "1"}, {"analysis": {"invalid": "shape"}}),
    ({"answer": "1"}, {"distractors": [2, "3", "4"]}),
    ({"answer": "1"}, {"distractors": "234"}),
    ({"answer": "1"}, {"conclusion": ["1"]}),
    ({"answer": "1"}, {"distractors": ["2", "$2$", "4"]}),
])
def test_two_step_solver_rejects_wrong_field_types_and_normalized_duplicates(
    monkeypatch, answer_payload, explain_payload,
):
    def solve(messages, **kwargs):
        if messages[0]["content"] == question_review.SOLVE_ANSWER_SYSTEM:
            return answer_payload
        return {"analysis": "关键步骤", "distractors": ["2", "3", "4"], **explain_payload}

    monkeypatch.setattr(question_review.llm, "chat_json", solve)
    question = _q("严格字段验证")
    before = question.model_dump()
    assert not question_review._solve_one(question, None)
    assert question.model_dump() == before


def _candidate_params(*items, source_mode="new", existing_stems=None):
    return GenerateParams(
        kb_id="fake-bank",
        doc_id="fake-doc",
        scope="导数与初等代数",
        source_mode=source_mode,
        existing_stems=existing_stems or [],
        types=[TypeCount(type=qtype, difficulty=tier, count=1) for qtype, tier in items],
    )


@pytest.mark.parametrize("outcome", ["pass", "duplicate", "empty_analysis", "changed_original"])
def test_solve_failure_passes_counterexample_to_repair_once(db, monkeypatch, outcome):
    q = _q("说明任意两个非空集合的交集非空。", QuestionType.essay)
    fixed = q.model_copy(update={"stem": "说明两个相同单元素集合的交集非空。",
                                 "answer": "成立", "analysis": "唯一元素属于两个集合。"})
    if outcome == "empty_analysis":
        fixed.analysis = ""
    evidence = "单元素集合 {1} 和 {2} 的交集为空。"
    calls = _model_replies(monkeypatch, solve={"status": "false_proposition", "evidence": evidence},
                           repair=fixed.model_dump())
    params = _candidate_params(
        (q.type, q.difficulty), source_mode="original" if outcome == "changed_original" else "new",
        existing_stems=[fixed.stem] if outcome == "duplicate" else [],
    )
    result, stats = real_review(db, "u", [q], params, "doc.md", None)
    assert [kind for kind, _ in calls] == ["judge", "solve", "repair", "final_repair"]
    assert evidence in calls[-2][1] and q.stem in calls[-2][1]
    if outcome == "pass":
        assert result[0].stem == fixed.stem and result[0].analysis == fixed.analysis
        assert stats.solved == stats.repaired == 1
    else:
        reason = {"empty_analysis": "题面缺陷", "duplicate": "重复题目",
                  "changed_original": "原题被改动"}[outcome]
        assert not result and stats.rejections == {(q.type, q.difficulty): {reason: 1}}


@pytest.mark.parametrize("solve_status, reason", [
    ("insufficient_conditions", "题设不足"),
    ("contradictory_conditions", "条件矛盾"),
    ("unverifiable", "无法验证"),
    ("", "无法验证"),
])
def test_missing_or_invalid_multiple_choice_is_never_delivered(db, monkeypatch, solve_status, reason):
    qtype = QuestionType.multiple
    eligible = Question(type=qtype, difficulty=Difficulty.low, stem="以下正确的说法有哪些？")
    other_tier = eligible.model_copy(update={"difficulty": Difficulty.high, "stem": "不在本组配额"})
    evidence = "缺少供判断的数学命题。"
    calls = _model_replies(monkeypatch, solve={"status": solve_status, "evidence": evidence},
                           repair={"type": "multiple", "stem": eligible.stem})
    result, stats = real_review(
        db, "u", [eligible, other_tier], _candidate_params((qtype, Difficulty.low)), "doc", None,
    )
    assert [kind for kind, _ in calls] == ["judge", "solve", "repair", "final_repair"]
    assert calls[1][1]["stem"] == eligible.stem and evidence in calls[-2][1]
    assert not result and stats.rejections == {(qtype, Difficulty.low): {"题面缺陷": 1}}
    assert reason in calls[-2][1]


def _option_verdicts(options, true_labels, *, select_true=True):
    return {
        "status": "solved", "evidence": "按题目要求逐项验算。", "selectTrue": select_true,
        "verdicts": [
            {"label": item.label, "truth": item.label in true_labels, "reason": f"验算 {item.text}"}
            for item in options
        ],
        "answer": [o.label for o in options if (o.label in true_labels) == select_true],
    }


@pytest.mark.parametrize("outcome", ["verified", "undefined_option", "missing_evidence", "wrong_tier", "partial_labels"])
def test_edit_joint_gate_checks_original_choice_options(db, monkeypatch, outcome):
    question = Question(
        type=QuestionType.multiple, difficulty=Difficulty.mid,
        stem="在实数范围内选出成立的陈述。",
        options=[
            OptionItem(label="A", text="$2^2=4$"), OptionItem(label="B", text="$3^2=9$"),
            OptionItem(label="C", text="$4^2=8$"), OptionItem(label="D", text="$5^2=10$"),
        ],
        answer="AB",
        analysis="逐项计算得 4、9、16、25，因此只有 A、B 成立。",
    )
    if outcome == "undefined_option":
        question.options[2].text = r"$\sqrt{-1}=0$"
    monkeypatch.setattr(
        question_review.llm, "chat_json",
        lambda *a, **k: _option_verdicts(question.options, "AB"),
    )

    def judge_or_repair(messages, **_):
        prompt = messages[0]["content"]
        if prompt.startswith("下面这道题没有通过"):
            assert outcome == "undefined_option" and "实数域无定义" in prompt
            return "{}"
        for value in [question.stem, question.answer, question.analysis]:
            assert value in prompt
        for option in question.options:
            assert json.dumps(option.text, ensure_ascii=False) in prompt
        score = 3 if outcome == "wrong_tier" else 2
        report = json.loads(_review_json({**dict.fromkeys(question_review._SCORE_KEYS, score), "unique": 5}, messages=messages))
        report["independentAnswer"] = "B" if outcome == "partial_labels" else "BA"
        if outcome == "undefined_option":
            report.update(optionsValid=False, passed=False, evidence="选项 C 在实数域无定义。")
        elif outcome == "missing_evidence":
            report["evidence"] = ""
        return json.dumps(report, ensure_ascii=False)

    monkeypatch.setattr(question_review.llm, "chat_text", judge_or_repair)
    solved = question_review._SolveResult(question_review.SolveStatus.SOLVED,
                                          "逐项验算", "AB", by_label=True)
    finding = question_review._accept_candidate(question, solved, "", None, None)
    if outcome == "verified":
        assert finding is None
    else:
        assert finding.reason == {"undefined_option": "选项不合格", "missing_evidence": "无法验证",
                                  "wrong_tier": "难度偏高", "partial_labels": "无法验证"}[outcome]


@pytest.mark.parametrize("conclusion, completed", [
    ("D、C、B、A", True), ("ABC", False), ("AABC", False), ("ABCE", False), ("", False),
])
def test_fixed_multiple_completion_uses_all_false_labels(monkeypatch, conclusion, completed):
    options = [OptionItem(label=k, text=f"$2^2={n}$") for k, n in zip("CEBAD", [1, 4, 2, 3, 5])]
    question = Question(type="multiple", stem="选出所有不成立的等式。", options=options)
    calls = []

    def read(messages, **kwargs):
        calls.append(messages)
        prompt = messages[-1]["content"]
        assert json.dumps([o.model_dump() for o in options], ensure_ascii=False) in prompt
        if len(calls) == 1:
            return _option_verdicts(options, "E", select_true=False)
        assert "选假项" in prompt and "E（真）" in prompt and "A（假）" in prompt
        return {"analysis": "平方为四，只有 E 成立，故选其余四项。", "conclusion": conclusion}

    monkeypatch.setattr(question_review, "_review_json", read)
    independent = question_review._ask_answer(question, None, structured=True)
    assert independent.answer == "CBAD"
    assert question_review._solve_one(question, None, independent=independent) is completed
    assert len(calls) == 2
    assert question.options == options
    assert question.answer == ("ABCD" if completed else "")


@pytest.mark.parametrize("defect", [
    "missing", "duplicate", "unknown", "reordered", "string_false", "no_reason", "wrong_polarity",
    "partial", "duplicate_answer", "one_selected", "all_selected",
])
def test_fixed_multiple_rejects_incomplete_or_inconsistent_verdicts(monkeypatch, defect):
    options = [OptionItem(label=k, text=f"陈述{k}") for k in "ABCD"]
    true_labels = {"one_selected": "A", "all_selected": "ABCD"}.get(defect, "AB")
    data = _option_verdicts(options, true_labels)
    rows = data["verdicts"]
    if defect == "missing":
        rows.pop()
    elif defect == "reordered":
        rows.reverse()
    elif defect in {"duplicate", "unknown"}:
        rows[-1]["label"] = "A" if defect == "duplicate" else "F"
    elif defect == "string_false":
        rows[-1]["truth"] = "false"
    elif defect == "no_reason":
        rows[-1]["reason"] = "  "
    elif defect == "wrong_polarity":
        data["selectTrue"] = False
    elif defect in {"partial", "duplicate_answer"}:
        data["answer"] = ["A"] if defect == "partial" else ["A", "A", "B"]

    monkeypatch.setattr(question_review, "_review_json", lambda *a, **k: data)
    question = Question(type="multiple", stem="选出正确的陈述。", options=options)
    result = question_review._ask_answer(question, None, structured=True)
    assert result.status == (
        "invalid_options" if defect in {"one_selected", "all_selected"} else "unverifiable"
    )


def test_false_judgment_is_a_valid_solution(db, monkeypatch):
    question = Question(
        type=QuestionType.judge, difficulty=Difficulty.low,
        stem="判断命题：所有实数的平方都严格大于零。",
    )

    calls = _model_replies(monkeypatch, solve=_solution("B", "取零即得反例。",
                           [{"label": "A", "text": "正确"}, {"label": "B", "text": "错误"}]))
    result = question_review._review_candidate(question, _candidate_params(
        (question.type, question.difficulty)), None, None)
    assert result.question.answer == "B" and result.question.analysis == "取零即得反例。"
    assert [kind for kind, _ in calls] == ["judge", "solve", "final_repair"]
    assert calls[1][1]["toolAnswer"] is None


@pytest.mark.parametrize("qtype, solved, texts, answer, accepted", [
    (QuestionType.single, "12", ["12", "2"], "B", False),
    (QuestionType.single, r"P\leftarrow Q", [r"Q\rightarrow P", r"P\rightarrow Q"], "B", False),
    (QuestionType.single, r"P\leftarrow Q", [r"P\leftarrow Q", r"P\rightarrow Q"], "A", True),
    (QuestionType.multiple, ["2", "3"], ["2", "3", "13", "5"], "AC", False),
    (QuestionType.multiple, ["3", "$2$"], ["2", "3", "13", "5"], "BA", True),
    (QuestionType.judge, "错误", ["正确", "错误"], "A", False),
    (QuestionType.judge, "错误", ["错误", "正确"], "B", False),
])
def test_edit_acceptance_requires_exact_selected_answer_texts(
    db, monkeypatch, qtype, solved, texts, answer, accepted,
):
    question = Question(
        type=qtype, difficulty=Difficulty.low, stem="按条件选出成立的结论。",
        options=[OptionItem(label=label, text=item) for label, item in zip("ABCD", texts)],
        answer=answer, analysis="根据条件逐项判断。",
    )
    independent = question_review._SolveResult(
        question_review.SolveStatus.SOLVED, "计算得到独立结果。",
        "AB" if qtype == QuestionType.multiple else solved, by_label=qtype == QuestionType.multiple,
    )
    monkeypatch.setattr(question_review, "evaluate", lambda *a, **k: {
        "total": 1, "passed": True, "unknown": False, "tier": "低",
    })
    finding = question_review._accept_candidate(question, independent, "", None, None)
    if accepted:
        assert finding is None
    else:
        assert finding.reason == "答案不成立"


def test_original_choice_without_source_options_is_rejected_before_solving(db, monkeypatch):
    question = Question(type=QuestionType.single, stem="求方程 $x+1=2$ 的解。")

    def unexpected(*args, **kwargs):
        pytest.fail("原题缺少选项时不应重新生成选项")

    monkeypatch.setattr(question_review.llm, "chat_json", unexpected)
    key = (question.type, question.difficulty)
    result, stats = real_review(
        db, "u", [question], _candidate_params(key, source_mode="original"), "doc.md", None,
    )
    assert not result
    assert stats.rejections == {key: {"原题选项缺失": 1}}


@pytest.mark.parametrize("outcome", ["accepted", "changed_answer", "still_out_of_scope"])
def test_explanation_only_repair_keeps_original_content_and_rechecks(
    db, monkeypatch, outcome,
):
    question = _q("用指定范围内的方法求此数列的首项。").model_copy(update={
        "difficulty": Difficulty.low, "analysis": "用生成函数求得 1。",
        "scoringPoints": ["代入首项"], "selfCheck": {"note": "候选自检"},
    })
    revised_analysis = "把首项下标代入递推式得 1。"
    key = (question.type, question.difficulty)
    repair_calls = []
    solve_calls = []
    revision_judgments = []

    def solve(messages, **_):
        solve_calls.append(messages[-1]["content"])
        return {"status": "solved", "answer": "1", "evidence": "代入可得 1。"}

    def judge_or_repair(messages, **_):
        prompt = messages[-1]["content"]
        if prompt.startswith("下面这道题没有通过解析验收"):
            repair_calls.append(prompt)
            assert "只使用递推式" in prompt and "生成函数越界" in prompt
            update = {"analysis": revised_analysis}
            if outcome == "changed_answer":
                update["answer"] = "B"
            return json.dumps(update, ensure_ascii=False)
        report = json.loads(_review_json(dict.fromkeys(question_review._SCORE_KEYS, 1), messages=messages))
        report["scores"]["unique"] = 5
        if revised_analysis in prompt:
            revision_judgments.append(prompt)
            assert '"answer": "A"' in prompt
        if not revision_judgments or outcome == "still_out_of_scope":
            report.update(
                scopeValid=False, analysisValid=False, explanationScopeOnly=True,
                passed=False, evidence="生成函数越界，可直接代入递推式。",
            )
        return json.dumps(report)

    monkeypatch.setattr(question_review.llm, "chat_json", solve)
    monkeypatch.setattr(question_review.llm, "chat_text", judge_or_repair)
    params = _candidate_params(key, source_mode="original")
    params.scope = "只使用递推式"
    finding = question_review._Finding("解析方法超出范围", "生成函数越界，可直接代入递推式。",
                                       explanation_only=True)
    fixed = question_review._repair(question, finding, question.difficulty, None,
                                     scope=params.scope, original=True)
    assert len(repair_calls) == 1
    if outcome == "changed_answer":
        assert fixed is None
    else:
        assert fixed.analysis == revised_analysis and fixed.answer == question.answer
        independent = question_review._SolveResult(question_review.SolveStatus.SOLVED, "代入", "1")
        review = question_review._accept_candidate(fixed, independent, params.scope, None, None)
        assert (review is None) == (outcome == "accepted")


def test_shared_review_bypasses_legacy_dedup(db, monkeypatch):
    question = _q("求这道已存在于调用方语料中的题目的选项。")
    key = (question.type, question.difficulty)

    def unexpected_dedup(*_args, **_kwargs):
        pytest.fail("shared review entered legacy dedup")

    monkeypatch.setattr(question_review, "load_corpus", unexpected_dedup)
    monkeypatch.setattr(question_review, "_drop_duplicates", unexpected_dedup)
    _model_replies(monkeypatch, solve=_solution("A", "计算结果为 1。"))
    result, stats = real_review(
        db, "u", [question, question], _candidate_params(key, existing_stems=[question.stem]),
        "doc.md", None, deduplicate=False,
    )
    assert [item.stem for item in result] == [question.stem, question.stem]
    assert stats.solved == 2 and stats.duplicates == 0 and not stats.rejections


def test_final_repair_corrects_answer_and_analysis_before_delivery(monkeypatch):
    question = Question(
        type="single", stem="实向量空间的零子空间包含哪些向量？",
        options=[OptionItem(label=label, text=text) for label, text in zip(
            "ABCD", ("所有向量", "所有非零向量", "不含任何向量", "仅含零向量"),
        )],
    )
    analysis = "零子空间仅含零向量，应选 D。"
    draft = "将选项D改为仅含零向量。最终答案：D"
    params = _candidate_params((question.type, question.difficulty), source_mode="original")
    fields = question.model_dump(include={"stem", "options", "scoringPoints"})
    corrected = {**fields, "answer": "D", "analysis": analysis, "scoringPoints": ["零子空间的定义"]}
    calls = _model_replies(
        monkeypatch, solve=_solution("A", draft),
        final_repair={"passed": False, "evidence": "答案标签与解析不一致。", "question": corrected},
    )
    result = question_review._review_candidate(question, params, None, None)

    assert [kind for kind, _ in calls] == ["judge", "solve", "final_repair"]
    payload = calls[-1][1]
    assert payload["scope"] == params.scope
    assert payload["question"]["answer"] == "A" and payload["question"]["analysis"] == draft
    assert payload["question"]["options"] == fields["options"]
    assert result.repaired and result.question.id == question.id
    assert result.question.model_dump(include=set(corrected)) == corrected


@pytest.mark.parametrize("unchanged_fields", [False, True], ids=["empty", "unchanged"])
def test_final_repair_rejects_no_effective_update(monkeypatch, unchanged_fields):
    question = _q("说明空集是否为有限集。", QuestionType.essay)
    answer, analysis = "是。", "空集有零个元素，故为有限集。"
    updates = {}
    if unchanged_fields:
        updates = question.model_dump(include={"stem", "options", "scoringPoints"})
        updates.update(answer=answer, analysis=analysis)
    calls = _model_replies(
        monkeypatch, solve=_solution(answer, analysis),
        final_repair={"passed": False, "evidence": "需要修改。", "question": updates},
    )
    result = question_review._review_candidate(
        question, _candidate_params((question.type, question.difficulty)), None, None,
    )

    assert [kind for kind, _ in calls] == ["judge", "solve", "final_repair"]
    sent = calls[-1][1]["question"]
    assert (sent["answer"], sent["analysis"]) == (answer, analysis)
    assert all(sent[key] == value for key, value in updates.items())
    assert result.question is None and result.reason == "无法验证"


def test_final_repair_can_complete_a_still_incomplete_repair(monkeypatch):
    question = _q("说明空集是否为有限集。", QuestionType.essay)
    unfinished = question.model_copy(update={"answer": "是。", "analysis": ""})
    corrected = unfinished.model_dump(include={"stem", "options", "answer", "scoringPoints"})
    corrected["analysis"] = "空集的元素个数是零，因此是有限集。"
    calls = _model_replies(
        monkeypatch, solve={"status": "unverifiable", "evidence": "未完成论证。"},
        repair=unfinished.model_dump(),
        final_repair={"passed": False, "evidence": "补齐了判断有限性的依据。", "question": corrected},
    )
    result = question_review._review_candidate(
        question, _candidate_params((question.type, question.difficulty)), None, None,
    )

    assert [kind for kind, _ in calls] == ["judge", "solve", "repair", "final_repair"]
    assert calls[-1][1]["question"]["answer"] == "是。" and calls[-1][1]["question"]["analysis"] == ""
    assert result.repaired and result.question.model_dump(include=set(corrected)) == corrected


@pytest.mark.parametrize("field", ["answer", "analysis"])
def test_incomplete_ai_solution_cannot_publish_after_empty_repair(monkeypatch, field):
    q = _q("说明空集的基数。", QuestionType.essay)
    data = _solution("零", "空集没有元素。")
    data[field] = ""
    calls = _model_replies(monkeypatch, solve=data, repair=q.model_copy(update={field: ""}).model_dump())
    result = question_review._review_candidate(q, _candidate_params((q.type, q.difficulty)), None, None)
    assert [kind for kind, _ in calls] == ["judge", "solve", "repair", "final_repair"]
    assert result.question is None and result.reason == "题面缺陷"


@pytest.mark.parametrize("cancel_at", ["judge", "solve", "repair"])
def test_candidate_cancellation_propagates_before_next_action(monkeypatch, cancel_at):
    q = _q("说明有限集合的基数。", QuestionType.essay)
    seen = []

    def reply(messages, api_key=None, **kwargs):
        step = ["judge", "solve", "repair"][len(seen)]
        seen.append(step)
        if step == cancel_at:
            raise GenerationCanceled
        return {"passed": True} if step == "judge" else {"status": "unverifiable", "evidence": "缺条件"}

    monkeypatch.setattr(question_review, "_review_json", reply)
    with pytest.raises(GenerationCanceled):
        question_review._review_candidate(q, _candidate_params((q.type, q.difficulty)), None, None)
    assert seen[-1] == cancel_at and q.analysis == "旧解析"


@pytest.mark.usefixtures("symbolic_result_budget")
def test_tool_answer_reaches_solver_and_ambiguous_repair_is_rejected_locally(
    db, monkeypatch, sdk_model,
):
    computation = Question(
        type=QuestionType.compute, difficulty=Difficulty.low, stem="计算 $0.1+0.2$ 的值。",
    )
    ambiguous = Question(
        type=QuestionType.single, difficulty=Difficulty.low, stem="计算 $0.25+0.25$ 的值。",
        options=[
            OptionItem(label="A", text="1/2"),
            OptionItem(label="B", text="0.5"),
            OptionItem(label="C", text="1/4"),
            OptionItem(label="D", text="1"),
        ],
        answer="A", analysis="两个 $0.25$ 相加得 $0.5$。",
    )
    compute_key = (computation.type, computation.difficulty)
    choice_key = (ambiguous.type, ambiguous.difficulty)
    analysis = "将 $0.1$ 与 $0.2$ 相加，得 $0.3$。"
    def solve(payload):
        assert payload["toolAnswer"] == "3/10" and payload["stem"] == computation.stem
        return _solution("3/10", analysis)

    calls = _model_replies(monkeypatch, solve=solve, repair=ambiguous.model_dump())
    result, stats = real_review(
        db, "u", [computation, ambiguous], _candidate_params(compute_key, choice_key), "doc.md", None,
    )
    accepted, = result
    assert (accepted.stem, accepted.answer, accepted.analysis) == (computation.stem, "3/10", analysis)
    assert stats.rejections == {choice_key: {"选项不合格": 1}}
    repairs = [prompt for kind, prompt in calls if kind == "repair"]
    assert len(repairs) == 1 and "2 个正确项" in repairs[0]
    assert [kind for kind, _ in calls].count("solve") == 1


def test_local_symbolic_cancellation_stops_before_worker(monkeypatch):
    from app.services import question_symbolic

    def cancel():
        raise GenerationCanceled

    def unexpected_worker(*args):
        pytest.fail("取消后仍启动符号验算进程")

    monkeypatch.setattr(question_symbolic, "_run", unexpected_worker)
    with pytest.raises(GenerationCanceled):
        sdk_validation_tools.solve_candidate_symbolically("计算 $1+2$ 的值。", "compute", cancel)


@pytest.mark.parametrize("has_defect", [True, False])
def test_edit_acceptance_keeps_verified_defect_when_peer_judge_is_unavailable(db, monkeypatch, has_defect):
    qtype = QuestionType.essay
    question = Question(
        type=qtype, difficulty=Difficulty.low, stem="证明实数平方非负。",
        answer="成立", analysis="依定理可知。",
    )
    repaired = question.model_copy(update={"analysis": "由实数乘法符号规则，平方非负。"})
    monkeypatch.setattr(question_review.llm, "chat_json", lambda *a, **k: {
        "status": "solved", "answer": "成立", "evidence": "同号实数相乘非负。",
    })
    lock = threading.Lock()
    completed = False
    repairs = []
    evidence = "解析未给出证明依据。"
    scores = {**dict.fromkeys(question_review._SCORE_KEYS, 1), "unique": 5}

    def judge_or_repair(messages, **_):
        nonlocal completed
        prompt = messages[-1]["content"]
        if prompt.startswith("下面这道题没有通过"):
            repairs.append(prompt)
            return repaired.model_dump_json()
        if repaired.analysis in prompt:
            return _review_json(scores, messages=messages)
        with lock:
            if completed:
                raise RuntimeError("fake judge unavailable")
            completed = True
        report = json.loads(_review_json(scores, messages=messages))
        if has_defect:
            report.update(analysisValid=False, passed=False, evidence=evidence)
            report["analysisChecks"][0].update(status="missing_step", reason=evidence)
        return json.dumps(report)

    monkeypatch.setattr(question_review.llm, "chat_text", judge_or_repair)
    independent = question_review._SolveResult(question_review.SolveStatus.SOLVED, "平方非负", "成立")
    finding = question_review._accept_candidate(question, independent, "", None, None)
    assert finding.reason == ("解析不成立" if has_defect else "无法验证")
    if has_defect:
        assert evidence in finding.evidence


def test_candidate_duplicate_check_cancels_between_embedding_sub_batches(monkeypatch):
    embeddings = question_review.embeddings
    requests = []
    config = SimpleNamespace(
        embedding_api_key="fake-key", embedding_base_url="https://embed.invalid",
        embedding_model="fake-model",
    )

    def respond(request):
        batch = json.loads(request.content)["input"]
        requests.append(batch)
        return httpx.Response(200, json={"data": [
            {"index": index, "embedding": [1.0]} for index in range(len(batch))
        ]})

    def cancel():
        if requests:
            raise GenerationCanceled("fixture canceled")

    client_class = httpx.Client
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(embeddings, "current_snapshot", lambda: SimpleNamespace(config=config))
    monkeypatch.setattr(embeddings, "embed_texts", _REAL_EMBED_TEXTS)
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client_class(
        transport=transport, **kwargs,
    ))
    corpus = [f"语料题 {index}" for index in range(65)]

    with pytest.raises(GenerationCanceled):
        question_review._drop_duplicates([_q("待判重题")], corpus, cancel_check=cancel)
    assert requests == [corpus[:32]]


def test_mathematical_asymmetry_is_not_a_draft_correction():
    assert not question_review._has_draft_trace("可逆矩阵也可以不对称。")
    assert question_review._has_draft_trace("答案为 2。不对，应该是 3。")


@pytest.mark.parametrize(("analysis", "status", "reason", "correction"), [
    (
        "仅当 $n=2$ 或 $|A|=1$ 时才等于 $A$；例如 $n=3,A=2E$ 时 "
        r"$(A^*)^*=16E\neq A$，故 B 不恒成立。",
        "incorrect", "四阶对角矩阵 diag(-1,1,1,1) 的行列式平方等于 1。",
        r"它等于 $A$ 的充要条件是 $\det(A)^{n-2}=1$。",
    ),
    (
        "C：这是第二行元素乘第一行代数余子式，属于异行展开，由异乘变零定理应为 $0$，"
        "不等于 $D$，C 错误。",
        "missing_step", "解析没有给出 D 非零的依据。",
        r"第一行代数余子式依次为 $6,-5,-20$，故 $D=2\cdot6+1\cdot(-5)+3\cdot(-20)=-53\ne0$。",
    ),
])
def test_joint_review_requires_product_evidence(monkeypatch, analysis, status, reason, correction):
    question = _q("核对各项所述矩阵性质", QuestionType.multiple)
    question.analysis = analysis
    independent = question_review._SolveResult(
        question_review.SolveStatus.SOLVED, "独立求解 D=-53，独立反例 A=2E。", "AC",
    )
    responses = iter(("omitted", "invented", "defect", "corrected"))

    def judge(messages, api_key=None, **_):
        response = next(responses)
        report = json.loads(_review_json(GOOD_SCORES, messages=messages))
        checks = report["analysisChecks"]
        if response == "omitted":
            checks.pop(0)
        elif response == "invented":
            checks[0]["basis"] = ["D=-53"]
        elif response == "defect":
            # A stale top-level pass must not hide a specific grounded defect.
            checks[0].update(status=status, reason=reason)
        return report

    monkeypatch.setattr(question_review, "_review_json", judge)

    def assess():
        return question_review._judge_once(
            question, question.difficulty, "", None, independent=independent, detailed_analysis=True,
        )

    assert assess() is None  # missing passage
    assert assess() is None  # source of the claimed derivation is the independent evidence
    finding = assess()["finding"]
    assert finding.explanation_only and finding.reason == "解析不成立"
    assert reason in finding.evidence
    question.analysis = correction
    assert assess()["finding"] is None
    assert list(responses) == []
