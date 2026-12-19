"""与记忆插件（astrbot_plugin_memory_companion）的联动：只写回，不读取、不注入。

v5.2.0 起本插件不再内置记忆：上下文里不出现「关于TA以前的事」或「TA之前说过…」，
检索与注入全部交给记忆插件自己。这里守住的是写回桥：

1. **拿桥只问宿主注册表**（get_all_stars / get_registered_star），不 importlib；
2. **拿到的桥必须真能写**：有 record_external_memory，能力快照声明了它；
3. **按返回字典判断成败**：ok=False / 非成功 state 都算失败，不能静默当成功；
4. **失败留痕、有上限、不拖垮回复**：写超时 8s、上限 10s，失败只记一次日志。
"""

from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace

from humanoid import memory_link

from .test_main_integration import main_module
from .test_v2273_life_note import _Harness


class _Bridge:
    """最小可用的记忆写回桥替身。"""

    def __init__(self, result=None, *, delay: float = 0.0, error: Exception | None = None):
        self.result = {"ok": True, "state": "stored"} if result is None else result
        self.delay = delay
        self.error = error
        self.calls: list = []

    async def record_external_memory(self, **kw):
        self.calls.append(kw)
        if self.error is not None:
            raise self.error
        if self.delay:
            await asyncio.sleep(self.delay)
        return self.result

    def probe_capability_snapshot(self):
        return {"methods": ["record_external_memory", "compose_context"]}


class FindMemoryBridgeTest(unittest.TestCase):
    """拿桥接只能问注册表；问不到就认「没装」。"""

    def setUp(self) -> None:
        memory_link.clear_cache()

    @staticmethod
    def _meta(module, **kw):
        base = dict(
            name=memory_link.MEMORY_PLUGIN_ID,
            display_name="",
            root_dir_name="",
            module_path="",
            activated=True,
            module=module,
        )
        base.update(kw)
        return SimpleNamespace(**base)

    def test_no_registry_means_not_installed(self):
        self.assertIsNone(memory_link.find_memory_bridge(SimpleNamespace()))
        self.assertTrue(memory_link.last_error().startswith(memory_link.FAIL_MISSING))

    def test_none_context_is_none(self):
        self.assertIsNone(memory_link.find_memory_bridge(None))

    def test_a_registered_plugin_hands_back_its_bridge(self):
        bridge = _Bridge()
        module = SimpleNamespace(get_memory_companion_bridge=lambda: bridge)
        ctx = SimpleNamespace(get_all_stars=lambda: [self._meta(module)])
        self.assertIs(memory_link.find_memory_bridge(ctx), bridge)

    def test_another_plugin_is_not_mistaken_for_it(self):
        module = SimpleNamespace(get_memory_companion_bridge=lambda: _Bridge())
        ctx = SimpleNamespace(get_all_stars=lambda: [self._meta(module, name="astrbot_plugin_别的")])
        self.assertIsNone(memory_link.find_memory_bridge(ctx))

    def test_an_inactive_plugin_is_not_used(self):
        module = SimpleNamespace(get_memory_companion_bridge=lambda: _Bridge())
        ctx = SimpleNamespace(get_all_stars=lambda: [self._meta(module, activated=False)])
        self.assertIsNone(memory_link.find_memory_bridge(ctx))
        self.assertTrue(memory_link.last_error().startswith(memory_link.FAIL_NOT_READY))

    def test_a_module_path_is_not_an_identity(self):
        module = SimpleNamespace(get_memory_companion_bridge=lambda: _Bridge())
        meta = self._meta(
            module,
            name="astrbot_plugin_别的",
            module_path=memory_link.MEMORY_PLUGIN_ID,
        )
        ctx = SimpleNamespace(get_all_stars=lambda: [meta])
        self.assertIsNone(memory_link.find_memory_bridge(ctx))

    def test_a_plugin_that_is_not_activated_yet_is_not_reported_as_missing(self):
        module = SimpleNamespace(get_memory_companion_bridge=lambda: None)
        ctx = SimpleNamespace(get_all_stars=lambda: [self._meta(module, activated=False)])
        self.assertIsNone(memory_link.find_memory_bridge(ctx))
        self.assertTrue(
            memory_link.last_error().startswith(memory_link.FAIL_NOT_READY),
            memory_link.last_error(),
        )

    def test_a_disabled_bridge_is_still_reported_as_disabled(self):
        module = SimpleNamespace(get_memory_companion_bridge=lambda: None)
        ctx = SimpleNamespace(get_all_stars=lambda: [self._meta(module)])
        self.assertIsNone(memory_link.find_memory_bridge(ctx))
        self.assertTrue(
            memory_link.last_error().startswith(memory_link.FAIL_DISABLED),
            memory_link.last_error(),
        )

    def test_a_bridge_without_the_write_method_is_rejected(self):
        module = SimpleNamespace(get_memory_companion_bridge=lambda: object())
        ctx = SimpleNamespace(get_all_stars=lambda: [self._meta(module)])
        self.assertIsNone(memory_link.find_memory_bridge(ctx))
        self.assertTrue(memory_link.last_error().startswith(memory_link.FAIL_SIGNATURE))

    def test_capability_probe_missing_write_method_is_rejected(self):
        bridge = _Bridge()
        bridge.probe_capability_snapshot = lambda: {"methods": ["compose_context"]}
        module = SimpleNamespace(get_memory_companion_bridge=lambda: bridge)
        ctx = SimpleNamespace(get_all_stars=lambda: [self._meta(module)])
        self.assertIsNone(memory_link.find_memory_bridge(ctx))
        self.assertTrue(memory_link.last_error().startswith(memory_link.FAIL_SIGNATURE))

    def test_registry_get_registered_star_fallback(self):
        bridge = _Bridge()
        module = SimpleNamespace(get_memory_companion_bridge=lambda: bridge)
        seen = []

        def get_registered(name):
            seen.append(name)
            return self._meta(module)

        ctx = SimpleNamespace(get_registered_star=get_registered)
        self.assertIs(memory_link.find_memory_bridge(ctx), bridge)
        self.assertEqual(seen, [memory_link.MEMORY_PLUGIN_ID])

    def test_a_registry_that_raises_is_survivable(self):
        def boom():
            raise RuntimeError("注册表坏了")

        self.assertIsNone(memory_link.find_memory_bridge(SimpleNamespace(get_all_stars=boom)))
        self.assertTrue(memory_link.last_error().startswith(memory_link.FAIL_EXCEPTION))


