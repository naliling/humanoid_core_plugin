"""v5.0.0 Stage 3：HP 事件按 turn 预留、提交与释放。"""

from __future__ import annotations

import re
import types
import unittest

from humanoid.mind.events import (
    ACTIVE,
    EXPRESSED,
    NEW,
    EventStore,
    RESERVATION_LEASE_SECONDS,
)
from humanoid.mind import aso_bridge
from humanoid.mind.runtime import MindRuntime
from humanoid import core_instance as core_instance_mod
from humanoid import injection_orchestrator as injection_orchestrator_mod


class _Cfg:
    mind_runtime_enabled = True


class _Scope:
    def __init__(self) -> None:
        self.users: dict = {}

    def peek_user(self, uid, key, default=None):
        return (self.users.get(uid) or {}).get(key, default)

    def set_user(self, uid, key, value):
        self.users.setdefault(uid, {})[key] = value


class _Core:
    def __init__(self) -> None:
        self.config = _Cfg()
        self._scope = _Scope()

    def now_epoch(self) -> float:
        return 1_000_000.0


class TurnReservationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.core = _Core()
        self.mind = MindRuntime(self.core)
        self.store = EventStore(self.core._scope)
        self.t0 = 1_000_000.0

    def _event(self, topic="news", text="TA 说下周要面试"):
        return self.store.add("u", "share", topic=topic, text=text, now=self.t0)

    def test_projection_reserves_without_expressing_and_is_idempotent(self):
        ev = self._event()
        first = self.mind.projection("u", now=self.t0, turn_id="t1")
        second = self.mind.projection("u", now=self.t0 + 1, turn_id="t1")
        self.assertIn("面试", first)
        self.assertEqual(first, second, "同一 turn 重复 build 不能重复/换事件")
        row = self.store._read("u", self.store.EVENTS_KEY)[0]
        self.assertEqual(row["state"], NEW, "构建提示词不等于表达")
        self.assertEqual(row["reserved_by"], "t1")
        self.assertGreater(row["reserved_until"], self.t0)

    def test_concurrent_turns_do_not_share_the_same_event(self):
        a = self._event("news", "TA 说下周要面试")
        b = self._event("rain", "TA 说今天下雨了")
        first = self.mind.projection("u", now=self.t0, turn_id="t1")
        second = self.mind.projection("u", now=self.t0 + 1, turn_id="t2")
        self.assertIn("面试", first)
        self.assertNotIn("面试", second)
        rows = {r["id"]: r for r in self.store._read("u", self.store.EVENTS_KEY)}
        self.assertEqual(rows[a["id"]]["reserved_by"], "t1")
        self.assertEqual(rows[b["id"]]["reserved_by"], "t2")

    def test_release_restores_event_for_later_turn(self):
        self._event()
        self.mind.projection("u", now=self.t0, turn_id="t1")
        self.mind.release_turn("u", "t1", self.t0 + 1)
        row = self.store._read("u", self.store.EVENTS_KEY)[0]
        self.assertEqual(row["reserved_by"], "")
        self.assertEqual(row["state"], NEW)
        again = self.mind.projection("u", now=self.t0 + 2, turn_id="t2")
        self.assertIn("面试", again)

    def test_lease_expiry_allows_another_turn_to_recover(self):
        ev = self._event()
        self.mind.projection("u", now=self.t0, turn_id="t1")
        rows = self.store._read("u", self.store.EVENTS_KEY)
        rows[0]["reserved_until"] = self.t0 - 1.0
        self.store._write("u", self.store.EVENTS_KEY, rows)
        again = self.mind.projection("u", now=self.t0 + 1, turn_id="t2")
        self.assertIn("面试", again)
        row = self.store._read("u", self.store.EVENTS_KEY)[0]
        self.assertEqual(row["reserved_by"], "t2")
        self.assertGreater(row["reserved_until"], self.t0 + 1)

    def test_related_outbound_expresses_only_matching_reserved_event(self):
        a = self._event("news", "TA 说下周要面试")
        b = self._event("rain", "TA 说今天下雨了")
        self.mind.projection("u", now=self.t0, turn_id="t1")
        self.store.reserve("u", "t1", self.t0, limit=2)
        self.mind.observe_outbound(
            "u", "下周要面试，加油", self.t0 + 1, turn_id="t1", commit=True
        )
        rows = {r["id"]: r for r in self.store._read("u", self.store.EVENTS_KEY)}
        self.assertEqual(rows[a["id"]]["state"], EXPRESSED)
        self.assertEqual(rows[b["id"]]["state"], NEW, "无关事件不能被一起消费")
        self.assertEqual(rows[b["id"]]["reserved_by"], "")
        self.assertTrue(self.store.recently_expressed("u", "news", self.t0 + 2))
        self.assertFalse(self.store.recently_expressed("u", "rain", self.t0 + 2))

    def test_unrelated_outbound_releases_without_expressing(self):
        ev = self._event()
        self.mind.projection("u", now=self.t0, turn_id="t1")
        self.mind.observe_outbound(
            "u", "今天天气不错", self.t0 + 1, turn_id="t1", commit=True
        )
        row = self.store._read("u", self.store.EVENTS_KEY)[0]
        self.assertEqual(row["state"], NEW)
        self.assertEqual(row["reserved_by"], "")
        again = self.mind.projection("u", now=self.t0 + 2, turn_id="t2")
        self.assertIn("面试", again)

    def test_outbound_without_turn_id_does_not_batch_express_active_events(self):
        self._event()
        self.mind.projection("u", now=self.t0, turn_id="t1")
        self.mind.observe_outbound("u", "下周要面试，加油", self.t0 + 1)
        row = self.store._read("u", self.store.EVENTS_KEY)[0]
        self.assertEqual(row["state"], NEW, "无 turn 关联不能把 ACTIVE 全部消费")
        self.assertEqual(row["reserved_by"], "t1")

    def test_old_event_without_reservation_fields_is_compatible(self):
        self.core._scope.users["u"] = {
            "mind_events": [
                {
                    "id": "old", "kind": "share", "topic": "old",
                    "text": "旧事件说要去海边", "state": NEW,
                    "ts": self.t0, "expires_at": self.t0 + 3600.0,
                    "presented_at": 0.0, "expressed_at": 0.0,
                    "importance": 0.5, "payload": {},
                }
            ]
        }
        text = self.mind.projection("u", now=self.t0, turn_id="t1")
        self.assertIn("海边", text)
        self.mind.observe_outbound(
            "u", "去海边吧", self.t0 + 1, turn_id="t1", commit=True
        )
        row = self.store._read("u", self.store.EVENTS_KEY)[0]
        self.assertEqual(row["state"], EXPRESSED)

    def test_legacy_active_event_is_reservable_and_commit_only_own_turn(self):
        self.core._scope.users["u"] = {
            "mind_events": [
                {
                    "id": "active", "kind": "share", "topic": "old",
                    "text": "旧事件说要去海边", "state": ACTIVE,
                    "ts": self.t0, "expires_at": self.t0 + 3600.0,
                    "presented_at": self.t0, "expressed_at": 0.0,
                    "importance": 0.5, "payload": {},
                }
            ]
        }
        text = self.mind.projection("u", now=self.t0, turn_id="t1")
        self.assertIn("海边", text)
        self.mind.observe_outbound(
            "u", "去海边吧", self.t0 + 1, turn_id="t1", commit=True
        )
        row = self.store._read("u", self.store.EVENTS_KEY)[0]
        self.assertEqual(row["state"], EXPRESSED)

    def test_reservation_lease_is_bounded(self):
        self.assertGreater(RESERVATION_LEASE_SECONDS, 0.0)
        self._event()
        self.mind.projection("u", now=self.t0, turn_id="t1")
        row = self.store._read("u", self.store.EVENTS_KEY)[0]
        self.assertAlmostEqual(
            row["reserved_until"] - row["reserved_at"],
            RESERVATION_LEASE_SECONDS,
            places=3,
        )


