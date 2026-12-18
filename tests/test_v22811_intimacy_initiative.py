"""v2.28.11：门面 intimacy() 多给 initiative（她这会儿有多想主动）。

社交层「想要了」通道缺的那一半：以前只有「次数/亲近欲」，没有「她想不想主动」。
这里只钉形状与边界：0~1、标签三档、空档案也带字段（调用方不用猜键在不在）。
"""

from __future__ import annotations

import unittest

from humanoid.api import CoreFacade

from .test_v2289_link_identity import _Roles, make_core, seed_user


if __name__ == "__main__":
    unittest.main()
