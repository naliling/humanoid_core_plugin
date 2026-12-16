"""Provider 解析与回退链。"""

from __future__ import annotations

import asyncio
import unittest

from humanoid.config import HumanoidConfig
from humanoid.llm import (
    GLOBAL_LABEL,
    OUTCOME_COOLDOWN,
    OUTCOME_EMPTY,
    OUTCOME_ERROR,
    OUTCOME_GATED,
    OUTCOME_NO_CANDIDATE,
    OUTCOME_NOT_FOUND,
    OUTCOME_TIMEOUT,
    PURPOSE_MOOD,
    PURPOSE_SCHEDULE,
    CallGate,
    LLMGateway,
    ProviderResolver,
    extract_text,
)

from .fakes import (
    FakeChainResponse,
    FakeClock,
    FakeContext,
    FakeLegacyContext,
    FakeMeta,
    FakeNonChatProvider,
    FakeProvider,
    FakeResponse,
    RecordingLogger,
)


def cfg(**overrides) -> HumanoidConfig:
    # 旧节流行为的回归用严格模式；自由日程的新行为另见 test_v4316_free_schedule.py。
    return HumanoidConfig.from_raw({"schedule_free_planning": False, **overrides})


class ResolverTest(unittest.TestCase):
    def test_resolves_by_id_using_real_astrbot_api(self):
        chat = FakeProvider("deepseek_v3")
        resolver = ProviderResolver(FakeContext(chat_providers=[chat]))
        self.assertIs(resolver.resolve("deepseek_v3"), chat)

    def test_falls_back_to_scanning_all_providers(self):
        chat = FakeProvider("gemini_flash")
        ctx = FakeContext(chat_providers=[chat])
        # get_provider_by_id 抛异常时仍应通过 get_all_providers 命中
        ctx.raise_on_get_by_id = True
        resolver = ProviderResolver(ctx)
        self.assertIs(resolver.resolve("gemini_flash"), chat)

    def test_case_insensitive_courtesy_match(self):
        chat = FakeProvider("OpenAI_Default")
        resolver = ProviderResolver(FakeContext(chat_providers=[chat]))
        self.assertIs(resolver.resolve("openai_default"), chat)

    def test_rejects_non_chat_provider(self):
        tts = FakeNonChatProvider("my_tts")
        resolver = ProviderResolver(FakeContext(other_providers=[tts]))
        self.assertIsNone(resolver.resolve("my_tts"))

    def test_missing_id_returns_none_and_lists_available(self):
        resolver = ProviderResolver(
            FakeContext(chat_providers=[FakeProvider("a"), FakeProvider("b")])
        )
        self.assertIsNone(resolver.resolve("does-not-exist"))
        self.assertEqual(resolver.available_ids(), ["a", "b"])

    def test_blank_id_is_not_resolved(self):
        resolver = ProviderResolver(FakeContext(chat_providers=[FakeProvider("a")]))
        self.assertIsNone(resolver.resolve(""))
        self.assertIsNone(resolver.resolve("   "))

    def test_survives_context_without_provider_apis(self):
        resolver = ProviderResolver(FakeLegacyContext())
        self.assertIsNone(resolver.resolve("anything"))
        self.assertIsNone(resolver.resolve_global("umo"))
        self.assertEqual(resolver.available_ids(), [])

    def test_global_provider_receives_umo(self):
        glob = FakeProvider("global_one")
        ctx = FakeContext(global_provider=glob)
        resolver = ProviderResolver(ctx)
        self.assertIs(resolver.resolve_global("aiocqhttp:private:123"), glob)
        self.assertEqual(ctx.using_calls[0], ("aiocqhttp:private:123",))

    def test_global_provider_rejects_non_chat(self):
        ctx = FakeContext(global_provider=FakeNonChatProvider("tts"))
        self.assertIsNone(ProviderResolver(ctx).resolve_global())

    def test_available_ids_tolerates_errors(self):
        ctx = FakeContext(chat_providers=[FakeProvider("a")], raise_on_get_all=True)
        self.assertEqual(ProviderResolver(ctx).available_ids(), [])


class _UnknownShape:
    """既没有 completion_text 也没有 result_chain 的响应对象。"""


class ExtractTextTest(unittest.TestCase):
    def test_prefers_completion_text(self):
        self.assertEqual(extract_text(FakeProvider("x") and _resp("hello")), "hello")

    def test_falls_back_to_result_chain(self):
        self.assertEqual(extract_text(FakeChainResponse("chained")), "chained")

    def test_none_is_empty(self):
        self.assertEqual(extract_text(None), "")

    def test_unknown_shape_is_none_not_repr(self):
        """认不出的响应形状返回 None，不再把 repr 当模型输出。"""
        self.assertIsNone(extract_text(_UnknownShape()))

    def test_blank_completion_text_without_chain_is_empty_string(self):
        self.assertEqual(extract_text(_resp("   ")), "   ")


def _resp(text: str):
    from .fakes import FakeResponse

    return FakeResponse(text)


class RootCauseWitnessTest(unittest.TestCase):
    """钉死 Provider API 的形状：这三个名字在 AstrBot 4.x 上不存在。

    用它们做探测会静默失败，表现为「下拉框选了模型却不生效」。哪天 AstrBot 真的
    加回这些名字，这个测试会失败并提醒复查；在此之前它防止代码又写回那套探测逻辑。
    """

    LEGACY_NAMES = ("get_provider", "providers", "get_providers")
    REAL_NAMES = ("get_provider_by_id", "get_all_providers", "get_using_provider")

    def test_fake_context_mirrors_real_api_surface(self):
        ctx = FakeContext()
        for name in self.LEGACY_NAMES:
            self.assertFalse(hasattr(ctx, name), f"假 Context 不应有 {name}")
        for name in self.REAL_NAMES:
            self.assertTrue(callable(getattr(ctx, name, None)), f"假 Context 缺少 {name}")

    def test_real_astrbot_context_if_available(self):
        try:
            from astrbot.core.star.context import Context  # type: ignore
        except Exception as exc:  # pragma: no cover - 无 AstrBot 环境时跳过
            self.skipTest(f"AstrBot 不可导入：{exc}")
        for name in self.LEGACY_NAMES:
            self.assertFalse(hasattr(Context, name), f"AstrBot Context 意外出现了 {name}")
        for name in self.REAL_NAMES:
            self.assertTrue(callable(getattr(Context, name, None)), f"AstrBot Context 缺少 {name}")



