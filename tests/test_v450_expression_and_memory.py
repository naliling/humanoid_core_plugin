"""v4.5.0：去掉内置记忆、表达面板可编辑、黑话日志降级。"""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from humanoid.jargon import JargonStore
from humanoid.llm import CallGate, GateVerdict, PURPOSE_JARGON
from humanoid.panel_api import PanelApi
from humanoid.panel_pages import PanelPages
from humanoid.style_learning import StyleStore

ROOT = Path(__file__).resolve().parent.parent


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


class JargonPanelMethodsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = JargonStore(self.tmp.name, "role-1", config_provider=lambda: _Cfg())

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def _seed_queued(store, term="绝绝子", count=2, users=("u1", "u2")):
        # 直接种候选用例，不依赖本机 jieba 词典怎么切词（CI 与本地切法不同）。
        store._data.setdefault("candidates", {})[term] = {
            "count": count,
            "users": list(users),
            "samples": ["样例一", "样例二"],
        }
        queued = store._data.setdefault("queued", [])
        if term not in queued:
            queued.append(term)

    def test_add_clears_queue_and_candidates(self):
        self._seed_queued(self.store)
        self.assertEqual(self.store.pending_count(), 1)
        self.assertTrue(self.store.add("绝绝子", "表示非常厉害"))
        self.assertEqual(self.store.pending_count(), 0)
        self.assertNotIn("绝绝子", self.store._data.get("candidates", {}))
        self.assertEqual(self.store.queued_details(), [])

    def test_update_meaning_and_rename(self):
        self.store.add("awsl", "表达激动")
        self.assertTrue(self.store.update_term("awsl", "表示非常激动"))
        self.assertEqual(self.store.terms_list()[0]["meaning"], "表示非常激动")
        self.assertTrue(self.store.update_term("awsl", "含义", new_term="xswl"))
        terms = {row["term"]: row for row in self.store.terms_list()}
        self.assertIn("xswl", terms)
        self.assertNotIn("awsl", terms)
        self.assertEqual(terms["xswl"]["meaning"], "含义")

    def test_rename_to_existing_is_rejected(self):
        self.store.add("a词", "含义一")
        self.store.add("b词", "含义二")
        self.assertFalse(self.store.update_term("a词", "含义", new_term="b词"))
        self.assertFalse(self.store.update_term("没有", "含义"))
        self.assertFalse(self.store.update_term("a词", ""))

    def test_panel_queued_and_candidate_views(self):
        self._seed_queued(self.store)
        self.store._data["candidates"]["观察词"] = {"count": 1, "users": ["u1"], "samples": []}
        queued = self.store.queued_details()
        self.assertEqual([x["term"] for x in queued], ["绝绝子"])
        self.assertEqual(queued[0]["count"], 2)
        self.assertEqual(queued[0]["users"], 2)
        self.assertEqual([x["term"] for x in self.store.top_candidates()], ["观察词"])
        self.store.remove("绝绝子")
        self.assertEqual(self.store.queued_details(), [])
        self.assertEqual([x["term"] for x in self.store.top_candidates()], ["观察词"])


class StylePanelMethodsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = StyleStore(self.tmp.name, "role-1", config_provider=lambda: _Cfg())

    def tearDown(self):
        self.tmp.cleanup()

    def test_manual_add_is_active_and_editable(self):
        row = self.store.add("别老说晚安", "u1")
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "active")
        self.assertIn("别老说晚安", self.store.inject_block("u1"))
        edited = self.store.update_text(row["id"], "说话自然点")
        self.assertEqual(edited["text"], "说话自然点")
        self.assertIn("说话自然点", self.store.inject_block("u1"))
        self.assertNotIn("别老说晚安", self.store.inject_block("u1"))

    def test_add_requires_user_and_text(self):
        self.assertIsNone(self.store.add("别老说晚安", ""))
        self.assertIsNone(self.store.add("", "u1"))
        self.assertIsNone(self.store.update_text("nope", "x"))

    def test_approve_and_retire_flow(self):
        self.store.observe("别老说晚安", "u1")
        row = self.store.list_items("u1")[0]
        self.assertEqual(row["status"], "review")
        self.store.approve(row["id"])
        self.assertIn("别老说晚安", self.store.inject_block("u1"))
        self.assertTrue(self.store.remove(row["id"]))
        self.assertEqual(self.store.inject_block("u1"), "")


