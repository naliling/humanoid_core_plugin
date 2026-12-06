"""三个固定上下文段：她眼里的自己 / 正在推进的事 / 最近经历的。

为什么单独一个模块：三段的数据分别住在 self_model（她认下的认知）、goals（活跃目标）、
experience（流水）里，但它们在 prompt 里的**装配规则是同一套**——每段 ≤200 token、
三段合计 ≤600 token、超了按整条丢、丢过就留一句「（更多略）」。规则要是分别写在三个
store 里，就会变成三份迟早互相漂移的实现（v13 那次「她→我」改口的口径统一就是先例）。

三条硬约束：

1. **不许抛异常**。`render_blocks` 逐段 try/except：任何一段取不到数据或炸了，只丢那
   一段，绝不让「拼 prompt」这条路把整轮回复带崩。上层 `Core.prompt_blocks` 外面还有
   一层 try/except，两层都只是 debug 日志，不惊动用户。
2. **不许新依赖**。token 用本模块的 `estimate_tokens` 估算（汉字≈1、其余 4 字符≈1），
   与 prompt_builder 里那个 3.5 字符一口径的函数**不是同一个**：那个是给整块注入用的
   旧口径，这里是本任务规定的口径，各自有单测，不要互相改。
3. **不许句中断句**。超预算按**整条**丢，模型看到的每一句都是完整的；宁可这一轮少说
   一句，也不要「她今天早上在超…」这种半句。

三段都只读、都不落历史。唯一会写盘的是「自我认知」那段的冷却时间戳
（`last_shown_at`，与 `SelfModel.render_block` 同一个字段、同一个目的：别每轮都念同一句）。
"""

from __future__ import annotations

import math
import re
import time
from typing import Any, List, Optional, Sequence, Tuple

from .experience import KIND_PLANNED, KINDS_REAL

LOG_PREFIX = "[prompt_blocks]"

#: 单段预算（token）。三段各自封顶，互不挪用。
BLOCK_MAX_TOKENS = 200
#: 三段合计预算（token）。
TOTAL_MAX_TOKENS = 600

#: 被预算截掉条目时的标记。整段只留一句，不解释「为什么略」——那是调试信息，不是给模型看的话。
MORE_MARK = "（更多略）"

#: 三段抬头。都是第一人称：注入正文最终由 `to_first_person` 统一改口，
#: 但这里直接写「我」更省事——抬头不在引号里，改口函数只兜底正文。
SELF_MARK = "〔我眼里的自己〕"
GOAL_MARK = "〔我正在推进的事〕"
EPISODE_MARK = "〔我最近经历的〕"

#: 每段最多取几条（不是 token 上限，是条目数上限：三段都只该是「一句带过」）。
MAX_SELF_LINES = 3
MAX_GOAL_LINES = 3
MAX_EPISODE_LINES = 3

#: 派生目标的保鲜期：超过 72 小时的「打算」不再算她正在推进的事。
GOAL_PLAN_TTL_SECONDS = 72 * 3600

_CJK_RE = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]"
)
_SPACE_RE = re.compile(r"\s+")
#: 句尾这些去掉：拼进「我在X，推进到 Y%」里，标题自己的句号会把句子切断两次。
_TAIL_CHARS = "。．.；;，,、 \t"


def estimate_tokens(text: str) -> int:
    """估算一段文本的 token 数：一个汉字算 1，其余字符 4 个算 1。

    为什么不用 tiktoken：插件要上架、要能在没有分词器的机器上跑，多一个二进制依赖
    就是多一类装不上的用户。为什么这个口径是「汉字 1 / 其余 4」而不是更细的：中文
    对话里 token 消耗几乎全由汉字决定，剩下的标点、英文、数字按 4 字符 1 token 是
    偏保守的估法——**宁可高估**：高估只是少说一句，低估会顶爆上下文。

    与 `prompt_builder.estimate_tokens`（汉字 1 + 其余 3.5）刻意不同：那个函数服务
    整块注入的旧预算，改它会牵动全部注入行为；这里是本模块自己的口径，有独立单测。
    """
    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    return int(math.ceil(cjk + (len(text) - cjk) / 4.0))


