"""个人主体层单测：SelfModel / private_life / Goals / Experience / Decision / SelfWriter。

对应报告第六部分的验收项：
  1. 换用户 SelfModel 不变         -> SelfModelTest.test_scope_is_role_level
  2. A 的私事不进 B                 -> ExperienceTest.test_private_records_do_not_cross_users
  3. 人设原文不被覆盖               -> SelfModelTest.test_entries_are_separate_from_persona
  4. 稳定认知有来源证据时间置信度   -> SelfModelTest.test_stable_entry_keeps_evidence_and_source
  5. 一条聊天不能永久改人格         -> SelfModelTest.test_one_chat_cannot_promote
  6. 目标可暂停放弃且留历史         -> GoalsTest.test_status_changes_are_logged
  7. 经历区分四类                   -> ExperienceTest.test_kinds_distinguish_real_from_planned
  8. 决策能回答为什么这样选         -> DecisionTest.test_reason_and_actual_are_kept
  9. 不增加每轮模型调用             -> SelfWriterTest.test_no_model_call_without_experience
 10. 重要认知可人工查看修正撤销     -> SelfModelTest.test_correct_sends_entry_back_to_candidate
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from humanoid import ccb
from humanoid.decision import DecisionLog, DecisionStore
from humanoid.experience import (
    KIND_ACTUAL, KIND_GENERATED, KIND_HYPOTHESIS, KIND_PLANNED,
    ExperienceStore, owner_tag,
)
from humanoid.goals import GoalBook, GoalsStore
from humanoid.self_model import (
    SELF_MARK, Consent, PrivateLife, SelfEntry, SelfModel, SelfStore, SelfWriter,
    pick_self_line, render_block,
)

DAY = 86400.0
T0 = 1_700_000_000.0


class _FakeScope:
    """只实现 SelfStore / GoalsStore / DecisionStore 用到的那两个方法。"""

    def __init__(self):
        self.self_state = {}

    def get_self(self, key, default=None):
        return self.self_state.get(key, default)

    def set_self(self, key, value):
        self.self_state[key] = value


class _FakeResult:
    def __init__(self, text):
        self.ok = True
        self.text = text


class _FakeGateway:
    def __init__(self, text):
        self.text = text
        self.calls = []

    async def generate(self, **kwargs):
        self.calls.append(kwargs)
        return _FakeResult(self.text)


def _model(rid="role1"):
    return SelfModel(role_id=rid)


def _stable(model, statement="她不喜欢被催", kind="preference", evidence=3, now=T0):
    entry, _ = model.add_candidate(kind, statement, source="chat",
                                   evidence=["e1"], now=now)
    for i in range(2, max(2, evidence + 1)):
        model.add_candidate(kind, statement, source="chat",
                            evidence=[f"e{i}"], now=now + (i - 1) * 2 * DAY)
    model.promote(entry.id, min_evidence=evidence, min_days=1.0, now=now + 30 * DAY)
    return entry


class SelfModelTest(unittest.TestCase):
    def test_scope_is_role_level(self):
        """换用户不换档案：条目里没有 user 维度。"""
        model = _model()
        entry, outcome = model.add_candidate("preference", "她喜欢下雨天",
                                             source="chat", evidence=["e1"], now=T0)
        self.assertEqual(outcome, "added")
        self.assertNotIn("user", entry.to_dict())
        self.assertEqual(entry.role_id, "role1")

    def test_entries_are_separate_from_persona(self):
        """自我认知另存一份，不动人设正文。"""
        scope = _FakeScope()
        scope.set_self("persona_text", "人设原文不许动")
        store = SelfStore(scope, "role1")
        model = store.model()
        model.add_candidate("belief", "她觉得人应该慢一点", source="chat",
                            evidence=["e1"], now=T0)
        self.assertTrue(store.save())
        self.assertEqual(scope.get_self("persona_text"), "人设原文不许动")
        self.assertIn("self_model", scope.self_state)

    def test_candidate_needs_evidence(self):
        model = _model()
        entry, outcome = model.add_candidate("preference", "她没有依据的说法", source="chat")
        self.assertIsNone(entry)
        self.assertEqual(outcome, "rejected")

    def test_one_chat_cannot_promote(self):
        """一条聊天只能累计成候选，凑不够证据与跨度不许变稳定。"""
        model = _model()
        entry, _ = model.add_candidate("self_view", "她其实很怕麻烦别人",
                                       source="chat", evidence=["e1"], now=T0)
        self.assertFalse(model.promote(entry.id, min_evidence=3, min_days=3.0, now=T0))
        model.add_candidate("self_view", "她其实很怕麻烦别人", source="chat",
                            evidence=["e2"], now=T0 + 60)
        self.assertFalse(model.promote(entry.id, min_evidence=3, min_days=3.0, now=T0 + 60),
                         "证据只有 2 条，不许稳定")
        model.add_candidate("self_view", "她其实很怕麻烦别人", source="chat",
                            evidence=["e3"], now=T0 + 120)
        self.assertFalse(model.promote(entry.id, min_evidence=3, min_days=3.0, now=T0 + 120),
                         "证据够了但跨度不到 3 天，仍不许稳定")
        # 跨度看首末证据的时间差：隔了 4 天又出现一次，才算她一直这样
        model.add_candidate("self_view", "她其实很怕麻烦别人", source="chat",
                            evidence=["e4"], now=T0 + 4 * DAY)
        self.assertTrue(model.promote(entry.id, min_evidence=3, min_days=3.0, now=T0 + 5 * DAY))

    def test_stable_only_enters_prompt(self):
        model = _model()
        model.add_candidate("preference", "她不喜欢被催", source="chat",
                            evidence=["e1"], now=T0)
        self.assertEqual(render_block(model, now=T0), "", "候选不许进上下文")
        entry = _stable(model)
        block = render_block(model, now=T0 + 40 * DAY)
        self.assertIn(SELF_MARK, block)
        self.assertIn("她不喜欢被催", block)
        self.assertEqual(entry.last_shown_at, T0 + 40 * DAY, "注入要记露面时间，避免每轮重复")

    def test_stable_entry_keeps_evidence_and_source(self):
        model = _model()
        entry = _stable(model)
        self.assertEqual(entry.status, "stable")
        self.assertGreaterEqual(len(entry.evidence), 3)
        self.assertEqual(entry.source, "chat")
        self.assertGreater(entry.confidence, 0.0)
        self.assertEqual(entry.first_seen, T0)

    def test_correct_sends_entry_back_to_candidate(self):
        model = _model()
        entry = _stable(model)
        self.assertTrue(model.correct(entry.id, "她只是不喜欢被陌生人催"))
        self.assertEqual(entry.status, "candidate", "人工改过就要重新攒证据")
        self.assertTrue(model.retire(entry.id))
        self.assertEqual(model.get(entry.id).status, "retired")
        self.assertEqual(render_block(model, now=T0 + 40 * DAY), "")

    def test_cross_role_entries_are_dropped(self):
        """人格桶收拢可能带来别人的条目：角色不匹配直接忽略。"""
        model = _model("role1")
        entry = _stable(model)
        data = model.to_dict()
        other = SelfModel.from_dict(data, role_id="role2")
        self.assertEqual(other.entries, {}, f"role2 不该拿到 {entry.statement}")

    def test_store_roundtrip_through_role_scope(self):
        scope = _FakeScope()
        store = SelfStore(scope, "role1")
        model = store.model()
        _stable(model)
        self.assertTrue(store.save(model))
        reopened = SelfStore(scope, "role1").model()
        self.assertEqual(len(reopened.stable()), 1)


class PickLineTest(unittest.TestCase):
    def test_cooldown_rotates_between_entries(self):
        model = _model()
        a = _stable(model, "她不喜欢被催", now=T0)
        b, _ = model.add_candidate("belief", "她相信慢一点更好", source="chat",
                                   evidence=["e1"], now=T0)
        for i in range(2, 5):
            model.add_candidate("belief", "她相信慢一点更好", source="chat",
                                evidence=[f"e{i}"], now=T0 + (i - 1) * 2 * DAY)
        model.promote(b.id, min_evidence=3, min_days=1.0, now=T0 + 20 * DAY)
        first = pick_self_line(model, now=T0 + 20 * DAY)
        self.assertIsNotNone(first)
        first.last_shown_at = T0 + 20 * DAY
        second = pick_self_line(model, now=T0 + 20 * DAY + 60)
        self.assertNotEqual(first.id, second.id, "冷却期内不许连着念同一条")
        self.assertIn(second.id, (a.id, b.id))


class PrivateLifeTest(unittest.TestCase):
    def _high(self):
        return dict(libido=60.0, base_libido=34.0, arousal=90.0, affection=95.0)

    def test_explicit_level_zero_blocks_even_with_high_numbers(self):
        """她自己说过「还不行」：这是她说出口的话，不是好感数字，仍然挡住。

        v3.1.67 改的只是「没有授权时按好感 0 级否决」那条，显式 0 例外。
        """
        life = PrivateLife()
        life.set_grant("u1", 0, basis="她说还不行", now=T0)
        consent = life.allows("u1", floor=0.30, now=T0, **self._high())
        self.assertFalse(consent.allowed)
        self.assertIn("许可", consent.reason)
        self.assertEqual(consent.stage_cap, 0)

    def test_orientation_alone_blocks(self):
        life = PrivateLife()
        life.set_orientation("alone", now=T0, ttl=3600)
        consent = life.allows("u1", floor=0.30, now=T0 + 60, **self._high())
        self.assertFalse(consent.allowed)
        self.assertIn("自己待着", consent.reason)

    def test_aftercare_blocks_then_recovers(self):
        life = PrivateLife(aftercare_need=0.5)
        life.set_grant("u1", 3, basis="长期", now=T0)
        life.note_intimacy(now=T0)
        blocked = life.allows("u1", floor=0.30, now=T0 + 60, **self._high())
        self.assertFalse(blocked.allowed)
        self.assertGreater(blocked.recovery_left, 0)
        later = T0 + life.recovery_seconds() + 120
        ok = life.allows("u1", floor=0.30, now=later, **self._high())
        self.assertTrue(ok.allowed)
        self.assertGreaterEqual(ok.stage_cap, 1)

    def test_revoked_grant_stays_revoked(self):
        life = PrivateLife()
        life.set_grant("u1", 3, basis="长期", now=T0)
        life.revoke_grant("u1", now=T0 + 10)
        consent = life.allows("u1", floor=0.30, now=T0 + 30 * DAY, **self._high())
        self.assertFalse(consent.allowed)
        self.assertIn("收回", consent.reason)

    def test_low_affection_only_caps_depth_not_intent(self):
        """v3.1.67：好感 30 但身体正热 → 她想；好感只压到第一档，不再否决。"""
        life = PrivateLife()
        low = life.allows("u2", floor=0.30, now=T0, libido=60.0, base_libido=34.0,
                          arousal=90.0, affection=30.0)
        self.assertTrue(low.allowed, "低好感不该替她决定有没有这个心思")
        self.assertEqual(low.stage_cap, 1, "低好感只能压到最浅一档")
        self.assertTrue(low.derived, "没有明确授权时，要标明这是按关系的估计")

    def test_low_affection_with_flat_numbers_is_her_own_no(self):
        """好感低、身体也没动静 → 是「她这会儿没那个心思」，不是「关系不够」。"""
        life = PrivateLife()
        flat = life.allows("u2", floor=0.30, now=T0, libido=34.0, base_libido=34.0,
                           arousal=50.0, affection=30.0)
        self.assertFalse(flat.allowed)
        self.assertIn("没那个心思", flat.reason)
        self.assertEqual(flat.stage_cap, 0)

    def test_grant_is_a_ceiling_not_an_order(self):
        """有授权也只是上限：她自己想独处时照样不。"""
        life = PrivateLife()
        life.set_grant("u3", 3, basis="长期", now=T0)
        life.set_orientation("alone", now=T0, ttl=3600)
        consent = life.allows("u3", floor=0.30, now=T0 + 60, **self._high())
        self.assertFalse(consent.allowed)
        self.assertIn("自己待着", consent.reason)

    def test_no_grant_never_yields_zero_ceiling(self):
        """没授权时上限至少一档：0 级不再被她当成准入。"""
        life = PrivateLife()
        low = life.allows("u4", floor=0.30, now=T0, libido=60.0, base_libido=34.0,
                          arousal=90.0, affection=0.0)
        self.assertGreaterEqual(low.grant_level, 1)

    def test_readiness_reads_her_own_numbers(self):
        life = PrivateLife()
        low = life.readiness(libido=34.0, base_libido=34.0, arousal=50.0,
                             affection=46.0, now=T0)
        high = life.readiness(**self._high(), now=T0)
        self.assertLess(low, high)
        self.assertGreaterEqual(low, 0.0)
        self.assertLessEqual(high, 1.0)


class GoalsTest(unittest.TestCase):
    def test_status_changes_are_logged(self):
        book = GoalBook(role_id="role1")
        goal = book.add("把阳台的花养回来", cause="他提过一句", next_step="先换土",
                        now=T0, role_id="role1")
        self.assertIsNotNone(goal)
        book.update(goal.id, progress=0.4, next_step="这周浇水", now=T0 + DAY)
        book.set_status(goal.id, "paused", note="最近忙", now=T0 + 2 * DAY)
        book.set_status(goal.id, "active", note="有空了", now=T0 + 3 * DAY)
        book.set_status(goal.id, "done", note="开花了", now=T0 + 9 * DAY)
        self.assertEqual(goal.status, "done")
        actions = [h.get("action") for h in goal.history]
        self.assertIn("paused", actions)
        self.assertIn("active", actions)
        self.assertIn("done", actions)
        self.assertGreaterEqual(goal.progress, 0.4)

    def test_over_active_cap_pauses_instead_of_dropping(self):
        book = GoalBook(role_id="role1")
        for i in range(4):
            book.add(f"目标{i}", priority=3, now=T0 + i, role_id="role1")
        first = book.add("后来居上", priority=1, now=T0 + 10, role_id="role1",
                         max_active=2)
        self.assertIsNotNone(first)
        self.assertEqual(len(book.active()), 2)
        self.assertGreaterEqual(len(book.paused()), 3, "挤出去的要挂起，不许丢")

    def test_same_title_is_not_duplicated(self):
        book = GoalBook(role_id="role1")
        a = book.add("学做面包", now=T0, role_id="role1")
        b = book.add("学做面包", now=T0 + 10, role_id="role1")
        self.assertIs(a, b)
        self.assertEqual(len(book.goals), 1)

    def test_inject_line_mentions_next_step(self):
        book = GoalBook(role_id="role1")
        goal = book.add("学做面包", cause="想给他做早餐", next_step="先试一次中种",
                        now=T0, role_id="role1")
        book.update(goal.id, progress=0.3, now=T0 + DAY)
        line = book.render_inject_line(now=T0 + DAY)
        self.assertIn("学做面包", line)
        self.assertIn("先试一次中种", line)

    def test_store_roundtrip(self):
        scope = _FakeScope()
        store = GoalsStore(scope, "role1")
        book = store.book()
        book.add("学做面包", now=T0, role_id="role1")
        self.assertTrue(store.save(book))
        reopened = GoalsStore(scope, "role1").book()
        self.assertEqual(len(reopened.goals), 1)


class ExperienceTest(unittest.TestCase):
    def _store(self, tmp, rid="role1"):
        return ExperienceStore(Path(tmp), rid)

    def test_kinds_distinguish_real_from_planned(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            store.add(KIND_ACTUAL, "她真的烤了一炉面包", who="u1", when=T0)
            store.add(KIND_PLANNED, "她打算明天去花市", who="u1", when=T0 + 1)
            store.add(KIND_HYPOTHESIS, "她猜他不喜欢甜的", who="u1", when=T0 + 2)
            store.add(KIND_GENERATED, "设定里她养过狗", who="u1", when=T0 + 3)
            real = store.read(limit=10, real_only=True)
            self.assertEqual([r["what"] for r in real], ["她真的烤了一炉面包"])
            lines = "\n".join(store.panel_lines(limit=10))
            self.assertIn("只是打算", lines)
            self.assertIn("生成设定", lines)

    def test_private_records_do_not_cross_users(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            store.add(KIND_ACTUAL, "他和她说了家里的事", who="u1", private=True, when=T0)
            store.add(KIND_ACTUAL, "店里来了新客人", who="", private=False, when=T0 + 1)
            for_u2 = store.read(limit=10, who="u2")
            self.assertEqual([r["what"] for r in for_u2], ["店里来了新客人"],
                             "A 的私事不许出现在 B 的上下文里")
            for_u1 = store.read(limit=10, who="u1")
            self.assertEqual(len(for_u1), 2)
            excluded = store.read(limit=10, exclude_who="u1")
            self.assertEqual([r["what"] for r in excluded], ["店里来了新客人"])

    def test_append_jsonl_and_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            store.add(KIND_ACTUAL, "第一件事", when=T0)
            store.add(KIND_ACTUAL, "第二件事", when=T0 + 1)
            self.assertTrue(store.path.endswith(".jsonl"))
            self.assertIn(owner_tag("role1"), store.path)
            reopened = self._store(tmp)
            self.assertEqual(reopened.count(), 2)
            self.assertEqual(reopened.read(limit=1)[0]["what"], "第二件事")

    def test_roles_do_not_share_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = self._store(tmp, "role1")
            b = self._store(tmp, "role2")
            self.assertNotEqual(a.path, b.path)
            b.add(KIND_ACTUAL, "另一个角色的经历", when=T0)
            self.assertEqual(a.count(), 0)


class DecisionTest(unittest.TestCase):
    def test_decision_needs_a_choice(self):
        log = DecisionLog(role_id="role1")
        self.assertIsNone(log.add("reach_out", "他一天没说话", "", now=T0))
        self.assertIsNone(log.add("whatever", "他一天没说话", "问了一句", now=T0))
        item = log.add("reach_out", "他一天没说话", "主动问了一句",
                       reason="她有点担心", expected="他会说没事", now=T0)
        self.assertIsNotNone(item)

    def test_reason_and_actual_are_kept(self):
        log = DecisionLog(role_id="role1")
        item = log.add("plan_change", "本来要去花市", "改成在家收拾屋子",
                       reason="下雨了，不想淋着", expected="他能早点吃上饭",
                       options=["照原计划去", "在家待着"], now=T0)
        log.settle(item.id, actual="他回来时饭刚好", outcome="他挺高兴", now=T0 + DAY)
        self.assertEqual(item.reason, "下雨了，不想淋着", "补实情不许改当初的理由")
        self.assertEqual(item.actual, "他回来时饭刚好")
        self.assertTrue(item.settled)
        self.assertEqual(log.pending(), [])

    def test_foreign_role_records_are_dropped(self):
        log = DecisionLog(role_id="role1")
        log.add("retreat", "她累了", "先睡了", now=T0)
        data = log.to_dict()
        other = DecisionLog.from_dict(data, role_id="role2")
        self.assertEqual(other.items, [])

    def test_store_roundtrip(self):
        scope = _FakeScope()
        store = DecisionStore(scope, "role1")
        log = store.log_book()
        log.add("goal_drop", "面包总是发不起来", "先放下这个目标",
                reason="连着失败三次", now=T0)
        self.assertTrue(store.save(log))
        reopened = DecisionStore(scope, "role1").log_book()
        self.assertEqual(len(reopened.items), 1)
        self.assertIn("放下", "\n".join(store.panel_lines(limit=5)))


class SelfWriterTest(unittest.TestCase):
    def _writer(self, scope, gateway, experiences=(), sink=None, cfg=None):
        store = SelfStore(scope, "role1")
        return store, SelfWriter(
            store, gateway=gateway, config=(cfg or {}),
            experience_provider=lambda limit=8, kinds=None: list(experiences),
            goals_provider=lambda: [],
            decision_sink=sink,
            time_source=lambda: T0,
        )

    def test_no_model_call_without_experience(self):
        scope = _FakeScope()
        gateway = _FakeGateway("{}")
        _, writer = self._writer(scope, gateway)
        import asyncio
        self.assertFalse(asyncio.run(writer.reflect(user_id="u1", now=T0)))
        self.assertEqual(gateway.calls, [], "没有经历就不该调模型")

    def test_only_cited_evidence_becomes_candidate(self):
        scope = _FakeScope()
        payload = json.dumps({
            "self": [
                {"kind": "preference", "statement": "她不喜欢被催着说话",
                 "evidence": ["exp:e1"], "confidence": 0.4},
                {"kind": "belief", "statement": "她其实会做木工",
                 "evidence": ["exp:missing"], "confidence": 0.6},
            ],
            "decisions": [
                {"kind": "reach_out", "context": "他一天没说话",
                 "chosen": "主动问了一句", "reason": "", "expected": "他会说没事"},
                {"kind": "nonsense", "chosen": ""},
            ],
        })
        gateway = _FakeGateway(payload)
        sink_calls = []

        def sink(**kw):
            sink_calls.append(kw)
            return True

        store, writer = self._writer(
            scope, gateway,
            experiences=[{"id": "e1", "kind": "actual", "what": "她说别催我",
                          "when_text": "今天"}],
            sink=sink,
        )
        import asyncio
        self.assertTrue(asyncio.run(writer.reflect(user_id="u1", her_lines="别催", now=T0)))
        model = store.model()
        statements = [e.statement for e in model.entries.values()]
        self.assertIn("她不喜欢被催着说话", statements)
        self.assertNotIn("她其实会做木工", statements, "引不到经历的条目必须丢掉")
        self.assertEqual(len(sink_calls), 1)
        self.assertEqual(sink_calls[0]["kind"], "reach_out")

    def test_should_run_is_throttled(self):
        scope = _FakeScope()
        store, writer = self._writer(scope, _FakeGateway("{}"))
        model = store.model()
        self.assertTrue(writer.should_run(now=T0))
        model.last_reflect_at = T0
        self.assertFalse(writer.should_run(now=T0 + 60))
        self.assertTrue(writer.should_run(now=T0 + 3600))


class CcbConsentTest(unittest.TestCase):
    def _ok(self, **kw):
        base = dict(enabled=True, is_group=False, persona_prompt="你是小满。",
                    affection=92.0, base_affection=46.0,
                    libido=47.0, base_libido=34.0,
                    energy=70.0, last_at=0.0, now=1_000_000.0)
        base.update(kw)
        return base

    def test_self_model_replaces_numeric_gate(self):
        """她的 private_life 说不行，数值再高也不进；说行，数值低也不卡。"""
        declined = Consent(False, 0, "她这会儿只想自己待着", 0.1, "alone", 0.0, 0, True)
        allowed = Consent(True, 1, "", 0.45, "neutral", 0.0, 2, True)
        self.assertIsNone(ccb.evaluate(**self._ok(consent=declined)))
        low = self._ok(consent=allowed, libido=35.0, base_libido=34.0, affection=30.0)
        result = ccb.evaluate(**low)
        self.assertIsNotNone(result, "门槛由她自己那侧决定，不再看 38/50 那几条线")
        self.assertEqual(result[2], 1, "她给的 cap=1 时不许越级")

    def test_without_consent_the_floor_is_thirty(self):
        """4.2.0：亲近欲的绝对线是 30，不再要求「比基线涨 4 点」。"""
        self.assertIsNone(ccb.evaluate(**self._ok(libido=29.9)))
        self.assertIsNotNone(ccb.evaluate(**self._ok(libido=30.0)))

    def test_real_private_life_drives_the_gate(self):
        """v3.1.67 端到端：好感 30 + 身体正热 → 她想，能进但只到第一档；
        好感 30 + 身体平 → 是她自己没心思，不是「关系不够」。"""
        life = PrivateLife()
        hot = life.allows("u1", libido=48.0, base_libido=34.0, arousal=90.0,
                          affection=30.0, floor=0.30, now=T0)
        self.assertTrue(hot.allowed)
        res = ccb.evaluate(**self._ok(consent=hot, libido=48.0, affection=30.0))
        self.assertIsNotNone(res, "好感低不该替她否决")
        self.assertEqual(res[2], 1, "好感低只把深度压到第一档")

        flat = life.allows("u1", libido=34.0, base_libido=34.0, arousal=50.0,
                           affection=30.0, floor=0.30, now=T0)
        self.assertFalse(flat.allowed)
        self.assertIsNone(ccb.evaluate(**self._ok(consent=flat, libido=34.0,
                                                  affection=30.0)))

    def test_initiative_uses_readiness(self):
        allowed = Consent(True, 2, "", 0.9, "approach", 0.0, 3, True)
        declined = Consent(False, 0, "她这会儿没那个心思", 0.05, "neutral", 0.0, 3, True)
        high = ccb.initiative(libido=47.0, base_libido=34.0, affection=92.0,
                              consent=allowed)
        low = ccb.initiative(libido=47.0, base_libido=34.0, affection=92.0,
                             consent=declined)
        self.assertGreater(high, low)


if __name__ == "__main__":
    unittest.main()
