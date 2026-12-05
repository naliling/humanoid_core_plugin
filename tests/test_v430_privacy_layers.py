# -*- coding: utf-8 -*-
"""v4.3.0：角色级自我认知的隐私边界、待写队列落盘、self_view 导出。

三条根因各有一组断言：
* 层 A（self_layer_text）不能把对方写进她的自我认知；
* 反思只读层 A（public_only），私人对话不进角色级；
* 亲密记忆队列重启后仍在盘上，写完才删。
"""

import os
import tempfile
import unittest
from types import SimpleNamespace

from humanoid import experience as _experience
from humanoid import link as _link
from humanoid.core_instance import HumanoidCoreInstance


class _FakeScope:
    """替身：只实现队列用到的两个方法与 last_umo。"""

    def __init__(self, data=None):
        self.data = dict(data or {})
        self.writes = []

    def get_self(self, key, default=None):
        return self.data.get(key, default)

    def set_self(self, key, value):
        self.data[key] = value
        self.writes.append(key)


def _reborn(scope):
    """模拟进程重启：新对象 + 从角色 self 区恢复队列。"""
    core = object.__new__(HumanoidCoreInstance)
    core._scope = scope
    core._intimacy_memory_queue = []
    core._intimacy_memory_warned = False
    core._log = None
    core._load_intimacy_queue()
    return core


class SelfLayerTextTest(unittest.TestCase):
    def test_second_person_sentences_are_dropped(self):
        line = _experience.self_layer_text(
            "我有点累，想早点睡。你那边忙完了吗？"
        )
        self.assertIn("我有点累", line)
        self.assertNotIn("你", line)

    def test_peer_echo_is_dropped(self):
        line = _experience.self_layer_text(
            "我想吃面。", "我想吃面，你呢"
        )
        self.assertEqual(line, "")

    def test_at_most_two_sentences(self):
        line = _experience.self_layer_text(
            "我把笔记整理完了。下午去了趟书店。晚上想早点睡。"
        )
        self.assertEqual(line.count("；"), 1)
        self.assertNotIn("早点睡", line)

    def test_short_fragments_are_not_her_self(self):
        self.assertEqual(_experience.self_layer_text("嗯。好。"), "")

    def test_empty_reply_yields_nothing(self):
        self.assertEqual(_experience.self_layer_text(""), "")

    def test_long_line_is_clipped(self):
        line = _experience.self_layer_text("我" + "把东西收拾了一遍" * 20, limit=40)
        # limit 只管正文（100 字上限不含前缀），截断后正文不超过 limit。
        self.assertLessEqual(len(line), 2 + 40)
        self.assertTrue(line.endswith("…"))


class PublicOnlyReadTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="hc_exp_")
        self.addCleanup(self._tmp.cleanup)
        self.store = _experience.ExperienceStore(self._tmp.name, "role-a")

    def test_public_only_skips_private_rows(self):
        self.store.add(
            _experience.KIND_ACTUAL, "她：把笔记整理完了", who="", private=False
        )
        self.store.add(
            _experience.KIND_ACTUAL, "他：我难受／她：先睡吧", who="u1", private=True
        )
        public = self.store.read(public_only=True)
        self.assertEqual([r["what"] for r in public], ["她：把笔记整理完了"])
        self.assertEqual(len(self.store.read()), 2)

    def test_public_only_also_respects_who_filter(self):
        self.store.add(_experience.KIND_ACTUAL, "她：出门了", who="", private=False)
        self.store.add(_experience.KIND_ACTUAL, "她：陪他说话", who="u2", private=True)
        rows = self.store.read(who="u2", include_private=True, public_only=True)
        # public_only 先筛掉私人行；剩下那条本来就对所有人可见。
        self.assertEqual([x["what"] for x in rows], ["她：出门了"])


