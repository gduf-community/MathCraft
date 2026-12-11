"""Verify a candidate using its bound stem and ordered options in the local worker."""

from collections.abc import Callable

from app.services.generation_cancellation import check_cancellation
from app.services.question_symbolic import SymbolicResult, solve_symbolic, verify_symbolic


def solve_candidate_symbolically(
    stem: str, kind: str, cancel_check: Callable[[], None] | None = None,
    *, options: tuple[str, ...] = (),
) -> SymbolicResult:
    """Solve the stem and check the supplied options against the exact answer."""
    solved = solve_symbolic(stem, kind, cancel_check)
    if solved.status == "solved" and options:
        solved = verify_symbolic(solved, solved.answer, options, cancel_check)
    check_cancellation(cancel_check)
    return solved
