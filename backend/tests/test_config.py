"""应用配置边界测试。"""

import pytest

from app.config import Settings


@pytest.mark.parametrize("value", [0, -1])
def test_agent_model_concurrency_must_be_positive(value: int) -> None:
    """模型调用并发上限为非正数时，配置应在启动阶段拒绝。"""
    with pytest.raises(ValueError, match="模型并发上限"):
        Settings(_env_file=None, app_env="test", agent_model_concurrency=value)