def _text(raw: Any, limit: int = 120) -> str:
    """压成一行：空白归一、去掉句尾标点、长度封顶。空串就是「这条不要」。"""
    value = _SPACE_RE.sub(" ", str(raw or "")).strip()
    value = value.strip(_TAIL_CHARS)
    return value[:limit]


def _first_person(text: str) -> str:
    """「她……」改成「我……」。

    复用 prompt_builder 的出口改口函数（引号内不替换），失败就原样返回——这里宁可
    留着第三人称，也不要因为改口炸掉整段。
    """
    value = str(text or "")
    if not value:
        return ""
    try:
        from .prompt_builder import to_first_person

        return to_first_person(value)
    except Exception:  # noqa: BLE001 - 改口失败不影响这一段能不能用
        return value


def _cfg(core: Any, name: str, default: Any) -> Any:
    """读 core.config 上的开关；config 可能是 dataclass，也可能是 dict（测试里常是后者）。"""
    cfg = getattr(core, "config", None)
    if cfg is None:
        return default
    if isinstance(cfg, dict):
        return cfg.get(name, default)
    return getattr(cfg, name, default)


def _at(rec: Any) -> float:
    """一条经历的时间戳；坏数据按 0 排到最后，绝不因为一行脏数据整段取不到。"""
    try:
        return float((rec or {}).get("at") or 0.0)
    except (AttributeError, TypeError, ValueError):
        return 0.0


def _now(core: Any) -> float:
    fn = getattr(core, "now_epoch", None)
    if callable(fn):
        try:
            return float(fn())
        except Exception:  # noqa: BLE001 - 时间取不到就用系统时间，不阻断
            pass
    return time.time()


def _debug(core: Any, message: str) -> None:
    """失败只留 debug：这三段是「锦上添花」，坏了不该在用户侧报警。"""
    log = getattr(core, "_log", None)
    fn = getattr(log, "debug", None)
    if callable(fn):
        try:
            fn(message)
        except Exception:  # noqa: BLE001 - 日志自己坏了也不许往上抛
            pass


def _join(mark: str, body: Sequence[str], truncated: bool) -> str:
    lines = [mark]
    lines.extend(body)
    if truncated:
        lines.append(MORE_MARK)
    return "\n".join(lines)


def _render(mark: str, items: Sequence[str], budget: int) -> Tuple[str, int]:
    """按整条丢弃把 items 压到 budget 内；返回（整段文本, 真正留下的条目数）。

    丢弃顺序：从**最后一条**往前丢。条目是按重要性排好序传进来的（自我认知按最久没
    出现优先、目标按活跃优先、近事按时间倒序），所以「后面的」本来就该先让位。
    一条都放不下就返回空串——整段不输出，而不是输出一个只剩抬头的空壳。
    """
    body: List[str] = [str(i).strip() for i in items if _text(i)]
    if not body:
        return "", 0
    truncated = False
    while body and estimate_tokens(_join(mark, body, truncated)) > budget:
        body.pop()
        truncated = True
    if not body:
        return "", 0
    if truncated and estimate_tokens(_join(mark, body, True)) > budget:
        # 连「（更多略）」都塞不下：那句标记就不加了，预算优先。
        truncated = False
    return _join(mark, body, truncated), len(body)


def _char_name(core: Any) -> str:
    """她叫什么。取不到就给空串——空串不会拼出「我是」这种半句。"""
    value = getattr(core, "char_name", None)
    try:
        name = value() if callable(value) else value
    except Exception:  # noqa: BLE001 - 名字取不到不该拖垮这一整段
        return ""
    return _text(name, 20)


