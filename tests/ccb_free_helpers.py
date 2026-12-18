"""无 ccb 依赖的测试 helper（从原 v2287 ccb 测试抽出，去掉场景状态写入）。

只保留构造 Core / 情绪档案 / 状态桶的公共部分；原先写 ccb_* 状态键的辅助函数
（_ready / _in_scene）本版本不再有对应状态机，因此不提供。
"""
from __future__ import annotations

import asyncio
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from tests.astrbot_stub import install as _install_astrbot_stub

_install_astrbot_stub()

from humanoid.config import HumanoidConfig  # noqa: E402
from humanoid.core_instance import HumanoidCoreInstance  # noqa: E402
from humanoid.persona import PersonaSource  # noqa: E402
from humanoid.state import StateStore  # noqa: E402
from tests.fakes import FrozenClock, RecordingLogger  # noqa: E402

FEMALE = "你是小满，24岁。她说话很短，喜欢安静。"
MALE = "你是阿明，26岁男设计师。他说话很直接。"


def _core(ccb_on: bool = True, persona: str = FEMALE, **extra) -> HumanoidCoreInstance:
    """构造一个冻结在 2026-09-26 23:00（北京）的 Core。

    ccb_on/extra 仅为兼容旧测试签名保留，ccb 键不再参与配置。
    """
    raw = {"timezone_city": "北京"}
    raw.update({k: v for k, v in extra.items() if not k.startswith("ccb")})
    conf = HumanoidConfig.from_raw(raw)
    st = StateStore(Path(tempfile.mkdtemp()) / "s.json", 0.01)
    st.load("2026-09-26", 28)

    class M:
        async def resolve_selected_persona(self, **k):
            return ("p", {"name": "", "prompt": persona, "begin_dialogs": []}, None, False)

        async def get_default_persona_v3(self):
            return {"name": "", "prompt": persona, "begin_dialogs": []}

    class C:
        persona_manager = M()
        conversation_manager = None

        def get_config(self, *a, **k):
            return None

    c = C()
    src = PersonaSource(c, lambda: RecordingLogger())
    core = HumanoidCoreInstance(
        role_id="bot1", state_store=st, config_provider=lambda: conf,
        logger=RecordingLogger(), stop_event=asyncio.Event(),
        resolver=c, gateway=None, persona_source=src,
    )
    asyncio.run(src.persona("bot1"))
    core.clock = FrozenClock(datetime(2026, 9, 26, 23, 0, tzinfo=ZoneInfo("Asia/Shanghai")))
    return core


def _mood(core: HumanoidCoreInstance, uid: str = "u1", **kw) -> dict:
    """给这个用户一份情绪档案（改哪一项由 kw 决定）。"""
    value = {
        "affection": 92.0, "base_affection": 46.0, "libido": 47.0,
        "base_libido": 34.0, "aggression": 20.0, "base_aggression": 10.0,
        "turn_count": 60, "last_interaction": 0.0, "mood_tag": "", "last_decay": 0.0,
    }
    value.update({k: v for k, v in kw.items() if k in value})
    core._scope.user_state(uid)["mood"] = value
    core._scope.set_self("energy", kw.get("energy", 70.0))
    return value


def _state(core: HumanoidCoreInstance, uid: str = "u1") -> dict:
    return core._scope.user_state(uid)


def _ready(core: HumanoidCoreInstance, uid: str = "u1") -> dict:
    """保留兼容：只建情绪档案，不再写任何场景状态键。"""
    _mood(core, uid)
    return _state(core, uid)