class ExpressionContextTest(unittest.TestCase):
    def setUp(self) -> None:
        self.core = _Core()
        self.t0 = 1_000_000.0
        self.core.prompt_builder = types.SimpleNamespace(config=self.core.config)
        self.core.mood = types.SimpleNamespace(
            readable=lambda *a, **k: True,
            profile=lambda uid: {
                "affection": 70.0,
                "turn_count": 20,
                "first_met": self.t0 - 30 * 86400.0,
            },
        )
        self.mind = MindRuntime(self.core)

    def test_context_uses_existing_emotion_relation_and_aso_meta(self):
        self.mind.emotions.feel("u", "焦虑", 0.5, cause="TA没回", now=self.t0)
        text = self.mind.expression_context(
            "u",
            now=self.t0,
            aso_meta={"summary": "TA 说下周要面试", "kind": "ask"},
        )
        self.assertIn("起念依据：TA 说下周要面试", text)
        self.assertIn("本轮沟通方向：提出一个有上下文的问题", text)
        self.assertIn("当前情绪底色：", text)
        self.assertIn("焦虑", text)
        self.assertIn("关系语气：", text)
        self.assertIn("声音参考：", text)
        self.assertIn("不要复述本块字段", text)
        self.assertIsNone(re.search(r"\d+\.\d+|%", text), "表达上下文不能泄露内部数值")

    def test_missing_aso_meta_does_not_fabricate_context(self):
        self.mind.emotions.feel("u", "焦虑", 0.5, cause="TA没回", now=self.t0)
        self.assertEqual(self.mind.expression_context("u", now=self.t0), "")
        self.assertEqual(
            self.mind.expression_context("u", now=self.t0, aso_meta={}), ""
        )

    def test_no_emotion_does_not_invent_one(self):
        text = self.mind.expression_context(
            "u", now=self.t0, aso_meta={"summary": "分享一件小事", "kind": "share"}
        )
        self.assertNotIn("当前情绪底色", text)
        self.assertIn("本轮沟通方向：分享一件自己的小事", text)


