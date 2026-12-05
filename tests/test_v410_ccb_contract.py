"""v4.1.0：ccb（亲密功能）的开关与门槛要能被社交层看见。

报告的原话是「ccb 门槛写死且与 ASC 割裂」。核实之后，门槛其实一直是配置项
（ccb_libido_min / ccb_libido_rise / ccb_affection_min / ccb_affection_rise /
ccb_affection_deep），真正缺的是**出口**：社交层读不到它们，只能猜。这个文件钉住
新加的那条出口，以及两处「漏了就不报错」的接线：

* 契约里的 ccb 块（enabled + 五个门槛 + scene_idle_minutes + in_scene 口径）；
* capabilities 里有 ccb，且 tests/test_v2290_command_audit.py 逐条比对；
* refresh_contract 的比较键里有 ccb——漏了它，旧 state 会一直 return previous，
  新块永远写不进去，而且什么都不报；
* 情绪衰减真的挂在维护循环里（decay_all 此前只有定义、没有任何周期调用）。
"""

from __future__ import annotations

import inspect
import unittest
from types import SimpleNamespace

from humanoid import core_instance
from humanoid.link import CONTRACT_CAPABILITIES, _ccb_block, build_contract

from .test_v2280_contract import make_core


class CCBBlockTest(unittest.TestCase):
    def test_defaults_when_config_is_thin(self):
        block = _ccb_block(SimpleNamespace())
        self.assertFalse(block["enabled"], "没有 ccb 键就是没开，不能默认开")
        self.assertEqual(block["libido_min"], 38.0)
        self.assertEqual(block["libido_rise"], 4.0)
        self.assertEqual(block["affection_min"], 50.0)
        self.assertEqual(block["affection_rise"], 8.0)
        self.assertEqual(block["affection_deep"], 75.0)
        self.assertEqual(block["scene_idle_minutes"], 360)
        self.assertIn("ccb_stage", block["in_scene_hint"])

    def test_thresholds_follow_the_config(self):
        cfg = SimpleNamespace(
            ccb=True,
            ccb_libido_min=32.0,
            ccb_libido_rise=6.0,
            ccb_affection_min=34.0,
            ccb_affection_rise=10.0,
            ccb_affection_deep=80.0,
        )
        block = _ccb_block(cfg)
        self.assertTrue(block["enabled"])
        self.assertEqual(block["libido_min"], 32.0)
        self.assertEqual(block["libido_rise"], 6.0)
        self.assertEqual(block["affection_min"], 34.0)
        self.assertEqual(block["affection_rise"], 10.0)
        self.assertEqual(block["affection_deep"], 80.0)

    def test_dirty_numbers_fall_back(self):
        cfg = SimpleNamespace(ccb="yes", ccb_libido_min="abc", ccb_affection_min=None)
        block = _ccb_block(cfg)
        self.assertTrue(block["enabled"], "字符串 'yes' 也是开")
        self.assertEqual(block["libido_min"], 38.0)
        self.assertEqual(block["affection_min"], 50.0)


class ContractCCBTest(unittest.TestCase):
    def test_capability_is_declared(self):
        self.assertIn("ccb", CONTRACT_CAPABILITIES)

    def test_contract_carries_the_block(self):
        contract = build_contract(make_core())
        self.assertIn("ccb", contract)
        self.assertIn("enabled", contract["ccb"])


class WiringTest(unittest.TestCase):
    def test_refresh_contract_compares_ccb(self):
        src = inspect.getsource(core_instance.HumanoidCoreInstance.refresh_contract)
        self.assertIn('"ccb"', src, "比较键漏了 ccb，新块永远写不进去且不报错")

    def test_mood_decay_runs_in_maintenance_loop(self):
        src = inspect.getsource(core_instance.HumanoidCoreInstance._maintenance_loop)
        self.assertIn("decay_all", src, "情绪衰减没有任何周期调用，会一直冻在上次读到的值")


if __name__ == "__main__":
    unittest.main()
