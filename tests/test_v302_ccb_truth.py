"""v3.0.2 / 4.2.0：注入只报她自己的身体与心思，不再替门槛做宣判。

旧版注入抄了一堆数值门槛，写好感的、写涨幅的、写「还差多少才到忍不住」的——
把「她能不能想」说成一条配置线。4.2.0 起：好感只决定这一场能走多深，亲近欲是
连续状态，门槛只留绝对线、精力、冷却这些真会挡住她的事。

测试盯三件事：

* 好感低或涨幅不够时，注入照常说她此刻想要，不许再写「关系还没到那一步」；
* `gate_gaps()` 与 `_values_hold()` 仍然同源（`_values_hold` 只看亲近欲绝对线）；
* 说「已经到了会自己想的程度」时，`ccb.evaluate()` 必须真放行。
"""

from __future__ import annotations

import unittest

from humanoid import ccb
from humanoid.config import HumanoidConfig
from humanoid.prompt_builder import PromptBuilder
from tests.test_v2287_ccb_presence import FEMALE, _core, _mood


def _conf(**raw) -> HumanoidConfig:
    data = {"timezone_city": "北京", "ccb": True}
    data.update(raw)
    return HumanoidConfig.from_raw(data)


def _desire(
    conf: HumanoidConfig,
    libido: float = 41.0,
    base_libido: float = 34.0,
    affection: float = 92.0,
    base_affection: float = 46.0,
    energy: float = 70.0,
    cooldown_left: float = 0.0,
) -> str:
    """只调这一句：`self` 在这条路径上没有用到，传 None 就够。"""
    return PromptBuilder._ccb_desire_presence(
        None,
        conf,
        libido,
        base_libido,
        affection=affection,
        base_affection=base_affection,
        energy=energy,
        cooldown_left=cooldown_left,
    )


def _evaluate(
    conf: HumanoidConfig,
    affection: float,
    base_affection: float,
    libido: float,
    base_libido: float,
    energy: float = 70.0,
):
    """和注入层同参数的 `evaluate()`：场景那一关按「模型说在亲近」算成立。"""
    return ccb.evaluate(
        enabled=True,
        is_group=False,
        persona_prompt=FEMALE,
        affection=affection,
        base_affection=base_affection,
        libido=libido,
        base_libido=base_libido,
        libido_min=getattr(conf, "ccb_libido_min", ccb.CCB_LIBIDO_MIN),
        libido_rise=getattr(conf, "ccb_libido_rise", ccb.CCB_LIBIDO_RISE),
        affection_min=getattr(conf, "ccb_affection_min", ccb.CCB_AFFECTION_MIN),
        affection_rise=getattr(conf, "ccb_affection_rise", ccb.CCB_AFFECTION_RISE),
        affection_deep=getattr(conf, "ccb_affection_deep", ccb.CCB_AFFECTION_DEEP),
        energy=energy,
        last_at=0.0,
        now=1_000_000.0,
        turns_today=0.0,
        intimacy_hint=True,
    )


CLAIM = "已经到了会自己想的程度"


class GateGapsAreTheSingleSource(unittest.TestCase):
    """面板 / 注入 / 状态机三处必须用同一份门槛，不再各抄一半。"""

    _KEYS = ("libido_gap", "libido_rise_gap", "affection_gap", "affection_rise_gap")

    def test_gate_gaps_agrees_with_values_hold(self):
        bad = []
        for aff in (0.0, 20.0, 35.0, 49.9, 50.0, 60.0, 74.9, 75.0, 92.0, 100.0):
            for drop in (-12.0, -4.0, 0.0, 3.0, 8.0):
                base_aff = max(0.0, aff + drop)
                for lib in (0.0, 20.0, 30.0, 37.9, 38.0, 41.0, 44.0, 49.0, 50.0):
                    for drop_lib in (-8.0, -4.0, 0.0, 2.0, 4.0):
                        base_lib = max(0.0, min(lib, lib + drop_lib))
                        gaps = ccb.gate_gaps(
                            affection=aff,
                            base_affection=base_aff,
                            libido=lib,
                            base_libido=base_lib,
                        )
                        hold = ccb._values_hold(
                            affection=aff,
                            base_affection=base_aff,
                            libido=lib,
                            base_libido=base_lib,
                        )
                        # 4.2.0：只有亲近欲绝对线还拦门；好感与两种涨幅只影响深度。
                        expect = gaps["libido_gap"] <= 0.0
                        if hold != expect:
                            bad.append((aff, base_aff, lib, base_lib, hold, gaps))
        self.assertEqual(bad, [], f"gate_gaps 与 _values_hold 走歪了：{bad[:3]}")

    def test_the_two_saturation_exceptions_survive(self):
        # 顶到量程 / 已进深入档：不再要求「这一阵还得涨」。
        self.assertTrue(ccb._values_hold(
            affection=80.0, base_affection=80.0, libido=50.0, base_libido=50.0))
        self.assertTrue(ccb._values_hold(
            affection=75.0, base_affection=75.0, libido=44.0, base_libido=40.0))
        gaps = ccb.gate_gaps(
            affection=35.0, base_affection=35.0, libido=41.0, base_libido=34.0)
        self.assertGreater(gaps["affection_gap"], 0.0)
        # 好感 35/35：涨幅要求照旧算满（没进深入档，不享受饱和例外）。
        self.assertGreater(gaps["affection_rise_gap"], 0.0)