class _Core:
    role_id = "r1"
    char_name = "测试"

    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.jargon = JargonStore(self.tmp.name, "r1", config_provider=lambda: _Cfg())
        self.style = StyleStore(self.tmp.name, "r1", config_provider=lambda: _Cfg())


class _Api:
    def __init__(self, core):
        self.core = core
        self.notes = []
        self._audit = SimpleNamespace(note=lambda *a: self.notes.append(a))
        self._plugin = SimpleNamespace(name="astrbot_plugin_humanoid_life")
        self._last_body = {}

    def _resolve_role(self, payload):
        rid = str(payload.get("role_id") or "").strip()
        return (rid, "") if rid else ("", "缺少角色")

    def _core(self, role_id):
        return self.core if role_id == "r1" else None

    def _who(self):
        return "tester"

    def _request(self):
        return SimpleNamespace(query=self._last_query)

    async def _json_body(self):
        return self._last_body


def _pages(core):
    api = _Api(core)
    pages = PanelPages(api, lambda data=None, **kw: {"status": "ok", "data": data}, lambda msg, **kw: {"status": "error", "message": msg})
    return pages, api


class ExpressionPanelTest(unittest.TestCase):
    def setUp(self):
        self.core = _Core()
        self.pages, self.api = _pages(self.core)

    def tearDown(self):
        self.core.tmp.cleanup()

    def test_payload_lists_terms_and_preferences(self):
        self.core.jargon.add("awsl", "表示激动")
        self.core.style.add("别老说晚安", "u1")
        out = self.pages.expression_payload("r1", "u1")
        self.assertTrue(out["available"])
        self.assertEqual(out["jargon"]["terms"][0]["term"], "awsl")
        self.assertEqual(out["style"]["items"][0]["text"], "别老说晚安")
        self.assertEqual(out["style"]["items"][0]["user_id"], "u1")

    def test_jargon_actions(self):
        r = self.pages.expression_act({"role_id": "r1", "action": "jargon_add", "term": "awsl", "meaning": "激动"})
        self.assertTrue(r["ok"])
        self.assertIn("awsl", [x["term"] for x in r["expression"]["jargon"]["terms"]])
        r = self.pages.expression_act({"role_id": "r1", "action": "jargon_update", "term": "awsl", "new_term": "xswl", "meaning": "笑死我了"})
        self.assertTrue(r["ok"])
        terms = {x["term"]: x for x in r["expression"]["jargon"]["terms"]}
        self.assertIn("xswl", terms)
        self.assertEqual(terms["xswl"]["meaning"], "笑死我了")
        r = self.pages.expression_act({"role_id": "r1", "action": "jargon_remove", "term": "xswl"})
        self.assertTrue(r["ok"])
        self.assertEqual(r["expression"]["jargon"]["terms"], [])
        self.assertTrue(any(n[0] == "expression:jargon_add" for n in self.api.notes))

    def test_jargon_add_rejects_empty(self):
        r = self.pages.expression_act({"role_id": "r1", "action": "jargon_add", "term": "", "meaning": "x"})
        self.assertFalse(r["ok"])
        r = self.pages.expression_act({"role_id": "r1", "action": "jargon_add", "term": "x", "meaning": ""})
        self.assertFalse(r["ok"])

    def test_style_actions_and_audit(self):
        r = self.pages.expression_act({"role_id": "r1", "action": "style_add", "user_id": "u1", "text": "别老说晚安"})
        self.assertTrue(r["ok"])
        row = r["expression"]["style"]["items"][0]
        self.assertEqual(row["status"], "active")
        r = self.pages.expression_act({"role_id": "r1", "action": "style_update", "id": row["id"], "text": "说话自然点"})
        self.assertTrue(r["ok"])
        self.assertEqual(r["expression"]["style"]["items"][0]["text"], "说话自然点")
        r = self.pages.expression_act({"role_id": "r1", "action": "style_retire", "id": row["id"]})
        self.assertTrue(r["ok"])
        self.assertEqual(r["expression"]["style"]["items"], [])
        actions = [n[0] for n in self.api.notes]
        for expected in ("expression:style_add", "expression:style_update", "expression:style_retire"):
            self.assertIn(expected, actions)

    def test_style_add_requires_user(self):
        r = self.pages.expression_act({"role_id": "r1", "action": "style_add", "text": "别老说晚安"})
        self.assertFalse(r["ok"])
        self.assertIn("用户 ID", r["message"])

    def test_unknown_action_rejected(self):
        r = self.pages.expression_act({"role_id": "r1", "action": "nope"})
        self.assertFalse(r["ok"])
        self.assertIn("未知动作", r["message"])

    def test_http_handlers(self):
        self.api._last_query = {"role_id": "r1", "user_id": "u1"}
        out = asyncio.run(self.pages.h_expression())
        self.assertEqual(out["status"], "ok")
        self.assertTrue(out["data"]["available"])

        self.api._last_body = {"role_id": "r1", "action": "jargon_add", "term": "awsl", "meaning": "激动"}
        out = asyncio.run(self.pages.h_expression_set())
        self.assertEqual(out["status"], "ok")
        self.assertTrue(out["data"]["ok"])

        self.api._last_body = {"role_id": "r1", "action": "jargon_add", "term": "", "meaning": "x"}
        out = asyncio.run(self.pages.h_expression_set())
        self.assertEqual(out["status"], "error")


