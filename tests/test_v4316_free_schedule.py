"""v4.3.16：自由日程（照 private_companion）——不再硬拒/降级、空档交给模型。"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from humanoid.config import HumanoidConfig
from humanoid.llm import CallGate, LLMResult, OUTCOME_OK, PURPOSE_SCHEDULE
from humanoid.persona import Persona
from humanoid.services.schedule import ScheduleService, segment_prompt

from .fakes import FakeContext, FrozenClock, RecordingLogger, ScopeStore
from .test_schedule import cfg, seg_reply

TZ = ZoneInfo("Asia/Shanghai")


class _Gateway:
    def __init__(self, texts):
        self.texts = list(texts)
        self.prompts = []

    async def generate(self, **kwargs):
        self.prompts.append(str(kwargs.get("prompt") or ""))
        text = self.texts[min(len(self.prompts) - 1, len(self.texts) - 1)]
        return LLMResult(ok=True, text=text, outcome=OUTCOME_OK, label="fake", provider_id="p1")


def _service(moment, persona_text="她是一名插画师", **overrides):
    conf = cfg(**{"schedule_free_planning": True, **overrides})
    store = ScopeStore(Path(tempfile.mkdtemp()) / "state.json")
    store.load(moment.strftime("%Y-%m-%d"), conf.cycle_length)

    async def persona_provider():
        return Persona(name="她", prompt=persona_text, source="test")

    service = ScheduleService(
        store.scope, lambda: conf, FrozenClock(moment),
        logger=RecordingLogger(), persona_provider=persona_provider,
        monotonic=lambda: 10_000.0,
    )
    return service, conf


class FreeScheduleConfigTest(unittest.TestCase):
    def test_default_is_free(self):
        conf = HumanoidConfig.from_raw({})
        self.assertTrue(conf.schedule_free_planning)

    def test_legacy_flag_still_selects_old_behavior(self):
        conf = HumanoidConfig.from_raw({"schedule_free_planning": False})
        self.assertFalse(conf.schedule_free_planning)


class FreeScheduleGateTest(unittest.TestCase):
    def test_idle_silence_does_not_block_schedule_in_free_mode(self):
        conf = HumanoidConfig.from_raw({
            "llm_idle_silence_minutes": 60,
            "schedule_min_interval_minutes": 60,
            "schedule_free_planning": True,
        })
        gate = CallGate(lambda: conf, wall_clock=lambda: 10_000.0, monotonic=lambda: 10_000.0)
        self.assertTrue(gate.check(PURPOSE_SCHEDULE).allowed, "自由日程不该被没人说话静默掉")

    def test_budget_still_blocks_schedule_in_free_mode(self):
        conf = HumanoidConfig.from_raw({
            "llm_daily_call_budget": 1,
            "schedule_free_planning": True,
        })
        gate = CallGate(lambda: conf)
        gate.consume(PURPOSE_SCHEDULE)
        verdict = gate.check(PURPOSE_SCHEDULE)
        self.assertFalse(verdict.allowed)
        self.assertIn("已用完", verdict.detail)

    def test_legacy_mode_still_quiet(self):
        conf = HumanoidConfig.from_raw({
            "llm_idle_silence_minutes": 60,
            "schedule_free_planning": False,
        })
        gate = CallGate(lambda: conf, wall_clock=lambda: 10_000.0, monotonic=lambda: 10_000.0)
        self.assertFalse(gate.check(PURPOSE_SCHEDULE).allowed)


class FreeScheduleGenerationTest(unittest.TestCase):
    def test_invented_fact_is_kept_without_rewrite(self):
        service, _ = _service(datetime(2026, 8, 22, 9, 0, tzinfo=TZ))
        gateway = _Gateway([seg_reply(event="下午去接孩子放学")])
        service.set_resolver_gateway(FakeContext(), gateway)
        asyncio.run(service.ensure_fresh(force=True))
        status = service.status()
        self.assertEqual(len(gateway.prompts), 1, "自由日程不再因编造硬拒重写")
        self.assertIn("孩子", str(status.get("active") or ""), "模型给的生活直接进入日程")
        self.assertEqual(status["source"], "llm")

    def test_heal_gap_leaves_gap_for_model(self):
        moment = datetime(2026, 8, 22, 9, 0, tzinfo=TZ)
        service, _ = _service(moment)
        service._scope.update_self(
            today_date="2026-08-22",
            daily_schedule=[
                {"start": "07:00", "end": "08:00", "event": "在书桌前画稿子", "location": "书房"},
            ],
        )
        gateway = _Gateway([seg_reply(event="去超市买菜")])
        service.set_resolver_gateway(FakeContext(), gateway)
        self.assertFalse(service.heal_gap(), "有模型可用时不在本地补中性段/倒热水")
        self.assertEqual(len(service.segments()), 1)


class FreePromptToneTest(unittest.TestCase):
    def test_free_prompt_prefers_concrete_day_over_sleep_default(self):
        free_prompt = segment_prompt(
            cfg(**{"schedule_free_planning": True}),
            now_text="09:00", weekday="六", prev_sleep=True,
        )
        self.assertIn("她自己的具体事", free_prompt)
        self.assertIn("别拿「没别的事」来填时间", free_prompt)
        self.assertIn("别把回笼觉", free_prompt)
        self.assertNotIn("实在没别的事可做", free_prompt)
        self.assertNotIn("这也是她的一天", free_prompt)
        legacy = segment_prompt(
            cfg(**{"schedule_free_planning": False}),
            now_text="09:00", weekday="六", prev_sleep=True,
        )
        self.assertIn("这也是她的一天", legacy)


if __name__ == "__main__":
    unittest.main()
