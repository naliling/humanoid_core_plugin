"""三个固定上下文段（humanoid/prompt_blocks.py）的预算、开关与失败安全。

覆盖：token 估算边界（纯中文 / 纯英文 / 混合 / 空串）、三段各自的「有数据就出现 /
没数据就不出现 / 超预算按整条丢且 ≤200」、三段合计 ≤600、总开关关掉三段都不出现、
以及 experience 新 kind（KIND_REFLECT）的写读与老 kind 集合不受影响。
"""

from __future__ import annotations

import tempfile
import unittest
from types import SimpleNamespace

from humanoid import prompt_blocks as pb
from humanoid.experience import (
    KIND_ACTUAL,
    KIND_OBSERVATION,
    KIND_PLANNED,
    KIND_REFLECT,
    KINDS_REAL,
    KINDS_UNREAL,
    ExperienceStore,
)

T0 = 1_700_000_000.0
_NO_STORE = object()


class _Entry:
    """self_model.SelfEntry 的最小替身：只带这三段用到的两个字段。"""

    def __init__(self, statement, *, last_shown_at=0.0):
        self.statement = statement
        self.last_shown_at = last_shown_at
        self.kind = "preference"


class _SelfModel:
    def __init__(self, stable):
        self._stable = list(stable)

    def stable(self):
        return list(self._stable)


class _SelfStore:
    def __init__(self, entries):
        self.model_obj = _SelfModel(entries)
        self.saves = 0

    def model(self):
        return self.model_obj

    def save(self, model):
        self.saves += 1


class _Book:
    def __init__(self, goals):
        self._goals = list(goals)

    def active(self):
        return list(self._goals)


class _GoalsStore:
    def __init__(self, goals):
        self._book = _Book(goals)

    def book(self):
        return self._book


def _goal(title, *, progress=0, next_step="", obstacles="", priority=0, updated_at=0.0):
    return SimpleNamespace(
        title=title, progress=progress, next_step=next_step, obstacles=obstacles,
        priority=priority, updated_at=updated_at,
    )


class _Core:
    """Core 的最小替身：三段只碰 config / self_store / goals_store / experience_store。"""

    def __init__(self, *, name="小雨", self_entries=_NO_STORE, goals=_NO_STORE,
                 experience=None, enabled=True, now=T0):
        self.config = SimpleNamespace(prompt_blocks_enabled=enabled)
        self._name = name
        self.self_store = (
            _SelfStore([] if self_entries is _NO_STORE else self_entries)
            if self_entries is not _NO_STORE else None
        )
        self.goals_store = (
            _GoalsStore([] if goals is _NO_STORE else goals)
            if goals is not _NO_STORE else None
        )
        self.experience_store = experience
        self._log = SimpleNamespace(debug=lambda *a, **k: None)
        self._now = now

    def char_name(self):
        return self._name

    def now_epoch(self):
        return self._now


def _store(tmp, role_id="r1"):
    return ExperienceStore(tmp, role_id)


class EstimateTokensTest(unittest.TestCase):
    """token 估算的四个边界。"""

    def test_empty(self):
        self.assertEqual(pb.estimate_tokens(""), 0)
        self.assertEqual(pb.estimate_tokens(None), 0)

    def test_pure_chinese_one_token_per_char(self):
        self.assertEqual(pb.estimate_tokens("你好"), 2)
        self.assertEqual(pb.estimate_tokens("她今天有点不对劲"), 8)

    def test_pure_ascii_four_chars_per_token(self):
        self.assertEqual(pb.estimate_tokens("abcd"), 1)
        self.assertEqual(pb.estimate_tokens("abcde"), 2)   # 向上取整，宁高估不低估
        self.assertEqual(pb.estimate_tokens("a" * 40), 10)

    def test_mixed(self):
        # 4 个汉字 + 4 个 ASCII = 4 + 1
        self.assertEqual(pb.estimate_tokens("今天很好abcd"), 5)
        self.assertGreater(
            pb.estimate_tokens("今天很好abcd"), pb.estimate_tokens("abcd")
        )


