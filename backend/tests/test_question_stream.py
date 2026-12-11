"""命题边界：SDK 响应修复、取消及可诊断的契约错误。"""

import json
from unittest.mock import Mock

import httpx
import pytest

from app.schemas.question import Difficulty, GenerateParams, Question, QuestionType, TypeCount
from app.services.generation_cancellation import GenerationCanceled
from app.services.rag import llm, question_gen, sdk_runtime
from app.services.rag.question_gen import (
    QuestionOutputError,
    _RollingParser,
    _draft_questions,
    _schema_validate,
)
from app.services.rag.sdk_runtime import open_model
from app.services.run_events import AgentMetadataClient


def _question(stem: str) -> dict[str, str]:
    return {
        "type": "compute", "stem": stem,
        "answer": "$2x$", "analysis": "使用幂函数求导法则",
    }


def test_rolling_parser_emits_complete_questions_before_stream_ends() -> None:
    """分片可切在 JSON 字符串与对象边界；已交付题目不能在收尾重复。"""
    first = _question('求导，保留字符串中的括号 } ] 与引号 "')
    second = _question("第二题：求函数 $x^2$ 的导数")
    encoded_first = json.dumps(first, ensure_ascii=False)
    encoded_second = json.dumps(second, ensure_ascii=False)
    parser = _RollingParser()
    parser.feed('<questions>\n{"ques')
    assert parser.extract(_schema_validate) == []
    parser.feed('tions": [' + encoded_first[:-1])
    assert parser.extract(_schema_validate) == []

    parser.feed(encoded_first[-1:] + ",")
    emitted_first = parser.extract(_schema_validate)
    assert [question.stem for question in emitted_first] == [first["stem"]]
    assert parser.extract(_schema_validate) == []

    emitted_second = []
    for character in encoded_second:
        parser.feed(character)
        emitted_second.extend(parser.extract(_schema_validate))
    assert [question.stem for question in emitted_second] == [second["stem"]]
    parser.feed("]}\n</questions>")
    assert parser.extract(_schema_validate) == []
    assert parser.finish(_schema_validate) == []


def test_sdk_draft_repairs_length_truncation_without_duplicate_questions(monkeypatch):
    """真实 SDK Runner 必须将被截断的文本交给命题的 JSON 修复。"""
    first = _question("第一题")
    second = _question("第二题")
    partial = (
        '<questions>\n{"questions": [' + json.dumps(first, ensure_ascii=False) + ","
        + json.dumps(second, ensure_ascii=False)[:-1] + ",}"
    )
    requests = []

    def complete(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "fixture-draft", "object": "chat.completion", "created": 1,
            "model": "fixture-model", "choices": [{
                "index": 0, "finish_reason": "length",
                "message": {"role": "assistant", "content": partial},
            }],
        })

    monkeypatch.setattr(sdk_runtime, "open_model", open_model)
    monkeypatch.setattr(llm, "_thinking_off_cache", {})
    monkeypatch.setattr(sdk_runtime, "AgentMetadataClient", lambda model: AgentMetadataClient(
        model, transport=httpx.MockTransport(complete),
    ))
    key = llm.ResolvedApiKey(llm.LlmRuntime(
        "fixture-personal-key", "https://fixture.invalid/v1", "fixture-model", "personal",
    ))
    questions = _draft_questions(
        "输出放在 <questions> 中", [{"role": "user", "content": "命制两道题"}], 100, key,
    )

    assert [question.stem for question in questions] == ["第一题", "第二题"]
    assert all(question.answer == "$2x$" for question in questions)
    request, = requests
    assert request["messages"] == [
        {"role": "system", "content": "输出放在 <questions> 中"},
        {"role": "user", "content": "命制两道题"},
    ]
    assert request["max_tokens"] == 100
    assert request["thinking"] == {"type": "disabled"}
    assert not request.get("stream")
    assert "response_format" not in request


