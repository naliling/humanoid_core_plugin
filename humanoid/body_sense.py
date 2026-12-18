"""身体感觉：生理周期当前阶段的一句日常体感。

只翻词，不改任何数值：周期的数值调制在各自原来的地方算，这里只负责让模型
知道「今天身上是什么感觉」。阶段名不出现，模型读到的是感受而不是分类。
"""

from __future__ import annotations

from typing import Any

_CYCLE_FEELING_SETS = (
    (
        "我这两天小腹坠着，腰也酸，人有点发懒",
        "我这会儿小腹一阵阵地坠，腰发沉，坐着都不太想动",
        "我身上没什么力气，小腹隐隐地抽着，腰也直不太起来",
    ),
    (
        "我这两天身子轻快起来了，心情也比前几天松",
        "我这两天缓过来了，身上不那么沉，心里也松快",
        "我这几天人渐渐回血，走路都比前几天轻",
    ),
    (
        "我这几天人挺有精神，皮肤也顺眼",
        "我这两天精神头不错，皮肤也透着点亮",
        "我这几天脑子转得快，人也显得好看些",
    ),
    (
        "我这几天心里特别软，容易被人一句好话打动",
        "我这两天总想有人陪着，心思也比平时活",
        "我这两天体温高一点，靠得近了会心跳快",
    ),
    (
        "我这两天身上最热，靠得近了会心跳快一点",
        "我这两天体温高一点，一侧小腹隐隐地疼",
        "我这两天身上燥，靠太近会有点心慌",
    ),
    (
        "我这两天胸口有点闷，脾气比平时短",
        "我这几天心里发闷，一点小事就容易烦",
        "我这两天身上发紧，说话比平时冲一点",
    ),
    (
        "我这几天人有点沉，总想吃东西，也容易累",
        "我这两天总犯馋，走两步就觉得累",
        "我这几天身上沉，胃口比平时大，睡也不太够",
    ),
    (
        "我这两天情绪起落大，小腹又开始隐隐地坠",
        "我这几天心里忽上忽下，小腹又开始坠了",
        "我这两天容易烦躁，身上也提前有了那种坠感",
    ),
)

# 每个阶段的第一句。面板/契约/旧断言仍按这一份读，措辞不变。
_CYCLE_FEELINGS = tuple(choices[0] for choices in _CYCLE_FEELING_SETS)


def cycle_line(core: Any) -> str:
    """生理周期当前阶段的一句感觉。关掉周期功能 / 读不到就返回空串。

    只翻词，不改任何数值：energy、libido 的调制仍在各自原来的地方算，
    这里只负责让模型知道「今天身上是什么感觉」。
    """
    cfg = getattr(core, "config", None)
    if not bool(getattr(cfg, "enable_cycle", False)):
        return ""
    scope = getattr(core, "_scope", None)
    if scope is None:
        return ""
    try:
        day = int(scope.get_self("current_cycle_day", 1) or 1)
    except Exception:
        return ""
    try:
        index = int(cfg.cycle_phase_index(day))
    except Exception:
        return ""
    if not (0 <= index < len(_CYCLE_FEELING_SETS)):
        return ""
    choices = _CYCLE_FEELING_SETS[index]
    # 按天轮换：同一天里所有请求拿到同一句（否则一轮一个说法，比重复更糟），
    # 换天换一句。阶段横跨好几天时，句子才不会连着五天一字不变。
    # 用 (day - 1) 而不是 day：周期第 10 天必须仍落在各阶段的第一句上——
    # 那是这套句子的原始措辞，注入快照与验收用例都以它为基准。
    return choices[(int(day) - 1) % len(choices)]
