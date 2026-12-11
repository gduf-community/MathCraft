"""pytest 公共夹具：临时 SQLite + 进程内隔离 Redis，外部模型全部打桩。"""
# ruff: noqa: E402 -- 必须先设置隔离环境与假凭据，再导入应用。
import itertools
import json
import os
import re
import sys
import socket
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 必须在导入 app 之前设置环境变量（settings 在模块导入时实例化）
TEST_ROOT = Path(tempfile.mkdtemp(prefix="mathcraft_test_"))
os.environ["DATABASE_URL"] = f"sqlite:///{(TEST_ROOT / 'test.db').as_posix()}?check_same_thread=false"
os.environ["REDIS_URL"] = "redis://127.0.0.1:1/15"
os.environ["APP_ENV"] = "test"
os.environ["AUTH_JWT_SECRET"] = "test-only-jwt-secret-not-for-production-0123456789"
os.environ["AUTH_CODE_SECRET"] = "test-only-code-secret-not-for-production-0123456789"
os.environ["CHROMA_DIR"] = str(TEST_ROOT / "chroma")
os.environ["UPLOAD_DIR"] = str(TEST_ROOT / "uploads")
os.environ["CHAT_ATTACHMENT_DIR"] = str(TEST_ROOT / "chat_attachments")
os.environ["OCR_DIR"] = str(TEST_ROOT / "ocr")
os.environ["AVATAR_DIR"] = str(TEST_ROOT / "avatars")
os.environ["DEEPSEEK_API_KEY"] = ""
# 用例固定回 DeepSeek 官方默认模型与地址，不受部署环境变量影响
os.environ["DEEPSEEK_MODEL"] = "deepseek-flash"
os.environ["DEEPSEEK_BASE_URL"] = "https://api.deepseek.com"
os.environ["CORS_ORIGINS"] = "http://127.0.0.1:5173"

# 测试从不读取个人 local_secrets.py；外部凭据固定为空。
_test_secrets = ModuleType("app.local_secrets")
_test_secrets.SILICONFLOW_API_KEY = ""
_test_secrets.MINERU_DEFAULT_TOKEN = "fake-mineru-token-for-isolated-tests-only"
sys.modules["app.local_secrets"] = _test_secrets

# 在 Settings 类首次实例化前排除 dotenv/file-secret 来源及继承的个人环境值。
# 只接收上方显式设置的测试变量；构造参数仍可供配置单元测试使用。
from pydantic_settings import BaseSettings

_TEST_ENV_KEYS = {
    "database_url", "redis_url", "app_env", "auth_jwt_secret", "auth_code_secret",
    "chroma_dir", "upload_dir", "chat_attachment_dir", "ocr_dir", "avatar_dir",
    "deepseek_api_key", "cors_origins",
}
_original_sources = BaseSettings.settings_customise_sources.__func__


def _test_settings_sources(cls, settings_cls, init_settings, env_settings,
                           dotenv_settings, file_secret_settings):
    if settings_cls.__module__ == "app.config":
        env_settings.env_vars = {
            key: value for key, value in env_settings.env_vars.items() if key in _TEST_ENV_KEYS
        }
        return init_settings, env_settings
    return _original_sources(cls, settings_cls, init_settings, env_settings,
                             dotenv_settings, file_secret_settings)


# DotEnvSettingsSource 会在 sources 选择前读取文件，因此同时禁止其读取入口。
from pydantic_settings.sources import DotEnvSettingsSource

DotEnvSettingsSource._read_env_files = lambda self: {}
BaseSettings.settings_customise_sources = classmethod(_test_settings_sources)

import fakeredis
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.db import Base, FTS_CREATE_SQL, SessionLocal, engine
from app.main import app as fastapi_app
import app.models  # noqa: F401
from app.models import User, UserModelSetting
from app.models.base import new_id
from app.services.auth import hash_password
from app.services import cache, mineru
from app.services import question_review, question_symbolic
from app.services.rag import embeddings, llm, question_gen, rerank, sdk_runtime, slots
from sdk_model_support import FakeSdkModel, SdkCall


@pytest.fixture(autouse=True)
def _isolate_mineru_system_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mineru, "getproxies", lambda: {})


# ---------------- 外部模型打桩 ----------------

def fake_embed_texts(texts: list[str]) -> list[list[float]]:
    """确定性 1024 维向量，保证 Chroma 可正常检索且不访问网络。"""
    out = []
    for content in texts:
        vec = [0.0] * 1024
        vec[0] = 0.5
        for i, ch in enumerate(content[:128]):
            vec[(ord(ch) + i * 17) % 1024] += 1.0
        out.append(vec)
    return out


