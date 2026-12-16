"""面板内联脚本语法回归（v4.3.20 / v4.4.6）。

背景：4.3.19/4.4.5 在 renderDay 里给「结构检查」加文案时，一个字符串用单引号开头、
双引号收尾，整段内联 <script> 直接 SyntaxError，页面只停在「加载中…」。
这里用 node 把页面里每个内联 <script> 都编译一遍，坏一个就失败；并用一段故意写坏
的脚本确认检查本身真的会报错（反向边界）。
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "views" / "panel" / "index.html"
NODE_CANDIDATES = [
    r"C:\Users\36328\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\node\bin\node.exe",
]

INLINE_SCRIPT = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.S)


def _node() -> str:
    for item in NODE_CANDIDATES:
        path = Path(item)
        if path.exists():
            return str(path)
    found = shutil.which("node")
    if found:
        return found
    raise unittest.SkipTest("本机没有 node，跳过面板脚本语法检查")


def _check(code: str) -> subprocess.CompletedProcess:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "panel.js"
        path.write_text(code, encoding="utf-8")
        return subprocess.run(
            [_node(), "--check", str(path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )


class PanelInlineScriptSyntaxTest(unittest.TestCase):
    def test_every_inline_script_compiles(self):
        html = PAGE.read_text(encoding="utf-8")
        scripts = INLINE_SCRIPT.findall(html)
        self.assertTrue(scripts, "面板页面没有内联脚本？")
        for index, code in enumerate(scripts, 1):
            proc = _check(code)
            self.assertEqual(
                proc.returncode, 0,
                f"第 {index} 段内联脚本语法错误：\n{proc.stderr[-800:]}",
            )

    def test_check_detects_broken_quote(self):
        # 4.3.19 的原样坏行：单引号开头、双引号收尾
        broken = "var s = '<div>结构检查没发现问题。</div>\");"
        proc = _check(broken)
        self.assertNotEqual(proc.returncode, 0, "坏引号没被检查出来，测试本身失效了")


if __name__ == "__main__":
    unittest.main()
