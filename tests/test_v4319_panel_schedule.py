"""关系面板接口与日程结构/完整一天/窄窗口注入回归。"""

from __future__ import annotations

import unittest
import unittest.mock
from datetime import datetime
from types import SimpleNamespace

from humanoid.role_scope import RoleScope
from humanoid.services import relationships as rel
from humanoid.services.schedule import ScheduleService, free_structure_issues
from humanoid.prompt_builder import PromptBuilder


def _scope():
    return RoleScope({"roles": {}}, "role-1", mark_dirty=lambda: None)


class PanelRelationshipPayloadTest(unittest.TestCase):
    def test_panel_payload_lists_profile_memories_and_affect(self):
        scope = _scope()
        rel.set_profile_field(scope, "u1", "称呼", "小A")
        rel.add_memory(scope, "u1", "最近在准备面试", state="proposed")
        rel.remember_by_user(scope, "u1", "养了一只橘猫", now=100.0)
        rel.note_message(scope, "u1", "谢谢你，好开心", now=100.0)
        data = rel.panel_payload(scope, "u1", now=100.0)
        self.assertEqual(data["profile"]["default_nickname"], "小A")
        self.assertEqual(data["profile_labels"]["default_nickname"], "称呼")
        self.assertIn("affect", data)
        self.assertIn("label", data["affect"])
        texts = {m["text"]: m["status"] for m in data["memories"]}
        self.assertEqual(texts["最近在准备面试"], "proposed")
        self.assertEqual(texts["养了一只橘猫"], "adopted")
        self.assertEqual(len(data["profile"]), len(rel.PROFILE_FIELDS))

    def test_retracted_memory_disappears_from_panel(self):
        scope = _scope()
        row = rel.remember_by_user(scope, "u1", "明天要面试", now=100.0)
        self.assertTrue(rel.forget_memory(scope, "u1", row["id"][:6]))
        data = rel.panel_payload(scope, "u1", now=100.0)
        self.assertFalse(any(m["text"] == "明天要面试" for m in data["memories"]))

    def test_digit_only_id_prefix_is_not_treated_as_list_index(self):
        scope = _scope()
        with unittest.mock.patch.object(
            rel.uuid, "uuid4", return_value=SimpleNamespace(hex="123456abcdef")
        ):
            row = rel.remember_by_user(scope, "u1", "明天要面试", now=100.0)
        self.assertTrue(rel.forget_memory(scope, "u1", row["id"][:6]))
        data = rel.panel_payload(scope, "u1", now=100.0)
        self.assertFalse(any(m["text"] == "明天要面试" for m in data["memories"]))


class FreeStructureTest(unittest.TestCase):
    def _cfg(self):
        return SimpleNamespace(schedule_follow_night_window=True, night_start_hour=23, night_end_hour=7)

    def _slot(self, start="09:00", end="10:00", event="去超市买菜", **extra):
        row = {"start": start, "end": end, "event": event}
        row.update(extra)
        return row

    def test_good_slot_has_no_structure_issue(self):
        self.assertEqual(free_structure_issues(self._slot(), 540, [], None, self._cfg()), [])

    def test_bad_time_short_gap_sleep_and_repeat(self):
        cfg = self._cfg()
        self.assertIn("structure_time", free_structure_issues(self._slot("12:00", "11:00"), 540, [], None, cfg))
        self.assertIn("structure_short", free_structure_issues(self._slot("09:00", "09:10"), 540, [], None, cfg))
        prev = {"start": "07:00", "end": "08:00", "event": "吃早饭"}
        self.assertIn("structure_gap", free_structure_issues(self._slot("10:00", "11:00"), 540, [], prev, cfg))
        sl = self._slot("09:00", "15:00", "睡觉")
        self.assertIn("structure_sleep", free_structure_issues(sl, 540, [], None, cfg))
        history = [{"event": "去超市买菜"}, {"event": "去超市买菜"}]
        self.assertIn("structure_repeat", free_structure_issues(self._slot(), 540, history, None, cfg))


class FullDayViewTest(unittest.TestCase):
    def test_full_day_fills_gaps_and_clips_overlap(self):
        now = datetime(2026, 8, 22, 10, 30)
        clock = SimpleNamespace(today_str=lambda: "2026-08-22", now=lambda: now)
        scope = SimpleNamespace(get_self=lambda key, default=None: "2026-08-22" if key == "today_date" else default)
        rows = [
            {"start": "07:00", "end": "08:00", "event": "吃早饭", "location": "家"},
            {"start": "07:30", "end": "09:00", "event": "看书", "location": "书房"},
        ]
        stub = SimpleNamespace(
            _clock=clock,
            _scope=scope,
            _migrate_new_day=lambda today: None,
            _stored_slots=lambda: rows,
            _shown=lambda slot: True,
            _carry_slot=lambda: None,
        )
        out = ScheduleService.full_day_view(stub)
        self.assertEqual(out[0]["start"], "00:00")
        self.assertTrue(out[0]["gap"])
        self.assertEqual(out[-1]["end"], "24:00")
        self.assertTrue(out[-1]["gap"])
        merged = [x for x in out if not x["gap"]]
        self.assertEqual([m["event"] for m in merged], ["吃早饭", "看书"])
        self.assertEqual(merged[1]["start"], "08:00")
        self.assertTrue(any(x.get("now") for x in out))

    def test_structure_report_counts_gap_and_repeats(self):
        now = datetime(2026, 8, 22, 10, 30)
        clock = SimpleNamespace(today_str=lambda: "2026-08-22", now=lambda: now)
        scope = SimpleNamespace(get_self=lambda key, default=None: "2026-08-22" if key == "today_date" else default)
        entries = [
            {"start": "00:00", "end": "07:00", "event": "还没排", "gap": True},
            {"start": "07:00", "end": "08:00", "event": "吃早饭", "gap": False},
            {"start": "08:00", "end": "09:00", "event": "吃早饭", "gap": False},
        ]
        stub = SimpleNamespace(
            _clock=clock,
            _scope=scope,
            _migrate_new_day=lambda today: None,
            _stored_slots=lambda: [],
            _shown=lambda slot: True,
            _carry_slot=lambda: None,
        )
        stub.full_day_view = lambda: entries
        report = ScheduleService.structure_report(stub)
        self.assertTrue(report["available"])
        self.assertEqual(report["gap_minutes"], 420)
        self.assertIn("吃早饭", report["repeated"])
        self.assertTrue(any("空档" in line for line in report["issues"]))
        self.assertEqual(report["sleep_minutes"], 0)
        self.assertTrue(any("重复" in line for line in report["issues"]))


class NarrowWindowPromptTest(unittest.TestCase):
    def test_prompt_line_contains_rules_and_window(self):
        now = datetime(2026, 8, 22, 10, 30)
        slot = {"start": "10:00", "end": "11:00", "event": "整理书架", "location": "书房"}
        schedule = SimpleNamespace(
            current_slots=lambda: [slot],
            _today_plans=lambda: ["下午去取快递"],
        )
        fake = SimpleNamespace(
            _core=SimpleNamespace(
                schedule=schedule,
                clock=SimpleNamespace(now=lambda: now),
            )
        )
        line = PromptBuilder._schedule_window_line(fake)
        self.assertIn("整理书架", line)
        self.assertIn("下午去取快递", line)
        self.assertIn("不是指令", line)
        self.assertIn("不是完全空闲", line)
        self.assertIn("计划只是打算", line)
        self.assertIn("临时改写日程", line)


if __name__ == "__main__":
    unittest.main()