def fake_rerank(query: str, documents: list[str], top_n: int | None = None) -> list[dict]:
    qchars = set(query)
    scored = []
    for i, doc in enumerate(documents):
        score = len(qchars & set(doc)) / max(1, len(qchars))
        scored.append((i, score))
    scored.sort(key=lambda x: x[1], reverse=True)
    return [{"index": i, "score": s} for i, s in scored[: (top_n or len(documents))]]


_stem_seq = itertools.count(1)


def fake_question_chat_json(messages, api_key=None, retries=1, **kwargs) -> dict:
    prompt = messages[-1]["content"]
    m = re.search(r"必须严格为 ([a-z]+)", prompt)
    qtype = m.group(1) if m else "single"
    m2 = re.search(r"数量：(\d+)", prompt)
    count = int(m2.group(1)) if m2 else 1

    questions = []
    for _ in range(count):
        # 每次调用都换一个题干，单题拆批后多批并发才不会互相判重
        i = next(_stem_seq)
        base = {
            "type": qtype,
            "score": 5,
            "difficulty": "中",
            "stem": f"第{i}题：函数 $f(x)=x^{i + 2}$ 的导数是什么？",
            "options": [],
            "answer": f"${i + 2}x^{i + 1}$",
            "analysis": "由幂函数求导法则可得。",
            "knowledgePoint": "导数",
        }
        if qtype in ("single", "multiple"):
            base["options"] = [
                {"label": "A", "text": "$x$"},
                {"label": "B", "text": "$2x$"},
                {"label": "C", "text": "$3x^2$"},
                {"label": "D", "text": "$0$"},
            ]
            base["answer"] = "A" if qtype == "single" else "AB"
        elif qtype == "judge":
            base["options"] = [{"label": "A", "text": "正确"}, {"label": "B", "text": "错误"}]
            base["answer"] = "A"
        questions.append(base)
    return {"questions": questions}


def fake_question_chat_stream(messages, api_key=None, max_tokens=None,
                              thinking_off=False, temperature=0.7, **kwargs):
    """出题走流式滚动解析；假服务按 24 字符分片输出同款 JSON。"""
    payload = fake_question_chat_json(messages)
    text = json.dumps(payload, ensure_ascii=False)
    for i in range(0, len(text), 24):
        yield text[i:i + 24]


def fake_slot_chat_json(messages, api_key=None, retries=1, **kwargs) -> dict:
    return {
        "types": [{"type": "single", "count": 2}],
        "scope": "导数",
        "source_mode": "variant_data",
        "difficulty": "中",
        "mixed_difficulty": False,
    }


@pytest.fixture(autouse=True)
def prohibit_network(monkeypatch):
    """拒绝服务网络；仅允许 Windows asyncio 自身 socketpair 的本地管道。"""
    pair_context = threading.local()
    original_connect = socket.socket.connect
    original_pair = socket.socketpair

    def denied(*args, **kwargs):
        raise AssertionError("测试禁止真实网络连接；请注入假服务")

    def connect(instance, address):
        if getattr(pair_context, "active", False):
            return original_connect(instance, address)
        return denied()

    def socketpair(*args, **kwargs):
        pair_context.active = True
        try:
            return original_pair(*args, **kwargs)
        finally:
            pair_context.active = False

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket, "socketpair", socketpair)


def fake_llm_chat_json(messages, api_key=None, retries=1, max_tokens=None,
                       thinking_off=False, thinking=None, **kwargs) -> dict:
    """JSON 调用桩：解题分两步，求解只给答案，讲解给解析与干扰项。"""
    system = (messages or [{}])[0].get("content", "") if messages else ""
    user = messages[-1].get("content", "") if messages else ""
    if system.startswith("判断候选题是否由指定原题改编"):
        payload = json.loads(user)
        original = payload["original"]["stem"]
        candidate = payload["candidate"]["stem"]
        power = r"f\(x\)\s*=\s*x\^\{?(\d+)"
        old_power = re.search(power, original)
        new_power = re.search(power, candidate)
        return {"is_variant": bool(
            payload["requested_transformation"].startswith("variant_data")
            and "导数" in original and "导数" in candidate
            and old_power and new_power and old_power[1] != new_power[1]
        )}
    if system.startswith("你负责数学题终稿检查修复"):
        return {"passed": True, "evidence": "已核对测试题终稿。"}
    if system.startswith("你是数学审题人"):
        return {"passed": True, "evidence": "已核对测试题的条件与所求。"}
    if system.startswith("独立求解学生看到的最终数学题"):
        payload = json.loads(user)
        options = payload["options"]
        answer = payload["toolAnswer"] or "$18$"
        if payload["type"] in {"single", "multiple", "judge"}:
            if not options:
                texts = ["正确", "错误"] if payload["type"] == "judge" else [
                    "$18$", "$-18$", "$81$", "$8.1$",
                ]
                options = [{"label": label, "text": text} for label, text in zip("ABCD", texts)]
            answer = "AB" if payload["type"] == "multiple" else "A"
        return {"status": "solved", "answer": answer, "options": options,
                "evidence": "按测试题条件求解。", "analysis": "关键步骤：按题设列式得到结论。"}
    m = re.search(r"【题型】(\S+?题)", user)
    qtype_cn = m.group(1) if m else "单选题"
    if "数学解题专家" in system:
        if qtype_cn == "多选题":
            return {"answer": ["$18$", "$-18$"], "confidence": "high"}
        if qtype_cn == "判断题":
            return {"answer": "正确", "confidence": "high"}
        return {"answer": "$18$", "confidence": "high"}
    if "数学阅卷讲评老师" in system:
        if qtype_cn == "单选题":
            return {"analysis": "关键步骤：列式求解得 $18$。",
                    "distractors": ["$-18$", "$81$", "$8.1$"], "confidence": "high"}
        if qtype_cn == "多选题":
            return {"analysis": "关键步骤：逐项判断。",
                    "distractors": ["$81$", "$8.1$"], "confidence": "high"}
        return {"analysis": "关键步骤：按定义判断成立。", "confidence": "high"}
    return {}