class IntimacyQueueTest(unittest.TestCase):
    def test_queue_is_written_to_the_role_self_area(self):
        scope = _FakeScope()
        core = _reborn(scope)
        core.queue_intimacy_memory("u1", "她和他做过什么", umo="a:b", key="k1")
        rows = scope.data.get("intimacy_pending")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["key"], "k1")
        self.assertEqual(rows[0]["user_id"], "u1")
        self.assertEqual(rows[0]["umo"], "a:b")

    def test_queue_survives_a_restart(self):
        scope = _FakeScope()
        core = _reborn(scope)
        core.queue_intimacy_memory("u1", "她和他做过什么", key="k1")
        reborn = _reborn(scope)
        self.assertEqual(reborn.peek_intimacy_memory()["key"], "k1")

    def test_the_same_scene_is_not_queued_twice(self):
        scope = _FakeScope()
        core = _reborn(scope)
        core.queue_intimacy_memory("u1", "第一次", key="k1")
        core.queue_intimacy_memory("u1", "第二次", key="k1")
        rows = scope.data["intimacy_pending"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content"], "第二次")

    def test_missing_key_is_not_queued(self):
        scope = _FakeScope()
        core = _reborn(scope)
        core.queue_intimacy_memory("u1", "没有稳定键", key="")
        self.assertNotIn("intimacy_pending", scope.data)
        self.assertIsNone(core.peek_intimacy_memory())

    def test_empty_content_is_not_queued(self):
        scope = _FakeScope()
        core = _reborn(scope)
        core.queue_intimacy_memory("u1", "   ", key="k1")
        self.assertNotIn("intimacy_pending", scope.data)

    def test_dropped_item_leaves_the_disk_too(self):
        scope = _FakeScope()
        core = _reborn(scope)
        core.queue_intimacy_memory("u1", "她和他做过什么", key="k1")
        item = core.peek_intimacy_memory()
        core.drop_intimacy_memory(item)
        self.assertEqual(scope.data["intimacy_pending"], [])
        self.assertIsNone(_reborn(scope).peek_intimacy_memory())

    def test_overflow_keeps_the_newest(self):
        scope = _FakeScope()
        core = _reborn(scope)
        core.INTIMACY_MEMORY_QUEUE_MAX = 3
        for i in range(5):
            core.queue_intimacy_memory("u1", f"第{i}场", key=f"k{i}")
        rows = scope.data["intimacy_pending"]
        self.assertEqual([r["key"] for r in rows], ["k2", "k3", "k4"])


class _FakeSelfStore:
    def __init__(self, entries=None, boom=False):
        self._entries = list(entries or [])
        self._boom = boom

    def stable(self):
        if self._boom:
            raise RuntimeError("store down")
        return list(self._entries)


class SelfViewBlockTest(unittest.TestCase):
    @staticmethod
    def _entry(statement, scope="global", sensitive=False):
        return SimpleNamespace(
            statement=statement, scope=scope, sensitive=sensitive
        )

    def _block(self, entries=None, goal="", ongoing=None, boom=False):
        core = SimpleNamespace(
            self_store=_FakeSelfStore(entries, boom=boom),
            goals_store=SimpleNamespace(render_inject_line=lambda: goal),
        )
        return _link._self_view_block(core, ongoing=ongoing)

    def test_private_life_and_sensitive_never_leave_the_role(self):
        block = self._block(
            [
                self._entry("她做事慢，但会做完"),
                self._entry("她在他面前会撒娇", scope="private_life"),
                self._entry("她有过一段不想提的事", sensitive=True),
            ]
        )
        self.assertEqual(block["stable"], ["她做事慢，但会做完"])

    def test_at_most_two_stable_lines(self):
        block = self._block([self._entry(f"说法{i}") for i in range(4)])
        self.assertEqual(len(block["stable"]), 2)

    def test_duplicates_collapse(self):
        block = self._block([self._entry("同一句"), self._entry("同一句")])
        self.assertEqual(block["stable"], ["同一句"])

    def test_goal_and_focus_are_carried(self):
        block = self._block(
            [self._entry("她做事慢")], goal="把笔记整理完", ongoing=["那页笔记"]
        )
        self.assertEqual(block["goal"], "把笔记整理完")
        self.assertEqual(block["focus"], "那页笔记")

    def test_missing_core_is_an_empty_block(self):
        block = _link._self_view_block(SimpleNamespace(), ongoing=None)
        self.assertEqual(block, {"stable": [], "goal": "", "focus": ""})

    def test_a_broken_store_does_not_break_the_contract(self):
        block = self._block([self._entry("她做事慢")], boom=True)
        self.assertEqual(block["stable"], [])


if __name__ == "__main__":
    unittest.main()