# ── 段一：她眼里的自己 ──
def self_block(core: Any, user_id: str, *, text: str = "") -> str:
    """身份 + 她**认下的**对自己的看法（最多 3 条，最久没出现过的先说）。

    候选（candidate）条目**不进这里**：那是 self_model 一开始就定下的规矩——没攒够
    证据的自我描述进上下文，等于让模型替她定人格。这里只读 `model.stable()`。
    """
    items: List[str] = []
    name = _char_name(core)
    has_identity = bool(name)
    if has_identity:
        items.append(f"我是{name}")

    store = getattr(core, "self_store", None)
    chosen: List[Any] = []
    model = None
    if store is not None:
        model = store.model()
        stable = [
            e for e in (model.stable() or [])
            if _text(getattr(e, "statement", ""), 120)
        ]
        # 轮换：最久没被注入过的那条先说。全部都是 0（从没说过）时保持原顺序。
        stable.sort(key=lambda e: float(getattr(e, "last_shown_at", 0.0) or 0.0))
        chosen = stable[:MAX_SELF_LINES]
        for entry in chosen:
            items.append(_first_person(_text(getattr(entry, "statement", ""), 100)))

    if not items:
        return ""
    block, kept = _render(SELF_MARK, items, BLOCK_MAX_TOKENS)
    if not block:
        return ""
    # 只给**真的进了上下文**的那几条打冷却戳：被预算丢掉的不算「说过」。
    shown = max(0, kept - (1 if has_identity else 0))
    if shown and chosen and store is not None and model is not None:
        now = _now(core)
        for entry in chosen[:shown]:
            try:
                entry.last_shown_at = now
            except Exception:  # noqa: BLE001 - 冻结的条目就算了，不影响注入
                pass
        try:
            store.save(model)
        except Exception as exc:  # noqa: BLE001 - 冷却戳没落盘只是下次可能重复一句
            _debug(core, f"{LOG_PREFIX} 自我认知冷却戳落盘失败: {exc}")
    return block


# ── 段二：她正在推进的事 ──
def _goal_line(goal: Any) -> str:
    title = _text(getattr(goal, "title", ""), 40)
    if not title:
        return ""
    parts = [f"我最近在{title}"]
    try:
        progress = int(float(getattr(goal, "progress", 0) or 0))
    except (TypeError, ValueError):
        progress = 0
    if 0 < progress <= 100:
        parts.append(f"推进到 {progress}%")
    next_step = _text(getattr(goal, "next_step", ""), 40)
    if next_step:
        parts.append(f"下一步：{next_step}")
    obstacle = _text(getattr(goal, "obstacles", ""), 40)
    if obstacle:
        parts.append(f"卡在{obstacle}")
    return "，".join(parts)


def _goal_items(core: Any) -> List[str]:
    """活跃目标（goals 存储）。读不到就给空列表，交给 planned 派生兜底。"""
    store = getattr(core, "goals_store", None)
    if store is None:
        return []
    goals = list(store.book().active() or [])
    if not goals:
        return []
    goals.sort(
        key=lambda g: (float(getattr(g, "priority", 0) or 0),
                       float(getattr(g, "updated_at", 0) or 0)),
        reverse=True,
    )
    out: List[str] = []
    for goal in goals[:MAX_GOAL_LINES]:
        line = _goal_line(goal)
        if line:
            out.append(line)
    return out


def _planned_items(core: Any, user_id: str, now: float) -> List[str]:
    """没有正式目标时，从 experience 里「只是打算」的条目派生（72 小时内）。

    纯读派生：不建新存储、不改 state 格式。planned 属于 KINDS_UNREAL（不是「发生过」），
    所以这里只拿来当「她想做什么」，不当作已完成的事实。
    """
    store = getattr(core, "experience_store", None)
    if store is None:
        return []
    rows = store.read(
        limit=MAX_GOAL_LINES * 4,
        kinds=[KIND_PLANNED],
        who=user_id or None,
        since=now - GOAL_PLAN_TTL_SECONDS,
    )
    # 不依赖 store 的返回顺序（read 的倒序假设建立在「写侧按时间正序追加」上），
    # 自己按时间排一遍：最近的打算先占位。
    rows.sort(key=_at, reverse=True)
    out: List[str] = []
    for rec in rows:
        what = _text(rec.get("what"), 60)
        if not what:
            continue
        line = _first_person(what)
        if line and not line.startswith("我"):
            line = f"我打算{line}"
        if line:
            out.append(line)
        if len(out) >= MAX_GOAL_LINES:
            break
    return out