@pytest.fixture
def symbolic_result_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """Allow worker startup on loaded CI hosts in tests of exact results."""
    monkeypatch.setattr(question_symbolic, "_TIMEOUT_SECONDS", 45.0)


@pytest.fixture(autouse=True)
def sdk_model(monkeypatch) -> FakeSdkModel:
    """替换模型工厂，保留 SDK Runner、工具校验和工具执行。"""
    model = FakeSdkModel()

    def generation_reply(call: SdkCall) -> str:
        messages = call.messages()
        if "高等数学教材的编写助手" in call.instructions:
            return llm.chat_text(
                messages, max_tokens=call.settings.max_tokens, thinking_off=True,
            )
        if "考研数学命题专家" in call.instructions:
            stream = llm.chat_stream(messages, max_tokens=call.settings.max_tokens, thinking_off=True)
            try:
                return "".join(stream)
            finally:
                close = getattr(stream, "close", None)
                if close is not None:
                    close()
        if "duplicate_index" in call.instructions or "判断候选题是否由指定原题改编" in call.instructions or (
            messages and "高等数学命题组长" in str(messages[0].get("content"))
        ):
            return json.dumps(llm.chat_json(
                messages, max_tokens=call.settings.max_tokens, thinking_off=True,
            ), ensure_ascii=False)
        return "你好。"

    model.reply_fallback = generation_reply
    monkeypatch.setattr(sdk_runtime, "open_model", model.open_model)
    return model


@pytest.fixture(autouse=True)
def fake_models(monkeypatch):
    monkeypatch.setattr(llm, "_platform_cache", None)
    monkeypatch.setattr(llm, "_platform_cached_at", 0.0)
    monkeypatch.setattr(embeddings, "embed_texts", fake_embed_texts)
    monkeypatch.setattr(embeddings, "embed_one", lambda t: fake_embed_texts([t])[0])
    monkeypatch.setattr(rerank, "rerank", fake_rerank)
    monkeypatch.setattr(llm, "chat_text", lambda *a, **k: "假设段落：导数的定义与求导法则。")
    monkeypatch.setattr(llm, "chat_json", fake_llm_chat_json)

    def review_json(messages, api_key=None, **options):
        if messages and messages[0].get("content") == question_review.BLIND_DIFFICULTY_PROMPT:
            return {"tier": "低", "evidence": "测试题可直接按定义求解。"}
        if (options.get("temperature") != 0.2 or messages and messages[0]["content"].startswith(
            ("你是数学审题人", "你负责数学题终稿检查修复"),
        )):
            return llm.chat_json(messages, api_key=api_key, **options)
        from app.services import latex_utils

        chat_options = {
            "temperature": 0.2, "max_tokens": options.get("max_tokens"),
            "thinking_off": True, "response_format": {"type": "json_object"},
        }
        if options.get("cancel_check") is not None:
            chat_options["cancel_check"] = options["cancel_check"]
        text = llm.chat_text(messages, api_key=api_key, **chat_options)
        if text.strip().startswith("```"):
            text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text.strip())
        return json.loads(latex_utils.escape_bare_commands_in_json(text))

    monkeypatch.setattr(question_review, "_review_json", review_json)
    monkeypatch.setattr(llm, "chat_stream", fake_question_chat_stream)
    monkeypatch.setattr(slots, "chat_json", fake_slot_chat_json)
    yield


# ---------------- 数据库与账号 ----------------

def _reset_database() -> None:
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS document_chunks_fts"))
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        conn.execute(text(FTS_CREATE_SQL))


