"""与 `astrbot_plugin_memory_companion`（我会牢牢记住你）的写回联动。

本插件不是记忆插件：长期记忆的检索与注入全部由记忆插件自己完成，这里**不读取、
不注入**记忆内容。这里只做一件事——把她自己生活里、聊天里看不见的事（过程结束）
通过记忆插件的公开桥接写回去，让记忆插件在事后能翻到。

拿桥接对象必须查宿主注册表，不能 importlib。注册表可用却没找到 = 真的没装，到此
为止，不再翻 `sys.modules`。写法与 memory_companion 自己的 capability_probe、
社交插件的 memory_bridge 一致。

写回按 memory_companion 的公开接口约定校验结果字典，不把拒绝当成成功；写失败只记
限流日志，绝不影响回复。
"""

from __future__ import annotations

import asyncio
import hashlib
import sys
import time
from typing import Any, Dict, Optional

from astrbot.api import logger

MEMORY_PLUGIN_ID = "astrbot_plugin_memory_companion"
MEMORY_PLUGIN_NAMES = {
    MEMORY_PLUGIN_ID,
    "MemoryCompanion",
    "我会牢牢记住你",
}

#: 写回时声明自己是谁。Pro 版与市场版共用同一个来源名：两版使用同一份数据目录，
#: 切换版本后记忆库里的归属不该跟着变。
SOURCE_PLUGIN = "astrbot_plugin_humanoid_life"

#: 写回超时与上限。memory_companion 的 record_external_memory 会落库并排队嵌入，
#: 官方建议的等待时间在数秒级；这里取 8 秒并夹到 10 秒，避免把一条回复无限挂住。
WRITE_TIMEOUT_SECONDS = 8.0
MAX_TIMEOUT_SECONDS = 10.0

FAIL_MISSING = "missing"
FAIL_SIGNATURE = "signature"
FAIL_EXCEPTION = "exception"
FAIL_TIMEOUT = "timeout"
FAIL_DISABLED = "disabled"
FAIL_NOT_READY = "not_ready"
FAIL_REJECTED = "rejected"

# 用户可理解的「对面把外部写入关了」类拒绝，日志降到 debug。
_USER_CHOICE_ERROR_CODES = frozenset(
    {"external_records_disabled", "records_disabled", "long_term_disabled"}
)

_THROTTLE_WINDOW_SECONDS = 600.0
_LAST_ERROR = ""


class _Throttle:
    """同类失败一个窗口内只报一条日志。"""

    def __init__(self, window: float = _THROTTLE_WINDOW_SECONDS) -> None:
        self._window = float(window)
        self._last: Dict[str, float] = {}
        self._skipped: Dict[str, int] = {}

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        last = self._last.get(key)
        if last is not None and now - last < self._window:
            self._skipped[key] = self._skipped.get(key, 0) + 1
            return False
        self._last[key] = now
        return True

    def summary(self, key: str) -> str:
        count = self._skipped.pop(key, 0)
        return f"（同类失败另有 {count} 次未记录）" if count else ""

    def reset(self) -> None:
        self._last.clear()
        self._skipped.clear()


_THROTTLE = _Throttle()


def last_error() -> str:
    """**当前**记忆桥的故障原因（含类别）；空串表示此刻没有故障。"""
    return _LAST_ERROR


def _note_failure(reason: str, detail: str) -> None:
    global _LAST_ERROR
    _LAST_ERROR = f"{reason}: {detail}"
    if not _THROTTLE.allow(reason):
        return
    message = (
        f"[humanoid_life] memory_companion 写回桥接不可用（{reason}）：{detail}"
        + _THROTTLE.summary(reason)
    )
    try:
        if reason in (FAIL_MISSING, FAIL_DISABLED, FAIL_NOT_READY):
            logger.debug(message)
        else:
            logger.warning(message)
    except Exception:
        pass


def _note_success() -> None:
    global _LAST_ERROR
    _LAST_ERROR = ""


def _brief(exc: BaseException, limit: int = 160) -> str:
    try:
        text = f"{type(exc).__name__}: {exc}"
    except Exception:
        text = type(exc).__name__
    return text if len(text) <= limit else text[:limit] + "…"


def _clamp_timeout(timeout: Any, default: float) -> float:
    try:
        value = float(timeout)
    except (TypeError, ValueError):
        value = float(default)
    if not (value > 0):
        value = float(default)
    return min(value, MAX_TIMEOUT_SECONDS)