@pytest.mark.parametrize("output", [
    "42", '{"questions": 42}', '{"questions": {"unexpected": true}}',
    '{"questions": [broken }',
])
def test_draft_rejects_scalars_and_damaged_output_as_question_errors(
    monkeypatch: pytest.MonkeyPatch, output: str,
) -> None:
    """真实 JSON Repair 遇到非题目输出时应返回业务错误，不能泄漏 TypeError。"""
    monkeypatch.setattr(sdk_runtime, "run_agent", Mock(return_value=output))

    with pytest.raises(QuestionOutputError) as caught:
        _draft_questions("", [], budget=100, api_key=None)

    assert caught.value.summary
    assert caught.value.raw_excerpt == output


def test_draft_preserves_bare_latex_commands(monkeypatch):
    """修复 JSON 控制转义时不能损坏公式。"""
    output = r'{"questions":[{"type":"compute","stem":"求 $\frac{1}{2} + \neq$"}]}'
    monkeypatch.setattr(sdk_runtime, "run_agent", Mock(return_value=output))
    question, = _draft_questions("", [], budget=100, api_key=None)
    assert question.stem == r"求 $\frac{1}{2} + \neq$"


def test_completed_draft_is_discarded_when_canceled(monkeypatch):
    completed = False

    def draft(*args, **kwargs):
        nonlocal completed
        completed = True
        return json.dumps({"questions": [_question("完整题目")]}, ensure_ascii=False)

    def check_canceled():
        if completed:
            raise GenerationCanceled("synthetic cancellation")

    parser = Mock(side_effect=AssertionError("canceled draft must not be parsed"))
    monkeypatch.setattr(sdk_runtime, "run_agent", draft)
    monkeypatch.setattr(question_gen, "_RollingParser", parser)
    with pytest.raises(GenerationCanceled):
        _draft_questions("", [], budget=100, api_key=None, cancel_check=check_canceled)
    parser.assert_not_called()


@pytest.mark.parametrize("qtype", [QuestionType.single, QuestionType.judge])
def test_gen_batch_discards_fast_model_solution_and_options(monkeypatch, qtype):
    """模型违背命题协议返回完整解答时，命题边界也必须丢弃该解答。"""
    payload = {
        "type": qtype.value, "stem": "函数的导数在原点是否等于零？",
        "answer": "B", "analysis": "快速模型给出的未经独立验证的解析。",
        "options": [{"label": "A", "text": "错误的判断选项一"},
                    {"label": "B", "text": "错误的判断选项二"}],
    }
    monkeypatch.setattr(sdk_runtime, "run_agent", Mock(
        return_value=json.dumps({"questions": [payload]}, ensure_ascii=False),
    ))
    tc = TypeCount(type=qtype, count=1)
    params = GenerateParams(kb_id="fake-bank", doc_id="fake-doc", types=[tc])
    question, = question_gen._gen_batch(
        tc, params, "fake.pdf", None, 1, [], False, None, [{"text": "fixture context"}], "",
    )
    assert question.answer == question.analysis == ""
    assert [item.model_dump() for item in question.options] == ([
        {"label": "A", "text": "正确"}, {"label": "B", "text": "错误"},
    ] if qtype == QuestionType.judge else [])


@pytest.mark.parametrize("constraints,width", [([], 4), (["单选题四个选项，多选题五个选项"], 5)])
def test_new_multiple_requires_final_options_before_independent_solve(monkeypatch, constraints, width):
    tc = TypeCount(type=QuestionType.multiple, count=1)
    params = GenerateParams(kb_id="bank", doc_id="doc", types=[tc], source_mode="new",
                            constraints=constraints)
    texts = ["$A$ 可逆", "$A$ 的秩为 2", "$A$ 的行列式为 0", "$A$ 的迹为 1", "$A$ 有零特征值"]
    options = [{"label": label, "text": text} for label, text in zip("ABCDE"[:width], texts)]
    draft = {"type": "multiple", "stem": "设 $A$ 为二阶单位矩阵，下列说法正确的是（　　）",
             "answer": "AB", "analysis": "命题阶段的答案"}
    replies = [json.dumps({"questions": [{**draft, "options": items}]}) for items in (
        options[:4] if constraints else [], options,
    )]
    nominate = Mock(side_effect=replies)
    monkeypatch.setattr(sdk_runtime, "run_agent", nominate)
    candidate, = question_gen._gen_batch(tc, params, "", "", 1, [], False, None, [], "")
    assert [option.model_dump() for option in candidate.options] == options
    assert candidate.answer == candidate.analysis == ""
    first, retry = nominate.call_args_list
    if constraints:
        assert constraints[0] in first.args[2][0]["content"]
    assert f"需要 {width} 项" in retry.args[2][-1]["content"]


