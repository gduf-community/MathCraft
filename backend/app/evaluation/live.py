"""Run approved source documents through live MathCraft and optionally DeepEval."""

import argparse
import asyncio
import json
import os
import secrets
import sys
from collections.abc import Sequence
from hashlib import sha256
from pathlib import Path
from types import ModuleType
from urllib.parse import urlsplit

from alembic import command
from alembic.config import Config
from pydantic import ValidationError

import app
from app.evaluation.deepeval_judge import DeepEvalJudge
from app.evaluation.live_manifest import LiveManifest
from app.evaluation.run_summary import summarize_run, summarize_stages
from app.evaluation.schema import EvaluationCase, EvaluationDataset
from app.evaluation.scoring import evaluate
from app.schemas.rag_settings import ServiceFields

_BACKEND = Path(__file__).resolve().parents[2]
_DEFAULT_URLS = {
    "DEEPSEEK_BASE_URL": "https://api.deepseek.com",
    "SILICONFLOW_BASE_URL": "https://api.siliconflow.cn/v1",
}


def _provider_urls() -> dict[str, str]:
    urls = {}
    for name, default in _DEFAULT_URLS.items():
        override = f"MATHCRAFT_EVAL_{name}"
        value = os.environ.get(override, default)
        try:
            normalized = ServiceFields.service_url(value)
            parts = urlsplit(normalized)
            if (not value.isprintable() or "\\" in value or parts.netloc.endswith(":")
                    or parts.port == 0):
                raise ValueError
        except ValueError:
            raise ValueError(f"invalid evaluation service URL in {override}") from None
        urls[name] = normalized
    return urls


def _initialize(
    workspace: Path, provider_key: str, mineru_token: str, redis_url: str,
    provider_urls: dict[str, str],
) -> None:
    if "app.config" in sys.modules or "app.local_secrets" in sys.modules:
        raise RuntimeError("live evaluation requires a fresh Python process")
    workspace.mkdir()
    # Settings folds environment names to lowercase even on case-sensitive systems.
    for name in tuple(os.environ):
        if name.upper() in provider_urls:
            del os.environ[name]
    os.environ.update({
        **provider_urls,
        "APP_ENV": "test",
        "AUTH_JWT_SECRET": secrets.token_urlsafe(48),
        "DEV_ACCOUNTS_ENABLED": "false",
        "DATABASE_URL": f"sqlite:///{(workspace / 'eval.db').as_posix()}",
        "REDIS_URL": redis_url,
        "CHROMA_DIR": str(workspace / "chroma"),
        "UPLOAD_DIR": str(workspace / "uploads"),
        "CHAT_ATTACHMENT_DIR": str(workspace / "chat_attachments"),
        "OCR_DIR": str(workspace / "ocr"),
        "AVATAR_DIR": str(workspace / "avatars"),
        "DEEPSEEK_API_KEY": os.environ.get("DEEPSEEK_API_KEY", ""),
        "ANONYMIZED_TELEMETRY": "false",
    })
    local = ModuleType("app.local_secrets")
    setattr(local, "SILICONFLOW_API_KEY", provider_key)
    setattr(local, "MINERU_DEFAULT_TOKEN", mineru_token)
    sys.modules[local.__name__] = local
    setattr(app, "local_secrets", local)
    config = Config(str(_BACKEND / "alembic.ini"))
    config.set_main_option("script_location", str(_BACKEND / "alembic").replace("%", "%%"))
    command.upgrade(config, "head")


def _write(path: Path, payload: object) -> None:
    with path.open("x", encoding="utf-8") as out:
        json.dump(payload, out, ensure_ascii=False, allow_nan=False, indent=2)
        out.write("\n")


def _contains_errors(value: object) -> bool:
    if isinstance(value, dict):
        return value.get("status") == "error" or any(
            _contains_errors(item) for item in value.values()
        )
    if isinstance(value, list):
        return any(_contains_errors(item) for item in value)
    return False


