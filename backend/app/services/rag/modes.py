"""对话模式与旧客户端使用的模式值。"""

MODES = ("generate", "creative", "qa", "data")
DEFAULT_MODE = "generate"
MODE_LABELS = {"generate": "出题", "qa": "知识答疑", "data": "数据管理"}


def product_mode(mode: str) -> str:
    """历史创新命题与快速出题共用同一产品模式，协议仍接受两个值。"""
    return DEFAULT_MODE if mode == "creative" else mode


def mode_label(mode: str) -> str:
    """返回用户可见的模式名称。"""
    return MODE_LABELS.get(product_mode(mode), mode)