class AsoBridgeTest(unittest.TestCase):
    class _Event:
        def __init__(self, extras=None):
            self._extras = dict(extras or {})

        def get_extra(self, name, default=None):
            return self._extras.get(name, default)

    def test_only_aso_simulated_event_gets_expression_context(self):
        core = _Core()
        mind = MindRuntime(core)
        mind.emotions.feel("u", "期待", 0.5, cause="TA来了", now=1_000_000.0)
        normal = self._Event()
        self.assertEqual(
            aso_bridge.expression_block(normal, mind, "u", now=1_000_000.0), ""
        )
        aso = self._Event(
            {
                "_aso_simulated": True,
                "_aso_sim_meta": {
                    "summary": "想问问 TA 到家没有",
                    "kind": "care",
                },
            }
        )
        text = aso_bridge.expression_block(aso, mind, "u", now=1_000_000.0)
        self.assertIn("起念依据：想问问 TA 到家没有", text)
        self.assertIn("本轮沟通方向：表达关心", text)
        self.assertIn("期待", text)

    def test_simulated_flag_without_meta_does_not_inject(self):
        core = _Core()
        mind = MindRuntime(core)
        ev = self._Event({"_aso_simulated": True})
        self.assertEqual(
            aso_bridge.expression_block(ev, mind, "u", now=1_000_000.0), ""
        )


