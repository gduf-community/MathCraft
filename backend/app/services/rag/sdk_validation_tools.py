"""SDK tools for obtaining server-bound mathematical verification evidence."""

import asyncio
from collections.abc import Callable
from typing import TypedDict

from agents import function_tool

from app.services.generation_cancellation import check_cancellation
from app.services.question_symbolic import (
    SymbolicResult,
    SymbolicStatus,
    solve_symbolic,
    supports_symbolic_input,
    verify_symbolic,
)
from app.services.rag import llm, sdk_runtime


class _SymbolicEvidence(TypedDict):
    status: SymbolicStatus
    answer: str
    answer_matches: bool | None
    true_option_indices: tuple[int, ...] | None


def solve_with_symbolic_tool(
    stem: str, kind: str, api_key: str | None, cancel_check: Callable[[], None] | None = None,
    *, options: tuple[str, ...] = (),
) -> SymbolicResult:
    """Obtain exact evidence through the bound SDK tool, with a local correctness fallback."""
    check_cancellation(cancel_check)
    if not supports_symbolic_input(stem, kind):
        return SymbolicResult("unsupported")

    def solve() -> SymbolicResult:
        check_cancellation(cancel_check)
        solved = solve_symbolic(stem, kind, cancel_check)
        if solved.status == "solved" and options:
            return verify_symbolic(solved, solved.answer, options, cancel_check)
        return solved

    result: SymbolicResult | None = None

    @function_tool(failure_error_function=None)
    async def verify_question_symbolically() -> _SymbolicEvidence:
        """精确验算当前候选题的题干和本步骤绑定的有序选项。"""
        nonlocal result
        check_cancellation(cancel_check)
        result = await asyncio.to_thread(solve)
        check_cancellation(cancel_check)
        return {
            "status": result.status,
            "answer": result.answer,
            "answer_matches": result.answer_matches,
            "true_option_indices": result.true_option_indices,
        }

    name = verify_question_symbolically.name
    try:
        sdk_runtime.run_agent(
            "question_symbolic_verification",
            "调用指定工具取得当前候选题的符号验算结果。",
            "核验当前候选题。", api_key, [verify_question_symbolically],
            terminal_tools=[name], first_tool=name, max_output_tokens=240,
            cancel_check=cancel_check,
        )
    except llm.LLMError:
        check_cancellation(cancel_check)
    return result if result is not None else solve()