def goals_block(core: Any, user_id: str, *, text: str = "") -> str:
    """她当前在推进的事：优先 goals 里的活跃目标，没有才退到 experience 的「打算」。"""
    now = _now(core)
    items = _goal_items(core)
    if not items:
        items = _planned_items(core, user_id, now)
    if not items:
        return ""
    block, _kept = _render(GOAL_MARK, items, BLOCK_MAX_TOKENS)
    return block


# ── 段三：近事 ──
def episode_block(core: Any, user_id: str, *, text: str = "") -> str:
    """最近经历过的事（experience 里**真的发生过**的条目，时间倒序最多 3 条）。

    只读 KINDS_REAL：planned/hypothesis/generated 不是经历，混进来会让模型把「她猜过」
    说成「她经历过」。who 给当前用户 → 别人的私事不会串进来（read 的 who 语义）。
    """
    store = getattr(core, "experience_store", None)
    if store is None:
        return ""
    rows = store.read(
        limit=MAX_EPISODE_LINES * 4,
        kinds=list(KINDS_REAL),
        who=user_id or None,
        real_only=True,
    )
    rows.sort(key=_at, reverse=True)
    items: List[str] = []
    for rec in rows:
        what = _text(rec.get("what"), 80)
        if not what:
            continue
        when = _text(rec.get("when_text"), 20)
        line = _first_person(what)
        items.append(f"{when} {line}" if when else line)
        if len(items) >= MAX_EPISODE_LINES:
            break
    if not items:
        return ""
    block, _kept = _render(EPISODE_MARK, items, BLOCK_MAX_TOKENS)
    return block


def render_blocks(core: Any, user_id: str, *, text: str = "") -> str:
    """三段拼成一段（段间空一行）；总开关关掉、或三段全空就返回空串。

    顺序：自我 → 目标 → 近事。从「她是谁」到「她在做什么」再到「刚发生了什么」，
    是由稳到变的顺序；模型读到的最后一句是最近发生的事，跟当下这轮对话接得上。
    """
    if not _cfg(core, "prompt_blocks_enabled", True):
        return ""
    blocks: List[str] = []
    for name, fn in (
        ("self", self_block),
        ("goals", goals_block),
        ("episode", episode_block),
    ):
        try:
            block = fn(core, user_id, text=text)
        except Exception as exc:  # noqa: BLE001 - 一段炸了只丢这一段
            _debug(core, f"{LOG_PREFIX} {name} 段取数失败，整段跳过: {exc}")
            continue
        block = str(block or "").strip()
        if block:
            blocks.append(block)
    while blocks and estimate_tokens("\n\n".join(blocks)) > TOTAL_MAX_TOKENS:
        # 总分超了就从最后一段（近事）整段丢：每段已各自 ≤200，丢一段必然回到 600 以内。
        blocks.pop()
    return "\n\n".join(blocks)


__all__ = [
    "BLOCK_MAX_TOKENS", "TOTAL_MAX_TOKENS", "MORE_MARK",
    "SELF_MARK", "GOAL_MARK", "EPISODE_MARK",
    "MAX_SELF_LINES", "MAX_GOAL_LINES", "MAX_EPISODE_LINES",
    "GOAL_PLAN_TTL_SECONDS", "estimate_tokens",
    "self_block", "goals_block", "episode_block", "render_blocks",
]