class SelfBlockTest(unittest.TestCase):
    """段一：她眼里的自己。"""

    def test_appears_with_data(self):
        core = _Core(self_entries=[_Entry("她喜欢下雨天")])
        block = pb.self_block(core, "u1")
        self.assertIn(pb.SELF_MARK, block)
        self.assertIn("我是小雨", block)
        self.assertIn("我喜欢下雨天", block)          # 出口改口成第一人称
        self.assertEqual(core.self_store.saves, 1)    # 冷却戳落盘一次
        self.assertEqual(core.self_store.model().stable()[0].last_shown_at, T0)

    def test_absent_without_data(self):
        self.assertEqual(pb.self_block(_Core(name="", self_entries=[]), "u1"), "")

    def test_render_drops_everything_when_one_item_exceeds_budget(self):
        # 预算原语本身：一条就超预算 → 整段不输出，而不是留个只剩抬头的空壳。
        block, kept = pb._render(pb.SELF_MARK, ["她很在意别人怎么看自己" * 40], 20)
        self.assertEqual((block, kept), ("", 0))

    def test_capped_at_200_and_marks_more(self):
        # 单条 72 字（_text 封顶 100），三条 216 token 顶爆 200 → 整条丢弃并留「（更多略）」
        entries = [_Entry("她很在意别人怎么看自己" * 6) for _ in range(12)]
        core = _Core(self_entries=entries)
        block = pb.self_block(core, "u1")
        self.assertLessEqual(pb.estimate_tokens(block), pb.BLOCK_MAX_TOKENS)
        self.assertIn(pb.MORE_MARK, block)
        # 整条丢：留下来的每一句都是完整的，没有半句
        whole = "我很在意别人怎么看自己" * 6
        body = [l for l in block.splitlines()
                if l not in (pb.SELF_MARK, pb.MORE_MARK, "我是小雨")]
        self.assertTrue(body)
        self.assertTrue(all(line == whole for line in body), body)


