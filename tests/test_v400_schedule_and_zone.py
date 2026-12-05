"""v4.0.0：诊断要能回答「这个时区是谁定的」，契约要能回答「这份日程能不能当由头」。

钉住四件事：

* `Clock.city_source` 与 `Clock.city` 同一套判定顺序（角色覆盖 → 插件配置 → 系统时区），
  并在 `zone_state()` 里一起导出——诊断只看得到 ZoneState，两个答案必须是同一次判定；
* 诊断页多一行「时区来源」，三种来源各说各的修法，老构造点（没有 source 的
  ZoneState）按城市名反推而不是留空；
* `contract["schedule"]` 是新加的只读块（source / quality / quality_total / reliable），
  `reliable` 的判据保守：模型现排 + 这次没兜底 + 累计兜底没过半；
* 能力清单里的 schedule 真的有一块（`tests/test_v2290_command_audit.py` 逐条比对路径）。
"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from humanoid import diagnostics
from humanoid.clock import (
    DEFAULT_CITY_PLACEHOLDER,
    ZONE_SOURCE_CONFIG,
    ZONE_SOURCE_ROLE,
    ZONE_SOURCE_SYSTEM,
    Clock,
    ZoneState,
    zone_source_label,
)
from humanoid.config import HumanoidConfig
from humanoid.link import CONTRACT_CAPABILITIES, _schedule_block, build_contract

from .test_v2280_contract import make_core

MOMENT = datetime(2026, 1, 1, 12, 0, tzinfo=timezone(timedelta(hours=8)))


class ZoneSourceTest(unittest.TestCase):
    """来源与城市必须是同一次判定：两处各算一遍就会出现「城市是东京、来源是配置」。"""

    def test_config_city(self):
        cfg = HumanoidConfig(timezone_city="Asia/Shanghai")
        clock = Clock(lambda: cfg)
        self.assertEqual(clock.city, "Asia/Shanghai")
        self.assertEqual(clock.city_source, ZONE_SOURCE_CONFIG)
        self.assertEqual(clock.zone_state().source, ZONE_SOURCE_CONFIG)

    def test_placeholder_is_system(self):
        cfg = HumanoidConfig(timezone_city=DEFAULT_CITY_PLACEHOLDER)
        clock = Clock(lambda: cfg)
        self.assertEqual(clock.city_source, ZONE_SOURCE_SYSTEM)

    def test_role_override_wins(self):
        cfg = HumanoidConfig(timezone_city="Asia/Shanghai")
        clock = Clock(lambda: cfg, city_provider=lambda: "Tokyo")
        self.assertEqual(clock.city, "Tokyo")
        self.assertEqual(clock.city_source, ZONE_SOURCE_ROLE)

    def test_empty_override_falls_back_to_config(self):
        cfg = HumanoidConfig(timezone_city="Asia/Shanghai")
        clock = Clock(lambda: cfg, city_provider=lambda: "   ")
        self.assertEqual(clock.city_source, ZONE_SOURCE_CONFIG)

    def test_broken_provider_does_not_raise(self):
        cfg = HumanoidConfig(timezone_city="Asia/Shanghai")
        def boom() -> str:
            raise RuntimeError("scope 坏了")
        clock = Clock(lambda: cfg, city_provider=boom)
        self.assertEqual(clock.city_source, ZONE_SOURCE_CONFIG)

    def test_labels(self):
        for source in (ZONE_SOURCE_ROLE, ZONE_SOURCE_CONFIG, ZONE_SOURCE_SYSTEM):
            self.assertTrue(zone_source_label(source))
        self.assertEqual(zone_source_label(""), "")
        self.assertEqual(zone_source_label("who-knows"), "")


class DiagnosticsZoneSourceLineTest(unittest.TestCase):
    """诊断页要一眼看出「我填了城市，为什么还是机器时间」。"""

    def _text(self, cfg, zone) -> str:
        return "\n".join(diagnostics._timezone_lines(cfg, zone, MOMENT))

    @staticmethod
    def _zone(city: str, zone_name: str, source: str) -> ZoneState:
        return ZoneState(city=city, zone_name=zone_name, offset_minutes=480, note="", source=source)

    def test_system_source_explains_how_to_fix(self):
        text = self._text(
            HumanoidConfig(),
            self._zone(DEFAULT_CITY_PLACEHOLDER, "", ZONE_SOURCE_SYSTEM),
        )
        self.assertIn("时区来源：系统时区（还没定城市）", text)
        self.assertIn("填 timezone_city", text)

    def test_role_source_says_it_only_affects_this_role(self):
        text = self._text(
            HumanoidConfig(timezone_city="Asia/Shanghai"),
            self._zone("Tokyo", "Asia/Tokyo", ZONE_SOURCE_ROLE),
        )
        self.assertIn("时区来源：角色单独设的城市（tz_city_override）", text)
        self.assertIn("只影响这个角色", text)

    def test_config_source_is_named(self):
        text = self._text(
            HumanoidConfig(timezone_city="Asia/Shanghai"),
            self._zone("Asia/Shanghai", "Asia/Shanghai", ZONE_SOURCE_CONFIG),
        )
        self.assertIn("时区来源：插件配置 timezone_city", text)

    def test_legacy_zone_without_source_is_inferred(self):
        # 老构造点（外部拼的 ZoneState / 旧测试桩）没有 source：按城市名反推，别空着，
        # 更不要一律当「配置」——占位符其实就是「没定城市」。
        legacy = ZoneState(city=DEFAULT_CITY_PLACEHOLDER, zone_name="", offset_minutes=0, note="")
        self.assertIn("时区来源：系统时区", self._text(HumanoidConfig(), legacy))
        legacy2 = ZoneState(city="Asia/Shanghai", zone_name="Asia/Shanghai", offset_minutes=480, note="")
        self.assertIn("时区来源：插件配置 timezone_city", self._text(HumanoidConfig(), legacy2))


class ScheduleBlockTest(unittest.TestCase):
    """契约里的日程成色：只读、归一化、判据保守。"""

    def test_model_scheduled_clean_run_is_reliable(self):
        block = _schedule_block(
            {"source": "llm", "source_text": "大模型现排", "generated_at": "2026-01-01 07:00"},
            {"repeat": 0, "invented": 1},
            {"repeat": 2, "rewrite": 3},
        )
        self.assertEqual(block["source"], "llm")
        self.assertEqual(block["quality"], {"repeat": 0, "invented": 1})
        self.assertEqual(block["quality_total"], {"repeat": 2, "rewrite": 3})
        self.assertTrue(block["reliable"])

    def test_template_fallback_is_not_reliable(self):
        block = _schedule_block({"source": "template"}, {}, {})
        self.assertFalse(block["reliable"])

    def test_fallback_this_run_kills_reliability(self):
        block = _schedule_block({"source": "llm"}, {"fallback": 1}, {})
        self.assertFalse(block["reliable"])

    def test_majority_fallback_in_total_kills_reliability(self):
        self.assertFalse(
            _schedule_block({"source": "llm"}, {}, {"fallback": 6, "repeat": 4})["reliable"]
        )
        self.assertTrue(
            _schedule_block({"source": "llm"}, {}, {"fallback": 2, "repeat": 8})["reliable"]
        )

    def test_dirty_counters_do_not_crash(self):
        block = _schedule_block(
            None,
            {"repeat": "3", "invented": None, "rewrite": True},
            {"fallback": "x", "content": 2},
        )
        self.assertEqual(block["source"], "")
        self.assertEqual(block["quality"], {})
        # 字符串 / None / bool 都不该进计数（bool 是 int 的子类，必须单独挡）。
        self.assertNotIn("invented", block["quality"])
        self.assertNotIn("rewrite", block["quality"])
        self.assertEqual(block["quality_total"], {"content": 2})

        self.assertFalse(block["reliable"])

    def test_empty_status_keeps_the_shape(self):
        block = _schedule_block({}, {}, {})
        self.assertEqual(
            set(block),
            {"source", "source_text", "generated_at", "last_error", "quality", "quality_total", "reliable"},
        )
        self.assertFalse(block["reliable"])


class ContractScheduleTest(unittest.TestCase):
    def test_contract_has_the_block(self):
        contract = build_contract(make_core())
        self.assertIn("schedule", CONTRACT_CAPABILITIES)
        block = contract["schedule"]
        self.assertIn("source", block)
        self.assertIn("reliable", block)
        self.assertIsInstance(block["quality"], dict)


if __name__ == "__main__":
    unittest.main()