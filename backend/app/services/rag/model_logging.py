"""Keep raw SDK and transport diagnostics inside the current model call private."""
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cache

_model_call = ContextVar("mathcraft_private_model_logs", default=False)


def _outside_model_call(_record: logging.LogRecord) -> bool:
    return not _model_call.get()


@cache
def _install_filters() -> None:
    # Logger filters apply at the emitter, even for handlers installed by SDK verbose mode.
    for name in (
        "openai", "openai.agents", "openai._base_client", "openai._response",
        "openai._legacy_response", "openai.lib.parsing", "httpx", "httpcore.connection",
        "httpcore.http11", "httpcore.http2", "httpcore.proxy", "httpcore.socks",
    ):
        logging.getLogger(name).addFilter(_outside_model_call)


@contextmanager
def private_model_logs() -> Iterator[None]:
    """Use application metadata events for model diagnostics while preserving other HTTP logs."""
    _install_filters()
    token = _model_call.set(True)
    try:
        yield
    finally:
        _model_call.reset(token)
