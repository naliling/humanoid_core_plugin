"""ASO → HP 主动表达桥接。

只读取 ASO 模拟事件上的既有 extra，不把内部状态伪装成用户消息，也不写会话历史。
"""

from __future__ import annotations

from typing import Any, Optional

ASO_SIM_EXTRA = "_aso_simulated"
ASO_SIM_META = "_aso_sim_meta"


def _extra(event: Any, name: str, default: Any = None) -> Any:
    getter = getattr(event, "get_extra", None)
    if not callable(getter):
        return default
    try:
        return getter(name, default)
    except TypeError:
        try:
            value = getter(name)
        except Exception:
            return default
        return default if value is None else value
    except Exception:
        return default


def expression_block(
    event: Any,
    mind: Any,
    user_id: str,
    *,
    is_group: bool = False,
    now: Optional[float] = None,
) -> str:
    """仅对 ASO 主动触发事件生成本轮表达参考；普通消息返回空串。"""
    if not _extra(event, ASO_SIM_EXTRA, False):
        return ""
    meta = _extra(event, ASO_SIM_META, {})
    if not isinstance(meta, dict) or not meta:
        return ""
    if mind is None or not user_id:
        return ""
    try:
        return mind.expression_context(
            user_id, is_group=is_group, now=now, aso_meta=meta
        )
    except Exception:
        return ""


__all__ = ["ASO_SIM_EXTRA", "ASO_SIM_META", "expression_block"]
