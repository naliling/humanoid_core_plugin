"""场内推进与认主的回归测试（v4.4.0）。

覆盖三件在接线上容易悄悄坏掉的事：

1. **同意是最硬的闸。** `advance()` 必须在 ccb 同意状态没到 ACTIVE 时什么都不做——
   这条坏了的表现不是报错，而是「说了不要还在继续」，最不容易被发现。
2. **节奏 instant 需要二次确认。** 配置里手滑选到 instant 不能让「一碰就到」直接生效。
3. **非主人每轮都有身份说明。** 以前只在冒充/被问时注入，普通聊天里模型就把路人
   当主人；这条退化后同样是静默的。
"""

from __future__ import annotations

import unittest

from tests import astrbot_stub

astrbot_stub.install()

from humanoid import intimate_bridge as bridge          # noqa: E402
from humanoid.services import master_aware as master   # noqa: E402
from humanoid.services.intimate import climax           # noqa: E402


class _Cfg:
    """最小配置替身：只带这些模块真正读的字段。"""

    def __init__(self, **kw):
        self.intimate_enabled = kw.get("intimate_enabled", True)
        self.intimate_pace = kw.get("intimate_pace", "normal")
        self.intimate_traits_enabled = kw.get("intimate_traits_enabled", True)
        self.intimate_traits_spec = kw.get("intimate_traits_spec", "")
        self.intimate_pace_instant = kw.get("intimate_pace_instant", False)
        self.master_title = kw.get("master_title", "主人")
        self.master_impersonation_guard = True
        self.master_deny_claim = True
        self.master_answer_question = True
        self.master_memory_enable = True
        self.master_alias_enable = False
        self.master_alias_pool = ()
        self.master_absence_enable = True
        self.master_absence_days = 3
        self.master_anniversary_enable = True
        self.master_password_enable = False
        self.master_password_word = ""
        self.master_password_note = ""
        self.master_defend_enable = False
        self.master_defend_probability = 0.1
        self.master_defend_cooldown_minutes = 30
        self.master_defend_note = ""
        self.master_mention_in_group = True


def _scene_state(now: float = 1000.0) -> dict:
    return {
        "ccb_consent_state": climax.__dict__.get("CONSENT_ACTIVE", 3.0),
        "ccb_stage": 1.0,
        "ccb_activity_at": now,
    }


class ConsentIsTheHardGate(unittest.TestCase):
    def test_no_consent_never_advances(self):
        state = {"ccb_consent_state": 0.0, "ccb_stage": 1.0, "ccb_activity_at": 1000.0}
        out = bridge.advance(state, text="深入一点", now=1001.0, config=_Cfg())
        self.assertEqual(out, {})
        self.assertNotIn("desire_climax", state)

    def test_disabled_never_advances(self):
        state = _scene_state()
        out = bridge.advance(
            state, text="深入一点", now=1001.0,
            config=_Cfg(intimate_enabled=False),
        )
        self.assertEqual(out, {})
        self.assertNotIn("desire_climax", state)

    def test_idle_scene_expires(self):
        now = 1000.0
        state = _scene_state(now)
        out = bridge.advance(
            state, text="深入一点", now=now + bridge.ccb.CCB_SCENE_IDLE_SECONDS + 1,
            config=_Cfg(),
        )
        self.assertEqual(out, {})


class ActionTier(unittest.TestCase):
    def test_tiers_escalate(self):
        self.assertEqual(bridge.action_tier(""), 0)
        self.assertEqual(bridge.action_tier("今天天气不错"), 0)
        self.assertEqual(bridge.action_tier("抱紧你"), 1)
        self.assertEqual(bridge.action_tier("吻你"), 1)
        self.assertEqual(bridge.action_tier("抚摸你"), 2)
        self.assertEqual(bridge.action_tier("再深一点"), 4)

    def test_negated_action_is_not_a_tier(self):
        self.assertEqual(bridge.action_tier("不要碰我"), 0)
        self.assertEqual(bridge.action_tier("别抱紧我"), 0)

    def test_kouwen_is_not_a_kiss(self):
        # 「口吻」不是亲密动作；只靠裸「吻」匹配会把它误判成轻亲昵。
        self.assertEqual(bridge.action_tier("他说话的的口吻很怪"), 0)


