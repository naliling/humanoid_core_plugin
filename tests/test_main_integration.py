"""main.py 的集成测试：把 Star 真正实例化，逐条驱动指令与钩子。

main.py 用的是相对导入（AstrBot 以 `data.plugins.<dir>.main` 载入插件），
所以这里给插件目录造一个合成包名再加载，等价于框架里的导入方式。
没有 astrbot / aiohttp 的环境自动跳过。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path

from .astrbot_stub import install as install_astrbot_stub
from .fakes import FakeContext, FakePersonaManager, FakeProvider, fake_persona

# 真实环境里 AstrBot 自己会把这些模块准备好；只有在缺框架的机器上才需要补。
install_astrbot_stub()

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
PKG_NAME = "_humanoid_plugin_under_test"


def _load_main():
    if PKG_NAME + ".main" in sys.modules:
        return sys.modules[PKG_NAME + ".main"]
    package = types.ModuleType(PKG_NAME)
    package.__path__ = [str(PLUGIN_ROOT)]
    sys.modules[PKG_NAME] = package
    spec = importlib.util.spec_from_file_location(PKG_NAME + ".main", PLUGIN_ROOT / "main.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


try:  # pragma: no cover - 取决于运行环境
    main_module = _load_main()
    SKIP_REASON = ""
except Exception as exc:  # pragma: no cover
    main_module = None
    SKIP_REASON = f"无法加载 main.py（缺少 astrbot 或 aiohttp）：{exc}"


class FakeResult:
    """消息发送结果的替身。

    真实 `MessageEventResult` 有 `result_content_type` 与 `get_plain_text()`，
    main.py 的 `note_her_reply` / `capture_reply_on_send` 两条钩子都靠这两个判断
    「这是不是她说的话」。替身必须照单全收，否则那些钩子在测试里会被误判成
    「不是 LLM 结果」而静默跳过。
    """

    def __init__(self, text: str, content_type: str = "LLM_RESULT") -> None:
        self.text = text
        self.result_content_type = type("CT", (), {"name": content_type})()

    def get_plain_text(self) -> str:
        return self.text


class FakeEvent:
    """只实现 main.py 真正用到的那几个方法。"""

    def __init__(
        self,
        message: str,
        sender: str = "10001",
        self_id: str = "99999",
        private: bool = True,
        admin: bool = False,
        sender_name: str = "",
        raw_text: str = "",
        wake_command: bool = True,
    ) -> None:
        self.message_str = message
        self._sender = sender
        self._self_id = self_id
        self._private = private
        self._admin = admin
        self._sender_name = sender_name
        # 唤醒标志：真实框架在 waking_check 里设置，指令只有当它为真时才执行。
        self.is_at_or_wake_command = wake_command
        # 消息链里的原始文本（未经唤醒前缀裁剪）。空时不造 message_obj，
        # 与旧版测试保持兼容。
        if raw_text:
            self.message_obj = type("MsgObj", (), {
                "message": [type("Plain", (), {"text": raw_text})()],
            })()
        self.unified_msg_origin = f"aiocqhttp:{'private' if private else 'group'}:{sender}"
        self.sent: list[str] = []
        self._extras: dict = {}
        self._stopped = False

    def get_sender_id(self) -> str:
        return self._sender

    def get_sender_name(self) -> str:
        return self._sender_name

    def get_self_id(self) -> str:
        return self._self_id

    def get_group_id(self) -> str:
        return "" if self._private else "2000"

    def is_private_chat(self) -> bool:
        return self._private

    def is_admin(self) -> bool:
        return self._admin

    def plain_result(self, text: str) -> FakeResult:
        return FakeResult(text)

    async def send(self, result: FakeResult) -> None:
        self.sent.append(result.text)

    def set_extra(self, key, value) -> None:
        self._extras[key] = value

    def get_extra(self, key=None, default=None):
        if key is None:
            return self._extras
        return self._extras.get(key, default)

    def stop_event(self) -> None:
        self._stopped = True

    def is_stopped(self) -> bool:
        return self._stopped


class FakeProviderRequest:
    def __init__(self, system_prompt: str = "", prompt: str = "") -> None:
        self.system_prompt = system_prompt
        self.prompt = prompt
        self.contexts: list = []
        self.extra_user_content_parts: list = []


def injected_text(req) -> str:
    """把 req 这一轮真正发给模型的内容拼起来：system_prompt + 临时内容块。"""
    parts = getattr(req, "extra_user_content_parts", []) or []
    return req.system_prompt + "\n" + "\n".join(getattr(p, "text", "") for p in parts)


GOOD_SCHEDULE = json.dumps(
    [
        {"start": "00:00", "end": "08:00", "event": "睡眠", "location": "卧室", "emotion": "平静", "energy_rate": 0.15},
        {"start": "08:00", "end": "18:00", "event": "工作", "location": "书房", "emotion": "专注", "energy_rate": -0.1},
        {"start": "18:00", "end": "24:00", "event": "休闲", "location": "客厅", "emotion": "轻松", "energy_rate": 0.05},
    ],
    ensure_ascii=False,
)


async def collect(generator) -> list[str]:
    return [item.text async for item in generator]


@unittest.skipIf(main_module is None, SKIP_REASON)
class MainIntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.provider = FakeProvider("p1", reply=GOOD_SCHEDULE)
        self.ctx = FakeContext(chat_providers=[self.provider], persona_manager=FakePersonaManager(default=fake_persona("Alice", "Default persona")))
        self.raw = {
            "timezone_city": "北京",
            "schedule_provider_name": "p1",
            "admin_qq": ["10001"],
            "state_flush_interval_seconds": 1,
        }
        # 不碰真实数据目录：直接替换 Star 用的路径
        main_module.get_astrbot_data_path = lambda: str(self.tmp)
        self.star = main_module.HumanoidCore(self.ctx, self.raw)
        await self.star.initialize()
        await self.star._core_for_event(FakeEvent("setup", self_id="99999"))

    async def asyncTearDown(self) -> None:
        await self.star.terminate()

    # ---------- 指令 ----------

    async def test_status_command(self):
        out = await collect(self.star.cmd_status(FakeEvent("/你的状态")))
        self.assertEqual(len(out), 1)
        self.assertIn("精力", out[0])
        self.assertIn("城市", out[0])

    async def test_settings_writes_throttle_numbers_as_ints(self):
        """/拟人 设置 间隔 45 必须存成 int 45，不能是字符串 "45"。"""
        out = await collect(self.star.cmd_settings(FakeEvent("拟人 设置 间隔 45")))
        self.assertIn("已设为", out[-1])
        self.assertIsInstance(self.star._config_box.raw["schedule_min_interval_minutes"], int)
        self.assertEqual(self.star._config.schedule_min_interval_minutes, 45)
        self.assertEqual(self.star._config_box.raw["schedule_min_interval_minutes"], 45)

    async def test_settings_accepts_the_legacy_no_space_form(self):
        """老的连写形式（直接调用/旧文本）也认，别把已经能用的写法规坏。"""
        out = await collect(self.star.cmd_settings(FakeEvent("/拟人设置 间隔 30")))
        self.assertIn("已设为", out[-1])
        self.assertEqual(self.star._config.schedule_min_interval_minutes, 30)

    async def test_settings_rejects_non_numeric_throttle_value(self):
        out = await collect(self.star.cmd_settings(FakeEvent("拟人 设置 预算 一堆")))
        self.assertIn("不是这一项能接受的值", out[-1])
        self.assertNotIn("llm_daily_call_budget", self.star._config_box.raw)

    async def test_settings_shows_throttle_line(self):
        # 真实会话里组指令是「拟人 设置」（中间一个空格），这里按真形态驱动。
        out = await collect(self.star.cmd_settings(FakeEvent("拟人 设置")))
        self.assertIn("调用节流", out[0])
        self.assertIn("间隔", out[0])

    async def test_settings_missing_value_shows_current(self):
        """不带值时友好回显当前值，而不是报「不是这一项能接受的值」。"""
        out = await collect(self.star.cmd_settings(FakeEvent("拟人 设置 间隔")))
        self.assertIn("现在是", out[-1])
        self.assertIn("拟人 设置 间隔", out[-1])

    async def test_char_name_uses_the_argument_only(self):
        """真形态 `/拟人 参照名称 小雨` 只把「小雨」当名字，别把整串塞进去。"""
        out = await collect(self.star.cmd_set_char_name(FakeEvent("拟人 参照名称 小雨")))
        self.assertIn("小雨", out[-1])
        core = self.star._core(FakeEvent("/你的状态"))
        self.assertEqual(core.char_name(), "小雨")
        # 不带参数：显示当前名字 + 用法，不改名字
        shown = await collect(self.star.cmd_set_char_name(FakeEvent("拟人 参照名称")))
        self.assertIn("当前参照名称：小雨", shown[0])
        self.assertEqual(core.char_name(), "小雨")

    async def test_gate_is_installed_and_shared(self):
        """闸门挂在全局网关上：所有 bot 共用同一份预算。"""
        self.assertIsNotNone(self.star.call_gate)
        self.assertIs(self.star.gateway.gate, self.star.call_gate)

    async def test_on_message_releases_idle_silence(self):
        self.star.call_gate.note_interaction(12345.0)
        snap = self.star.call_gate.snapshot()
        self.assertFalse(snap["never_interacted"], "一条真实消息就该松开静默")

    async def test_help_lists_diagnose(self):
        out = await collect(self.star.cmd_help(FakeEvent("/拟人 帮助")))
        self.assertIn("/拟人 诊断", out[0])
        self.assertIn("/拟人 参照名称", out[0])
        self.assertIn(main_module.__version__, out[0])

    async def test_mood_commands(self) -> None:
        self.raw["ccb"] = True
        self.star._config_box.reload(self.raw)
        group_event = FakeEvent("/好感度", private=False)
        private_event = FakeEvent("/好感度", private=True)
        core = self.star._core(private_event)
        summary = core.mood.intimacy_summary("10001")
        self.assertTrue(summary)

        group = (await collect(self.star.cmd_mood(group_event)))[0]
        private = (await collect(self.star.cmd_mood(private_event)))[0]
        self.assertIn("情绪档案", group)
        self.assertNotIn("亲近欲", group)
        self.assertNotIn("门槛", group)
        self.assertNotIn(summary, group)
        self.assertIn("亲近欲", private)
        self.assertIn("门槛", private)
        self.assertIn(summary, private)

        group_detail = (await collect(
            self.star.cmd_mood_detail(FakeEvent("/情绪详情", private=False))
        ))[0]
        private_detail = (await collect(
            self.star.cmd_mood_detail(FakeEvent("/情绪详情", private=True))
        ))[0]
        self.assertIn("情绪详细档案", group_detail)
        self.assertNotIn("亲近欲", group_detail)
        self.assertNotIn("门槛", group_detail)
        self.assertNotIn(summary, group_detail)
        self.assertIn("亲近欲", private_detail)
        self.assertIn("门槛", private_detail)
        self.assertIn(summary, private_detail)
        self.assertIn("暂无情绪", (await collect(self.star.cmd_mood_log(FakeEvent("/情绪日志"))))[0])

    async def test_time_command(self):
        out = await collect(self.star.cmd_time(FakeEvent("/时间 上海")))
        self.assertIn("上海", out[0])
        bad = await collect(self.star.cmd_time(FakeEvent("/时间 火星")))
        self.assertIn("认不出城市", bad[0])
        default = await collect(self.star.cmd_time(FakeEvent("/时间")))
        self.assertIn("北京", default[0])

    async def test_nickname_command(self):
        out = await collect(self.star.cmd_set_nickname(FakeEvent("/叫我 小灵")))
        self.assertIn("小灵", out[0])
        core = self.star._core(FakeEvent("/你的状态"))
        self.assertEqual(core.mood.nickname("10001"), "小灵")
        # 已有称呼的人再发空 /叫我：告诉他现状与来路，不让人重复设
        shown = await collect(self.star.cmd_set_nickname(FakeEvent("/叫我")))
        self.assertIn("现在叫你「小灵」", shown[0])
        self.assertIn("你自己设的", shown[0])
        missing = await collect(self.star.cmd_set_nickname(FakeEvent("/叫我", sender="8888")))
        self.assertIn("用法", missing[0])
        too_long = await collect(self.star.cmd_set_nickname(FakeEvent("/叫我 " + "长" * 40)))
        self.assertIn("太长", too_long[0])
        # 已有称呼的人，自动认定硬塞也塞不进去
        core.mood.auto_nickname("10001", "谁都不许改的名")  # 已非空，不碰
        self.assertEqual(core.mood.nickname("10001"), "小灵")

    async def test_nickname_lands_in_persona_scope_after_message(self):
        """冷缓存下 /叫我 也必须写进人格桶，而不是本角色桶。"""
        from .fakes import FakeConversationManager, FakePersonaManager, fake_persona

        self.ctx.persona_manager = FakePersonaManager(
            personas={"a": fake_persona("Alice", "Persona A")}
        )
        conversations = FakeConversationManager({})
        self.ctx.conversation_manager = conversations
        event = FakeEvent("/叫我 宝宝", sender="3881756548")
        conversations.binding[event.unified_msg_origin] = "a"
        out = await collect(self.star.cmd_set_nickname(event))
        self.assertIn("宝宝", out[0])

        core = await self.star._core_for_event(FakeEvent("/你的状态", sender="3881756548"))
        self.assertEqual(core.mood.nickname("3881756548"), "宝宝")
        data = core._state_store.data
        bucket = data.get("persona_relations", {}).get("persona-id:a", {}).get("users", {})
        self.assertEqual(bucket.get("3881756548", {}).get("nickname"), "宝宝")
        # 再走一次消息钩子，账号别名不能被清掉
        await self.star.on_message(FakeEvent("在吗", sender="3881756548"))
        self.assertEqual(core.mood.nickname("3881756548"), "宝宝")

    async def test_bots_with_same_persona_share_core_before_self_id_routing(self):
        from .fakes import FakeConversationManager, FakePersonaManager, fake_persona

        self.ctx.persona_manager = FakePersonaManager(
            personas={"a": fake_persona("Alice", "Persona A")}
        )
        conversations = FakeConversationManager({})
        self.ctx.conversation_manager = conversations
        first_event = FakeEvent("hello", sender="user-a", self_id="3632823490")
        second_event = FakeEvent("hello", sender="user-b", self_id="3989477337")
        conversations.binding[first_event.unified_msg_origin] = "a"
        conversations.binding[second_event.unified_msg_origin] = "a"

        first = await self.star._core_for_event(first_event)
        count_after_first = len(self.star.role_manager.get_all())
        second = await self.star._core_for_event(second_event)

        self.assertIs(first, second)
        self.assertEqual(len(self.star.role_manager.get_all()), count_after_first)
        identity = "persona-id:a"
        self.assertEqual(self.star._state_store.data["persona_core_roles"][identity], first.role_id)
        self.assertEqual(self.star._state_store.data["persona_role_aliases"]["3989477337"], [identity])
        self.assertNotIn("3989477337", self.star._state_store.data["roles"])

        unresolved = await self.star._core_for_event(
            FakeEvent("hello", sender="user-c", self_id="unknown_selfid")
        )
        self.assertIsNone(unresolved)
        self.assertEqual(len(self.star.role_manager.get_all()), count_after_first)
        self.assertNotIn("unknown_selfid", self.star._state_store.data["roles"])
        self.assertIsNot(unresolved, first)

    async def test_one_bot_switching_personas_does_not_replace_first_core_cache(self):
        from .fakes import FakeConversationManager, FakePersonaManager, fake_persona

        self.ctx.persona_manager = FakePersonaManager(
            personas={
                "a": fake_persona("Alice", "Persona A"),
                "b": fake_persona("Bob", "Persona B"),
            }
        )
        conversations = FakeConversationManager({})
        self.ctx.conversation_manager = conversations
        first_event = FakeEvent("hello", sender="user-a", self_id="3632823490")
        second_event = FakeEvent("hello", sender="user-b", self_id="3632823490")
        conversations.binding[first_event.unified_msg_origin] = "a"
        conversations.binding[second_event.unified_msg_origin] = "b"
        source = self.star.persona_source

        first = await self.star._core_for_event(first_event)
        self.assertEqual(first.char_name(), "Alice")
        self.assertEqual(source.cached_name(first.role_id), "Alice")
        second = await self.star._core_for_event(second_event)

        self.assertIsNot(first, second)
        self.assertEqual(source.umo_for(first.role_id), first_event.unified_msg_origin)
        self.assertEqual(source.cached_name(first.role_id), "Alice")
        self.assertEqual(source.umo_for(second.role_id), second_event.unified_msg_origin)
        self.assertEqual(second.char_name(), "Bob")
        self.assertEqual(source.cached_name(second.role_id), "Bob")

    async def test_view_schedule(self):
        out = await collect(self.star.cmd_view_schedule(FakeEvent("/查看日程")))
        self.assertIn("日程", out[0])
        self.assertIn("动态日程", out[0], "要说明只排到当前这段，不预排未来")

    # ---------- 权限 ----------

    async def test_admin_commands_reject_outsiders(self):
        stranger = FakeEvent("拟人 诊断", sender="777")
        out = await collect(self.star.cmd_diagnose(stranger))
        self.assertIn("权限不足", out[0])

    async def test_astrbot_admin_is_accepted(self):
        event = FakeEvent("拟人 诊断", sender="777", admin=True)
        out = await collect(self.star.cmd_diagnose(event))
        self.assertIn("拟人诊断", out[0])

    async def test_diagnose_hides_the_model_id_list_unless_debug(self):
        """issue #11 第 1 条：默认只给主模型 + 回退模型，id 长列表要开 debug 才看。"""
        out = await collect(self.star.cmd_diagnose(FakeEvent("拟人 诊断")))
        self.assertNotIn("可用对话模型 id", out[0])
        self.assertIn("本次实际将使用", out[0])

    async def test_diagnose_report_content(self):
        # `_config` 是只读 property（engine 与插件共用同一个 config box），改配置只能走 box。

        self.star._config_box.reload({**self.raw, "debug_mode": True})
        out = await collect(self.star.cmd_diagnose(FakeEvent("拟人 诊断")))
        report = out[0]
        self.assertIn("可用对话模型 id", report)
        self.assertIn("p1", report)
        self.assertIn("本次实际将使用", report)

    async def test_reload_config(self):
        self.raw["inject_activity_context"] = "full"
        out = await collect(self.star.cmd_reload(FakeEvent("/重载配置")))
        self.assertIn("配置已重载", out[0])
        self.assertEqual(self.star.engine.config.inject_activity_context, "full")

    async def test_reset_schedule_reports_result(self):
        out = await collect(self.star.cmd_reset_schedule(FakeEvent("/重置日程")))
        self.assertIn("正在决定下一段", out[0])
        self.assertIn("新的一段已排好", out[-1])

    async def test_reset_schedule_reports_failure(self):
        """模型挂了也不失败：按身体现排一段，并指路诊断。"""
        self.provider.error = RuntimeError("connection refused")
        self.raw["schedule_allow_global_fallback"] = False
        self.star.engine.reload_config(self.raw)
        out = await collect(self.star.cmd_reset_schedule(FakeEvent("/重置日程")))
        self.assertIn("按身体现排", out[-1])
        self.assertIn("拟人 诊断", out[-1])

    async def test_reset_state_and_mood(self):
        out = await collect(self.star.cmd_reset_state(FakeEvent("/重置状态")))
        self.assertIn("已重置", out[0])
        out2 = await collect(self.star.cmd_reset_mood(FakeEvent("/重置情绪")))
        self.assertIn("好感度", out2[0])

    async def test_set_and_batch_affection(self):
        out = await collect(self.star.cmd_set_affection(FakeEvent("/设置好感度 88")))
        self.assertIn("88", out[0])
        bad = await collect(self.star.cmd_set_affection(FakeEvent("/设置好感度 999")))
        self.assertIn("0-100", bad[0])
        usage = await collect(self.star.cmd_set_affection(FakeEvent("/设置好感度")))
        self.assertIn("用法", usage[0])
        batch = await collect(
            self.star.cmd_batch_affection(FakeEvent("/批量好感度 111:30, 222:200"))
        )
        self.assertIn("1 个用户", batch[0])
        self.assertIn("跳过", batch[0])

    async def test_list_nicknames(self):
        empty = await collect(self.star.cmd_list_nicknames(FakeEvent("/查看所有昵称")))
        self.assertIn("暂无昵称", empty[0])
        core = self.star._core(FakeEvent("/你的状态"))
        core.mood.set_nickname("555", "阿五")
        out = await collect(self.star.cmd_list_nicknames(FakeEvent("/查看所有昵称")))
        self.assertIn("阿五", out[0])
        self.assertIn("用户自设", out[0])
        # v3.1.61：自动认定只给已经有档案的人，先建档案
        core.mood._scope.set_user("556", "affection", 40)
        core.mood.auto_nickname("556", "自动的")
        out = await collect(self.star.cmd_list_nicknames(FakeEvent("/查看所有昵称")))
        self.assertIn("自动的（自动认定）", out[0])
        self.assertIn("阿五（用户自设）", out[0])

    # ---------- 称呼自动认定（v2.19.0） ----------

    async def test_auto_nickname_fills_once_on_message(self):
        # v3.1.61：只给**已经有档案**的人认定称呼（档案由真实互动建立），
        # 先给这个人造一份档案，再验证首条消息就把名片名记下来。
        core = self.star._core(FakeEvent("/你的状态"))
        core.mood._scope.set_user("7101", "affection", 40)
        await self.star.on_message(FakeEvent("你好呀", sender="7101", sender_name="阿哲"))
        self.assertEqual(core.mood.nickname("7101"), "阿哲")
        self.assertEqual(core.mood.nickname_source("7101"), "auto")
        # 换了群名片也不会改口
        await self.star.on_message(FakeEvent("在吗", sender="7101", sender_name="改名了"))
        self.assertEqual(core.mood.nickname("7101"), "阿哲")

    async def test_auto_nickname_never_touches_user_set_one(self):
        await collect(self.star.cmd_set_nickname(FakeEvent("/叫我 小灵", sender="7102")))
        core = self.star._core(FakeEvent("/你的状态"))
        self.assertEqual(core.mood.nickname_source("7102"), "user")
        await self.star.on_message(FakeEvent("你好", sender="7102", sender_name="QQ昵称别认"))
        self.assertEqual(core.mood.nickname("7102"), "小灵")

    async def test_auto_nickname_rejects_junk_names(self):
        for index, junk in enumerate(("N/A", "123456789", "😀😘❤️", "李 白", "这是一个长得不能再长的QQ昵称")):
            await self.star.on_message(FakeEvent("你好", sender=f"710{index}", sender_name=junk))
        core = self.star._core(FakeEvent("/你的状态"))
        for index in range(5):
            self.assertEqual(core.mood.nickname(f"710{index}"), "", f"垃圾名被认了: {junk!r}")

    async def test_auto_nickname_disabled_by_config(self):
        self.raw["auto_nickname"] = False
        self.star._config_box.reload(self.raw)
        await self.star.on_message(FakeEvent("你好", sender="7110", sender_name="小芳"))
        core = self.star._core(FakeEvent("/你的状态"))
        self.assertEqual(core.mood.nickname("7110"), "")

    async def test_junk_name_still_allows_later_valid_one(self):
        """第一条消息名片是垃圾不认；之后来了个像样的名字才认——只填空白不拦以后。"""
        await self.star.on_message(FakeEvent("你好", sender="7111", sender_name="123"))
        core = self.star._core(FakeEvent("/你的状态"))
        self.assertEqual(core.mood.nickname("7111"), "")
        await self.star.on_message(FakeEvent("早", sender="7111", sender_name="阿早"))
        self.assertEqual(core.mood.nickname("7111"), "阿早")

    async def test_once_set_never_retriggered_across_restart(self):
        """设置过一次就只有一次：落盘重启后依然如此，名片再怎么变也不改口；
        唯一能再改的是用户自己发 /叫我。"""
        # v3.1.61：先有档案才会被认定称呼
        self.star._core(FakeEvent("/你的状态")).mood._scope.set_user("7130", "affection", 40)
        await self.star.on_message(FakeEvent("你好", sender="7130", sender_name="阿哲"))
        await self.star.terminate()
        # 模拟重启：同一数据目录再造一个实例，称呼从 state.json 读回
        star2 = main_module.HumanoidCore(self.ctx, self.raw)
        await star2.initialize()
        try:
            await star2.on_message(FakeEvent("在吗", sender="7130", sender_name="换了的名片"))
            await star2.on_message(FakeEvent("再来一条", sender="7130", sender_name="N/A"))
            core2 = star2._core(FakeEvent("/你的状态"))
            self.assertEqual(core2.mood.nickname("7130"), "阿哲")
            self.assertEqual(core2.mood.nickname_source("7130"), "auto")
            # 用户自己重新设置是唯一的例外
            out = await collect(star2.cmd_set_nickname(FakeEvent("/叫我 小灵", sender="7130")))
            self.assertIn("小灵", out[0])
            self.assertEqual(core2.mood.nickname("7130"), "小灵")
            self.assertEqual(core2.mood.nickname_source("7130"), "user")
            await star2.on_message(FakeEvent("又一条", sender="7130", sender_name="又换的名片"))
            self.assertEqual(core2.mood.nickname("7130"), "小灵")
        finally:
            await star2.terminate()
            self.star = star2  # teardown 再终止一次是幂等的

    async def test_injection_without_nickname_does_not_nudge_asking(self):
        """旧版「还没问过TA叫什么」会被模型当待办逢人就问名字：这行必须在任何注入里消失。"""
        req = FakeProviderRequest("")
        await self.star.inject_context(FakeEvent("你好", sender="7120"), req)
        self.assertNotIn("还没问过", injected_text(req))
        self.assertNotIn("叫什么", injected_text(req))
        # 认下名字后同一个位置换成「对TA的称呼是X」
        await self.star.on_message(FakeEvent("你好", sender="7120", sender_name="阿名"))
        req2 = FakeProviderRequest("")
        await self.star.inject_context(FakeEvent("在吗", sender="7120"), req2)
        self.assertIn("对TA的称呼是「阿名」", injected_text(req2))

    async def test_user_set_nickname_overrides_identified_sender_name(self):
        self.raw["auto_identify_user"] = True
        self.star.engine.reload_config(self.raw)
        self.assertTrue(self.star._config.auto_identify_user)
        user_id = "7121"
        await collect(self.star.cmd_set_nickname(FakeEvent("/叫我 宝宝", sender=user_id, sender_name="灰凝·陌")))

        req = FakeProviderRequest("")
        await self.star.inject_context(FakeEvent("该叫我啥？", sender=user_id, sender_name="灰凝·陌"), req)
        content = injected_text(req)
        self.assertIn("对宝宝的称呼是「宝宝」", content)
        self.assertIn("〔humanoid_core:用户自设称呼优先〕", req.system_prompt)
        self.assertIn("之后需要称呼对方时使用「宝宝」", req.system_prompt)
        self.assertNotIn("灰凝", content)

    async def test_auto_nickname_does_not_enable_user_priority_rule(self):
        self.raw["auto_identify_user"] = True
        self.star.engine.reload_config(self.raw)
        self.assertTrue(self.star._config.auto_identify_user)
        user_id = "7122"
        core = self.star._core(FakeEvent("你好", sender=user_id))
        core.mood._scope.ensure_user(user_id)
        self.assertEqual(core.mood.auto_nickname(user_id, "阿哲"), "阿哲")

        req = FakeProviderRequest("")
        await self.star.inject_context(FakeEvent("在吗", sender=user_id, sender_name="灰凝"), req)
        content = injected_text(req)
        self.assertNotIn("〔humanoid_core:用户自设称呼优先〕", content)
        self.assertIn("对灰凝的称呼是「阿哲」", content)

    async def test_goodbye_message_does_not_suppress_core_reply(self):
        event = FakeEvent("晚安")
        self.star._closing_decision = lambda *_: self.fail("closing guard must not run")
        req = FakeProviderRequest("")
        await self.star.inject_context(event, req)
        self.assertFalse(event.is_stopped())

    # ---------- 钩子 ----------

    async def test_conversation_time_gap_is_injected_and_retry_safe(self):
        self.raw["input_state_enabled"] = False
        self.star.engine.reload_config(self.raw)
        core = self.star._core(FakeEvent("第一条"))
        self.assertIsNone(main_module._update_conversation_time(core, "10001", "private:10001", 1000))
        gap = main_module._update_conversation_time(core, "10001", "private:10001", 1037)
        self.assertEqual(gap, 37)
        self.assertIsNone(main_module._update_conversation_time(core, "10001", "group:2000", 1038))
        self.assertEqual(main_module._update_conversation_time(core, "10001", "private:10001", 1065), 28)

        event = FakeEvent("回来了")
        event.set_extra(main_module._TIME_GAP_EXTRA, gap)
        req = FakeProviderRequest("")
        await self.star.show_input_state(event, req)
        content = injected_text(req)
        self.assertIn("【Core会话间隔】", content)
        self.assertIn("相隔 37 秒", content)
        await self.star.show_input_state(event, req)
        self.assertEqual(injected_text(req), content)
        req.extra_user_content_parts.clear()
        await self.star.show_input_state(event, req)
        self.assertEqual(injected_text(req).count("【Core会话间隔】"), 1)

    async def test_on_message_freezes_same_umo_gap_for_request(self):
        first = FakeEvent("晚安")
        await self.star.on_message(first)
        self.assertTrue(first.get_extra(main_module._TIME_CAPTURED_EXTRA))
        self.assertIsNone(first.get_extra(main_module._TIME_GAP_EXTRA))

        await asyncio.sleep(0.02)
        returned = FakeEvent("回来了")
        await self.star.on_message(returned)
        gap = returned.get_extra(main_module._TIME_GAP_EXTRA)
        self.assertIsNotNone(gap)
        self.assertGreaterEqual(gap, 0.01)
        frozen = gap
        await self.star.on_message(returned)
        self.assertEqual(returned.get_extra(main_module._TIME_GAP_EXTRA), frozen)

        self.raw["input_state_enabled"] = False
        self.star.engine.reload_config(self.raw)
        req = FakeProviderRequest("")
        await self.star.show_input_state(returned, req)
        self.assertIn("【Core会话间隔】", injected_text(req))

    async def test_conversation_time_anchor_is_bounded_and_never_moves_back(self):
        core = self.star._core(FakeEvent("消息"))
        main_module._update_conversation_time(core, "10001", "private:1", 2000)
        self.assertIsNone(main_module._update_conversation_time(core, "10001", "private:1", 1990))
        for index in range(300):
            main_module._update_conversation_time(core, "10001", f"group:{index}", 3000 + index)
        records = core.scope.get_self(main_module._TIME_SESSIONS_KEY)
        self.assertEqual(len(records), main_module._TIME_SESSION_LIMIT)
        self.assertNotIn("", records)

    async def test_registered_hook_injects_local_time_even_when_input_state_is_disabled(self):
        self.raw["input_state_enabled"] = False
        self.star.engine.reload_config(self.raw)
        event = FakeEvent("现在几点？")
        req = FakeProviderRequest("")
        await self.star.show_input_state(event, req)
        content = injected_text(req)
        self.assertIn("【Core本地时钟】", content)
        self.assertIn(self.star._core(event).clock.now().strftime("%Y-%m-%d"), content)
        self.assertIn("UTC+08:00", content)
        self.assertIn("不要调用 shell", content)
        await self.star.show_input_state(event, req)
        self.assertEqual(injected_text(req), content)

    async def test_registered_hook_time_uses_context_and_prompt_fallbacks(self):
        self.raw["input_state_enabled"] = False
        self.star.engine.reload_config(self.raw)
        event = FakeEvent("今天几号？")
        context_req = types.SimpleNamespace(contexts=[], system_prompt="")
        await self.star.show_input_state(event, context_req)
        self.assertTrue(main_module._request_holds_blocks(context_req, ["【Core本地时钟】"]))

        prompt_req = types.SimpleNamespace(system_prompt="")
        await self.star.show_input_state(event, prompt_req)
        self.assertTrue(main_module._request_holds_blocks(prompt_req, ["【Core本地时钟】"]))

    async def test_injection_appends_to_existing_prompt(self):
        req = FakeProviderRequest("你是一个助手。")
        await self.star.inject_context(FakeEvent("你好", private=False), req)
        self.assertIn("你是一个助手。", req.system_prompt)
        self.assertIn("【我现在的身体】", req.system_prompt)
        self.assertIn("群聊", injected_text(req))

    async def test_injection_creates_prompt_when_empty(self):
        req = FakeProviderRequest("")
        await self.star.inject_context(FakeEvent("你好"), req)
        self.assertTrue(req.system_prompt)
        self.assertIn("私聊", injected_text(req))

    async def test_injection_uses_temp_parts_and_leaves_history_alone(self):
        """每轮变化的内容走 mark_as_temp 的临时块：不落历史，也不逐轮改写 system_prompt。"""
        req = FakeProviderRequest("")
        req.contexts = [
            {"role": "user", "content": "〔她的身体与生活 v12 uid=x〕\n旧块：她上午很困。"},
            {"role": "assistant", "content": "嗯。"},
        ]
        before = [dict(item) for item in req.contexts]
        await self.star.inject_context(FakeEvent("你好"), req)
        self.assertEqual(req.contexts, before, "注入不该回写历史消息")
        self.assertTrue(req.extra_user_content_parts, "事实应进临时内容块")
        self.assertTrue(
            all(getattr(p, "_no_save", False) for p in req.extra_user_content_parts),
            "临时块必须标 _no_save，否则会落进会话历史",
        )
        self.assertNotIn("私聊", req.system_prompt, "变化的事实不该再进 system_prompt")
        self.assertNotIn("【我现在的情况】", req.system_prompt, "变化的状态段不该再进 system_prompt")

    async def test_injection_is_fast_even_with_slow_provider(self):
        """provider 慢不该拖住注入。

        v4.3.0：断言从「绝对 1.0 秒」改成「与同一进程空载基线的增量」，并保留 3 秒
        绝对上限。原来的 1.0 秒贴在这台机器的满载耗时上（全量跑到这里实测 1.17 秒、
        单独跑 0.66~0.86 秒），钩子里一旦真的 await provider，30 次至少 150 秒，
        用增量判既能抓住阻塞，又不会因为机器忙就误报。
        """
        loop = asyncio.get_running_loop()
        self.raw["schedule_provider_name"] = "p1"
        self.star.engine.reload_config(self.raw)

        self.provider.delay = 0.0
        started = loop.time()
        for _ in range(30):
            await self.star.inject_context(FakeEvent("你好"), FakeProviderRequest(""))
        baseline = loop.time() - started

        self.provider.delay = 5.0
        self.star.engine.reload_config(self.raw)
        started = loop.time()
        for _ in range(30):
            await self.star.inject_context(FakeEvent("你好"), FakeProviderRequest(""))
        elapsed = loop.time() - started
        self.assertLess(
            elapsed - baseline,
            1.0,
            f"provider 慢 5 秒时注入比基线多花 {elapsed - baseline:.2f}s，说明钩子里在等 provider",
        )
        self.assertLess(elapsed, 3.0, f"30 次注入耗时 {elapsed:.2f}s，说明钩子里有阻塞调用")

    async def test_injection_respects_environment_mode(self):
        self.raw["environment_mode"] = "group"
        self.star.engine.reload_config(self.raw)
        req = FakeProviderRequest("")
        await self.star.inject_context(FakeEvent("你好", private=True), req)
        self.assertEqual(req.system_prompt, "", "私聊在 group 模式下不应被注入")

    async def test_on_message_bookkeeping(self):
        core = self.star._core(FakeEvent("/你的状态"))
        before = core.social.value
        await self.star.on_message(FakeEvent("你好呀"))
        await asyncio.sleep(0.05)
        self.assertLessEqual(core.social.value, before)

    async def test_on_message_ignores_self_and_empty(self):
        core = self.star._core(FakeEvent("/你的状态"))
        core.mood.profile("99999")
        turns = core.mood.profile("99999").get("turn_count")
        await self.star.on_message(FakeEvent("你好", sender="99999"))
        await self.star.on_message(FakeEvent("   "))
        await asyncio.sleep(0.02)
        self.assertEqual(core.mood.profile("99999").get("turn_count"), turns)

    async def test_terminate_is_idempotent_and_closes_session(self):
        await self.star._ensure_session()
        session = self.star._session
        self.assertIsNotNone(session)
        await self.star.terminate()
        self.assertTrue(session.closed)
        await self.star.terminate()  # 再来一次不应抛异常

    async def test_state_file_written_on_terminate(self):
        core = await self.star._core_for_event(FakeEvent("/你的状态"))
        core.mood.set_nickname("10001", "落盘测试")
        await self.star.terminate()
        state_files = list(Path(self.tmp).rglob("state.json"))
        self.assertTrue(state_files, "终止时应把状态写到 state.json")
        saved = json.loads(state_files[0].read_text(encoding="utf-8"))
        self.assertEqual(
            saved["persona_relations"]["persona-id:default"]["users"]["10001"]["nickname"], "落盘测试"
        )


if __name__ == "__main__":
    unittest.main()
