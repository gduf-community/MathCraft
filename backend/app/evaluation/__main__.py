"""Run DeepEval against a local, approved MathCraft dataset."""

import argparse
import json
from collections.abc import Sequence
from hashlib import sha256
from pathlib import Path

from pydantic import ValidationError

from app.evaluation.deepeval_judge import DeepEvalJudge
from app.evaluation.schema import EvaluationDataset
from app.evaluation.scoring import evaluate, report_has_errors


def main(argv: Sequence[str] | None = None) -> int:
    """Validate inputs before loading the optional SDK and write a local JSON report."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--judge", required=True, help="explicit OpenAI judge model name")
    args = parser.parse_args(argv)
    judge_model = args.judge.strip()
    if not judge_model:
        parser.error("--judge must specify a model")
    if args.dataset.resolve() == args.output.resolve():
        parser.error("--output must differ from --dataset")
    try:
        dataset_bytes = args.dataset.read_bytes()
        dataset = EvaluationDataset.model_validate_json(dataset_bytes)
    except OSError:
        parser.error("unable to read dataset")
    except ValidationError as exc:
        parser.error(f"invalid or unapproved evaluation dataset ({exc.error_count()} errors)")
    try:
        judge = DeepEvalJudge(judge_model)
    except ModuleNotFoundError as exc:
        if exc.name == "deepeval":
            parser.error("DeepEval is unavailable; run from backend with uv run --extra eval")
        parser.error("DeepEval is installed with a missing dependency")
    except ValueError:
        parser.error("the specified judge model is unsupported")
    try:
        with args.output.open("x", encoding="utf-8") as output:
            report = evaluate(dataset, judge, judge_model)
            report["dataset"] = {
                "version": dataset.version, "sha256": sha256(dataset_bytes).hexdigest(),
            }
            json.dump(report, output, indent=2, ensure_ascii=False, allow_nan=False)
            output.write("\n")
    except OSError:
        parser.error("unable to create output report (the path must be writable and unused)")
    return 1 if report_has_errors(report) else 0


if __name__ == "__main__":
    raise SystemExit(main())
