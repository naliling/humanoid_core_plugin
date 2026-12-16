"""检测词表使用中性措辞，日常语句不会被误判。"""

from __future__ import annotations

import unittest

from tests import astrbot_stub

astrbot_stub.install()

from humanoid import ccb  # noqa: E402
from humanoid import intimate_bridge as bridge  # noqa: E402
from humanoid.services import mood, schedule_content  # noqa: E402


class Wording(unittest.TestCase):
    def test_detection_tables_use_neutral_words(self):
        self.assertIn("做过了", ccb._CCB_HAPPENED)
        self.assertIn("抚摸", bridge.TIER_MID_WORDS)

    def test_neutral_request_phrase_is_recognized(self):
        self.assertTrue(mood._SEXUAL_REQUEST_PATTERN.search("我们亲近吧"))

    def test_daily_words_are_not_flagged_as_private(self):
        self.assertEqual(schedule_content.content_issues("抱了一会儿，又亲了一下额头"), [])


if __name__ == "__main__":
    unittest.main()
