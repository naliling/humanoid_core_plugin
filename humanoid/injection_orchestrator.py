"""HP 注入编排：关系块、心智块与 PromptBuilder 事实块。

从 humanoid/core_instance.py 提取；HumanoidCoreInstance.build_injection 保留为转发入口。
只改变代码组织，不改变注入顺序、去重规则或提示词内容。
"""

from __future__ import annotations

from astrbot.api import logger

from .mind.events import LIVE_STATES
from .services import relationships


def _log_inject_failure(stage: str, exc: Exception, turn_id: str = "") -> None:
    logger.debug(
        f"[humanoid_life][inject:{stage}] {type(exc).__name__}: {exc}"
        f" turn={turn_id}"
    )


def build_injection(
    core,
    user_id: str,
    is_group: bool = False,
    text: str = "",
    user_name: str = "",
    char_name: str = "",
    memory_text: str = "",
    turn_id: str = "",
) -> str:
    """拼本次请求要追加的事实块。

    **不记互动**：时间间隔、情绪都在 `on_message` 里记过账，这里再记一次就会把
    「上一次说话」推到当前这一条上，间隔永远算不出来。
    但它并不是纯粹只读——`soma.advance()` 会把身体推进到此刻（身体本来就该随时间
    自己走），注意力的在意度也可能回写（只限**已有**记录的用户，见 `behavior.care`）。

    `memory_text` 由调用方（`main.inject_context`，异步）从记忆插件取好后传进来：
    这里是同步的，不能在热路径上 await。空串表示没装记忆插件或这次没取到，
    事实块照常拼，只是少那一句。
    """
    now = core.now_epoch()
    if core.config.soma_enabled:
        core.soma.advance(now)
    events = core.behavior.consume_relevant_events(user_id, now)
    # compute_agency 的基线来自 social_energy / energy，跟有没有事件无关；events 只是
    # 往上叠增量。原来包了一层 `if events:`，于是她一天里绝大多数时候算出来的 agency
    # 都是空的——而那恰恰是最该给模型的参考：精力足、社交意愿高的时候，模型不会知道
    # 「她现在其实挺想说点什么」，只能自己从身体读数猜。
    try:
        agency = core.behavior.compute_agency(
            events=events,
            social_energy=core.social.value,
            energy=core.energy.energy,
        )
    except Exception as exc:
        _log_inject_failure("agency", exc, turn_id)
        agency = {}
    # 注意力三轴：上心程度要看 TA 这句活本身，所以得把原文递进去。
    try:
        interest = core.behavior.interest_state(user_id, now, text=text, is_group=is_group)
    except Exception as exc:
        _log_inject_failure("interest", exc, turn_id)
        interest = {}
    # 人设不进这里：以前会摘「说话方式」的原句传下去，结果人设里写给作者看的示例
    # 对话原样进了每一轮聊天。AstrBot 已经把人设放进 system_prompt，不需要再搬一遍。
    result = core.prompt_builder.build(
        user_id, is_group, events=events, agency=agency, text=text,
        interest=interest,
        char_name=char_name or core.char_name(),
        user_name=user_name,
        memory_text=memory_text,
    )
    # v4.3.16：只注入采用过的关系理解；没有资料/记忆/明显情绪偏移时返回空串。
    try:
        rel_block = relationships.prompt_block(core._scope, user_id, now)
    except Exception as exc:
        _log_inject_failure("relationship", exc, turn_id)
        rel_block = ""
    # 心智投影：情绪短句 + 未表达事件 + 复读护栏。只给本轮变化，不重放静态事实。
    try:
        mind_block = core.mind.projection(
            user_id, is_group=is_group, now=now, turn_id=turn_id
        )
    except Exception as exc:
        _log_inject_failure("mind", exc, turn_id)
        mind_block = ""
    # v5.1.0：群黑话解释 + 表达偏好/回复避重（各自 fail-open）
    try:
        jargon_block = core.jargon.inject_block(text) if getattr(core, "jargon", None) else ""
    except Exception as exc:
        _log_inject_failure("jargon", exc, turn_id)
        jargon_block = ""
    try:
        style_block = core.style.inject_block(user_id, text) if getattr(core, "style", None) else ""
    except Exception as exc:
        _log_inject_failure("style", exc, turn_id)
        style_block = ""
    parts = [p for p in (rel_block, mind_block, jargon_block, style_block, result) if p]
    return "\n".join(parts)


def debug_last_injection(core, user_id: str, turn_id: str = "") -> str:
    """返回本次注入的单行摘要（只读，不推进身体/事件，不调用模型）。"""
    try:
        scope = getattr(core, "_scope", None)
        peek = getattr(scope, "peek_user", None)
        live_events = []
        if callable(peek):
            raw = peek(str(user_id or ""), "mind_events", None)
            if isinstance(raw, list):
                live_events = [
                    row for row in raw
                    if isinstance(row, dict)
                    and str(row.get("state") or "new") in LIVE_STATES
                ]
        emo_raw = peek(str(user_id or ""), "mind_emotion", None) if callable(peek) else None
        active_emo = 0
        if isinstance(emo_raw, dict):
            items = emo_raw.get("active")
            if isinstance(items, list):
                active_emo = len([i for i in items if isinstance(i, dict)])
        mind = getattr(core, "mind", None)
        mind_on = False
        enabled = getattr(mind, "enabled", None)
        if callable(enabled):
            try:
                mind_on = bool(enabled())
            except Exception:
                mind_on = False
    except Exception:
        return "轨道=未知 | 事件=- | 情绪=-"
    return (
        f"轨道=humanoid | turn_id={str(turn_id or '') or '-'} | "
        f"live事件={len(live_events)} | 活跃情绪={active_emo} | 心智={'开' if mind_on else '关'}"
    )


__all__ = ["build_injection", "debug_last_injection"]
