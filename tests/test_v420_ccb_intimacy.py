"""4.2.0：亲密是她自己的身体感受，记忆留下每一场，群里不外露。

这一版把 CCB 从「五道门槛全中的彩蛋」改成连续状态：好感只决定走多深，
亲近欲过线越久越容易。测试因此盯三件事：

1. **身体进注入**：场景里和余韵里，模型读到她自己的部位与感觉，而不是
   一句「正在亲密」的抽象话；群里一个字都不许露。
2. **记忆留得住**：收场排队、写成功才丢、同一条按幂等键不会重复入库。
3. **写不进去也不丢**：记忆插件超时/不在时条目留在队列里，退避后补写。
"""
from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace

from humanoid import ccb, memory_link
from humanoid.core_instance import HumanoidCoreInstance
from tests.test_v2286_scene import _core, _mood, _state
from tests.test_main_integration import main_module

# 「小腹」单独排除：周期那句「我这两天小腹坠着」是正常身体状态，群里可以有；
# 这里要抓的是 CCB 场景/欲望那一套器官与湿/胀的话。
ORGAN_WORDS = ("下面", "\u7a74\u53e3", "\u8089\u7a74", "\u5c0f\u7a74", "\u5916\u9634", "\u505a\u7231", "\u9ad8\u6f6e")


class BodyInPrompt(unittest.TestCase):
    """场景/余韵里的注入写她自己的身体；群里只留表面。"""

    def _scene(self, core):
        state = _state(core)
        state["ccb_stage"] = 3.0
        state["ccb_consent_state"] = ccb.CONSENT_ACTIVE
        state["ccb_consent_active_at"] = core.now_epoch()
        # 45 + 40 = 85 → 相位 3；到顶会立刻收场，测不到场景句。
        state["ccb_satisfy"] = 45.0
        state["ccb_pose"] = 0.0
        state["ccb_site"] = 1.0
        return state

    def test_the_scene_says_her_own_body(self):
        core = _core()
        _mood(core)
        self._scene(core)
        text = core.build_injection("u1")
        self.assertIn("心里一阵阵发紧", text)
        self.assertIn("静不下来", text)

    def test_the_aftercare_window_carries_the_body_too(self):
        core = _core()
        _mood(core)
        state = _state(core)
        state["ccb_stage"] = 0.0
        state["ccb_aftercare_until"] = core.now_epoch() + 7000.0
        text = core.build_injection("u1")
        self.assertIn("身上还热着", text)
        self.assertIn("腿有点软", text)

    def test_a_group_gets_the_surface_but_not_the_body(self):
        # 群里不禁：她照样有状态、语气会不一样；但读不出发生了什么。
        core = _core()
        _mood(core)
        self._scene(core)
        text = core.build_injection("u1", is_group=True)
        self.assertIn("坐不太住", text)
        for word in ORGAN_WORDS:
            self.assertNotIn(word, text, f"群聊注入了身体词：{word!r}")

    def test_a_group_aftercare_is_lazy_not_explicit(self):
        core = _core()
        _mood(core)
        state = _state(core)
        state["ccb_stage"] = 0.0
        state["ccb_aftercare_until"] = core.now_epoch() + 7000.0
        text = core.build_injection("u1", is_group=True)
        self.assertIn("说话都有点懒", text)
        for word in ORGAN_WORDS:
            self.assertNotIn(word, text, f"群聊注入了身体词：{word!r}")