class OutcomeCheckTest(unittest.TestCase):
    def test_success_shapes(self):
        for result in (
            {"ok": True, "state": "stored"},
            {"ok": True, "state": "deduplicated"},
            {"ok": False, "state": "exists"},
            {"state": "accepted"},
            True,
        ):
            self.assertTrue(memory_link._result_ok(result)[0], result)

    def test_rejections_are_not_success(self):
        for result, code in (
            ({"ok": False, "error_code": "external_records_disabled"}, "external_records_disabled"),
            ({"ok": False, "state": "rejected"}, "rejected"),
            (False, "invalid_result"),
            (None, "invalid_result"),
        ):
            ok, error = memory_link._result_ok(result)
            self.assertFalse(ok, result)
            self.assertEqual(error, code)


class WriteLifeEventTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        memory_link.clear_cache()

    async def test_it_writes_an_event_under_her_own_name(self):
        bridge = _Bridge()
        wrote = await memory_link.write_life_event(bridge, "u1", "整理完了那份个案", umo="umo", key="p1")
        self.assertTrue(wrote)
        call = bridge.calls[0]
        self.assertIn("整理完了那份个案", call["content"])
        self.assertEqual(call["source_plugin"], memory_link.SOURCE_PLUGIN)
        self.assertEqual(call["tags"], ["life"])
        self.assertEqual(call["idempotency_key"], "life:umo:p1")
        self.assertEqual(memory_link.last_error(), "")

    async def test_a_stable_key_keeps_replays_idempotent(self):
        first, second = _Bridge(), _Bridge()
        await memory_link.write_life_event(first, "u1", "同一件事", umo="umo", key="p1")
        await memory_link.write_life_event(second, "u1", "同一件事", umo="umo", key="p1")
        self.assertEqual(
            first.calls[0]["idempotency_key"], second.calls[0]["idempotency_key"]
        )

    async def test_without_a_key_the_content_decides(self):
        first, second = _Bridge(), _Bridge()
        await memory_link.write_life_event(first, "u1", "甲", umo="umo")
        await memory_link.write_life_event(second, "u1", "乙", umo="umo")
        self.assertNotEqual(
            first.calls[0]["idempotency_key"], second.calls[0]["idempotency_key"]
        )

    async def test_empty_content_writes_nothing(self):
        bridge = _Bridge()
        self.assertFalse(await memory_link.write_life_event(bridge, "u1", "   "))
        self.assertEqual(bridge.calls, [])

    async def test_a_broken_plugin_does_not_raise(self):
        bridge = _Bridge(error=RuntimeError("坏了"))
        self.assertFalse(await memory_link.write_life_event(bridge, "u1", "甲"))
        self.assertTrue(memory_link.last_error().startswith(memory_link.FAIL_EXCEPTION))

    async def test_rejected_write_is_false_and_recorded(self):
        bridge = _Bridge(result={"ok": False, "error_code": "duplicate_conflict"})
        self.assertFalse(await memory_link.write_life_event(bridge, "u1", "甲"))
        self.assertTrue(memory_link.last_error().startswith(memory_link.FAIL_REJECTED))

    async def test_user_disabled_write_maps_to_disabled(self):
        bridge = _Bridge(result={"ok": False, "error_code": "external_records_disabled"})
        self.assertFalse(await memory_link.write_life_event(bridge, "u1", "甲"))
        self.assertTrue(memory_link.last_error().startswith(memory_link.FAIL_DISABLED))

    async def test_timeout_is_bounded_and_returns_false(self):
        bridge = _Bridge(delay=0.3)
        started = asyncio.get_running_loop().time()
        wrote = await memory_link.write_life_event(bridge, "u1", "甲", timeout=0.02)
        elapsed = asyncio.get_running_loop().time() - started
        self.assertFalse(wrote)
        self.assertLess(elapsed, 0.25)
        self.assertTrue(memory_link.last_error().startswith(memory_link.FAIL_TIMEOUT))

    async def test_defaults_are_bounded(self):
        self.assertEqual(memory_link.WRITE_TIMEOUT_SECONDS, 8.0)
        self.assertEqual(memory_link.MAX_TIMEOUT_SECONDS, 10.0)
        self.assertEqual(memory_link._clamp_timeout(99.0, 8.0), 10.0)
        self.assertEqual(memory_link._clamp_timeout(-1, 8.0), 8.0)
        self.assertEqual(memory_link._clamp_timeout("坏值", 8.0), 8.0)