class InjectionFailureLogTest(unittest.TestCase):
    def test_build_injection_logs_all_failed_stages_and_degrades_empty(self):
        from unittest import mock

        class _Cfg:
            soma_enabled = False

        class _Behavior:
            def consume_relevant_events(self, user_id, now):
                return []

            def compute_agency(self, **kwargs):
                raise RuntimeError("agency boom")

            def interest_state(self, *args, **kwargs):
                raise RuntimeError("interest boom")

        class _Builder:
            def build(self, *args, **kwargs):
                return ""

        class _Mind:
            def projection(self, user_id, **kwargs):
                raise RuntimeError("mind boom")

        class _Social:
            value = 1.0

        class _Energy:
            energy = 50.0

        class _Core:
            config = _Cfg()
            _scope = object()
            behavior = _Behavior()
            prompt_builder = _Builder()
            mind = _Mind()
            social = _Social()
            energy = _Energy()

            def now_epoch(self):
                return 1_000_000.0

            def char_name(self):
                return "角色"

        with mock.patch.object(
            injection_orchestrator_mod.relationships,
            "prompt_block",
            side_effect=RuntimeError("rel boom"),
        ), self.assertLogs(level="DEBUG") as caught:
            block = injection_orchestrator_mod.build_injection(
                _Core(), "u1", turn_id="turn-x"
            )

        joined = "\n".join(caught.output)
        self.assertEqual(block, "", "全部注入失败时仍按旧行为降级为空串")
        for stage in ("agency", "interest", "relationship", "mind"):
            self.assertIn(f"[humanoid_life][inject:{stage}]", joined)
        self.assertIn("turn=turn-x", joined)


class OutboundFailureCommitTest(unittest.TestCase):
    def test_failed_send_releases_without_committing(self):
        class _MindSpy:
            def __init__(self):
                self.released = []
                self.observed = []

            def release_turn(self, user_id, turn_id, now):
                self.released.append((user_id, turn_id, now))

            def observe_outbound(self, user_id, text, now, turn_id="", commit=False):
                self.observed.append((user_id, text, turn_id, commit))

        class _OutboundCore:
            def __init__(self):
                self.mind = _MindSpy()
                self._log = None

        core = _OutboundCore()
        core_instance_mod.HumanoidCoreInstance.note_mind_outbound(
            core, "u", "回复正文", turn_id="t1", sent_ok=False, now=1_000_000.0
        )
        self.assertEqual(core.mind.released, [("u", "t1", 1_000_000.0)])
        self.assertEqual(core.mind.observed, [], "发送失败不得提交已表达")

        core_instance_mod.HumanoidCoreInstance.note_mind_outbound(
            core, "u", "回复正文", turn_id="t1", sent_ok=True, now=1_000_001.0
        )
        self.assertEqual(
            core.mind.observed,
            [("u", "回复正文", "t1", True)],
            "成功发送只提交本 turn 的事件",
        )


class DebugInjectionSummaryTest(unittest.TestCase):
    def test_inject_failure_log_names_stage_and_turn(self):
        from humanoid.injection_orchestrator import _log_inject_failure

        with self.assertLogs(level="DEBUG") as caught:
            _log_inject_failure("mind", RuntimeError("boom"), "turn-1")
        joined = "\n".join(caught.output)
        self.assertIn("[humanoid_life][inject:mind]", joined)
        self.assertIn("RuntimeError: boom", joined)
        self.assertIn("turn=turn-1", joined)

    def test_read_only_summary_counts_live_events_and_emotion(self):
        class _PeekScope:
            def __init__(self):
                self.calls = []

            def peek_user(self, uid, key, default=None):
                self.calls.append((uid, key))
                if key == "mind_events":
                    return [
                        {"state": "new"},
                        {"state": "active"},
                        {"state": "expressed"},
                    ]
                if key == "mind_emotion":
                    return {"active": [{"word": "期待"}, {"word": "好奇"}]}
                return default

        class _Mind:
            def enabled(self):
                return True

        class _DebugCore:
            def __init__(self):
                self._scope = _PeekScope()
                self.mind = _Mind()

        core = _DebugCore()
        line = core_instance_mod.debug_last_injection(core, "u", "turn-7")
        self.assertIn("轨道=humanoid", line)
        self.assertIn("turn_id=turn-7", line)
        self.assertIn("live事件=2", line)
        self.assertIn("活跃情绪=2", line)
        self.assertIn("心智=开", line)
        self.assertEqual(len(core._scope.calls), 2, "只读查询，不推进/不写状态")


if __name__ == "__main__":
    unittest.main()
