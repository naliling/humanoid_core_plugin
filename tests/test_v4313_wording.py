"""v4.3.13 市场版亲密层用词回归：文案保持日常、含蓄的表述。"""

from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

_FILES = (
    "humanoid/services/intimate/climax.py",
    "humanoid/services/intimate/traits.py",
    "humanoid/intimate_bridge.py",
    "_conf_schema.json",
    "views/panel/index.html",
)
_BANNED = ("淫", "高潮", "阴道", "阴蒂", "射精", "抽插", "做爱", "自慰", "手淫", "跳蛋", "震动棒", "情趣", "舔")


class IntimateWording(unittest.TestCase):
    def test_market_wording_is_plain(self):
        for rel in _FILES:
            text = (ROOT / rel).read_text(encoding="utf-8")
            for word in _BANNED:
                self.assertNotIn(word, text, f"{rel} 仍含 {word}")


if __name__ == "__main__":
    unittest.main()
