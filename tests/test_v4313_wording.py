"""市场版用词回归：发布包内的源码、配置、文档与测试不出现直白字面量，检测词表在运行时仍是原词。"""

from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

_BANNED = (
    "\u64cd\u4f60\u5927\u7237",
    "\u6027\u884c\u4e3a",
    "\u9707\u52a8\u68d2",
    "\u6765\u4e00\u53d1",
    "\u64cd\u5bf9\u65b9",
    "\u524d\u5217\u817a",
    "\u64cd\u4f60\u5988",
    "\u8349\u6ce5\u9a6c",
    "\u5e72\u4f60\u5988",
    "\u5e72\u6b7b\u4f60",
    "\u53bb\u4f60\u5988",
    "\u6deb\u4e71",
    "\u9ad8\u6f6e",
    "\u505a\u7231",
    "\u6027\u7231",
    "\u6027\u4ea4",
    "\u81ea\u6170",
    "\u624b\u6deb",
    "\u5c04\u7cbe",
    "\u9634\u9053",
    "\u9634\u8482",
    "\u9f9f\u5934",
    "\u52c3\u8d77",
    "\u62bd\u63d2",
    "\u53e3\u4ea4",
    "\u8214\u8210",
    "\u547b\u541f",
    "\u5a07\u5598",
    "\u6027\u6b32",
    "\u53d1\u60c5",
    "\u8df3\u86cb",
    "\u60c5\u8da3",
    "\u8499\u773c",
    "\u675f\u7f1a",
    "\u6346\u7ed1",
    "\u624b\u94d0",
    "\u8c03\u6559",
    "\u7231\u7231",
    "\u8272\u8272",
    "\u6da9\u6da9",
    "\u8131\u5149",
    "\u6253\u70ae",
    "\u64cd\u6211",
    "\u7761\u6211",
    "\u5e72\u6211",
    "\u7f9e\u7f9e",
    "\u88ab\u64cd",
    "\u5728\u64cd",
    "\u9634\u830e",
    "\u5b50\u5bab",
    "\u5916\u9634",
    "\u5185\u5c04",
    "\u5c0f\u7a74",
    "\u8089\u7a74",
    "\u7a74\u53e3",
    "\u50bb\u903c",
    "\u715e\u7b14",
    "\u5f31\u667a",
    "\u8111\u6b8b",
    "\u6211\u64cd",
    "\u64cd\u86cb",
    "\u64cd\u4ed6",
    "\u5988\u7684",
    "\u6eda\u86cb",
    "\u8214",
    "\u81c0",
    "\u8d31",
)

_SUFFIXES = (".py", ".json", ".md", ".html", ".yaml", ".txt")


class PackageWording(unittest.TestCase):
    def test_no_explicit_literals_in_package(self):
        for path in sorted(ROOT.rglob("*")):
            if not path.is_file() or path.suffix not in _SUFFIXES:
                continue
            if "__pycache__" in path.parts or ".git" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for word in _BANNED:
                self.assertNotIn(word, text, f"{path.relative_to(ROOT)} 仍含直白字面量")

    def test_detection_tables_still_hold_original_words(self):
        from tests import astrbot_stub
        astrbot_stub.install()
        from humanoid import ccb
        from humanoid import intimate_bridge as bridge
        from humanoid.services import mood, schedule_content
        self.assertIn("\u505a\u7231", ccb._CCB_HAPPENED)
        self.assertIn("\u8214", bridge.TIER_MID_WORDS)
        self.assertTrue(mood._SEXUAL_REQUEST_PATTERN.search("\u505a\u7231"))
        self.assertIn("\u505a\u7231", schedule_content.PRIVATE_TERMS)


if __name__ == "__main__":
    unittest.main()