def _seed_users() -> None:
    db = SessionLocal()
    try:
        for account, role, name, user_no in [
            ("teacher", "teacher", "张老师", "TK20240001"),
            ("student", "student", "小明", "ST20250001"),
        ]:
            user = User(
                id=new_id("u"),
                account=account,
                password_hash=hash_password("123123"),
                role=role,
                identity="教师" if role == "teacher" else "学生",
                display_name=name,
                user_no=user_no,
                email=f"{account}@example.test",
                email_normalized=f"{account}@example.test",
                email_verified=True,
                email_verified_at=datetime.now(timezone.utc),
                school="广东金融学院",
                status="active",
            )
            db.add(user)
            db.flush()
            db.add(UserModelSetting(user_id=user.id))
        db.commit()
    finally:
        db.close()


@pytest.fixture(autouse=True)
def fake_auth_verification():
    """在 HTTP 依赖边界替换 Turnstile，测试不访问外部验证服务。"""
    from app.services.auth_delivery import get_turnstile_verifier

    class Verifier:
        def verify(self, token: str, action: str, remote_ip: str) -> None:
            if token != "test-turnstile-token":
                from app.errors import AppError
                raise AppError("TURNSTILE_FAILED", "测试人机验证失败", 403)

    fastapi_app.dependency_overrides[get_turnstile_verifier] = lambda: Verifier()
    yield
    fastapi_app.dependency_overrides.pop(get_turnstile_verifier, None)


@pytest.fixture(autouse=True)
def isolated_redis(monkeypatch):
    """每个测试使用独立内存 Redis，绝不连接或清空本机实例。"""
    instance = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(cache, "get_redis", lambda: instance)
    yield instance
    instance.close()


@pytest.fixture()
def client():
    _reset_database()
    _seed_users()
    with TestClient(fastapi_app) as c:
        yield c


@pytest.fixture()
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def auth(client):
    def _login(account: str, role: str, password: str = "123123") -> dict:
        resp = client.post("/api/auth/login/account", json={
            "account": account, "password": password,
            "turnstile_token": "test-turnstile-token",
        })
        assert resp.status_code == 200, resp.text
        return {"Authorization": f"Bearer {resp.json()['access_token']}"}

    return _login


@pytest.fixture()
def teacher(auth):
    return auth("teacher", "teacher")


@pytest.fixture()
def student(auth):
    return auth("student", "student")


# ---------------- 常用辅助 ----------------

def create_bank(client, headers, name="测试题库") -> dict:
    resp = client.post("/api/banks", json={"name": name}, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


def upload_markdown(client, headers, bank_id: str, name="notes.md") -> dict:
    content = """# 导数与微分

## 导数的定义

函数 $f(x)$ 在点 $x_0$ 处的导数定义为差商的极限。导数刻画函数在该点的瞬时变化率。

## 求导法则

幂函数求导法则：$(x^n)' = n x^{n-1}$。乘积法则与商法则用于复合结构的求导。

## 隐函数求导

方程两边同时对 $x$ 求导，再解出 $y'$。这是隐函数求导的基本方法。

## 应用

导数可用于判断单调性、求极值与最值，也可用于近似计算。
"""
    resp = client.post(
        f"/api/banks/{bank_id}/documents",
        files={"file": (name, content.encode("utf-8"), "text/markdown")},
        headers=headers,
    )
    assert resp.status_code == 202, resp.text
    return resp.json()


def make_questions(db, user_id: str, specs: list[tuple[str, str, int]]) -> list[str]:
    """直接插入题目，返回题目 id 列表。specs: [(type, answer, score)]。"""
    import json

    from app.models import GenerationBatch, Question
    from app.models.base import new_id

    batch = GenerationBatch(
        id=new_id("batch"),
        user_id=user_id,
        bank_id="bank_test",
        document_id="doc_test",
        mode="parametric",
        params_json="{}",
        question_count=len(specs),
        status="done",
    )
    db.add(batch)
    db.flush()
    ids = []
    for i, (qtype, answer, score) in enumerate(specs):
        options = []
        if qtype in ("single", "multiple"):
            options = [
                {"label": "A", "text": "选项 A"},
                {"label": "B", "text": "选项 B"},
                {"label": "C", "text": "选项 C"},
                {"label": "D", "text": "选项 D"},
            ]
        elif qtype == "judge":
            options = [{"label": "A", "text": "正确"}, {"label": "B", "text": "错误"}]
        q = Question(
            id=new_id("q"),
            batch_id=batch.id,
            bank_id="bank_test",
            document_id="doc_test",
            type=qtype,
            score=score,
            difficulty="中",
            stem=f"测试题目 {i + 1}",
            options_json=json.dumps(options, ensure_ascii=False) if options else None,
            answer=answer,
            analysis="测试解析",
            knowledge_point="导数",
            source_mode="variant_data",
            created_by=user_id,
        )
        db.add(q)
        ids.append(q.id)
    db.commit()
    return ids