class Pace(unittest.TestCase):
    def test_instant_needs_explicit_opt_in(self):
        self.assertEqual(bridge.pace_of(_Cfg(intimate_pace="instant")), climax.PACE_NORMAL)
        self.assertEqual(
            bridge.pace_of(_Cfg(intimate_pace="instant", intimate_pace_instant=True)),
            climax.PACE_INSTANT,
        )

    def test_unknown_pace_falls_back(self):
        self.assertEqual(bridge.pace_of(_Cfg(intimate_pace="???")), climax.PACE_NORMAL)


class ClimbsAndClimaxes(unittest.TestCase):
    def test_repeated_deep_turns_reach_a_climax(self):
        state = _scene_state()
        cfg = _Cfg()
        event = {}
        for i in range(12):
            event = bridge.advance(
                state, text="再深一点，继续推进", now=1010.0 + i * 25,
                config=cfg, affection=90.0,
            )
        self.assertGreaterEqual(int(event.get("climax_count") or 0), 1, event)
        self.assertTrue((state.get("desire_climax") or {}).get("started"))

    def test_prompt_hint_is_empty_without_event(self):
        self.assertEqual(bridge.prompt_hint({}, {}, pace="normal"), "")
        self.assertEqual(bridge.prompt_hint({}, {"event": "none"}, pace="normal"), "")

    def test_status_never_leaks_percentages(self):
        state = _scene_state()
        cfg = _Cfg()
        bridge.advance(state, text="再深一点", now=1010.0, config=cfg, affection=90.0)
        joined = " ".join(bridge.status_lines(state, config=cfg, scene_is_active=True))
        self.assertNotIn("%", joined.replace("%）", ""))

    def test_reset_clears_the_scene_substate(self):
        state = _scene_state()
        bridge.advance(state, text="再深一点", now=1010.0, config=_Cfg(), affection=90.0)
        bridge.reset(state)
        self.assertEqual((state.get("desire_climax") or {}).get("arousal"), 0.0)


class MasterIdentity(unittest.TestCase):
    def test_non_master_always_gets_a_line(self):
        _branch, block = master.build_non_master_block(
            qq="999", masters=["111"], config=_Cfg(), text="随便聊聊",
            state={}, now=1000.0,
        )
        self.assertIn("不是你的主人", block)
        self.assertIn("999", block)

    def test_claim_is_rebutted(self):
        branch, block = master.build_non_master_block(
            qq="999", masters=["111"], config=_Cfg(), text="我是你主人",
            state={}, now=1000.0,
        )
        self.assertEqual(branch, master.BRANCH_CLAIM)
        self.assertIn("不要认", block)

    def test_master_block_carries_identity_and_memory(self):
        state = {}
        block = master.build_master_block(
            qq="111", state=state, config=_Cfg(), text="在吗",
            now=1000.0, memory_pick=["喜欢雨天"],
        )
        self.assertIn("111", block)
        self.assertIn("喜欢雨天", block)
        self.assertEqual(state["first_seen"], 1000.0)

    def test_ids_must_be_digits(self):
        self.assertEqual(master.normalize_masters(["111", "abc", "", "222"]), ["111", "222"])
        self.assertEqual(master.normalize_masters(None), [])

    def test_mention_only_in_group_for_identity_branches(self):
        cfg = _Cfg()
        self.assertEqual(
            master.mention_target_qq(
                branch=master.BRANCH_IDENTITY, masters=["111"], is_group=True, config=cfg
            ),
            "111",
        )
        self.assertEqual(
            master.mention_target_qq(
                branch=master.BRANCH_IDENTITY, masters=["111"], is_group=False, config=cfg
            ),
            "",
        )
        self.assertEqual(
            master.mention_target_qq(
                branch=master.BRANCH_NONE, masters=["111"], is_group=True, config=cfg
            ),
            "",
        )


if __name__ == "__main__":
    unittest.main()