class NoBuiltInMemoryTest(unittest.TestCase):
    """本插件不再是记忆插件：没有任何自己读取、拼接或注入的记忆通道。"""

    def setUp(self) -> None:
        self.h = _Harness()

    def tearDown(self) -> None:
        self.h.store.flush_sync()

    def test_build_injection_rejects_memory_text_argument(self):
        with self.assertRaises(TypeError):
            self.h.core.build_injection("10001", memory_text="TA 的猫叫团子")

    def test_no_memory_fragment_in_injection(self):
        block = self.h.core.build_injection("10001")
        for phrase in ("关于TA以前的事", "TA之前说过"):
            self.assertNotIn(phrase, block)

    def test_prompt_builder_has_no_memory_formatter(self):
        from humanoid import prompt_builder

        for name in (
            "MEMORY_TEXT_MAX_CHARS",
            "_flatten_memory",
            "_memory_lines",
            "_memory_link_line",
        ):
            self.assertFalse(hasattr(prompt_builder, name), name)

    def test_memory_link_exposes_no_read_path(self):
        for name in ("fetch_memory_text", "READ_TIMEOUT_SECONDS", "READ_MAX_CHARS"):
            self.assertFalse(hasattr(memory_link, name), name)

    def test_on_message_no_longer_stores_said(self):
        self.h.core.on_message("42", "我猫今天吐了，带去医院看了一下", umo="qq:FriendMessage:42")
        dumped = json.dumps(self.h.store.data, ensure_ascii=False)
        self.assertNotIn('"said"', dumped)
        self.assertFalse(hasattr(self.h.core.mood, "note_said"))
        self.assertFalse(hasattr(self.h.core.mood, "recall_lines"))
        block = self.h.core.build_injection("42")
        self.assertNotIn("我猫今天吐了", block)

    def test_no_recall_module(self):
        with self.assertRaises(ImportError):
            __import__("humanoid.recall")