class DesiredButNotYet(unittest.TestCase):
    """别的门槛没过时，这句只说「还没到，因为…」，不许说到了。"""

    def test_low_affection_still_says_she_is_wanting(self):
        # 好感 35/35 只说明这一场走不深，不说明她没那个心思。
        text = _desire(_conf(), affection=35.0, base_affection=35.0)
        self.assertNotIn(CLAIM, text, text)
        self.assertIn("她此刻的欲望：比平常想要", text)
        self.assertNotIn("关系还没到那一步", text)
        self.assertNotRegex(text, r"\d+/\d+")

    def test_low_energy_says_so(self):
        text = _desire(_conf(), energy=20.0)
        self.assertNotIn(CLAIM, text, text)
        self.assertIn("她累坏了", text, text)
        self.assertNotRegex(text, r"\d+/\d+")

    def test_cooldown_says_so(self):
        text = _desire(_conf(), cooldown_left=1500.0)
        self.assertNotIn(CLAIM, text, text)
        self.assertIn("刚收场不久", text, text)
        self.assertIn("还要等", text, text)

    def test_affection_rise_no_longer_appears(self):
        # 涨幅不再是闸，也不再是一句解释；身体与心思照说。
        text = _desire(_conf(), affection=52.0, base_affection=48.0)
        self.assertNotIn(CLAIM, text, text)
        self.assertNotIn("这份亲近还没攒够", text, text)
        self.assertIn("她此刻的欲望", text, text)

    def test_when_she_is_already_there_it_says_so(self):
        # 38/38：过了绝对线、也没有「比平常想要」的方向，只报结论。
        text = _desire(_conf(), libido=38.0, base_libido=38.0)
        self.assertIn("她此刻的欲望", text, text)
        self.assertNotRegex(text, r"\d+/\d+")
        self.assertIn(CLAIM, text, text)

    def test_below_baseline_keeps_the_plain_conclusion(self):
        text = _desire(_conf(), libido=22.0, base_libido=34.0)
        self.assertEqual(text, "她此刻没有那个心思，亲近的念头比平常还淡")


class ClaimImpliesTheSceneWouldOpen(unittest.TestCase):
    """说「忍不住」的那一档，`evaluate()` 必须真的返回放行。"""

    def test_no_false_claim_over_the_grid(self):
        conf = _conf()
        checked = 0
        for aff, base_aff in ((35.0, 35.0), (50.0, 44.0), (52.0, 48.0),
                              (60.0, 46.0), (74.0, 46.0), (75.0, 46.0), (92.0, 46.0)):
            for lib, base_lib in ((38.0, 34.0), (41.0, 34.0), (44.0, 40.0), (50.0, 50.0)):
                for energy in (20.0, 70.0):
                    text = _desire(
                        conf,
                        libido=lib,
                        base_libido=base_lib,
                        affection=aff,
                        base_affection=base_aff,
                        energy=energy,
                    )
                    if CLAIM not in text:
                        continue
                    checked += 1
                    self.assertIsNotNone(
                        _evaluate(conf, aff, base_aff, lib, base_lib, energy),
                        f"注入说她已经忍不住，evaluate 却挡住：{text}",
                    )
        self.assertGreater(checked, 0, "网格里一个「忍不住」都没出现，断言等于没跑")


class PresenceLineWiring(unittest.TestCase):
    """真链路：`build_injection` 取到的是档案里的好感 / 精力，不是写死的默认值。"""

    def test_the_injected_line_reads_her_own_mood(self):
        """v3.1.67：注入那句是她此刻的心思，不是「对这个人还没到那一步」。"""
        core = _core()
        _mood(core, affection=35.0, base_affection=35.0,
              libido=41.0, base_libido=34.0)
        text = core.build_injection("u1")
        self.assertIn("没有那个心思", text)
        self.assertNotIn("还没到那一步", text)
        self.assertNotRegex(text, r"\d+/\d+")
        self.assertNotIn(CLAIM, text)

    def test_with_deep_affection_it_reads_her_own_side(self):
        """v3.1.66：「已经到了会忍不住」这种门槛宣判退休；改写她自己的意愿与权限。"""
        core = _core()
        _mood(core)
        text = core.build_injection("u1")
        self.assertIn("我此刻的欲望：比平常想要", text)
        self.assertNotIn("我自己那侧", text, "不再把意愿读数写进注入")
        self.assertNotIn("意愿 0.", text)
        self.assertNotIn(CLAIM, text)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
