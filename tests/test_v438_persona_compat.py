"""4.38：人格解析对 AstrBot 4.28+ 两参 keyword-only 的兼容。

AstrBot 4.30 起 PersonaManager.resolve_selected_persona 收成 (umo, platform_name) 两个
keyword-only 参数，conversation_persona_id / provider_settings 已删除。插件原来固定传
四个 kwarg，4.30 上抛 TypeError 被 except 吞掉 → 日程静默退回全局默认人格。本文件锁住
「三种签名都要真的调用到 resolver」以及哨兵语义不变。
"""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace

from humanoid.persona import NO_PERSONA, resolve_persona


def _persona(pid, name):
    return {"persona_id": pid, "name": name, "prompt": name + "的设定原文"}


def _async(value):
    async def _call(*args, **kwargs):
        return value

    return _call


def _ctx(persona_mgr, conversation_persona_id=None):
    conv_mgr = SimpleNamespace(
        get_curr_conversation_id=_async("conversation"),
        get_conversation=_async(SimpleNamespace(persona_id=conversation_persona_id)),
    )
    return SimpleNamespace(persona_manager=persona_mgr, conversation_manager=conv_mgr)


class _Base:
    def __init__(self, resolution):
        self.resolution = resolution
        self.calls = []
        self.default_calls = 0

    async def get_default_persona_v3(self, umo=None):
        self.default_calls += 1
        return _persona("default", "默认人格")


class OldStyleManager(_Base):
    """4.30 之前：四个参数。"""

    async def resolve_selected_persona(
        self, umo, conversation_persona_id, platform_name, provider_settings=None
    ):
        self.calls.append({
            "umo": umo,
            "conversation_persona_id": conversation_persona_id,
            "platform_name": platform_name,
            "provider_settings": provider_settings,
        })
        return self.resolution


class New430Manager(_Base):
    """4.30 起：keyword-only 两参，第三位变成 use_webchat_special_default。"""

    async def resolve_selected_persona(self, *, umo, platform_name):
        self.calls.append({"umo": umo, "platform_name": platform_name})
        return self.resolution


class PermissiveManager(_Base):
    """签名写成 **kwargs 的实现。"""

    async def resolve_selected_persona(self, **kwargs):
        self.calls.append(kwargs)
        return self.resolution


class ResolverSignatureCompatTest(unittest.IsolatedAsyncioTestCase):
    async def test_all_three_signatures_are_actually_called(self):
        for label, factory in (
            ("old", OldStyleManager),
            ("4.30", New430Manager),
            ("kwargs", PermissiveManager),
        ):
            mgr = factory(("P", _persona("P", "会话人格"), None, False))
            persona = await resolve_persona(_ctx(mgr, "P"), "qq:GroupMessage:42")
            self.assertEqual(len(mgr.calls), 1, label + ": resolver 没被调用（异常被吞）")
            self.assertEqual(persona.name, "会话人格")
            self.assertIn("设定原文", persona.prompt)
            self.assertEqual(mgr.default_calls, 0, label + ": 不该回落默认人格")

    async def test_new_signature_never_receives_removed_kwargs(self):
        mgr = New430Manager(("P", _persona("P", "会话人格"), False))
        await resolve_persona(_ctx(mgr, "P"), "qq:GroupMessage:42")
        self.assertEqual(set(mgr.calls[0]), {"umo", "platform_name"})

    async def test_old_signature_still_gets_conversation_persona_id(self):
        mgr = OldStyleManager(("P", _persona("P", "会话人格"), "P", False))
        await resolve_persona(_ctx(mgr, "P"), "qq:GroupMessage:42")
        self.assertEqual(mgr.calls[0]["conversation_persona_id"], "P")
        self.assertEqual(mgr.calls[0]["platform_name"], "")

    async def test_empty_umo_falls_back_to_placeholder(self):
        mgr = New430Manager(("P", _persona("P", "会话人格"), False))
        persona = await resolve_persona(_ctx(mgr, None), "")
        self.assertEqual(mgr.calls[0]["umo"], "::")
        self.assertEqual(persona.name, "会话人格")

    async def test_sentinel_still_means_no_persona(self):
        for label, factory in (
            ("old", lambda: OldStyleManager(("[%None]", None, "[%None]", False))),
            ("4.30", lambda: New430Manager(("[%None]", None, False))),
            ("kwargs", lambda: PermissiveManager(("[%None]", None, None, False))),
        ):
            mgr = factory()
            persona = await resolve_persona(_ctx(mgr, None), "qq:GroupMessage:42")
            self.assertEqual(persona.name, "", label)
            self.assertEqual(persona.source, NO_PERSONA, label)
            self.assertEqual(mgr.default_calls, 0, label + ": 哨兵不能回落默认人格")


if __name__ == "__main__":
    unittest.main()