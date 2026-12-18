"""P1 体感层：把身体参数翻成感觉，并守住「不写读数 / 不写档位名 / 不写临床解剖名」。

4.3.2 起这一层只说发热、心跳、发软、走神这类感受，不写具体部位、体液与
行为描述；临床解剖名、读数、档位名与动作指令也不许出现——那些是面板、病历
与指令的语言，不是她在说话。

这里的用例分两类。**翻词表**：直接构造 `Sense` 打边界，不搭 core；**读路径**：
用真的 core 确认 `collect()` 纯读（不建档、不落盘），以及「拿不到就不说话」。
"""

from __future__ import annotations

import json
import re
import unittest

from humanoid import body_sense
from humanoid.config import HumanoidConfig

from .ccb_free_helpers import _core, _mood, _state

#: 临床读数与病历用语不许出现：她只会说自己的身体，不会说病历。
BANNED_CLINICAL = (
    "血压", "病历", "读数", "指标", "器官",
)
#: 她自己的感受载体（4.3.2 起）：至少要有身体/情绪落点，不能退回纯抽象。
HER_OWN_PARTS = ("身上", "心里", "腰", "腿", "呼吸", "心口")
#: 读数、百分比、cm 都不进注入：模型会把它们当绩效指标去解释。
BANNED_NUMBERS = re.compile(r"[0-9０-９]|cm|厘米")
#: 状态机的档位名（面板用）不许漏进感觉层。
BANNED_STAGES = ()


def _sense(**kw) -> body_sense.Sense:
    """一份默认「在场景里、关系已深、体力正常」的体感来源，按需覆盖。"""
    base = dict(
        now=1000.0, phase=2, stage=2.0, satisfy=50.0, pose=0, site=1,
        depth_cm=10.0, cap_cm=14.0, sensitivity=60.0, energy=70.0,
        rel_stage=2, activity_at=940.0, aftercare_until=0.0,
    )
    base.update(kw)
    return body_sense.Sense(**base)


class CycleLineTest(unittest.TestCase):
    def test_every_phase_is_reachable(self):
        core = _core()
        cfg = HumanoidConfig.from_raw({})
        by_phase = {}
        seen = {}
        for day in range(1, 29):
            core._scope.update_self(current_cycle_day=day)
            line = body_sense.cycle_line(core)
            self.assertTrue(line, f"第 {day} 天没有周期感觉")
            self.assertTrue(line.startswith("我"), "周期句必须自带主语「我」")
            seen.setdefault(line, []).append(day)
            by_phase.setdefault(cfg.cycle_phase_index(day), set()).add(line)
        # 8 个阶段各至少一句；跨多天的阶段按天轮换，所以候选句总数可以多于 8。
        self.assertEqual(len(by_phase), 8, f"8 个阶段应各有一句，实得 {sorted(by_phase)}")
        self.assertGreaterEqual(len(seen), 8)
        rotated = [p for p, lines in by_phase.items() if len(lines) > 1]
        self.assertTrue(rotated, "没有任何一个阶段按天换措辞：月经期会五天一字不变")

    def test_the_same_day_keeps_one_wording(self):
        """同一天里所有请求必须拿到同一句：一轮一个说法比重复更糟。"""
        core = _core()
        core._scope.update_self(current_cycle_day=10)
        self.assertEqual(
            body_sense.cycle_line(core), body_sense.cycle_line(core)
        )

    def test_disabled_cycle_says_nothing(self):
        core = _core(enable_cycle=False)
        core._scope.update_self(current_cycle_day=3)
        self.assertEqual(body_sense.cycle_line(core), "")

    def test_bad_cycle_day_says_nothing_instead_of_raising(self):
        core = _core()
        core._scope.update_self(current_cycle_day="不是数字")
        self.assertEqual(body_sense.cycle_line(core), "")

    def test_cycle_lines_never_use_the_third_person(self):
        core = _core()
        for day in range(1, 29):
            core._scope.update_self(current_cycle_day=day)
            self.assertNotIn("她", body_sense.cycle_line(core),
                             "周期句自带主语，不该等 to_first_person 去换")


