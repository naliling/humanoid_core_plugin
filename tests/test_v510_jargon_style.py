"""v5.1.0：群黑话学习、表达偏好与回复避重。"""

from __future__ import annotations

import tempfile
import unittest

from humanoid.jargon import JargonStore, extract_terms
from humanoid.style_learning import StyleStore, looks_like_feedback


class _Cfg:
    jargon_enabled = True
    jargon_min_occurrences = 2
    jargon_min_users = 2
    jargon_max_inject = 3
    jargon_daily_limit = 0
    jargon_llm_timeout_seconds = 30
    jargon_provider_name = ""
    jargon_fallback_provider_name = ""
    jargon_allow_global_fallback = True
    style_learning_enabled = True
    style_max_inject = 5
    reply_echo_enabled = True


class JargonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = JargonStore(self.tmp.name, "role-1", config_provider=lambda: _Cfg())

    def tearDown(self):
        self.tmp.cleanup()

    def test_extract_terms_skips_common(self):
        terms = extract_terms("今天天气不错 哈哈 awsl")
        self.assertNotIn("今天", terms)
        self.assertNotIn("哈哈", terms)
        self.assertIn("awsl", terms)

    def test_observe_reaches_threshold(self):
        self.store.observe("awsl 这波操作", "u1")
        self.assertEqual(self.store.pending_count(), 0)
        self.store.observe("awsl 又来了", "u2")
        self.assertEqual(self.store.pending_count(), 1)

    def test_add_and_inject(self):
        self.assertTrue(self.store.add("绝绝子", "表示非常厉害"))
        self.assertIn("表示非常厉害", self.store.inject_block("这也太绝绝子了"))
        self.assertEqual(self.store.inject_block("别的话"), "")

    def test_remove(self):
        self.store.add("绝绝子", "表示非常厉害")
        self.assertTrue(self.store.remove("绝绝子"))
        self.assertFalse(self.store.remove("绝绝子"))

    def test_summary(self):
        self.store.add("awsl", "表示非常激动")
        self.assertEqual(self.store.summary()["active"], 1)


class StyleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = StyleStore(self.tmp.name, "role-1", config_provider=lambda: _Cfg())

    def tearDown(self):
        self.tmp.cleanup()

    def test_feedback_detection(self):
        self.assertTrue(looks_like_feedback("别老说晚安"))
        self.assertTrue(looks_like_feedback("说话自然点"))
        self.assertFalse(looks_like_feedback("今天吃什么"))
        self.assertFalse(looks_like_feedback("别老说晚安吗"))
        self.assertFalse(looks_like_feedback("/表达 采用 abc"))

    def test_observe_review_then_approve(self):
        self.store.observe("别老说晚安", "u1")
        rows = self.store.list_items("u1")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "review")
        self.assertEqual(self.store.inject_block("u1"), "")
        row = self.store.approve(rows[0]["id"])
        self.assertIsNotNone(row)
        self.assertIn("别老说晚安", self.store.inject_block("u1"))

    def test_note_reply_echo(self):
        self.store.note_reply("u1", "我在呢")
        block = self.store.inject_block("u1")
        self.assertIn("我在呢", block)
        self.assertIn("别原样重复", block)

    def test_approve_unknown(self):
        self.assertIsNone(self.store.approve("nope"))


if __name__ == "__main__":
    unittest.main()
