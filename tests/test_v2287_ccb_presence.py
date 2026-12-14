"""v2.28.7：让模型每一轮都看得见「她的欲望在什么位置 / 在不在亲密场景里」。

用户原话：「core 的 ccb 场景没有在进行，也看不到\u6027\u6b32状态，以至于在\u64cd\u5bf9\u65b9时
完全不知道 bot 有没有进入状态」。原因有两条，这一版各补一条：

* `PromptBuilder._ccb_presence_line()`：**常驻事实句**。原来 ccb 只有
  「条件全中、真的进场景」时才出一句内心话，其余轮次注入里关于欲望一个字都没有；
  而 `_emotion_line` 又是多候选竞争、每轮只出一条，欲望句经常被别的情绪压掉。
* `EmotionLayer._ccb_line()` 在读路径按天滚动状态：`decay_satisfy` 只挂在
  `advance_satisfy` 上，而进场景又被「当日 >= 8 次」挡住，于是第 8 次之后
  `ccb_turns` 永久卡死、ccb 再也不触发（*"计数不会变"* 的那个 P0）。

测试盯三类最容易静默出错的地方：

* **该出的时候出了**：不在场景给数字 + 相对基线的方向；在场景给「亲密 + 满足 + 次数」；
  余韵窗给剩余时间。
* **不该出的时候一个字都不出**：群聊 / ccb 关 / 开关关 / 人设安全闸 / 男角色。
* **跨天能重新进**：P0 bug 的回归。
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

from humanoid import ccb
from humanoid.config import HumanoidConfig
from humanoid.core_instance import HumanoidCoreInstance
from humanoid.emotion import EmotionLayer
from humanoid.persona import PersonaSource
from humanoid.state import StateStore
from tests.fakes import FrozenClock, RecordingLogger

FEMALE = "你是小满，24岁。她说话很短，喜欢安静。"
MALE = "你是阿明，26岁男设计师。他说话很直接。"
MINOR = "你是小满，14岁。她说话很短。"

SCHEMA_PATH = Path(__file__).resolve().parent.parent / "_conf_schema.json"


def _core(ccb_on: bool = True, persona: str = FEMALE, **extra) -> HumanoidCoreInstance:
    raw = {"timezone_city": "北京", "ccb": ccb_on}
    raw.update(extra)
    conf = HumanoidConfig.from_raw(raw)
    st = StateStore(Path(tempfile.mkdtemp()) / "s.json", 0.01)
    st.load("2026-09-26", 28)

    class M:
        async def resolve_selected_persona(self, **k):
            return ("p", {"name": "", "prompt": persona, "begin_dialogs": []}, None, False)

        async def get_default_persona_v3(self):
            return {"name": "", "prompt": persona, "begin_dialogs": []}

    class C:
        persona_manager = M()
        conversation_manager = None

        def get_config(self, *a, **k):
            return None

    c = C()
    src = PersonaSource(c, lambda: RecordingLogger())
    core = HumanoidCoreInstance(
        role_id="bot1", state_store=st, config_provider=lambda: conf,
        logger=RecordingLogger(), stop_event=asyncio.Event(),
        resolver=c, gateway=None, persona_source=src,
    )
    asyncio.run(src.persona("bot1"))
    # 冻结时刻要带上**她的**时区（配置城市北京）：不带 tzinfo 时 `clock.tz` 是 None，
    # 日键会退成宿主日——测试机在纽约/UTC 时「跨天」就会算错一天（假失败）。
    core.clock = FrozenClock(datetime(2026, 9, 26, 23, 0, tzinfo=ZoneInfo("Asia/Shanghai")))
    return core


def _mood(core: HumanoidCoreInstance, **kw) -> dict:
    """给她一份「亲近欲 41（基线 34）」的情绪档案：够热但还没过 38/Δ4 那道门槛。"""
    value = {
        "affection": 92.0, "base_affection": 46.0, "libido": 41.0,
        "base_libido": 34.0, "aggression": 20.0, "base_aggression": 10.0,
        "turn_count": 60, "last_interaction": 0.0, "mood_tag": "", "last_decay": 0.0,
    }
    value.update(kw)
    core._scope.user_state("u1")["mood"] = value
    core._scope.set_self("energy", kw.get("energy", 70.0))
    return value


def _state(core: HumanoidCoreInstance, uid: str = "u1") -> dict:
    return core._scope.user_state(uid)


def _in_scene(core: HumanoidCoreInstance, stage: float = 2.0, satisfy: float = 45.0) -> dict:
    state = _state(core)
    now = core.now_epoch()
    state["ccb_stage"] = stage
    state["ccb_consent_state"] = ccb.CONSENT_ACTIVE
    state["ccb_consent_active_at"] = now
    state["ccb_consent_at"] = now
    state["ccb_activity_at"] = now - 60.0
    state["ccb_satisfy"] = satisfy
    state["ccb_pose"] = 0.0
    state["ccb_site"] = 1.0
    state["ccb_gate_at"] = now - 60.0
    state["ccb_last_at"] = now - 60.0
    return state


class DesireOutsideTheScene(unittest.TestCase):
    """不在场景时的常驻那句：数字 + 相对基线的方向，让模型判断"到没到"。"""

    def test_the_prompt_carries_direction_without_a_number(self):
        core = _core()
        _mood(core)
        text = core.build_injection("u1")
        # R2：体检单读数不进上下文，但「往哪个方向偏」必须留着。
        self.assertIn("我此刻的欲望", text)
        self.assertIn("比平常想要", text)
        self.assertNotRegex(text, r"\d+/\d+")

    def test_when_shell_not_have_the_mood_it_says_so(self):
        core = _core()
        _mood(core, libido=22.0)
        text = core.build_injection("u1")
        self.assertIn("没有那个心思", text)
        self.assertIn("比平常还淡", text)
        self.assertNotRegex(text, r"\d+/\d+")

    def test_it_appears_even_though_ccb_did_not_fire(self):
        """用户的核心诉求：场景没在进行，也要看得见欲望在哪。"""
        core = _core()
        _mood(core, libido=41.0)
        text = core.build_injection("u1")
        state = _state(core)
        self.assertEqual(float(state.get("ccb_stage", 0.0) or 0.0), 0.0, "这个用例里不该进场景")
        self.assertIn("我此刻的欲望", text)

    def test_when_she_decides_she_is_not_up_for_it(self):
        """v3.1.66：决定权在她自己的 private_life，不再写「还差多少才到线」。"""
        core = _core()
        _mood(core, libido=22.0)
        text = core.build_injection("u1")
        self.assertIn("我此刻没有那个心思", text)
        self.assertIn("比平常还淡", text)
        # 门槛算术已经不作数了，注入里不该再出现这种话
        self.assertNotIn("还没到忍不住的那条线", text)
        self.assertNotIn("还差", text)
        self.assertNotRegex(text, r"\d+/\d+")

    def test_mood_only_mode_also_carries_it(self):
        """最轻的一档也要看得见——那是最常被用到的模式。"""
        core = _core(inject_activity_context="mood_only")
        _mood(core)
        self.assertIn("我此刻的欲望", core.build_injection("u1"))


class InsideTheScene(unittest.TestCase):
    """在场景里：明确写「正在亲密里」＋阶段＋满足度。"""

    def test_the_prompt_says_shell_in_a_scene(self):
        core = _core()
        _mood(core)
        state = _in_scene(core)
        # 已经在场景里 = 今天已经开过 1 场（F5：当日次数按场计，进场时 +1）。
        state["ccb_turns"] = 1.0
        text = core.build_injection("u1")
        self.assertIn("双方明确同意的虚构亲密模拟", text)
        self.assertIn("满足", text)
        self.assertNotRegex(text, r"\d+/\d+")
        # #62：场景块里给的是感受词（45 + 40 = 85 → 相位 3「呼吸有点乱」），
        # 档位名（临界）是面板用的内部刻度，不进上下文。
        self.assertIn("呼吸有点乱", text)
        self.assertNotIn("临界", text)
        self.assertIn("背后", text)
        # v13：次数是系统账本（今日第几次），模型读到只会切回「我在读系统」的元视角。
        self.assertNotIn("今日第 1 次", text)

    def test_presence_line_does_not_repeat_the_phase_when_detail_is_on(self):
        """场景 note 已经写了阶段，presence 行就不再写一遍（别两句同一状态）。"""
        core = _core()
        _mood(core)
        _in_scene(core, satisfy=45.0)  # 45 → 沉醉
        line = core.prompt_builder._ccb_presence_line("u1")
        self.assertIn("双方明确同意的虚构亲密模拟", line)
        self.assertIn("她还不太满足", line)  # 45 < 2×40：没到「挺满足」那档
        self.assertNotIn("沉醉", line, f"与场景 note 重复了阶段：{line!r}")

    def test_scene_detail_off_does_not_smuggle_the_phase_back(self):
        """#82：关掉场景细节就只留满足度那句，不再补阶段名。

        以前 presence 行有一条补偿分支——细节关掉时把阶段名补回来，于是这个开关
        只关掉了余韵句，阶段名照样每轮进注入，schema 承诺的「退回纯单行」不成立。
        """
        core = _core(ccb_scene_detail=False)
        _mood(core)
        _in_scene(core, satisfy=45.0)
        line = core.prompt_builder._ccb_presence_line("u1")
        self.assertIn("她还不太满足", line)
        self.assertNotIn("沉醉", line, f"关掉细节后阶段名不该再进注入：{line!r}")

    def test_a_recent_pose_change_is_not_a_ledger_line(self):
        """v13：姿势是系统账本，不再进注入（模型读「刚换过姿势」只会出戏）。"""
        core = _core()
        _mood(core)
        state = _in_scene(core)
        state["ccb_log"] = [{"kind": "pose", "value": 0, "at": core.now_epoch() - 60.0}]
        self.assertNotIn("刚换过姿势", core.prompt_builder._ccb_presence_line("u1"))

    def test_an_old_pose_change_is_not_called_recent(self):
        core = _core()
        _mood(core)
        state = _in_scene(core)
        state["ccb_log"] = [{"kind": "pose", "value": 0, "at": core.now_epoch() - 3600.0}]
        self.assertNotIn("刚换过姿势", core.prompt_builder._ccb_presence_line("u1"))


class AftercarePresence(unittest.TestCase):
    def test_the_window_says_a_feeling_not_a_countdown(self):
        """v13/P1：余韵窗按还剩多久给三档身体感受，不再报「还剩 N 分钟」（那是账本）。

        三档的分界在 body_sense：>1h 最热、>15min 缓过来一些、否则差不多缓过来。
        这里三个时间点都走一遍——只测一档的话，档位边界写反了也照样绿。
        """
        core = _core()
        _mood(core)
        state = _state(core)
        state["ccb_stage"] = 0.0
        for left, expected in (
            (7000.0, "身上还热着"),
            (2000.0, "缓过来一些"),
            (300.0, "差不多缓过来"),
        ):
            state["ccb_aftercare_until"] = core.now_epoch() + left
            line = core.prompt_builder._ccb_presence_line("u1")
            self.assertIn(expected, line, f"还剩 {left:.0f} 秒时应给「{expected}」")
            self.assertNotIn("还剩", line)
            self.assertNotIn("分钟", line)

    def test_after_the_window_it_falls_back_to_desire(self):
        core = _core()
        _mood(core)
        state = _state(core)
        state["ccb_aftercare_until"] = core.now_epoch() - 10.0
        line = core.prompt_builder._ccb_presence_line("u1")
        self.assertNotIn("余韵里", line)
        self.assertIn("她此刻的欲望", line)


class HardGates(unittest.TestCase):
    """不该出的人/场合一个字都不出。"""

    def _assert_absent(self, text: str) -> None:
        # 只查这句常驻事实自己的措辞，不查「欲望」两个字：身体/状态那句本来就会写
        # 「社交的欲望也在抬头」，那不是 ccb，命中它等于这条硬闸永远是红的。
        for word in ("我此刻的欲望", "我此刻没有那个心思", "我正在亲密里", "身上还热着"):
            self.assertNotIn(word, text, f"不该出现却出现了「{word}」：{text}")

    def test_ccb_off(self):
        core = _core(ccb_on=False)
        _mood(core)
        text = core.build_injection("u1")
        self.assertEqual(core.prompt_builder._ccb_presence_line("u1"), "")
        self._assert_absent(text)

    def test_group_chat(self):
        core = _core()
        _mood(core)
        _in_scene(core)
        text = core.build_injection("u1", is_group=True)
        self._assert_absent(text)

    def test_presence_switch_off(self):
        core = _core(ccb_presence=False)
        _mood(core)
        text = core.build_injection("u1")
        self.assertEqual(core.prompt_builder._ccb_presence_line("u1"), "")
        self._assert_absent(text)

    def test_minor_persona(self):
        core = _core(persona=MINOR)
        _mood(core)
        self._assert_absent(core.build_injection("u1"))

    def test_male_persona(self):
        core = _core(persona=MALE)
        _mood(core)
        self._assert_absent(core.build_injection("u1"))

    def test_ccb_off_keeps_the_other_three_modes_untouched(self):
        """ccb 关掉时这条注入必须与旧版一致：任何模式下都不多一个字。"""
        for mode in ("mood_only", "medium", "full"):
            with self.subTest(mode=mode):
                core = _core(ccb_on=False, inject_activity_context=mode)
                _mood(core)
                self._assert_absent(core.build_injection("u1"))


class Significance(unittest.TestCase):
    """显著度必须够高：token 预算裁剪时它是先被保住的那一批。"""

    def _presence_salience(self, sents) -> float:
        for text, salience, *_ in sents:
            # 认这句常驻事实自己的开头，不认「欲望」二字：full 模式里身体/状态那句
            # 会先写「社交的欲望也在抬头」，按两个字找会量到它的 4.0 而不是这句的 9.5。
            if text and (
                "她此刻的欲望" in text
                or "她此刻没有那个心思" in text
                or "她正在亲密里" in text
            ):
                return float(salience)
        self.fail(f"组装结果里没有常驻状态句：{sents!r}")
        return 0.0

    def test_medium_and_full_keep_it_high(self):
        core = _core()
        _mood(core)
        builder = core.prompt_builder
        for name, builder_fn in (
            ("medium", builder._build_medium),
            ("full", builder._build_full),
        ):
            with self.subTest(mode=name):
                salience = self._presence_salience(
                    builder_fn("u1", False, [], {}, "", {})
                )
                self.assertGreaterEqual(salience, 9.0)
                self.assertLess(salience, 10.0, "不该压过场景/称呼那些必需品")


class BadData(unittest.TestCase):
    """拿不到数据 / 坏值 → 空串或少说一句，绝不抛、绝不写 nan。"""

    def test_broken_scope_returns_empty(self):
        core = _core()
        _mood(core)
        core._scope = object()  # 连 peek_user 都没有
        self.assertEqual(core.prompt_builder._ccb_presence_line("u1"), "")

    def test_nan_readings_do_not_reach_the_prompt(self):
        core = _core()
        core._scope.user_state("u1")["mood"] = {
            "libido": float("nan"), "base_libido": "不是数字",
        }
        line = core.prompt_builder._ccb_presence_line("u1")
        self.assertNotIn("nan", line.lower())
        # v3.1.66：常驻句现在由她自己的 private_life 出结论，可能是「想」也可能是
        # 「没那个心思」，但绝不允许是坏值推出来的半句话。
        self.assertTrue(
            ("她此刻的欲望" in line) or ("没有那个心思" in line), line
        )
        self.assertNotRegex(line, r"\d+/\d+")

    def test_no_profile_means_nothing_to_say(self):
        core = _core()
        self.assertEqual(core.prompt_builder._ccb_presence_line("stranger"), "")


class NewSwitch(unittest.TestCase):
    def test_default_on_and_round_trips(self):
        self.assertTrue(HumanoidConfig.from_raw({}).ccb_presence)
        self.assertFalse(HumanoidConfig.from_raw({"ccb_presence": False}).ccb_presence)

    def test_schema_registers_it_as_a_bool_default_on(self):
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        self.assertIn("ccb_presence", schema)
        self.assertEqual(schema["ccb_presence"]["type"], "bool")
        self.assertIs(schema["ccb_presence"]["default"], True)
        self.assertIn("欲望", schema["ccb_presence"]["description"])
        # 面板顺序的不变量（test_ccb.py 也盯着这条）：ccb 组之后只能还是 ccb_ 项。
        keys = list(schema)
        idx = keys.index("ccb")
        strays = [k for k in keys[idx:] if k != "ccb" and not k.startswith("ccb_")]
        self.assertEqual(strays, [])


class DailyCapRegression(unittest.TestCase):
    """P0：第 8 次之后 `ccb_turns` 卡死、第二天再也进不去。

    根因链：`decay_satisfy` 只被 `advance_satisfy` 调（那是"真的进场景"才走的路），
    而"进场景"的条件里又有 `turns_today < 8`。打满 8 次之后两条路互为前提，
    `ccb_turns` 永久停在 8。修法是在读路径、进 `evaluate` 之前先按天滚一次。
    """

    def test_roll_is_a_noop_within_the_same_day(self):
        core = _core()
        _mood(core)
        state = _state(core)
        layer = EmotionLayer(core)
        now = core.now_epoch()
        state["ccb_day"] = float(ccb._day_index(now, core.clock.tz))
        state["ccb_turns"] = 3.0
        state["ccb_satisfy"] = 50.0
        self.assertFalse(layer._roll_ccb_day(state, now), "同一天不该动状态")
        self.assertEqual(float(state["ccb_turns"]), 3.0)

    def test_roll_resets_the_counter_across_days(self):
        core = _core()
        _mood(core)
        state = _state(core)
        layer = EmotionLayer(core)
        now = core.now_epoch()
        state["ccb_day"] = float(ccb._day_index(now, core.clock.tz))
        state["ccb_turns"] = 8.0
        state["ccb_satisfy"] = 80.0
        self.assertTrue(layer._roll_ccb_day(state, now + 86400.0))
        self.assertEqual(float(state["ccb_turns"]), 0.0, "「一天 8 次」不能变成「一辈子 8 次」")
        self.assertLess(float(state["ccb_satisfy"]), 80.0)

    def _capped_state(self, core) -> dict:
        state = _state(core)
        now = core.now_epoch()
        gate = now - ccb.CCB_COOLDOWN_SECONDS - 60.0
        state["ccb_turns"] = 8.0
        state["ccb_day"] = float(ccb._day_index(now, core.clock.tz))
        state["ccb_satisfy"] = 0.0
        state["ccb_gate_at"] = gate
        state["ccb_last_at"] = gate
        return state

    def test_the_counter_rolls_on_the_read_path(self):
        core = _core()
        _mood(core, libido=47.0)
        state = self._capped_state(core)
        # 当天：封顶，进不去，计数也不该变（这里没有跨天）
        core.build_injection("u1")
        self.assertEqual(float(state["ccb_turns"]), 8.0)
        # 第二天：即使这一轮仍然进不去（没有亲密信号），计数也必须已经回到 0
        core.clock.advance(days=1)
        core.build_injection("u1")
        self.assertEqual(float(state["ccb_turns"]), 0.0)

    def test_she_can_enter_again_the_next_day(self):
        core = _core()
        _mood(core, libido=47.0)
        state = self._capped_state(core)
        core.build_injection("u1")
        self.assertEqual(float(state.get("ccb_stage", 0.0) or 0.0), 0.0, "当天已经封顶")
        core.clock.advance(days=1)
        state["ccb_intimacy_at"] = core.now_epoch()  # 第二天有亲密信号
        state["ccb_consent_state"] = ccb.CONSENT_ACTIVE
        state["ccb_consent_at"] = core.now_epoch()
        state["ccb_consent_active_at"] = core.now_epoch()
        state["ccb_activity_at"] = core.now_epoch()
        core.build_injection("u1")
        self.assertGreater(
            float(state.get("ccb_stage", 0.0) or 0.0), 0.0,
            "第二天必须能重新进场景（否则就是 `ccb_turns` 永久卡死的 P0）",
        )
        self.assertEqual(
            float(state.get("ccb_day", 0.0) or 0.0),
            float(ccb._day_index(core.now_epoch(), core.clock.tz)),
            "跨天滚动必须把 ccb_day 推到今天",
        )


class IntimateSceneLine(unittest.TestCase):
    """场内推进那句：开关关 / 不在场景 / 群里，都不许漏出数值。

    这条线的失败方式全是静默的——注入多一句少一句不会报错，只会让模型在场景里
    凭想象编进度，或者在群聊里说出不该出现的细节。
    """

    def _climax(self, **extra):
        value = {
            "started": True, "arousal": 62.0, "climax_count": 1,
            "stamina": 48.0, "phase": "climb",
        }
        value.update(extra)
        return value

    def test_off_by_default(self):
        core = _core()
        _mood(core)
        self.assertEqual(core.prompt_builder._intimate_scene_line("u1"), "")

    def test_on_without_scene_state_stays_quiet(self):
        core = _core(intimate_enabled=True)
        _mood(core)
        _in_scene(core)
        # ccb 场景在推进、但没有 desire_climax 这份场内状态：不说话。
        self.assertEqual(core.prompt_builder._intimate_scene_line("u1"), "")

    def test_without_consent_it_stays_quiet(self):
        core = _core(intimate_enabled=True)
        _mood(core)
        state = _in_scene(core)
        state["ccb_consent_state"] = 0.0
        state["desire_climax"] = self._climax()
        self.assertEqual(core.prompt_builder._intimate_scene_line("u1"), "")

    def test_minor_persona_is_gated(self):
        """场景进行中换人设：同意状态还在，但未成年/血缘人设不许看到场内数值。"""
        core = _core(intimate_enabled=True, persona=MINOR)
        _mood(core)
        state = _in_scene(core)
        state["desire_climax"] = self._climax(arousal=90.0)
        self.assertEqual(core.prompt_builder._intimate_scene_line("u1"), "")

    def test_male_persona_is_gated(self):
        core = _core(intimate_enabled=True, persona=MALE)
        _mood(core)
        state = _in_scene(core)
        state["desire_climax"] = self._climax(arousal=90.0)
        self.assertEqual(core.prompt_builder._intimate_scene_line("u1"), "")

    def test_whitelist_denies_the_line(self):
        core = _core(intimate_enabled=True, ccb_allowed_users=["999"])
        _mood(core)
        state = _in_scene(core)
        state["desire_climax"] = self._climax(arousal=90.0)
        self.assertEqual(core.prompt_builder._intimate_scene_line("u1"), "")

    def test_group_only_gets_a_vague_hint(self):
        core = _core(intimate_enabled=True)
        _mood(core)
        state = _in_scene(core)
        state["desire_climax"] = self._climax()
        line = core.prompt_builder._intimate_scene_line("u1", is_group=True)
        self.assertTrue(line)
        self.assertNotRegex(line, r"\d")

    def test_private_scene_speaks_without_readings(self):
        core = _core(intimate_enabled=True)
        _mood(core)
        state = _in_scene(core)
        # 78 是「临近\u9ad8\u6f6e」的阈值：到了这一档提示词才有话可说。
        state["desire_climax"] = self._climax(arousal=90.0)
        line = core.prompt_builder._intimate_scene_line("u1")
        self.assertTrue(line)
        self.assertNotRegex(line, r"\d")

    def test_the_line_reaches_the_prompt(self):
        core = _core(intimate_enabled=True)
        _mood(core)
        state = _in_scene(core)
        state["desire_climax"] = self._climax()
        line = core.prompt_builder._intimate_scene_line("u1")
        self.assertIn(line, core.build_injection("u1"))


if __name__ == "__main__":
    unittest.main()
