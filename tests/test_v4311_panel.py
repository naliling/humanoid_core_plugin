"""面板接口契约的回归测试。

背景：宿主 4.30 的 dashboard/api/plugins.py:204 _match_registered_web_api 会把
"/" + subpath 拿去 re.fullmatch 注册路由，而前端 bridge.apiGet("panel/x") 最终
产生的 subpath 是 "<插件名>/panel/x"。注册时少写 panel 段，六个接口会整排返回
「未找到该路由」——4.3.9 的真机故障就是这个。
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from humanoid.panel_api import PanelApi

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "views" / "panel" / "index.html"
META = ROOT / "metadata.yaml"
QUOTE = chr(34)

_TEMPLATE = re.compile(r"<(?:(path):)?([A-Za-z_][A-Za-z0-9_]*)>")


def host_route_pattern(route: str) -> str:
    """复刻宿主 dashboard/api/plugins.py:184-201 的路由模板展开。"""
    route = route.strip()
    if not route.startswith("/"):
        route = "/" + route
    chunks = []
    pos = 0
    for match in _TEMPLATE.finditer(route):
        chunks.append(re.escape(route[pos:match.start()]))
        name = match.group(2)
        chunks.append(f"(?P<{name}>.*)" if match.group(1) else f"(?P<{name}>[^/]+)")
        pos = match.end()
    chunks.append(re.escape(route[pos:]))
    return "".join(chunks)


class _Context:
    def __init__(self) -> None:
        self.registered_web_apis: list = []

    def register_web_api(self, route, handler, methods, desc) -> None:
        self.registered_web_apis.append((route, handler, list(methods), desc))


class _OldContext:
    """4.27.5 之前的宿主：没有 register_web_api。"""


def _build():
    return PanelApi(object(), None, ROOT)


class PanelRouteTest(unittest.TestCase):
    def test_registered_routes_carry_panel_segment(self) -> None:
        api = _build()
        ctx = _Context()
        done = api.register(ctx)
        self.assertEqual(len(done), len(api.routes()))
        self.assertGreaterEqual(len(done), 14)
        for route, _handler, _methods, _desc in ctx.registered_web_apis:
            self.assertIn("/panel/", "/" + route + "/", route)

    def test_each_route_matches_the_host_subpath(self) -> None:
        api = _build()
        ctx = _Context()
        api.register(ctx)
        for route, _handler, methods, _desc in ctx.registered_web_apis:
            tail = route.split("/panel/", 1)[1]
            request_path = "/" + api.plugin_name + "/panel/" + tail
            pattern = host_route_pattern(route)
            self.assertIsNotNone(re.fullmatch(pattern, request_path), route)
            self.assertIn(methods[0], ("GET", "POST"))

    def test_frontend_calls_match_backend_routes(self) -> None:
        html = PAGE.read_text(encoding="utf-8")
        backend = {sub for _h, sub, _m in _build().routes()}
        self.assertTrue(backend)
        for sub in sorted(backend):
            self.assertIn("call(" + QUOTE + sub, html, sub)
        self.assertNotIn("call(" + QUOTE + "panel/", html)

    def test_register_degrades_without_host_api(self) -> None:
        self.assertEqual(_build().register(_OldContext()), [])

    def test_metadata_declares_panel_page(self) -> None:
        text = META.read_text(encoding="utf-8")
        self.assertIn("views:", text)
        self.assertIn("name: panel", text)
        self.assertIn("target: plugin_page", text)


if __name__ == "__main__":
    unittest.main()