class GatewayTest(unittest.IsolatedAsyncioTestCase):
    def build(self, ctx, config=None, clock=None, logger=None):
        conf = config or cfg()
        log = logger or RecordingLogger()
        resolver = ProviderResolver(ctx, log)
        gateway = LLMGateway(resolver, lambda: conf, log, clock or FakeClock())
        return gateway, log

    async def test_uses_primary_when_healthy(self):
        primary = FakeProvider("p1", reply="OK-PRIMARY")
        ctx = FakeContext(chat_providers=[primary])
        gw, _ = self.build(ctx)
        res = await gw.generate(
            prompt="hi", chain=(("首选模型", "p1"),), allow_global=False, timeout=5
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.text, "OK-PRIMARY")
        self.assertEqual(res.provider_id, "p1")
        self.assertEqual(primary.calls, 1)

    async def test_primary_not_found_falls_back_to_secondary(self):
        secondary = FakeProvider("p2", reply="OK-SECONDARY")
        ctx = FakeContext(chat_providers=[secondary])
        gw, log = self.build(ctx)
        res = await gw.generate(
            prompt="hi",
            chain=(("首选模型", "typo_id"), ("备用模型", "p2")),
            allow_global=False,
            timeout=5,
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.provider_id, "p2")
        self.assertEqual(res.attempts[0].outcome, OUTCOME_NOT_FOUND)
        # 失败日志必须给出可用 id，否则用户无从排查
        self.assertIn("typo_id", log.text("warning"))
        self.assertIn("p2", log.text("warning"))

    async def test_no_providers_at_all_does_not_enter_cooldown(self):
        # v3.1.13：启动早期 AstrBot 还没注册对话模型时，不能按「配置错」进 30 分钟
        # provider 冷却——那样每次重启后头半小时日程生成全挂、回落模板，社交层拿到
        # 的素材就变成「睡一觉 / 侧躺 / 喝水」。结果带 retry_soon，日程据此不退避。
        ctx = FakeContext(chat_providers=[])
        gw, _log = self.build(ctx)
        res = await gw.generate(
            prompt="hi", chain=(("首选模型", "p1"),), allow_global=False, timeout=5
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.outcome, OUTCOME_NOT_FOUND)
        self.assertTrue(res.retry_soon)
        self.assertEqual(gw.cooldown_remaining("p1"), 0.0)

    async def test_primary_timeout_falls_back_to_secondary(self):
        slow = FakeProvider("slow", delay=5.0)
        fast = FakeProvider("fast", reply="OK")
        ctx = FakeContext(chat_providers=[slow, fast])
        gw, _ = self.build(ctx)
        res = await gw.generate(
            prompt="hi",
            chain=(("首选模型", "slow"), ("备用模型", "fast")),
            allow_global=False,
            timeout=0.05,
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.provider_id, "fast")
        self.assertEqual(res.attempts[0].outcome, OUTCOME_TIMEOUT)

    async def test_primary_error_falls_back_to_secondary(self):
        broken = FakeProvider("broken", error=RuntimeError("401 unauthorized"))
        fast = FakeProvider("fast", reply="OK")
        ctx = FakeContext(chat_providers=[broken, fast])
        gw, _ = self.build(ctx)
        res = await gw.generate(
            prompt="hi",
            chain=(("首选模型", "broken"), ("备用模型", "fast")),
            allow_global=False,
            timeout=5,
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.attempts[0].outcome, OUTCOME_ERROR)
        self.assertIn("401", res.attempts[0].detail)

    async def test_empty_reply_counts_as_failure(self):
        empty = FakeProvider("empty", reply="   ")
        good = FakeProvider("good", reply="OK")
        ctx = FakeContext(chat_providers=[empty, good])
        gw, _ = self.build(ctx)
        res = await gw.generate(
            prompt="hi",
            chain=(("首选模型", "empty"), ("备用模型", "good")),
            allow_global=False,
            timeout=5,
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.attempts[0].outcome, OUTCOME_EMPTY)

    async def test_unrecognized_response_counts_as_failure(self):
        """响应形状认不出 = 失败，不再把对象 repr 当模型输出算成功。"""
        weird = FakeProvider("weird", response_factory=lambda _reply: _UnknownShape())
        good = FakeProvider("good", reply="OK")
        ctx = FakeContext(chat_providers=[weird, good])
        gw, log = self.build(ctx)
        res = await gw.generate(
            prompt="hi",
            chain=(("首选模型", "weird"), ("备用模型", "good")),
            allow_global=False,
            timeout=5,
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.provider_id, "good")
        self.assertEqual(res.attempts[0].outcome, OUTCOME_ERROR)
        self.assertIn("_UnknownShape", res.attempts[0].detail)
        self.assertIn("_UnknownShape", log.text("warning"))

    async def test_both_fail_then_global(self):
        glob = FakeProvider("global_one", reply="OK-GLOBAL")
        ctx = FakeContext(chat_providers=[], global_provider=glob)
        gw, _ = self.build(ctx)
        res = await gw.generate(
            prompt="hi",
            chain=(("首选模型", "x"), ("备用模型", "y")),
            allow_global=True,
            timeout=5,
            umo="aiocqhttp:private:1",
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.label, GLOBAL_LABEL)
        self.assertEqual(res.provider_id, "global_one")

    async def test_global_disabled_returns_failure(self):
        ctx = FakeContext(chat_providers=[], global_provider=FakeProvider("g"))
        gw, _ = self.build(ctx)
        res = await gw.generate(
            prompt="hi", chain=(("首选模型", "x"),), allow_global=False, timeout=5
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.outcome, OUTCOME_NOT_FOUND)
        self.assertEqual(len(res.attempts), 1)

    async def test_no_candidate_at_all(self):
        gw, _ = self.build(FakeContext())
        res = await gw.generate(prompt="hi", chain=(), allow_global=False, timeout=5)
        self.assertFalse(res.ok)
        self.assertEqual(res.outcome, OUTCOME_NO_CANDIDATE)

    async def test_retries_same_provider_then_gives_up(self):
        broken = FakeProvider("broken", error=RuntimeError("rate limit"))
        gw, _ = self.build(FakeContext(chat_providers=[broken]))
        res = await gw.generate(
            prompt="hi",
            chain=(("首选模型", "broken"),),
            allow_global=False,
            timeout=5,
            attempts_per_provider=3,
        )
        self.assertFalse(res.ok)
        self.assertEqual(broken.calls, 3)
        self.assertEqual(len(res.attempts), 3)

    async def test_cooldown_skips_failed_provider_then_expires(self):
        clock = FakeClock()
        broken = FakeProvider("broken", error=RuntimeError("down"))
        good = FakeProvider("good", reply="OK")
        ctx = FakeContext(chat_providers=[broken, good])
        gw, _ = self.build(ctx, cfg(schedule_provider_cooldown_minutes=30), clock)
        chain = (("首选模型", "broken"), ("备用模型", "good"))

        first = await gw.generate(prompt="a", chain=chain, allow_global=False, timeout=5)
        self.assertTrue(first.ok)
        self.assertEqual(broken.calls, 1)

        # 冷却期内：坏 provider 应被直接跳过，不再白等一轮
        second = await gw.generate(prompt="b", chain=chain, allow_global=False, timeout=5)
        self.assertTrue(second.ok)
        self.assertEqual(broken.calls, 1, "冷却期内不应再调用坏 provider")
        self.assertEqual(second.attempts[0].outcome, OUTCOME_COOLDOWN)
        self.assertIn("broken", gw.cooldowns())

        # 冷却到期后重新尝试
        clock.advance(30 * 60 + 1)
        self.assertEqual(gw.cooldowns(), {})
        third = await gw.generate(prompt="c", chain=chain, allow_global=False, timeout=5)
        self.assertTrue(third.ok)
        self.assertEqual(broken.calls, 2)

    async def test_cooldown_key_is_configured_id_even_after_case_fold_match(self):
        """配置里写的名字与真实 provider id 大小写不同时，冷却仍必须生效。

        回归（审核 t4d-llm 第 3 条）：冷却写入曾用解析后的 actual_id、读取却用
        configured_id。`resolve()` 的忽略大小写兜底一命中，两者就分叉，写进去的
        冷却永远读不到，坏 provider 每一轮都被重新打一次。
        """
        clock = FakeClock()
        broken = FakeProvider("broken", error=RuntimeError("down"))
        gw, _ = self.build(
            FakeContext(chat_providers=[broken]),
            cfg(schedule_provider_cooldown_minutes=30),
            clock,
        )
        chain = (("首选模型", "BROKEN"),)  # 靠 casefold 兜底命中真实的 broken

        first = await gw.generate(prompt="a", chain=chain, allow_global=False, timeout=5)
        self.assertFalse(first.ok)
        self.assertEqual(broken.calls, 1)
        self.assertIn("BROKEN", gw.cooldowns(), "冷却要记在配置里写的名字上")

        second = await gw.generate(prompt="b", chain=chain, allow_global=False, timeout=5)
        self.assertFalse(second.ok)
        self.assertEqual(broken.calls, 1, "冷却期内不该再打向同一个坏 provider")
        self.assertEqual(second.attempts[0].outcome, OUTCOME_COOLDOWN)

    async def test_failure_attribution_is_first_real_failure(self):
        """归因取第一个真实失败：后面的候选「冷却中已跳过」不能覆盖它。

        回归（审核 #139）：结果取 attempts[-1]，于是「首选模型 401 失败、备用
        模型还在冷却」时，面板只显示「冷却中已跳过」，坏 provider 的真实症状
        （超时 / 401 / 空回复）被永久掩盖。
        """
        clock = FakeClock()
        broken = FakeProvider("broken", error=RuntimeError("boom 401"))
        standby = FakeProvider("standby", error=RuntimeError("down"))
        gw, _ = self.build(
            FakeContext(chat_providers=[broken, standby]),
            cfg(schedule_provider_cooldown_minutes=30),
            clock,
        )
        # 先让备用模型进冷却
        first = await gw.generate(
            prompt="a", chain=(("备用模型", "standby"),), allow_global=False, timeout=5
        )
        self.assertEqual(first.outcome, OUTCOME_ERROR)

        res = await gw.generate(
            prompt="b",
            chain=(("首选模型", "broken"), ("备用模型", "standby")),
            allow_global=False,
            timeout=5,
        )
        self.assertFalse(res.ok)
        self.assertEqual(
            [a.outcome for a in res.attempts], [OUTCOME_ERROR, OUTCOME_COOLDOWN]
        )
        self.assertEqual(res.outcome, OUTCOME_ERROR, "冷却跳过不能覆盖真实失败原因")
        self.assertEqual(res.label, "首选模型")
        self.assertIn("boom 401", res.detail)

    async def test_attribution_falls_back_to_cooldown_when_nothing_was_tried(self):
        """全部候选都在冷却 → 没有真实失败可取，归因仍是冷却。"""
        clock = FakeClock()
        a = FakeProvider("a", error=RuntimeError("down"))
        b = FakeProvider("b", error=RuntimeError("down"))
        gw, _ = self.build(
            FakeContext(chat_providers=[a, b]),
            cfg(schedule_provider_cooldown_minutes=30),
            clock,
        )
        await gw.generate(prompt="x", chain=(("甲", "a"),), allow_global=False, timeout=5)
        await gw.generate(prompt="x", chain=(("乙", "b"),), allow_global=False, timeout=5)
        res = await gw.generate(
            prompt="y", chain=(("甲", "a"), ("乙", "b")), allow_global=False, timeout=5
        )
        self.assertEqual([x.outcome for x in res.attempts], [OUTCOME_COOLDOWN, OUTCOME_COOLDOWN])
        self.assertEqual(res.outcome, OUTCOME_COOLDOWN)

    async def test_cooldown_disabled_when_zero(self):
        broken = FakeProvider("broken", error=RuntimeError("down"))
        good = FakeProvider("good", reply="OK")
        ctx = FakeContext(chat_providers=[broken, good])
        gw, _ = self.build(ctx, cfg(schedule_provider_cooldown_minutes=0))
        chain = (("首选模型", "broken"), ("备用模型", "good"))
        await gw.generate(prompt="a", chain=chain, allow_global=False, timeout=5)
        await gw.generate(prompt="b", chain=chain, allow_global=False, timeout=5)
        self.assertEqual(broken.calls, 2)
        self.assertEqual(gw.cooldowns(), {})

    async def test_ignore_cooldown_for_manual_retry(self):
        clock = FakeClock()
        broken = FakeProvider("broken", error=RuntimeError("down"))
        gw, _ = self.build(
            FakeContext(chat_providers=[broken]), cfg(schedule_provider_cooldown_minutes=30), clock
        )
        chain = (("首选模型", "broken"),)
        await gw.generate(prompt="a", chain=chain, allow_global=False, timeout=5)
        await gw.generate(prompt="b", chain=chain, allow_global=False, timeout=5, ignore_cooldown=True)
        self.assertEqual(broken.calls, 2, "/重置日程 这类显式操作应能绕过冷却")

    async def test_success_clears_cooldown(self):
        clock = FakeClock()
        flaky = FakeProvider("flaky", error=RuntimeError("down"))
        gw, _ = self.build(
            FakeContext(chat_providers=[flaky]), cfg(schedule_provider_cooldown_minutes=30), clock
        )
        chain = (("首选模型", "flaky"),)
        await gw.generate(prompt="a", chain=chain, allow_global=False, timeout=5)
        self.assertIn("flaky", gw.cooldowns())
        flaky.error = None
        flaky.reply = "OK"
        res = await gw.generate(
            prompt="b", chain=chain, allow_global=False, timeout=5, ignore_cooldown=True
        )
        self.assertTrue(res.ok)
        self.assertEqual(gw.cooldowns(), {})

    async def test_global_failure_never_enters_cooldown(self):
        ctx = FakeContext(global_provider=FakeProvider("g", error=RuntimeError("down")))
        gw, _ = self.build(ctx, cfg(schedule_provider_cooldown_minutes=30))
        res = await gw.generate(prompt="a", chain=(), allow_global=True, timeout=5)
        self.assertFalse(res.ok)
        self.assertEqual(gw.cooldowns(), {}, "全局默认模型不该被本插件拉黑")

    async def test_cooldown_is_scoped_per_purpose(self):
        """情绪分析的失败不能把日程生成也打下去，两边的时长也各按自己的配置算。

        默认 `mood_provider_name` 留空时 `mood_provider_ids` 就是 `schedule_provider_ids`，
        所以两个用途解析到的是同一个 provider —— 只按 id 记冷却会互相污染。
        """
        clock = FakeClock()
        broken = FakeProvider("shared", error=RuntimeError("down"))
        conf = cfg(schedule_provider_cooldown_minutes=30, mood_provider_cooldown_minutes=5)
        gw, _ = self.build(FakeContext(chat_providers=[broken]), conf, clock)
        chain = (("首选模型", "shared"),)

        await gw.generate(
            prompt="a", chain=chain, allow_global=False, timeout=5, purpose=PURPOSE_MOOD
        )
        self.assertAlmostEqual(gw.cooldown_remaining("shared", PURPOSE_MOOD), 300.0)
        self.assertEqual(
            gw.cooldown_remaining("shared", PURPOSE_SCHEDULE), 0.0, "情绪的冷却不该拦住日程"
        )

        await gw.generate(
            prompt="b", chain=chain, allow_global=False, timeout=5, purpose=PURPOSE_SCHEDULE
        )
        self.assertEqual(broken.calls, 2, "日程应该真的发出了请求，而不是被情绪的冷却短路")
        self.assertAlmostEqual(gw.cooldown_remaining("shared", PURPOSE_SCHEDULE), 1800.0)
        self.assertAlmostEqual(
            gw.cooldown_remaining("shared", PURPOSE_MOOD), 300.0, msg="情绪不该被日程的 30 分钟顶掉"
        )

        # 不带 purpose 的合并视图取最长的那个，诊断报告靠它一次列全
        self.assertAlmostEqual(gw.cooldowns()["shared"], 1800.0)
        self.assertAlmostEqual(gw.cooldowns(PURPOSE_MOOD)["shared"], 300.0)

    async def test_success_clears_only_its_own_purpose(self):
        clock = FakeClock()
        flaky = FakeProvider("shared", error=RuntimeError("down"))
        conf = cfg(schedule_provider_cooldown_minutes=30, mood_provider_cooldown_minutes=5)
        gw, _ = self.build(FakeContext(chat_providers=[flaky]), conf, clock)
        chain = (("首选模型", "shared"),)
        for purpose in (PURPOSE_MOOD, PURPOSE_SCHEDULE):
            await gw.generate(
                prompt="a", chain=chain, allow_global=False, timeout=5, purpose=purpose
            )

        flaky.error = None
        flaky.reply = "OK"
        res = await gw.generate(
            prompt="b",
            chain=chain,
            allow_global=False,
            timeout=5,
            purpose=PURPOSE_MOOD,
            ignore_cooldown=True,
        )
        self.assertTrue(res.ok)
        self.assertEqual(gw.cooldown_remaining("shared", PURPOSE_MOOD), 0.0)
        self.assertGreater(
            gw.cooldown_remaining("shared", PURPOSE_SCHEDULE), 0.0, "日程那边还没成功过，不该被解除"
        )

    async def test_last_result_recorded_for_diagnostics(self):
        ctx = FakeContext(chat_providers=[FakeProvider("p", reply="OK")])
        gw, _ = self.build(ctx)
        await gw.generate(
            prompt="a", chain=(("首选模型", "p"),), allow_global=False, timeout=5, purpose="schedule"
        )
        last = gw.last_result("schedule")
        self.assertIsNotNone(last)
        self.assertTrue(last.ok)
        self.assertIn("成功", last.summary())
        self.assertIsNone(gw.last_result("mood"))

    async def test_cancellation_propagates(self):
        slow = FakeProvider("slow", delay=10)
        gw, _ = self.build(FakeContext(chat_providers=[slow]))
        task = asyncio.create_task(
            gw.generate(prompt="a", chain=(("首选模型", "slow"),), allow_global=False, timeout=30)
        )
        await asyncio.sleep(0.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_chain_from_config_dedupes_and_skips_blanks(self):
        conf = cfg(schedule_provider_name="p1", schedule_fallback_provider_name="")
        self.assertEqual(conf.schedule_provider_ids, (("首选模型", "p1"),))
        good = FakeProvider("p1", reply="OK")
        gw, _ = self.build(FakeContext(chat_providers=[good]), conf)
        res = await gw.generate(
            prompt="a",
            chain=conf.schedule_provider_ids,
            allow_global=conf.schedule_allow_global_fallback,
            timeout=5,
        )
        self.assertTrue(res.ok)




class SystemPromptProbeTest(unittest.IsolatedAsyncioTestCase):
    """能力探测看**签名**，不看 `except TypeError`。

    TypeError 会在 `text_chat` 内部任意位置抛出——包括 HTTP 往返**之后**。原写法
    把「请求已经发出去了、只是后面解析炸了」也当成「参数不支持」，于是**再发一次
    完整请求**（重复计费），并在降级时静默丢掉 system_prompt。
    """

    def build(self, ctx, config=None, clock=None):
        conf = config or cfg()
        log = RecordingLogger()
        resolver = ProviderResolver(ctx, log)
        return LLMGateway(resolver, lambda: conf, log, clock or FakeClock()), log

    async def test_internal_typeerror_does_not_resend(self):
        class InternalTypeError(FakeProvider):
            """签名里明确收 system_prompt，但内部（网络之后）抛 TypeError。"""

            async def text_chat(self, prompt=None, system_prompt=None, **kwargs):
                self.calls += 1
                self.last_kwargs = {"prompt": prompt, "system_prompt": system_prompt, **kwargs}
                raise TypeError("解析响应时炸了")

        broken = InternalTypeError("broken")
        gw, _ = self.build(FakeContext(chat_providers=[broken]))
        res = await gw.generate(
            prompt="hi",
            chain=(("首选模型", "broken"),),
            allow_global=False,
            timeout=5,
            attempts_per_provider=1,
            system_prompt="你是小雨",
        )
        self.assertFalse(res.ok)
        self.assertEqual(broken.calls, 1, "不该因为内部 TypeError 再发一次完整请求")
        self.assertIsNotNone(broken.last_kwargs.get("system_prompt"), "system_prompt 不该被丢掉")

    async def test_provider_without_system_prompt_is_called_plain(self):
        """签名里既没有 system_prompt 也没有 **kwargs → 去掉它再调，且不抛 TypeError。"""

        class OldProvider:
            def __init__(self, provider_id):
                self._id = provider_id
                self.calls = 0
                self.last_kwargs = {}

            def meta(self):
                return FakeMeta(self._id)

            async def text_chat(self, prompt=None):
                self.calls += 1
                self.last_kwargs = {"prompt": prompt}
                return FakeResponse("OK-OLD")

        old = OldProvider("old")
        gw, _ = self.build(FakeContext(chat_providers=[old]))
        res = await gw.generate(
            prompt="hi",
            chain=(("首选模型", "old"),),
            allow_global=False,
            timeout=5,
            system_prompt="你是小雨",
        )
        self.assertTrue(res.ok, "不支持 system_prompt 的旧 provider 应自动降级")
        self.assertEqual(res.text, "OK-OLD")
        self.assertEqual(old.calls, 1)
        self.assertNotIn("system_prompt", old.last_kwargs, "旧 provider 的签名收不了它")
        self.assertEqual(
            old.last_kwargs["prompt"],
            "你是小雨\n\nhi",
            "降级不能把指令丢掉：system 文本要并进首条 user 消息",
        )

    async def test_empty_prompt_is_carried_by_system_text(self):
        """prompt 为空时指令自己就是那条 user 消息——仍然只有一次调用、不丢内容。"""

        class OldProvider:
            def __init__(self, provider_id):
                self._id = provider_id
                self.calls = 0
                self.last_kwargs = {}

            def meta(self):
                return FakeMeta(self._id)

            async def text_chat(self, prompt=None):
                self.calls += 1
                self.last_kwargs = {"prompt": prompt}
                return FakeResponse("OK-OLD")

        old = OldProvider("old")
        gw, _ = self.build(FakeContext(chat_providers=[old]))
        res = await gw.generate(
            prompt="",
            chain=(("首选模型", "old"),),
            allow_global=False,
            timeout=5,
            system_prompt="你是小雨",
        )
        self.assertTrue(res.ok)
        self.assertEqual(old.calls, 1)
        self.assertEqual(old.last_kwargs["prompt"], "你是小雨", "空 prompt 时指令就是 user 消息")


class RetryPolicyTest(unittest.IsolatedAsyncioTestCase):
    """重试只对「再试一次可能就好了」的错误有意义。"""

    def build(self, ctx, config=None, clock=None):
        conf = config or cfg()
        log = RecordingLogger()
        resolver = ProviderResolver(ctx, log)
        return LLMGateway(resolver, lambda: conf, log, clock or FakeClock()), log

    async def test_permanent_error_is_not_retried(self):
        broken = FakeProvider("broken", error=RuntimeError("401 unauthorized"))
        gw, _ = self.build(FakeContext(chat_providers=[broken]))
        res = await gw.generate(
            prompt="hi",
            chain=(("首选模型", "broken"),),
            allow_global=False,
            timeout=5,
            attempts_per_provider=3,
        )
        self.assertFalse(res.ok)
        self.assertEqual(broken.calls, 1, "鉴权失败不该重试三次")
        self.assertEqual(len(res.attempts), 1)

    async def test_content_moderation_is_not_retried(self):
        broken = FakeProvider("broken", error=RuntimeError("content policy violation"))
        gw, _ = self.build(FakeContext(chat_providers=[broken]))
        res = await gw.generate(
            prompt="hi",
            chain=(("首选模型", "broken"),),
            allow_global=False,
            timeout=5,
            attempts_per_provider=3,
        )
        self.assertFalse(res.ok)
        self.assertEqual(broken.calls, 1)

    async def test_total_deadline_stops_retrying(self):
        """总时间闸：跨候选/重试的总预算用完就不再试。

        原来没有总闸，候选数 × 重试数 × 超时会相乘（3×2×60s 最坏 6 分钟），
        而日程生成期间 `_generating` 全程为真。
        """
        state = {"t": 0.0}

        def monotonic() -> float:
            return state["t"]

        class TimeEater(FakeProvider):
            async def text_chat(self, prompt=None, **kwargs):
                self.calls += 1
                state["t"] += 200.0  # 一次调用就吃掉远超总预算的时间
                raise RuntimeError("rate limit")

        broken = TimeEater("broken")
        conf = cfg()
        log = RecordingLogger()
        resolver = ProviderResolver(FakeContext(chat_providers=[broken]), log)
        gw = LLMGateway(resolver, lambda: conf, log, monotonic)
        res = await gw.generate(
            prompt="hi",
            chain=(("首选模型", "broken"),),
            allow_global=False,
            timeout=5,
            attempts_per_provider=5,
        )
        self.assertFalse(res.ok)
        self.assertEqual(broken.calls, 1, "总闸到期后不该再重试")




class CallGateTest(unittest.TestCase):
    """节流闸门：空闲静默 / 最小间隔 / 每日预算，以及情绪豁免。"""

    def build(self, **overrides):
        conf = cfg(**overrides)
        # 两台钟都从 0 起算：空闲判定看「距上次互动多久」，间隔判定看单调钟。
        wall = FakeClock(0.0)
        mono = FakeClock(0.0)
        gate = CallGate(lambda: conf, wall_clock=wall, monotonic=mono)
        return gate, conf, wall, mono

    def test_never_interacted_is_idle_right_away(self):
        """插件刚装好、还没人说过话时就得静默——那正是空转的来源。"""
        gate, _conf, wall, _mono = self.build(llm_idle_silence_minutes=60)
        wall.advance(3600 * 24)
        verdict = gate.check(PURPOSE_SCHEDULE)
        self.assertFalse(verdict.allowed)
        self.assertIn("空闲", verdict.describe())

    def test_interaction_releases_idle_but_only_until_threshold(self):
        gate, _conf, wall, _mono = self.build(llm_idle_silence_minutes=60)
        wall.advance(3600 * 24)
        gate.note_interaction()
        self.assertTrue(gate.check(PURPOSE_SCHEDULE).allowed)
        wall.advance(60 * 60)
        self.assertFalse(gate.check(PURPOSE_SCHEDULE).allowed)

    def test_legacy_global_interaction_releases_a_role_scoped_check(self):
        """老的记账方式（不传角色）不能被按角色的判定读成「没人说过话」。

        判定侧传 role_id 之后，记账侧如果还是旧的全局键（空串），`interaction_at(role)`
        曾经只认那个角色自己的键，于是返回 None、闸门永久静默——2026-11 的
        test_schedule.ThrottleTest::test_talking_releases_the_throttle 就是这样红的。
        """
        gate, _conf, wall, _mono = self.build(llm_idle_silence_minutes=60)
        wall.advance(3600 * 24)
        gate.note_interaction()  # 不传角色 = 旧调用方
        self.assertTrue(gate.check(PURPOSE_SCHEDULE, role_id="bot-1").allowed)
        self.assertTrue(gate.check(PURPOSE_SCHEDULE, role_id="bot-2").allowed)
        wall.advance(61 * 60)
        self.assertFalse(gate.check(PURPOSE_SCHEDULE, role_id="bot-1").allowed)

    def test_role_scoped_interaction_does_not_leak_to_other_roles(self):
        """按角色记账之后，A 说过话不能把 B 的空转闸门也松开。"""
        gate, _conf, wall, _mono = self.build(llm_idle_silence_minutes=60)
        wall.advance(3600 * 24)
        gate.note_interaction(role_id="bot-a")
        self.assertTrue(gate.check(PURPOSE_SCHEDULE, role_id="bot-a").allowed)
        self.assertFalse(gate.check(PURPOSE_SCHEDULE, role_id="bot-b").allowed)

    def test_idle_disabled_never_blocks(self):
        gate, _conf, wall, _mono = self.build(llm_idle_silence_minutes=0)
        wall.advance(3600 * 24 * 30)
        self.assertTrue(gate.check(PURPOSE_SCHEDULE).allowed)

    def test_min_interval_blocks_then_releases(self):
        """间隔是随机的（下限~上限）：刚过下限仍可能被挡，过了上限必然放行。"""
        gate, _conf, wall, mono = self.build(
            llm_idle_silence_minutes=0,
            schedule_min_interval_minutes=30,
            schedule_max_interval_minutes=60,
        )
        gate.consume(PURPOSE_SCHEDULE)
        mono.advance(29 * 60)
        self.assertFalse(gate.check(PURPOSE_SCHEDULE).allowed)
        mono.advance(32 * 60)  # 共 61 分钟 > 上限，必然放行
        self.assertTrue(gate.check(PURPOSE_SCHEDULE).allowed)

    def test_daily_budget_blocks_and_resets_next_day(self):
        gate, _conf, wall, _mono = self.build(
            llm_idle_silence_minutes=0, schedule_min_interval_minutes=0,
            llm_daily_call_budget=2,
        )
        gate.consume(PURPOSE_SCHEDULE)
        gate.consume(PURPOSE_SCHEDULE)
        self.assertFalse(gate.check(PURPOSE_SCHEDULE).allowed)
        self.assertEqual(gate.used_today, 2)
        # 跨过零点：计数归零，预算重新可用
        wall.advance(86400)
        self.assertEqual(gate.used_today, 0)
        self.assertTrue(gate.check(PURPOSE_SCHEDULE).allowed)

    def test_mood_skips_idle_and_interval_but_still_counts_budget(self):
        """情绪分析不参与空闲/间隔节流，但它花的同样是真实请求，必须计入每日预算。

        以前这里整条豁免：一个 30 秒一轮的群只要有人说话，情绪分析就能无限调用，
        日预算形同虚设。
        """
        gate, _conf, wall, _mono = self.build(
            llm_idle_silence_minutes=1, schedule_min_interval_minutes=1,
            llm_daily_call_budget=1,
        )
        wall.advance(86400)
        # 空闲/间隔都没满足，但情绪分析照旧放行
        self.assertTrue(gate.check(PURPOSE_MOOD).allowed)
        gate.consume(PURPOSE_MOOD)
        self.assertEqual(gate.used_today, 1, "情绪分析必须计入每日预算")
        # 预算用完之后同样要挡住
        verdict = gate.check(PURPOSE_MOOD)
        self.assertFalse(verdict.allowed)
        self.assertEqual(verdict.reason, "budget")
        self.assertIn("情绪分析", verdict.detail)

    def test_zero_everything_disables_gating(self):
        gate, _conf, wall, mono = self.build(
            llm_idle_silence_minutes=0, schedule_min_interval_minutes=0,
            llm_daily_call_budget=0,
        )
        wall.advance(86400)
        for _ in range(50):
            gate.consume(PURPOSE_SCHEDULE)
            self.assertTrue(gate.check(PURPOSE_SCHEDULE).allowed)

    def test_snapshot_reports_state(self):
        gate, _conf, wall, _mono = self.build(llm_idle_silence_minutes=60)
        wall.advance(7200)
        snap = gate.snapshot()
        self.assertTrue(snap["never_interacted"])
        self.assertTrue(snap["idle_active"])
        self.assertEqual(snap["idle_limit_minutes"], 60)
        self.assertFalse(snap["verdict"].allowed)

    def test_block_logging_is_rate_limited(self):
        conf = cfg(llm_idle_silence_minutes=1)
        log = RecordingLogger()
        wall = FakeClock(0.0)
        mono = FakeClock(0.0)
        gate = CallGate(lambda: conf, log, wall_clock=wall, monotonic=mono)
        wall.advance(7200)
        verdict = gate.check(PURPOSE_SCHEDULE)
        for _ in range(50):
            gate.log_block(PURPOSE_SCHEDULE, verdict)
        self.assertEqual(
            len([r for r in log.records if r[0] == "info"]), 1, "同一理由不能每 30 秒刷一条日志"
        )


class GateIntegrationTest(unittest.IsolatedAsyncioTestCase):
    """闸门接进网关后的行为：拦截不报错、不计数、不影响用户主动触发。"""

    def build(self, ctx, config, gate, clock):
        log = RecordingLogger()
        resolver = ProviderResolver(ctx, log)
        return LLMGateway(resolver, lambda: config, log, clock, gate=gate), log

    async def test_gated_call_returns_blocked_without_touching_provider(self):
        conf = cfg(llm_idle_silence_minutes=1, schedule_min_interval_minutes=0,
                   llm_daily_call_budget=0)
        wall = FakeClock(7200.0)
        gate = CallGate(lambda: conf, wall_clock=wall, monotonic=FakeClock(7200.0))
        provider = FakeProvider("p1", reply="OK")
        gw, _log = self.build(FakeContext(chat_providers=[provider]), conf, gate, FakeClock(7200.0))
        res = await gw.generate(
            prompt="hi", chain=(("首选模型", "p1"),), allow_global=False, timeout=5
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.outcome, OUTCOME_GATED)
        self.assertEqual(provider.calls, 0, "被节流时根本不该发请求")
        self.assertEqual(gate.used_today, 0, "被节流不该占额度")

    async def test_ignore_cooldown_bypasses_gate(self):
        """/重置日程 这类用户主动要求必须给出去。"""
        conf = cfg(llm_idle_silence_minutes=1, schedule_min_interval_minutes=0,
                   llm_daily_call_budget=0)
        wall = FakeClock(7200.0)
        gate = CallGate(lambda: conf, wall_clock=wall, monotonic=FakeClock(7200.0))
        provider = FakeProvider("p1", reply="OK")
        gw, _log = self.build(FakeContext(chat_providers=[provider]), conf, gate, FakeClock(7200.0))
        res = await gw.generate(
            prompt="hi", chain=(("首选模型", "p1"),), allow_global=False, timeout=5,
            ignore_cooldown=True,
        )
        self.assertTrue(res.ok)
        self.assertEqual(provider.calls, 1)

    async def test_gate_is_shared_across_every_bot(self):
        """多 bot 场景：多个网关共用一个闸门，预算是一起算的。"""
        conf = cfg(llm_idle_silence_minutes=0, schedule_min_interval_minutes=0,
                   llm_daily_call_budget=3)
        mono = FakeClock(0.0)
        gate = CallGate(lambda: conf, wall_clock=mono, monotonic=mono)
        provider = FakeProvider("p1", reply="OK")
        ctx = FakeContext(chat_providers=[provider])
        for _ in range(3):
            gw, _log = self.build(ctx, conf, gate, mono)
            res = await gw.generate(
                prompt="hi", chain=(("首选模型", "p1"),), allow_global=False, timeout=5
            )
            self.assertTrue(res.ok)
        self.assertEqual(gate.used_today, 3)
        fourth, _ = self.build(ctx, conf, gate, mono)
        res = await fourth.generate(
            prompt="hi", chain=(("首选模型", "p1"),), allow_global=False, timeout=5
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.outcome, OUTCOME_GATED)
        self.assertEqual(provider.calls, 3, "第 4 个 bot 应被预算挡住")

    async def test_cooldown_skipped_provider_does_not_spend_budget(self):
        """候选全在冷却里时并没有真的发请求，不该占掉一次额度。"""
        conf = cfg(llm_idle_silence_minutes=0, schedule_min_interval_minutes=0,
                   llm_daily_call_budget=5, schedule_provider_cooldown_minutes=30)
        mono = FakeClock(0.0)
        gate = CallGate(lambda: conf, wall_clock=mono, monotonic=mono)
        provider = FakeProvider("p1", reply="OK")
        gw, _log = self.build(FakeContext(chat_providers=[provider]), conf, gate, mono)
        res = await gw.generate(
            prompt="hi", chain=(("首选模型", "typo"),), allow_global=False, timeout=5
        )
        self.assertFalse(res.ok)
        self.assertEqual(gate.used_today, 0)


if __name__ == "__main__":
    unittest.main()


class DailyBudgetSurvivesRestart(unittest.TestCase):
    """每日额度必须落盘——以前它只活在内存里。

    `CallGate._used_today` 是纯内存字段，AstrBot 重启（改配置、崩溃恢复、容器重启）
    都会让它归零。于是「一天 200 次」实际是「每次重启再来 200 次」，额度形同虚设，
    而诊断页里 `_used_today` 归零，看起来一切正常。**查不出来的那种洞。**
    """

    # 用真实的日期推导而不是写死：`_day` 是 CallGate 自己从墙钟算出来的，
    # 这里手写一个值会绕过 `_roll_day`，测试就测不到真实路径了（写死过一次，
    # 测出来的失败是假的）。
    DAY_NOW = 1758844800.0     # 2025-09-26
    DAY_TOMORROW = 1758844800.0 + 86400.0

    def _gate(self, ledger, wall=None):
        from humanoid.llm import CallGate

        class Cfg:
            llm_daily_call_budget = 5
            schedule_min_interval_minutes = 0
            llm_idle_silence_minutes = 0

        t = self.DAY_NOW if wall is None else wall
        g = CallGate(lambda: Cfg(), None, wall_clock=lambda: t, monotonic=lambda: t)
        g.bind_ledger(ledger)
        return g

    def test_used_count_is_restored_in_a_fresh_gate(self):
        import tempfile
        from pathlib import Path
        ledger = Path(tempfile.mkdtemp()) / "llm_usage.json"
        first = self._gate(ledger)
        for _ in range(3):
            first.consume("schedule")
        self.assertEqual(first.used_today, 3)

        # 用满预算（上限 5）。用 3 次的话根本撞不到上限，测不出「重启后还认不认账」。
        for _ in range(2):
            first.consume("schedule")
        self.assertEqual(first.used_today, 5)

        # 模拟重启：全新的 CallGate，同一个账本文件
        second = self._gate(ledger)
        self.assertEqual(second.used_today, 5,
                         "重启后额度归零 = 预算形同虚设")
        self.assertFalse(second.check("schedule").allowed,
                         "重启后应该仍然撞上预算上限")

    def test_ledger_rolls_over_at_midnight(self):
        import tempfile
        from pathlib import Path
        ledger = Path(tempfile.mkdtemp()) / "llm_usage.json"
        self._gate(ledger).consume("schedule")          # 今天用掉一次
        g2 = self._gate(ledger, wall=self.DAY_TOMORROW)  # 同一个账本，明天
        self.assertEqual(g2.used_today, 0, "换了一天就该重新给额度")

    def test_usage_is_broken_down_by_purpose(self):
        import tempfile
        from pathlib import Path
        ledger = Path(tempfile.mkdtemp()) / "llm_usage.json"
        g = self._gate(ledger)
        g.consume("schedule")
        g.consume("schedule")
        g.consume("mood")
        self.assertEqual(g.snapshot()["used_by_purpose"], {"schedule": 2, "mood": 1},
                         "预算被谁吃掉了必须查得到")

    def test_corrupt_ledger_does_not_freeze_the_plugin(self):
        """坏账本按「今天还没用过」处理。

        反过来做（读不出来就当超预算）会让所有日程和情绪分析永久停摆——那比
        多放行几次严重得多。"""
        import tempfile
        from pathlib import Path
        ledger = Path(tempfile.mkdtemp()) / "llm_usage.json"
        ledger.write_text("{半个文件", encoding="utf-8")
        g = self._gate(ledger)
        self.assertEqual(g.used_today, 0)
        self.assertTrue(g.check("schedule").allowed)

    def test_two_instances_do_not_erase_each_others_usage(self):
        """两个实例共用一个账本：谁后写都不能把对方抹掉。

        旧实现每次整文件覆盖写 {"day":…, "used": 自己}，于是热重载/多开时
        「一天 N 次」变成 N × 实例数，而诊断页里每个实例都只显示自己那一半。
        """
        import tempfile
        from pathlib import Path
        ledger = Path(tempfile.mkdtemp()) / "llm_usage.json"
        a = self._gate(ledger)
        b = self._gate(ledger)
        for _ in range(3):
            a.consume("schedule")
        for _ in range(2):
            b.consume("schedule")
        self.assertEqual(a.used_today, 5, "A 应该看到 A+B 的合计")
        self.assertEqual(b.used_today, 5, "B 应该看到 A+B 的合计")
        self.assertEqual(self._gate(ledger).used_today, 5,
                         "账本里只剩一个实例的数 = 另一个被覆盖了")

    def test_two_instances_merge_purpose_breakdown(self):
        """按用途的明细也要合并，不能只看总数。"""
        import tempfile
        from pathlib import Path
        ledger = Path(tempfile.mkdtemp()) / "llm_usage.json"
        a = self._gate(ledger)
        b = self._gate(ledger)
        a.consume("schedule")
        b.consume("mood")
        b.consume("schedule")
        self.assertEqual(self._gate(ledger).snapshot()["used_by_purpose"],
                         {"schedule": 2, "mood": 1})

    def test_other_instances_usage_counts_against_the_budget(self):
        """B 启动之后 A 又用掉的额度，B 判预算时必须算进去。

        只在启动时读一次账本，等于两个实例各拿一份预算，一起把上限撞穿。
        """
        import tempfile
        from pathlib import Path
        ledger = Path(tempfile.mkdtemp()) / "llm_usage.json"
        a = self._gate(ledger)
        for _ in range(4):
            a.consume("schedule")
        b = self._gate(ledger)
        self.assertTrue(b.check("schedule").allowed)
        a.consume("schedule")
        self.assertFalse(b.check("schedule").allowed,
                         "B 只在启动时读过一次账本 = A 之后用的那次不算数")

    def test_ledger_write_retries_a_transient_replace_failure(self):
        """L-5：`os.replace` 被瞬时占用时重试，最终落盘且不留 `.tmp`。

        旧实现一次失败就放弃（`except OSError: return`），临时文件还留在目录里：
        这一轮用量丢了，下次目录扫描还会把半个账本当账本。
        """
        import json
        import os as _os
        import tempfile
        from pathlib import Path
        from unittest import mock

        ledger = Path(tempfile.mkdtemp()) / "llm_usage.json"
        gate = self._gate(ledger)
        real_replace = _os.replace
        calls = []

        def flaky_replace(src, dst, *args, **kwargs):
            calls.append((src, dst))
            if len(calls) == 1:
                raise OSError(13, "拒绝访问")     # 杀软/索引短暂持有目标文件
            return real_replace(src, dst, *args, **kwargs)

        with mock.patch("humanoid.llm.os.replace", side_effect=flaky_replace):
            gate.consume("schedule")

        self.assertEqual(len(calls), 2, "第一次失败后必须重试一次")
        payload = json.loads(ledger.read_text(encoding="utf-8"))
        self.assertEqual(payload["used"], 1, "重试成功后必须真的落盘")
        self.assertEqual(gate.used_today, 1)
        leftovers = sorted(p.name for p in ledger.parent.iterdir() if p.name.endswith(".tmp"))
        self.assertEqual(leftovers, [], "临时文件必须清理干净")

    def test_ledger_write_gives_up_quietly_and_cleans_tmp(self):
        """L-5：重试也失败时不许抛、不许抬内存同步位，且不留下 `.tmp`。"""
        import tempfile
        from pathlib import Path
        from unittest import mock

        ledger = Path(tempfile.mkdtemp()) / "llm_usage.json"
        gate = self._gate(ledger)
        with mock.patch("humanoid.llm.os.replace", side_effect=OSError(13, "拒绝访问")):
            gate.consume("schedule")            # 不许把异常抛给调用方

        self.assertFalse(ledger.exists(), "没替换成功就不该有账本文件")
        self.assertEqual(gate.used_today, 1, "内存里这一笔仍要算，否则会超发")
        self.assertEqual(gate._synced_used, 0, "没落盘就不能抬同步位，差额下次补")
        leftovers = sorted(p.name for p in ledger.parent.iterdir() if p.name.endswith(".tmp"))
        self.assertEqual(leftovers, [], "失败的临时文件必须清理")


class RetryableJudgementTest(unittest.TestCase):
    """`_is_retryable` 看的是 HTTP 状态语义，不是错误文本里的裸数字。

    原来用 `\\b(400|401|403|404|422)\\b` 裸扫子串，于是「重试第 400 次」「4000 字超限」
    这类文本被判成永久失败——该重试的不重试，而且完全看不出为什么。
    """

    class _Http(Exception):
        def __init__(self, code, message=""):
            super().__init__(message or f"HTTP {code}")
            self.status_code = code

    def test_permanent_status_codes(self):
        from humanoid.llm import _is_retryable

        for code in (400, 401, 403, 404, 422):
            with self.subTest(code=code):
                self.assertFalse(_is_retryable(self._Http(code)))

    def test_rate_limit_and_server_errors_are_retryable(self):
        from humanoid.llm import _is_retryable

        for code in (408, 429, 500, 502, 503):
            with self.subTest(code=code):
                self.assertTrue(_is_retryable(self._Http(code)))

    def test_bare_numbers_in_text_are_not_status_codes(self):
        from humanoid.llm import _is_retryable

        self.assertTrue(_is_retryable(RuntimeError("重试第 400 次还是失败")), "裸数字不是状态码")
        self.assertTrue(_is_retryable(RuntimeError("prompt 4000 字超限")))
        self.assertTrue(_is_retryable(RuntimeError("connection reset by peer")))

    def test_status_written_in_text_still_counts(self):
        from humanoid.llm import _is_retryable

        self.assertFalse(_is_retryable(RuntimeError("HTTP 400 Bad Request")))
        self.assertFalse(_is_retryable(RuntimeError("HTTP/1.1 401 Unauthorized")))
        self.assertTrue(_is_retryable(RuntimeError("HTTP 503 Service Unavailable")))

    def test_permanent_words_without_a_status_code(self):
        from humanoid.llm import _is_retryable

        self.assertFalse(_is_retryable(RuntimeError("invalid api key")))
        self.assertFalse(_is_retryable(RuntimeError("quota exceeded")))
        self.assertTrue(_is_retryable(RuntimeError("timeout while reading response")))