class PluginSideBridgeTest(unittest.TestCase):
    """插件侧那层缓存：没装时不该每条消息都翻一次注册表。"""

    def _plugin(self, ctx):
        obj = main_module.HumanoidCore.__new__(main_module.HumanoidCore)
        obj.context = ctx
        obj._memory_bridge_resolved = False
        obj._memory_bridge_obj = None
        obj._memory_bridge_checked_at = 0.0
        return obj

    def test_a_missing_plugin_resolves_to_none_and_is_not_retried(self):
        calls: list = []

        class _Ctx:
            def get_all_stars(self):
                calls.append(1)
                return []

        obj = self._plugin(_Ctx())
        self.assertIsNone(obj._memory_bridge())
        self.assertIsNone(obj._memory_bridge())
        self.assertEqual(len(calls), 1, "没装时不该每条消息都去翻一次注册表")

    def test_the_bridge_is_handed_out_once(self):
        bridge = _Bridge()
        module = SimpleNamespace(get_memory_companion_bridge=lambda: bridge)
        meta = SimpleNamespace(
            name=memory_link.MEMORY_PLUGIN_ID,
            display_name="",
            root_dir_name="",
            module_path="",
            activated=True,
            module=module,
        )
        obj = self._plugin(SimpleNamespace(get_all_stars=lambda: [meta]))
        self.assertIs(obj._memory_bridge(), bridge)
        self.assertIs(obj._memory_bridge(), bridge)