def _text_of(value: Any) -> str:
    try:
        return str(value or "").strip()
    except Exception:
        return ""


def _identity_matches(meta: Any) -> bool:
    try:
        names = {
            _text_of(getattr(meta, attr, ""))
            for attr in ("name", "display_name", "root_dir_name")
        }
    except Exception:
        return False
    return bool(names & MEMORY_PLUGIN_NAMES)


def _module_of(meta: Any) -> Any:
    module = getattr(meta, "module", None)
    if module is not None:
        return module
    star_cls = getattr(meta, "star_cls", None)
    mod_name = getattr(star_cls, "__module__", "") if star_cls is not None else ""
    return sys.modules.get(mod_name) if mod_name else None


def _probe_supports_write(bridge: Any) -> Optional[bool]:
    """对面提供能力快照时校验它声明了 record_external_memory；没有快照返回 None（不校验）。"""
    probe = getattr(bridge, "probe_capability_snapshot", None)
    if not callable(probe):
        return None
    try:
        snapshot = probe()
    except Exception:
        return None
    if not isinstance(snapshot, dict):
        return None
    methods = snapshot.get("methods")
    if not isinstance(methods, (list, tuple, set)):
        return None
    names = {str(item).strip() for item in methods if str(item).strip()}
    return "record_external_memory" in names


def _bridge_from(meta: Any) -> Optional[Any]:
    factory = getattr(_module_of(meta), "get_memory_companion_bridge", None)
    if not callable(factory):
        _note_failure(
            FAIL_SIGNATURE,
            "已找到 memory_companion，但没有可调用的 get_memory_companion_bridge 工厂",
        )
        return None
    try:
        bridge = factory()
    except Exception as exc:
        _note_failure(FAIL_EXCEPTION, f"get_memory_companion_bridge() 抛异常：{_brief(exc)}")
        return None
    if bridge is None:
        if not bool(getattr(meta, "activated", True)):
            _note_failure(
                FAIL_NOT_READY,
                "memory_companion 已安装但尚未激活完成，桥接对象还没建出来"
                "（启动时序问题，不是配置问题；下一轮会再试）",
            )
        else:
            _note_failure(
                FAIL_DISABLED,
                "memory_companion 的桥接开关是关的（配置页「记忆插件协同 → 启用桥接 API」"
                "= private_companion_bridge.enabled）；要用记忆就把那个开关打开",
            )
        return None
    if not callable(getattr(bridge, "record_external_memory", None)):
        _note_failure(
            FAIL_SIGNATURE,
            "memory_companion 桥接对象没有可调用的 record_external_memory（接口签名不符）",
        )
        return None
    supported = _probe_supports_write(bridge)
    if supported is False:
        _note_failure(
            FAIL_SIGNATURE,
            "memory_companion 的能力快照里没有 record_external_memory（对面版本不兼容）",
        )
        return None
    return bridge


def find_memory_bridge(context: Any) -> Optional[Any]:
    """返回 memory_companion 的桥接对象；没装 / 没就绪返回 None。"""
    if context is None:
        return None
    get_all_stars = getattr(context, "get_all_stars", None)
    get_registered_star = getattr(context, "get_registered_star", None)
    if not (callable(get_all_stars) or callable(get_registered_star)):
        _note_failure(
            FAIL_MISSING, "宿主没有 get_all_stars/get_registered_star，无法确认对面是否安装"
        )
        return None

    seen: set = set()
    saw_identity = False
    lookup_failed = False

    def inspect(meta: Any) -> Optional[Any]:
        nonlocal saw_identity
        if meta is None or id(meta) in seen:
            return None
        seen.add(id(meta))
        if not _identity_matches(meta):
            return None
        saw_identity = True
        if not bool(getattr(meta, "activated", True)):
            _note_failure(
                FAIL_NOT_READY,
                "memory_companion 已安装但尚未激活完成（启动时序问题，下一轮会再试）",
            )
            return None
        return _bridge_from(meta)

    if callable(get_all_stars):
        try:
            stars = list(get_all_stars() or [])
        except Exception as exc:
            lookup_failed = True
            _note_failure(FAIL_EXCEPTION, f"get_all_stars() 抛异常：{_brief(exc)}")
            stars = []
        for meta in stars:
            bridge = inspect(meta)
            if bridge is not None:
                return bridge
    if callable(get_registered_star):
        try:
            meta = get_registered_star(MEMORY_PLUGIN_ID)
        except Exception as exc:
            lookup_failed = True
            _note_failure(FAIL_EXCEPTION, f"get_registered_star() 抛异常：{_brief(exc)}")
            meta = None
        bridge = inspect(meta)
        if bridge is not None:
            return bridge
    if not saw_identity and not lookup_failed:
        _note_failure(FAIL_MISSING, "宿主注册表里没有 memory_companion（没装）")
    return None