class MemoryQueue(unittest.TestCase):
    """Core 侧的待写队列：同一场只留一条，写成功才丢。"""

    def _queue(self):
        class _Q:
            queue_intimacy_memory = HumanoidCoreInstance.queue_intimacy_memory
            peek_intimacy_memory = HumanoidCoreInstance.peek_intimacy_memory
            drop_intimacy_memory = HumanoidCoreInstance.drop_intimacy_memory
            _save_intimacy_queue = HumanoidCoreInstance._save_intimacy_queue
            INTIMACY_MEMORY_QUEUE_MAX = HumanoidCoreInstance.INTIMACY_MEMORY_QUEUE_MAX

        q = _Q()
        q._intimacy_memory_queue = []
        q._intimacy_memory_warned = True
        q._log = None
        q._scope = SimpleNamespace(get_self=lambda *a, **k: "umo")
        return q

    def test_the_same_scene_replaces_itself(self):
        q = self._queue()
        q.queue_intimacy_memory("u1", "第一次", umo="umo", key="ccb:100", occurred_at=100.0)
        q.queue_intimacy_memory("u1", "重放的同一场", umo="umo", key="ccb:100", occurred_at=100.0)
        self.assertEqual(len(q._intimacy_memory_queue), 1)
        self.assertEqual(q.peek_intimacy_memory()["content"], "重放的同一场")

    def test_the_queue_has_a_ceiling(self):
        q = self._queue()
        for i in range(q.INTIMACY_MEMORY_QUEUE_MAX + 10):
            q.queue_intimacy_memory("u1", f"第{i}场", umo="umo", key=f"ccb:{i}")
        self.assertEqual(
            len(q._intimacy_memory_queue), q.INTIMACY_MEMORY_QUEUE_MAX
        )
        self.assertEqual(q.peek_intimacy_memory()["key"], "ccb:10")

    def test_drop_only_removes_that_item(self):
        q = self._queue()
        q.queue_intimacy_memory("u1", "甲", umo="umo", key="ccb:1")
        q.queue_intimacy_memory("u1", "乙", umo="umo", key="ccb:2")
        first = q.peek_intimacy_memory()
        q.drop_intimacy_memory(first)
        self.assertEqual(q.peek_intimacy_memory()["key"], "ccb:2")
        q.drop_intimacy_memory(q.peek_intimacy_memory())
        self.assertIsNone(q.peek_intimacy_memory())

    def test_without_a_stable_key_nothing_is_queued(self):
        q = self._queue()
        q.queue_intimacy_memory("u1", "没有键", umo="umo")
        self.assertEqual(q._intimacy_memory_queue, [])


class WriteIntimacyEvent(unittest.IsolatedAsyncioTestCase):
    """写回载荷：她和他之间的事、标签 intimacy、按场幂等。"""

    class _Recorder:
        def __init__(self) -> None:
            self.calls: list = []

        async def record_external_memory(self, **kw):
            self.calls.append(kw)

    async def test_it_writes_what_happened_between_them(self):
        bridge = self._Recorder()
        await memory_link.write_intimacy_event(
            bridge,
            "u1",
            "2026-09-26 23:00，和你发生过一次亲密的事，走到「临界」才收场。",
            umo="umo",
            key="ccb:123",
            occurred_at=1700000000.0,
        )
        call = bridge.calls[0]
        self.assertIn("（她和对方之间发生的事）", call["content"])
        self.assertIn("走到「临界」才收场", call["content"])
        self.assertEqual(call["source_plugin"], memory_link.SOURCE_PLUGIN)
        self.assertEqual(call["tags"], ["intimacy"])
        self.assertEqual(call["idempotency_key"], "intimacy:umo:ccb:123:1700000000")
        self.assertEqual(call["importance"], 0.6)

    async def test_a_replay_keeps_the_same_key(self):
        first, second = self._Recorder(), self._Recorder()
        await memory_link.write_intimacy_event(
            first, "u1", "同一场", umo="umo", key="ccb:123", occurred_at=1700000000.0
        )
        await memory_link.write_intimacy_event(
            second, "u1", "同一场", umo="umo", key="ccb:123", occurred_at=1700000000.0
        )
        self.assertEqual(
            first.calls[0]["idempotency_key"], second.calls[0]["idempotency_key"]
        )

    async def test_a_broken_plugin_does_not_raise(self):
        class _Bad:
            async def record_external_memory(self, **kw):
                raise RuntimeError("记忆插件不在")

        self.assertFalse(
            await memory_link.write_intimacy_event(_Bad(), "u1", "一场", umo="umo", key="k")
        )

    async def test_empty_content_writes_nothing(self):
        bridge = self._Recorder()
        self.assertFalse(
            await memory_link.write_intimacy_event(bridge, "u1", "   ", umo="umo", key="k")
        )
        self.assertEqual(bridge.calls, [])