def main(argv: Sequence[str] | None = None) -> int:
    """Validate the run before loading the isolated app and write local JSON artifacts."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    scoring = parser.add_mutually_exclusive_group(required=True)
    scoring.add_argument("--judge", help="explicit OpenAI judge model name")
    scoring.add_argument("--capture-only", action="store_true", help="compute local metrics only")
    args = parser.parse_args(argv)

    try:
        input_path = args.manifest.resolve()
        manifest_bytes = input_path.read_bytes()
        manifest = LiveManifest.model_validate_json(manifest_bytes)
        documents = {
            key: (input_path.parent / path).resolve() for key, path in manifest.documents.items()
        }
        if not all(path.is_file() for path in documents.values()):
            parser.error("a manifest document does not exist or is not a regular file")
        output = args.output_dir.resolve()
        if "%" in str(output):
            parser.error("the SQLite workspace path cannot contain %")
    except ValidationError as exc:
        parser.error(f"invalid manifest ({exc.error_count()} errors)")
    except OSError:
        parser.error("unable to read manifest or resolve input paths")

    try:
        provider_urls = _provider_urls()
    except ValueError as exc:
        parser.error(str(exc))
    provider_key = os.environ.get("MATHCRAFT_EVAL_SILICONFLOW_API_KEY", "").strip()
    redis_url = os.environ.get("MATHCRAFT_EVAL_REDIS_URL", "").strip()
    try:
        redis = urlsplit(redis_url)
        if redis.scheme not in ("redis", "rediss") or not redis.hostname:
            parser.error("set MATHCRAFT_EVAL_REDIS_URL to the evaluation Redis instance")
    except ValueError:
        parser.error("invalid evaluation Redis URL")
    if not provider_key:
        parser.error("set MATHCRAFT_EVAL_SILICONFLOW_API_KEY for embedding and reranking")
    if any(case.kind != "retrieval" for case in manifest.cases) and not os.environ.get(
        "DEEPSEEK_API_KEY", ""
    ).strip():
        parser.error("set DEEPSEEK_API_KEY for chat workloads")
    judge_model = (args.judge or "").strip()
    if not args.capture_only and (not judge_model or not os.environ.get("OPENAI_API_KEY", "").strip()):
        parser.error("specify a judge model and set OPENAI_API_KEY, or use --capture-only")
    if output.exists():
        parser.error("--output-dir must be a fresh directory")
    try:
        judge = DeepEvalJudge(judge_model) if judge_model else None
    except (ModuleNotFoundError, ValueError):
        parser.error("unable to initialize the judge; check the model and install the eval extra")
    try:
        output.mkdir(parents=True)
    except OSError:
        parser.error("unable to create --output-dir")

    captures: list[EvaluationCase] = []
    runs: list[dict[str, object]] = []
    fatal_code = None
    try:
        _initialize(
            output / "workspace", provider_key,
            os.environ.get("MATHCRAFT_EVAL_MINERU_TOKEN", "").strip(), redis_url, provider_urls,
        )
        from app.evaluation.live_app import replay

        with (output / "stages.jsonl").open("x", encoding="utf-8") as stages:
            asyncio.run(replay(manifest, documents, stages, captures, runs))
    except KeyboardInterrupt:
        fatal_code = "RUN_INTERRUPTED"
    except Exception as exc:
        fatal_code = "RUN_SETUP_OR_EXECUTION_ERROR"
        print(f"evaluation run stopped ({type(exc).__name__})", file=sys.stderr)

    report = None
    if captures:
        dataset = EvaluationDataset(version=1, cases=captures)
        data = (dataset.model_dump_json(indent=2) + "\n").encode()
        (output / "dataset.json").write_bytes(data)
        report = evaluate(dataset, judge, judge_model or None)
        report["dataset"] = {"version": 1, "sha256": sha256(data).hexdigest()}
        _write(output / "report.json", report)
    failed = bool(fatal_code or len(captures) != len(manifest.cases) or _contains_errors(report))
    summary = summarize_run(report, runs)
    summary["stages"] = summarize_stages(output / "stages.jsonl")
    summary.update(
        status="failed" if failed else "completed", fatal_code=fatal_code,
        manifest_sha256=sha256(manifest_bytes).hexdigest(),
        planned_cases=len(manifest.cases), judge=judge_model or None,
    )
    _write(output / "summary.json", summary)
    print(json.dumps({
        "status": summary["status"], "summary": str(output / "summary.json"),
    }, ensure_ascii=False))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