def clear_cache() -> None:
    """清掉故障状态（测试与手动重连时用）。"""
    global _LAST_ERROR
    _LAST_ERROR = ""
    _THROTTLE.reset()


def _content_digest(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:16]


def _idempotency_key(
    umo: str, payload: str, key: str, occurred_at: float = 0.0, *, scope: str = "life"
) -> str:
    stable = _text_of(key)
    stamp = ""
    try:
        value = float(occurred_at or 0.0)
    except (TypeError, ValueError):
        value = 0.0
    if value > 0:
        stamp = f":{int(value)}"
    head = f"{_text_of(scope) or 'life'}:{umo}"
    if stable:
        return f"{head}:{stable}{stamp}"
    return f"{head}:c:{_content_digest(payload)}{stamp}"


def _result_ok(result: Any) -> tuple[bool, str]:
    """按 memory_companion 的返回约定判断这次写是否真的成功。

    bridge.record_external_memory 正常返回 {"ok": bool, "state": str, "error_code": ...}；
    旧版/替身可能返回 bool 或纯字符串。正常返回的拒绝（ok=False）不能当成成功。
    """
    if isinstance(result, dict):
        if result.get("ok") is True:
            return True, ""
        state = str(result.get("state") or "").strip().lower()
        if state in ("stored", "updated", "deduplicated", "exists", "accepted"):
            return True, ""
        error = str(result.get("error_code") or result.get("error") or state or "rejected")
        return False, error
    if result is True:
        return True, ""
    if result is False or result is None:
        return False, "invalid_result"
    return bool(result), ""


async def _record_external(
    bridge: Any,
    *,
    uid: str,
    content: str,
    payload: str,
    umo: str,
    key: str,
    occurred_at: float,
    importance: float,
    tags: list[str],
    scope: str,
    timeout: float,
) -> bool:
    text = _text_of(content)
    if bridge is None or not text:
        return False
    fn = getattr(bridge, "record_external_memory", None)
    if not callable(fn):
        _note_failure(
            FAIL_SIGNATURE, "桥接对象没有可调用的 record_external_memory（接口签名不符）"
        )
        return False
    limit = _clamp_timeout(timeout, WRITE_TIMEOUT_SECONDS)
    try:
        result = await asyncio.wait_for(
            fn(
                user_id=str(uid or ""),
                content=payload,
                source_plugin=SOURCE_PLUGIN,
                idempotency_key=_idempotency_key(umo, payload, key, occurred_at, scope=scope),
                importance=float(importance),
                tags=tags,
            ),
            timeout=limit,
        )
    except asyncio.TimeoutError:
        _note_failure(
            FAIL_TIMEOUT,
            f"record_external_memory() 超过 {limit:g}s 未返回，已放弃本次写回",
        )
        return False
    except Exception as exc:
        _note_failure(FAIL_EXCEPTION, f"record_external_memory() 调用失败：{_brief(exc)}")
        return False
    ok, error = _result_ok(result)
    if not ok:
        if error in _USER_CHOICE_ERROR_CODES:
            _note_failure(FAIL_DISABLED, f"record_external_memory 被拒绝：{error}")
        else:
            _note_failure(FAIL_REJECTED, f"record_external_memory 被拒绝：{error}")
        return False
    _note_success()
    return True


async def write_life_event(
    bridge: Any,
    uid: str,
    content: str,
    *,
    umo: str = "",
    key: str = "",
    occurred_at: float = 0.0,
    importance: float = 0.5,
    timeout: float = WRITE_TIMEOUT_SECONDS,
) -> bool:
    """把她做完一件事的事件写进长期记忆；失败只记日志。"""
    text = _text_of(content)
    if not text:
        return False
    return await _record_external(
        bridge,
        uid=uid,
        content=text,
        payload=f"（她自己生活里的事）{text}",
        umo=umo,
        key=key,
        occurred_at=occurred_at,
        importance=importance,
        tags=["life"],
        scope="life",
        timeout=timeout,
    )