class GoalsBlockTest(unittest.TestCase):
    """段二：她正在推进的事。"""

    def test_active_goal_appears(self):
        core = _Core(goals=[_goal("学吉他", progress=40, next_step="找老师", updated_at=T0)])
        block = pb.goals_block(core, "u1")
        self.assertIn(pb.GOAL_MARK, block)
        self.assertIn("我最近在学吉他", block)
        self.assertIn("推进到 40%", block)
        self.assertIn("下一步：找老师", block)

    def test_absent_without_goal_or_plan(self):
        self.assertEqual(pb.goals_block(_Core(goals=[]), "u1"), "")

    def test_falls_back_to_planned_experience(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            store.add(KIND_PLANNED, "明天去花市", who="u1", when=T0 - 3600)
            block = pb.goals_block(_Core(goals=[], experience=store), "u1")
        self.assertIn(pb.GOAL_MARK, block)
        self.assertIn("我打算明天去花市", block)

    def test_expired_plan_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            store.add(KIND_PLANNED, "明天去花市", who="u1",
                      when=T0 - pb.GOAL_PLAN_TTL_SECONDS - 600)
            self.assertEqual(pb.goals_block(_Core(goals=[], experience=store), "u1"), "")

    def test_capped_at_200_and_marks_more(self):
        # 每条约 116 token（标题 / 下一步 / 卡点各 40 字封顶），两条就顶爆 200 → 留一条 + 标记
        goals = [_goal("整理她自己的房间和旧照片" * 4, progress=30,
                       next_step="找一位靠谱的老师傅" * 3,
                       obstacles="旧东西太多舍不得扔" * 3, updated_at=T0)
                 for _ in range(8)]
        block = pb.goals_block(_Core(goals=goals), "u1")
        self.assertLessEqual(pb.estimate_tokens(block), pb.BLOCK_MAX_TOKENS)
        self.assertIn(pb.MORE_MARK, block)
        self.assertIn("推进到 30%", block)


class EpisodeBlockTest(unittest.TestCase):
    """段三：近事。"""

    def _seed(self, tmp):
        store = _store(tmp)
        store.add(KIND_ACTUAL, "一起看了场电影", who="u1", when=T0 - 60)
        store.add(KIND_OBSERVATION, "她注意到雨停了", who="u1", when=T0 - 120)
        store.add(KIND_PLANNED, "打算周末去爬山", who="u1", when=T0 - 30)
        store.add(KIND_ACTUAL, "他给她带了糖", who="u1", when=T0 - 300)
        store.add(KIND_ACTUAL, "聊到很晚", who="u1", when=T0 - 400)
        return store

    def test_recent_three_newest_first_and_plan_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            block = pb.episode_block(_Core(experience=self._seed(tmp)), "u1")
        self.assertIn(pb.EPISODE_MARK, block)
        lines = block.splitlines()[1:]
        self.assertLessEqual(len(lines), pb.MAX_EPISODE_LINES)
        self.assertIn("一起看了场电影", block)
        self.assertNotIn("爬山", block)                 # planned 不算「经历过」
        self.assertTrue(
            block.index("一起看了场电影") < block.index("我注意到雨停了")
        )

    def test_absent_without_experience(self):
        self.assertEqual(pb.episode_block(_Core(experience=None), "u1"), "")

    def test_capped_at_200_and_marks_more(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            for i, tag in enumerate("甲乙丙"):
                store.add(KIND_ACTUAL, tag + "最近发生的事" * 12, who="u1",
                          when=T0 - 60 * (i + 1))
            block = pb.episode_block(_Core(experience=store), "u1")
        self.assertLessEqual(pb.estimate_tokens(block), pb.BLOCK_MAX_TOKENS)
        self.assertIn(pb.MORE_MARK, block)
        self.assertIn("甲", block)          # 最新的那条留下
        self.assertNotIn("丙", block)       # 最旧的整条丢掉

    def test_other_users_private_rows_stay_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            store.add(KIND_ACTUAL, "别人的私事", who="u2", when=T0 - 10)
            block = pb.episode_block(_Core(experience=store), "u1")
        self.assertEqual(block, "")


class RenderBlocksTest(unittest.TestCase):
    """三段合起来：总预算、开关、失败安全。"""

    def _fat_core(self, *, enabled=True):
        entries = [_Entry("她很在意别人怎么看自己" * 4) for _ in range(10)]
        goals = [_goal("整理她自己的房间" * 4, progress=30, updated_at=T0) for _ in range(6)]
        return _Core(name="小雨", self_entries=entries, goals=goals, enabled=enabled)

    def test_total_budget_under_600(self):
        text = pb.render_blocks(self._fat_core(), "u1")
        self.assertTrue(text)
        self.assertLessEqual(pb.estimate_tokens(text), pb.TOTAL_MAX_TOKENS)

    def test_each_block_under_200(self):
        core = self._fat_core()
        for fn in (pb.self_block, pb.goals_block):
            block = fn(core, "u1")
            self.assertTrue(block)
            self.assertLessEqual(pb.estimate_tokens(block), pb.BLOCK_MAX_TOKENS)

    def test_switch_off_injects_nothing(self):
        self.assertEqual(pb.render_blocks(self._fat_core(enabled=False), "u1"), "")

    def test_broken_section_does_not_raise(self):
        class _Boom:
            def book(self):
                raise RuntimeError("boom")

        core = _Core(self_entries=[_Entry("她喜欢下雨天")])
        core.goals_store = _Boom()
        text = pb.render_blocks(core, "u1")
        self.assertIn(pb.SELF_MARK, text)   # 坏的那段被丢掉，好的那段照常注入

    def test_missing_core_attributes_inject_nothing(self):
        bare = SimpleNamespace(config=SimpleNamespace(prompt_blocks_enabled=True))
        self.assertEqual(pb.render_blocks(bare, "u1"), "")


class ExperienceKindTest(unittest.TestCase):
    """experience 的新 kind：写一条、读一条，且不动老 kind 的行为。"""

    def test_reflect_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            rec = store.add(KIND_REFLECT, "她今天有点不对劲", who="u1", when=T0)
            self.assertIsNotNone(rec)
            self.assertFalse(rec["real"])          # 回看自己不是「发生过」
            rows = store.read(limit=5, kinds=[KIND_REFLECT])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["what"], "她今天有点不对劲")

    def test_planned_still_writable(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            rec = store.add(KIND_PLANNED, "打算去花市", who="u1", when=T0)
            self.assertEqual(rec["kind"], KIND_PLANNED)
            self.assertEqual(len(store.read(limit=5, kinds=[KIND_PLANNED])), 1)

    def test_new_kinds_do_not_touch_old_ones(self):
        self.assertIn(KIND_REFLECT, KINDS_UNREAL)
        self.assertNotIn(KIND_REFLECT, KINDS_REAL)
        self.assertEqual(
            sorted(KINDS_REAL),
            sorted(["actual", "attempt", "failure", "observation", "change"]),
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