class FlushPendingMemory(unittest.IsolatedAsyncioTestCase):
    """main 的写回编排：成功才丢；失败留队并退避。"""

    class _Core:
        role_id = "bot1"
        INTIMACY_MEMORY_QUEUE_MAX = 8

        def __init__(self, items):
            self.items = list(items)

        def peek_intimacy_memory(self):
            return self.items[0] if self.items else None

        def drop_intimacy_memory(self, item):
            self.items = [row for row in self.items if row is not item]

    class _Bridge:
        def __init__(self, fail=False):
            self.fail = fail
            self.calls = []

        async def record_external_memory(self, **kw):
            self.calls.append(kw)
            if self.fail:
                raise RuntimeError("超时")

    def _plugin(self, bridge):
        plugin = main_module.HumanoidCore.__new__(main_module.HumanoidCore)
        plugin._intimacy_write_failed_at = {}
        plugin._config_box = SimpleNamespace(
            value=SimpleNamespace(memory_bridge_timeout_seconds=0.5)
        )
        plugin._memory_bridge = lambda: bridge
        return plugin

    def _item(self, key="ccb:123"):
        return {
            "user_id": "u1",
            "content": "一场亲密的事",
            "umo": "umo",
            "key": key,
            "occurred_at": 1700000000.0,
            "importance": 0.6,
        }

    async def test_a_written_item_leaves_the_queue(self):
        core = self._Core([self._item()])
        plugin = self._plugin(self._Bridge())
        await plugin._flush_intimacy_memory(core)
        self.assertEqual(core.items, [])

    async def test_a_failed_write_stays_and_opens_a_backoff(self):
        core = self._Core([self._item()])
        plugin = self._plugin(self._Bridge(fail=True))
        await plugin._flush_intimacy_memory(core)
        self.assertEqual(len(core.items), 1)
        self.assertIn("bot1", plugin._intimacy_write_failed_at)

    async def test_one_request_writes_at_most_two(self):
        core = self._Core([self._item(f"ccb:{i}") for i in range(4)])
        bridge = self._Bridge()
        plugin = self._plugin(bridge)
        await plugin._flush_intimacy_memory(core)
        self.assertEqual(len(bridge.calls), 2)
        self.assertEqual([row["key"] for row in core.items], ["ccb:2", "ccb:3"])

    async def test_backoff_suppresses_immediate_retries(self):
        core = self._Core([self._item()])
        bridge = self._Bridge()
        plugin = self._plugin(bridge)
        import time as _time

        plugin._intimacy_write_failed_at["bot1"] = _time.time()
        await plugin._flush_intimacy_memory(core)
        self.assertEqual(bridge.calls, [])
        self.assertEqual(len(core.items), 1)


class PeakMemoryOrdering(unittest.TestCase):
    """收场写记忆必须发生在场景状态归零之前。

    这是行为回归，不是风格问题：`body_sense.collect()` 靠 stage/pose/site 翻词，
    先归零就只剩时间与阶段名，用户要的「她当时的身体感受」会整段丢掉。
    """

    def test_memory_is_queued_before_the_scene_is_cleared(self):
        source = (Path(__file__).resolve().parents[1] / "humanoid" / "emotion.py").read_text(
            encoding="utf-8"
        )
        queued = source.index("self._queue_intimacy_memory(user_state, user_id, moment, stage)")
        cleared = source.index('user_state["ccb_stage"] = 0.0')
        self.assertLess(
            queued,
            cleared,
            "收场时先归零再读体感，记忆里不会留下她当时的身体感受",
        )


if __name__ == "__main__":
    unittest.main()