class FinishedProcessWriteTest(unittest.IsolatedAsyncioTestCase):
    """她刚做完一件事 → 交一条给记忆库。这件事在聊天里看不见，只有她知道。"""

    class _Recorder:
        def __init__(self) -> None:
            self.calls: list = []

        async def record_external_memory(self, **kw):
            self.calls.append(kw)
            return {"ok": True, "state": "stored"}

    class _Process:
        def __init__(self, name: str) -> None:
            self.name = name

        def recent(self, limit=None):
            return [self.name] if self.name else []

    class _Core:
        role_id = "bot1"

        def __init__(self, name: str) -> None:
            self.process = FinishedProcessWriteTest._Process(name)

    def _plugin(self, bridge):
        obj = main_module.HumanoidCore.__new__(main_module.HumanoidCore)
        obj._memory_bridge_obj = bridge
        obj._memory_bridge_resolved = True
        obj._last_written_process = {}
        obj._life_write_stamps = {}
        obj._life_write_failed_at = {}
        obj._life_event_seen_at = {}
        return obj

    async def test_the_first_sighting_only_records(self):
        rec = self._Recorder()
        obj = self._plugin(rec)
        await obj._write_finished_process(self._Core("写方案"), "umo", "u1")
        self.assertEqual(rec.calls, [], "重启后第一次看到的名字不该当成刚做完")

    async def test_a_new_name_is_written_once(self):
        rec = self._Recorder()
        obj = self._plugin(rec)
        await obj._write_finished_process(self._Core("写方案"), "umo", "u1")
        await obj._write_finished_process(self._Core("整理个案"), "umo", "u1")
        self.assertEqual(len(rec.calls), 1)
        self.assertIn("整理个案", rec.calls[0]["content"])
        self.assertEqual(rec.calls[0]["tags"], ["life"])
        await obj._write_finished_process(self._Core("整理个案"), "umo", "u1")
        self.assertEqual(len(rec.calls), 1, "同一件事不该写第二条")

    async def test_a_day_is_capped(self):
        rec = self._Recorder()
        obj = self._plugin(rec)
        await obj._write_finished_process(self._Core("第零件"), "umo", "u1")
        for i in range(6):
            await obj._write_finished_process(self._Core(f"第{i}件"), "umo", "u1")
        self.assertEqual(len(rec.calls), obj.LIFE_WRITE_PER_DAY)

    async def test_a_capped_day_does_not_swallow_the_event(self):
        rec = self._Recorder()
        obj = self._plugin(rec)
        await obj._write_finished_process(self._Core("第零件"), "umo", "u1")
        for i in range(obj.LIFE_WRITE_PER_DAY + 1):
            await obj._write_finished_process(self._Core(f"第{i}件"), "umo", "u1")
        self.assertEqual(len(rec.calls), obj.LIFE_WRITE_PER_DAY)
        obj._life_write_stamps["bot1"] = []
        await obj._write_finished_process(self._Core(f"第{obj.LIFE_WRITE_PER_DAY}件"), "umo", "u1")
        self.assertEqual(len(rec.calls), obj.LIFE_WRITE_PER_DAY + 1)

    async def test_a_failed_write_is_retried_later(self):
        class _Flaky:
            def __init__(self) -> None:
                self.calls = 0

            async def record_external_memory(self, **kw):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("坏了")
                return {"ok": True, "state": "stored"}

        flaky = _Flaky()
        obj = self._plugin(flaky)
        await obj._write_finished_process(self._Core("第零件"), "umo", "u1")
        await obj._write_finished_process(self._Core("整理个案"), "umo", "u1")
        self.assertEqual(flaky.calls, 1)
        await obj._write_finished_process(self._Core("整理个案"), "umo", "u1")
        self.assertEqual(flaky.calls, 1, "退避期内不该重复调用")
        obj._life_write_failed_at["bot1"] = 0.0
        await obj._write_finished_process(self._Core("整理个案"), "umo", "u1")
        self.assertEqual(flaky.calls, 2, "失败过的那条必须在退避期后补写")

    async def test_a_rejected_write_is_not_marked_as_written(self):
        class _Rejecting:
            def __init__(self):
                self.calls = []

            async def record_external_memory(self, **kw):
                self.calls.append(kw)
                return {"ok": False, "error_code": "duplicate_conflict"}

        rec = _Rejecting()
        obj = self._plugin(rec)
        await obj._write_finished_process(self._Core("第零件"), "umo", "u1")
        await obj._write_finished_process(self._Core("整理个案"), "umo", "u1")
        self.assertEqual(len(rec.calls), 1)
        obj._life_write_failed_at["bot1"] = 0.0
        await obj._write_finished_process(self._Core("整理个案"), "umo", "u1")
        self.assertEqual(len(rec.calls), 2, "对面拒绝不能当成写过")

    async def test_no_bridge_and_no_user_are_both_silent(self):
        obj = self._plugin(None)
        await obj._write_finished_process(self._Core("写方案"), "umo", "u1")
        rec = self._Recorder()
        obj = self._plugin(rec)
        await obj._write_finished_process(self._Core("写方案"), "umo", "u1")
        await obj._write_finished_process(self._Core("整理个案"), "umo", "")
        self.assertEqual(rec.calls, [])

    async def test_a_broken_plugin_does_not_raise(self):
        class _Bad:
            async def record_external_memory(self, **kw):
                raise RuntimeError("坏了")

        obj = self._plugin(_Bad())
        await obj._write_finished_process(self._Core("写方案"), "umo", "u1")
        await obj._write_finished_process(self._Core("整理个案"), "umo", "u1")


if __name__ == "__main__":
    unittest.main()