class ExpressionWiringTest(unittest.TestCase):
    def test_routes_replace_memory_with_expression(self):
        api = PanelApi.__new__(PanelApi)
        routes = api.routes()
        rows = {(handler, sub): methods for handler, sub, methods in routes}
        self.assertEqual(rows.get(("h_expression", "expression")), ["GET"])
        self.assertEqual(rows.get(("h_expression_set", "expression/set")), ["POST"])
        self.assertNotIn(("h_memory", "memory"), rows)
        self.assertFalse(any(sub == "memory" for _h, sub, _m in routes))

    def test_page_has_expression_tab_and_no_memory_tab(self):
        html = (ROOT / "views" / "panel" / "index.html").read_text(encoding="utf-8")
        self.assertIn('data-tab="expression"', html)
        self.assertIn('data-page="expression"', html)
        self.assertNotIn('data-tab="memory"', html)
        self.assertNotIn('data-page="memory"', html)
        for token in ("renderExpression", "expr_jargon_add", "expr_jargon_update", "expr_jargon_remove",
                      "expr_style_add", "expr_style_update", "expr_style_approve", "expr_style_retire",
                      "expression/set"):
            self.assertIn(token, html, token)

    def test_metadata_and_schema_cleaned(self):
        meta = (ROOT / "metadata.yaml").read_text(encoding="utf-8")
        self.assertIn("version: 4.5.0", meta)
        tags = re.search(r"tags:\n((?:  - .*\n)+)", meta)
        self.assertIsNotNone(tags)
        self.assertNotIn("长期记忆", tags.group(1))
        self.assertIn("表达", meta)
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        self.assertNotIn("master_memory_enable", schema)
        self.assertEqual(len(schema), 174)


class JargonLogLevelTest(unittest.TestCase):
    def test_jargon_budget_block_logs_at_debug(self):
        class _Log:
            def __init__(self):
                self.info_calls = []
                self.debug_calls = []

            def info(self, msg, *a, **kw):
                self.info_calls.append(msg)

            def debug(self, msg, *a, **kw):
                self.debug_calls.append(msg)

        log = _Log()
        gate = CallGate(lambda: SimpleNamespace(), log)
        gate.log_block(PURPOSE_JARGON, GateVerdict(False, "budget", "今日 1056/1000 次已用完"), "娜莉灵")
        self.assertEqual(log.info_calls, [], "黑话预算拦截不该再刷 INFO")
        self.assertTrue(any("今日 1056/1000" in line for line in log.debug_calls))


if __name__ == "__main__":
    unittest.main()