def test_generation_refills_through_fifth_round_and_reports_zero_to_hundred(monkeypatch):
    attempts = []
    progress = []
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-document",
        types=[TypeCount(type=QuestionType.blank, count=1)],
    )

    def generate(*args, **kwargs):
        attempts.append(1)
        if len(attempts) < 5:
            raise ValueError("fixture batch failed")
        return [Question(type=QuestionType.blank, stem="第五轮完成的题目")]

    monkeypatch.setattr(question_gen, "_gen_batch", generate)
    result = question_gen.generate_questions(
        params, "fake.pdf", retrieve_fn=lambda query: [{"text": "fixture context"}],
        progress_cb=lambda percent, stage: progress.append(percent),
    )
    assert len(result) == 1 and len(attempts) == 5
    assert progress[0] == 0 and progress[-1] == 100
    assert progress == sorted(progress)


@pytest.mark.parametrize("all_fail", [False, True])
def test_initial_partial_generation_reports_recoverable_group_failures(monkeypatch, all_fail):
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc", difficulty=Difficulty.mid,
        types=[
            TypeCount(type=QuestionType.single, difficulty=Difficulty.low, count=1),
            TypeCount(type=QuestionType.blank, count=1),
            TypeCount(type=QuestionType.compute, count=1),
        ],
    )
    events = []

    def retrieve(query):
        return [] if "填空题" in query else [{"text": "fixture context"}]

    def draft(_name, _instructions, messages, *_args, **_kwargs):
        prompt = messages[-1]["content"]
        if "为 single" in prompt:
            raise question_gen.llm.LLMError("synthetic model timeout")
        if all_fail:
            return '{"questions": []}'
        return '{"questions": [{"type": "compute", "stem": "合成计算题"}]}'

    monkeypatch.setattr(sdk_runtime, "run_agent", draft)
    output = question_gen.generate_questions(
        params, "fake.pdf", retrieve_fn=retrieve, allow_partial=True,
        on_failure=lambda *event: events.append(event),
    )
    assert [question.type for question in output] == ([] if all_fail else [QuestionType.compute])
    assert events[:2] == [
        (QuestionType.single, Difficulty.low, "模型响应超时，请稍后重试"),
        (QuestionType.blank, Difficulty.mid, "生成未返回可用候选题"),
    ]
    assert events[2:] == (
        [(QuestionType.compute, Difficulty.mid, "生成未返回可用候选题")] if all_fail else []
    )


def test_all_model_failed_groups_raise_first_safe_error(monkeypatch: pytest.MonkeyPatch) -> None:
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc",
        types=[
            TypeCount(type=QuestionType.blank, count=1),
            TypeCount(type=QuestionType.single, count=1),
        ],
    )
    on_failure = Mock()

    def draft(_name, _instructions, messages, *_args, **_kwargs):
        if "为 blank" in messages[-1]["content"]:
            raise llm.LLMError("synthetic timeout with private diagnostic", diagnostic=llm.ModelDiagnostic(kind="timeout"))
        raise llm.LLMError("synthetic rate limit", diagnostic=llm.ModelDiagnostic(kind="http", http_status=429))

    monkeypatch.setattr(sdk_runtime, "run_agent", draft)
    observations = []
    with llm.observe_diagnostics(lambda item, _: observations.append(item)), pytest.raises(
        llm.LLMError, match="^模型响应超时，请稍后重试$",
    ):
        question_gen.generate_questions(
            params, "fake.pdf", retrieve_fn=lambda _: [{"text": "fixture context"}],
            allow_partial=True, on_failure=on_failure,
        )

    assert {(d.kind, d.http_status) for d in observations if d.stage == "candidate"} == {
        ("timeout", None), ("http", 429),
    }
    on_failure.assert_not_called()


