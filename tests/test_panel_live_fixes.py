"""真机自测暴露的几处问题的回归测试。

1. persona 角色的用户档案在 persona_relations 里，不在 roles[role_id]["users"]。
   面板没有消息上下文，ContextVar 恒为空，必须靠 role_id 认出来。
2. ScheduleService.source_text 是 @property，当方法调用会拿到 str 再调一次。
3. 页面里不能再出现占位泄漏（[object Object]、counts.candidates 拼错等）。
"""

from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace

from humanoid.panel_pages import PanelPages
from humanoid.role_scope import RoleScope

ROOT = Path(__file__).resolve().parent.parent
PAGE = (ROOT / "views" / "panel" / "index.html").read_text(encoding="utf-8")
PERSONA = "persona-id:娜莉灵"


def _ok(data):
    return {"status": "ok", "data": data}


def _fail(message, code=""):
    return {"status": "error", "message": message, "code": code}


def _pages(core):
    api = SimpleNamespace(_core=lambda role_id: core)
    return PanelPages(api, _ok, _fail)


def _state(users=None, persona=PERSONA):
    return {
        "roles": {
            persona: {"self": {}, "users": {}},
            "webchat": {"self": {}, "users": {"99": {"mood": {"affection": 10}}}},
        },
        "persona_relations": {persona: {"name": "娜莉灵", "users": dict(users or {})}},
    }


class PersonaScopeTest(unittest.TestCase):
    """面板（没有消息上下文）也必须认得出 persona 分区。"""

    def _scope(self, users=None):
        state = _state(users)
        scope = RoleScope(state, PERSONA)
        return scope, state

    def test_peek_user_ids_reads_persona_bucket(self):
        scope, _ = self._scope({"u1": {"mood": {"affection": 70}}, "u2": {}})
        self.assertEqual(sorted(scope.peek_user_ids()), ["u1", "u2"])

    def test_peek_user_reads_persona_bucket(self):
        scope, _ = self._scope({"u1": {"mood": {"affection": 70}}})
        self.assertEqual(scope.peek_user("u1", "mood"), {"affection": 70})

    def test_peek_user_is_readonly(self):
        scope, state = self._scope({"u1": {}})
        scope.peek_user_ids()
        scope.peek_user("nobody", "mood")
        self.assertEqual(sorted(state["persona_relations"][PERSONA]["users"]), ["u1"])

    def test_user_state_writes_persona_bucket_not_root(self):
        scope, state = self._scope({"u1": {}})
        scope.user_state("u2")["mood"] = {"affection": 5}
        persona_users = state["persona_relations"][PERSONA]["users"]
        self.assertIn("u2", persona_users)
        self.assertEqual(state["roles"][PERSONA]["users"], {})

    def test_root_bucket_used_for_plain_role(self):
        state = _state()
        scope = RoleScope(state, "webchat")
        self.assertEqual(scope.peek_user_ids(), ["99"])
        self.assertEqual(scope.peek_user("99", "mood"), {"affection": 10})

    def test_bound_persona_wins_over_role_id(self):
        state = _state({"u1": {}})
        state["persona_relations"]["persona-id:露娜"] = {"name": "露娜", "users": {"u9": {}}}
        scope = RoleScope(state, PERSONA)
        scope._active_persona.set("persona-id:露娜")
        self.assertEqual(scope.peek_user_ids(), ["u9"])

    def test_relations_payload_sees_persona_users(self):
        state = _state({
            "u1": {"mood": {"affection": 88, "libido": 10, "aggression": 5, "turn_count": 12}},
            "u2": {},
        })
        scope = RoleScope(state, PERSONA)
        core = SimpleNamespace(_scope=scope)
        out = _pages(core).relations_payload(PERSONA, limit=10)
        self.assertTrue(out["available"])
        self.assertEqual(out["count"], 2)
        self.assertEqual(out["stats"]["with_record"], 1)
        top = out["rows"][0]
        self.assertEqual(top["user_id"], "u1")
        self.assertEqual(top["affection"], 88)
        self.assertEqual(top["turns"], 12)


class _ScheduleProperty:
    """真机的样子：source_text 是 @property。"""

    @property
    def source_text(self):
        return "按身体与作息推算"

    def status(self):
        return {"source": "live"}

    def display_segments(self):
        return [{"start": "07:00", "end": "08:00", "activity": {"name": "吃早饭"}}]

    def suspended_info(self):
        return {}

    def current_activity(self):
        return {"name": "吃早饭"}

    def current_slot(self):
        return {"start": "07:00", "end": "08:00"}


class _ScheduleMethod(_ScheduleProperty):
    """以后要是改回方法形态，也不能再炸一次。"""

    @property
    def source_text(self):
        return lambda: "按身体与作息推算"


class DayPayloadTest(unittest.TestCase):

    def test_source_text_property(self):
        core = SimpleNamespace(schedule=_ScheduleProperty())
        out = _pages(core).day_payload(PERSONA)
        self.assertTrue(out["available"])
        self.assertEqual(out["source_text"], "按身体与作息推算")
        self.assertEqual(out["active"]["name"], "吃早饭")

    def test_source_text_callable(self):
        core = SimpleNamespace(schedule=_ScheduleMethod())
        out = _pages(core).day_payload(PERSONA)
        self.assertEqual(out["source_text"], "按身体与作息推算")


class PageContractTest(unittest.TestCase):

    def test_no_object_object_leak_path(self):
        # 日程/机会对象只能经 activityText 渲染，不能直接拼进字符串
        self.assertNotIn('page.innerHTML = "<div class="empty">' + "[object Object]", PAGE)
        self.assertIn("function activityText(", PAGE)

    def test_weather_uses_env_sentence(self):
        self.assertIn("weather.env", PAGE)

    def test_mind_warns_when_psyche_off(self):
        self.assertIn("p.available === false", PAGE)
        self.assertIn("心理层没启用", PAGE)

    def test_diag_role_count_handles_number(self):
        self.assertIn('typeof ov.roles === "number"', PAGE)

if __name__ == "__main__":
    unittest.main()