@pytest.mark.parametrize(
    "failure", [ValueError("index unavailable"), RuntimeError("index offline")],
)
def test_partial_first_round_propagates_retrieval_infrastructure_failure(failure):
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc", types=[TypeCount(type=QuestionType.single, count=1)],
    )
    on_failure = Mock()
    with pytest.raises(type(failure)) as caught:
        question_gen.generate_questions(
            params, "fake.pdf", retrieve_fn=Mock(side_effect=failure),
            allow_partial=True, on_failure=on_failure,
        )
    assert caught.value is failure
    on_failure.assert_not_called()


def test_partial_single_group_without_callback_propagates_refill_failure():
    params = GenerateParams(
        kb_id="fake-bank", doc_id="fake-doc", types=[TypeCount(type=QuestionType.blank, count=1)],
    )
    with pytest.raises(ValueError, match="无结果"):
        question_gen.generate_questions(
            params, "fake.pdf", retrieve_fn=lambda _: [], allow_partial=True,
        )


def test_high_pressure_planning_budget_and_scoped_fallback(monkeypatch):
    requests = []

    def plan(*args, **kwargs):
        requests.append(kwargs)
        return {"points": ["分部积分", "分部积分"]}

    monkeypatch.setattr(sdk_runtime, "run_json_agent", plan)
    points = question_gen._plan_points("定积分", "填空题", "高", 25, [], None)
    assert requests[0]["max_output_tokens"] == question_gen.HIGH_PRESSURE_PLAN_TOKENS
    assert len(points) == 25 and len(set(points)) == 25
    assert all("定积分" in point for point in points[1:])


@pytest.mark.parametrize("repaired", [42, {"unexpected": "dictionary"}, None])
def test_draft_handles_non_list_repair_result(
    monkeypatch: pytest.MonkeyPatch, repaired: object,
) -> None:
    """数组内残损内容被修成标量或字典时，收尾不能直接切片该结果。"""
    output = '{"questions": [broken }'
    repair = Mock(return_value=repaired)
    monkeypatch.setattr(question_gen.json_repair, "loads", repair)
    monkeypatch.setattr(sdk_runtime, "run_agent", Mock(return_value=output))

    with pytest.raises(QuestionOutputError, match="未解析出任何题目对象"):
        _draft_questions("", [], budget=100, api_key=None)

    repair.assert_called_once()


@pytest.mark.parametrize("missing_field", ["stem"])
def test_draft_missing_required_field_reports_question_output_error(
    monkeypatch: pytest.MonkeyPatch, missing_field: str,
) -> None:
    """完整对象缺必填字段时立即阻断，报告字段名并保留原输出以供重试。

    answer/analysis 已改为可选（出题模型只命制题干，答案与解析由解题模型填充），
    缺失它们不再触发 QuestionOutputError。
    """
    question = _question("缺字段的题目")
    del question[missing_field]
    output = json.dumps({"questions": [question]}, ensure_ascii=False)
    monkeypatch.setattr(sdk_runtime, "run_agent", Mock(return_value=output))

    observations = []
    with llm.observe_diagnostics(lambda item, _: observations.append(item)), pytest.raises(
        QuestionOutputError,
    ) as caught:
        _draft_questions("", [], budget=100, api_key=None)
    diagnostic, = observations
    assert diagnostic.kind == "candidate_schema" and diagnostic.format_error == "schema_mismatch"
    assert diagnostic.response_fragment.startswith("{*:[{")
    assert set(diagnostic.response_fragment) <= set("*{}[]:,")
    assert "compute" not in diagnostic.model_dump_json()
    assert missing_field in caught.value.summary
    assert caught.value.raw_excerpt == output
