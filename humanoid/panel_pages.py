"""面板的扩展页：角色、自我、目标、记忆、一天、导出。

为什么单独一个文件：panel_api.py 已经背着路由、设置、自由台和六块诊断，
再把四页塞进去它就变成第二个 main.py。这里只做两件事——把插件里真实存在
的结构摊平成 dict，以及对应的 handler（handler 只解析参数、包回执）。

所有数据方法对每块单独兜底：某一块读不到就返回 available=False 与原因，
不填占位数字。这是面板的硬规矩。
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional

LOG_PREFIX = "[humanoid-pro]"

ORIENT_TEXT: Dict[str, str] = {
    "approach": "想被靠近",
    "alone": "想自己待着",
    "neutral": "没什么特别的倾向",
}

GOAL_STATUS_TEXT: Dict[str, str] = {
    "active": "进行中",
    "paused": "暂停",
    "done": "已完成",
    "abandoned": "已放弃",
}

ENTRY_STATUS_TEXT: Dict[str, str] = {
    "stable": "已确认",
    "candidate": "候选",
    "disputed": "有争议",
    "retired": "已退役",
}


def _text(value: Any, limit: int = 0) -> str:
    out = str(value or "").strip()
    return out[:limit] if limit > 0 else out


def _clock(ts: Any) -> str:
    try:
        value = float(ts)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    try:
        return time.strftime("%m-%d %H:%M", time.localtime(value))
    except Exception:
        return ""


def _pct(value: Any) -> int:
    try:
        return max(0, min(100, int(round(float(value) * 100))))
    except (TypeError, ValueError):
        return 0


def _int_query(value: Any, default: int) -> int:
    """查询参数转整数：拿不到就退回默认值，不让一个脏参数把整页打回 500。"""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _num_or_none(value: Any) -> Optional[float]:
    """能转成有限浮点就返回，转不了（含 None / inf / nan）返回 None。"""
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if out != out or out in (float("inf"), float("-inf")):
        return None
    return out


_SECRET_HINTS = ("key", "token", "secret", "password", "passwd", "cookie", "credential")
MASK_TEXT = "***（导出时打码）"
RELATION_PAGE_DEFAULT = 50
RELATION_PAGE_MAX = 500
# 「显示全部」是一次性把整个名册拉到前端，只在用户主动点开时才用；
# 真机最大的角色有 2499 人，这里留到 10000 兜住异常大的号。
RELATION_ALL_MAX = 10000
#: 记忆页一次最多扫多少条再做过滤。经历文件是 jsonl，单角色 30 万字节量级，
#: 扫 2000 条是毫秒级；再大就没有意义——没人会翻第 2001 条经历。
MEMORY_SCAN_MAX = 2000
MEMORY_PAGE_DEFAULT = 30
MEMORY_PAGE_MAX = 200


def _is_secret_key(key: str) -> bool:
    low = str(key or "").lower()
    return any(hint in low for hint in _SECRET_HINTS)


def _mask_secrets(raw: Dict[str, Any]) -> tuple[Dict[str, Any], List[str]]:
    """导出前把疑似密钥的配置值打码，返回 (脱敏后的配置, 被打码的键名)。

    为什么一定要打码：导出文件是给人下载、转发、贴进工单的，`weather_api_key`
    这类值跟着走等于把 key 一起送出去。只打码值、保留键名——读的人仍然知道
    这一项存在、也能自己从配置里补回来。
    """
    out: Dict[str, Any] = {}
    masked: List[str] = []
    for key, value in raw.items():
        # 只打码字符串：键名里带 token 的数值项不是密钥载荷，
        # 例如 inject_token_budget=3500、max_tokens=800——它们被换成一句话
        # 就等于导出的配置少了一项能直接用的值，而且类型从 int 变 str。
        if _is_secret_key(key) and isinstance(value, str) and value.strip():
            out[key] = MASK_TEXT
            masked.append(str(key))
        else:
            out[key] = value
    return out, masked


class PanelPages:
    """四页数据 + 对应 handler。"""

    def __init__(self, api: Any, ok: Any, fail: Any) -> None:
        self._api = api
        self._ok = ok
        self._fail = fail

    # ───────────────────────── 小工具 ─────────────────────────

    @property
    def _plugin(self) -> Any:
        return self._api._plugin

    def _core(self, role_id: str) -> Any:
        return self._api._core(role_id)

    def _role_ids(self) -> List[str]:
        try:
            return list(self._api._role_ids())
        except Exception:
            return []

    def _name_of(self, core: Any) -> str:
        if core is None:
            return ""
        getter = getattr(core, "char_name", None)
        if not callable(getter):
            return ""
        try:
            return _text(getter())
        except Exception:
            return ""

    def _manager(self) -> Any:
        return getattr(self._plugin, "role_manager", None)

    # ───────────────────────── 角色 ─────────────────────────

    def roles_payload(self) -> Dict[str, Any]:
        rm = self._manager()
        payload: Dict[str, Any] = {
            "available": rm is not None,
            "reason": "" if rm is not None else "角色管理器还没启动",
            "live": [],
            "preset": [],
            "legacy": [],
            "persona": [],
            "failed": [],
        }
        if rm is None:
            return payload
        live: Dict[str, Any] = {}
        try:
            for core in rm.get_all() or []:
                rid = _text(getattr(core, "role_id", ""))
                if rid:
                    live[rid] = core
        except Exception as exc:
            payload["error"] = f"{type(exc).__name__}: {exc}"
        for rid in self._role_ids():
            core = live.get(rid)
            payload["live"].append(
                {
                    "role_id": rid,
                    "char_name": self._name_of(core),
                    "live": core is not None,
                }
            )
        preset = getattr(rm, "_preset_role_ids", None)
        if callable(preset):
            try:
                payload["preset"] = [_text(x) for x in preset() or [] if _text(x)]
            except Exception:
                payload["preset"] = []
        legacy = getattr(rm, "legacy_role_inventory", None)
        if callable(legacy):
            try:
                payload["legacy"] = [dict(x) for x in legacy() or [] if isinstance(x, dict)]
            except Exception as exc:
                payload["legacy_error"] = f"{type(exc).__name__}: {exc}"
        persona = getattr(rm, "persona_alias_ids", None)
        if callable(persona):
            try:
                payload["persona"] = [_text(x) for x in persona() or [] if _text(x)]
            except Exception:
                payload["persona"] = []
        failed = getattr(rm, "failed_roles", None)
        if callable(failed):
            try:
                payload["failed"] = [
                    {"role_id": _text(k), "at": _clock(v)} for k, v in (failed() or {}).items()
                ]
            except Exception:
                payload["failed"] = []
        return payload

    def attach_role(self, role_id: str) -> Dict[str, Any]:
        rid = _text(role_id, 128)
        if not rid:
            return {"ok": False, "message": "先填一个角色号"}
        rm = self._manager()
        if rm is None:
            return {"ok": False, "message": "角色管理器还没启动"}
        getter = getattr(rm, "get_or_create", None)
        if not callable(getter):
            return {"ok": False, "message": "这个版本的 role_manager 没有 get_or_create"}
        try:
            core = getter(rid)
        except Exception as exc:
            return {"ok": False, "message": f"{type(exc).__name__}: {exc}"}
        if core is None:
            return {"ok": False, "message": f"接入 {rid} 失败，管理器返回空"}
        return {
            "ok": True,
            "role_id": rid,
            "char_name": self._name_of(core),
            "message": f"角色 {rid} 已接入",
        }

    # ───────────────────────── 自我 ─────────────────────────

    @staticmethod
    def _entry(entry: Any) -> Dict[str, Any]:
        data = entry.to_dict() if hasattr(entry, "to_dict") else dict(entry or {})
        return {
            "id": _text(data.get("id")),
            "kind": _text(data.get("kind")),
            "statement": _text(data.get("statement"), 400),
            "status": _text(data.get("status")),
            "status_text": ENTRY_STATUS_TEXT.get(_text(data.get("status")), _text(data.get("status"))),
            "source": _text(data.get("source")),
            "confidence": float(data.get("confidence") or 0.0),
            "revision": int(data.get("revision") or 0),
            "sensitive": bool(data.get("sensitive")),
            "seen": _clock(data.get("last_seen")),
            "evidence": list(data.get("evidence") or [])[:6],
        }

    def self_payload(self, role_id: str) -> Dict[str, Any]:
        core = self._core(role_id)
        if core is None:
            return {"available": False, "reason": f"角色 {role_id} 没有活着的实例"}
        store = getattr(core, "self_store", None)
        if store is None:
            return {"available": False, "reason": "自我模型还没启动（她还没说过话）"}
        try:
            model = store.model()
        except Exception as exc:
            return {"available": False, "reason": f"{type(exc).__name__}: {exc}"}
        private = getattr(model, "private_life", None)
        private_view: Dict[str, Any] = {"available": private is not None}
        if private is not None:
            try:
                grants = []
                for uid, item in (getattr(private, "grants", {}) or {}).items():
                    if not isinstance(item, dict):
                        continue
                    grants.append(
                        {
                            "user_id": _text(uid),
                            "level": int(item.get("level") or 0),
                            "basis": _text(item.get("basis"), 80),
                            "since": _clock(item.get("since")),
                            "updated": _clock(item.get("updated_at")),
                            "revoked": bool(item.get("revoked")),
                        }
                    )
                private_view.update(
                    {
                        "pace": _text(getattr(private, "pace", "")),
                        "solitude_need": _pct(getattr(private, "solitude_need", 0.0)),
                        "aftercare_need": _pct(getattr(private, "aftercare_need", 0.0)),
                        "autonomy": _text(getattr(private, "body_autonomy", "")),
                        "orientation": _text(private.orientation_now()),
                        "orientation_text": ORIENT_TEXT.get(_text(private.orientation_now()), "没什么特别的倾向"),
                        "recovery_left_minutes": int(round(float(private.recovery_left()) / 60.0)),
                        "prefs": [_text(x, 40) for x in (getattr(private, "intimacy_prefs", []) or [])[:8]],
                        "boundaries": [dict(x) for x in (getattr(private, "boundaries", []) or [])[:8] if isinstance(x, dict)],
                        "grants": grants,
                        "lines": list(private.panel_lines()),
                    }
                )
            except Exception as exc:
                private_view["error"] = f"{type(exc).__name__}: {exc}"
        counts: Dict[str, Any] = {}
        try:
            counts = dict(model.counts())
        except Exception:
            counts = {}
        return {
            "available": True,
            "role_id": role_id,
            "char_name": self._name_of(core),
            "counts": counts,
            "stable": [self._entry(x) for x in model.stable()],
            "candidates": [self._entry(x) for x in model.candidates()],
            "disputed": [self._entry(x) for x in model.disputed()],
            "private": private_view,
        }

    def self_act(self, role_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        core = self._core(role_id)
        if core is None:
            return {"ok": False, "message": f"角色 {role_id} 没有活着的实例"}
        store = getattr(core, "self_store", None)
        if store is None:
            return {"ok": False, "message": "自我模型还没启动"}
        model = store.model()
        op = _text(payload.get("op"))
        entry_id = _text(payload.get("entry_id"))
        done = True
        try:
            if op == "promote":
                # 面板点「确认」就是人工确认这一条：promote 的 force 入口本来就是给人工用的，
                # 不 force 的话新候选要凑够 3 条证据 + 跨 3 天，按钮点了永远没反应。
                done = model.promote(entry_id, force=True)
                msg = "已确认为稳定认知（人工确认）" if done else "没找到这条，或已经退役了"
            elif op == "retire":
                done = model.retire(entry_id, note="面板操作")
                msg = "已退役" if done else "没找到这条"
            elif op == "correct":
                statement = _text(payload.get("statement"), 200)
                if not statement:
                    return {"ok": False, "message": "改写内容不能为空"}
                done = model.correct(entry_id, statement)
                msg = "已改写" if done else "没找到这条"
            elif op == "disputed":
                done = model.mark_disputed(entry_id, note=_text(payload.get("note"), 80) or "面板标记")
                msg = "已标记为有争议" if done else "没找到这条"
            elif op == "orientation":
                value = _text(payload.get("value"))
                if value not in ORIENT_TEXT:
                    return {"ok": False, "message": f"不认识的倾向 {value}"}
                model.private_life.set_orientation(value)
                msg = f"此刻改为：{ORIENT_TEXT[value]}"
            elif op == "grant":
                uid = _text(payload.get("user_id"), 64)
                if not uid:
                    return {"ok": False, "message": "先填用户 ID"}
                level = int(payload.get("level") or 1)
                if level < 0 or level > 3:
                    return {"ok": False, "message": "授权等级只能 0~3"}
                model.private_life.set_grant(uid, level, basis="面板授予")
                msg = f"已给 {uid} 授权到第 {level} 级"
            elif op == "revoke":
                uid = _text(payload.get("user_id"), 64)
                if not uid:
                    return {"ok": False, "message": "先填用户 ID"}
                done = model.private_life.revoke_grant(uid)
                msg = f"已撤回 {uid} 的授权" if done else f"{uid} 本来就没有授权"
            else:
                return {"ok": False, "message": f"未知动作 {op}"}
        except Exception as exc:
            return {"ok": False, "message": f"{type(exc).__name__}: {exc}"}
        if not done:
            # 模型说没找到 / 已经退役过：不要再报「已保存」，那是假回执。
            return {"ok": False, "message": msg}
        saved = store.save(model)
        return {"ok": True, "message": msg, "saved": bool(saved)}

    # ───────────────────────── 目标 ─────────────────────────

    @staticmethod
    def _goal(goal: Any) -> Dict[str, Any]:
        data = goal.to_dict() if hasattr(goal, "to_dict") else dict(goal or {})
        return {
            "id": _text(data.get("id")),
            "title": _text(data.get("title"), 120),
            "cause": _text(data.get("cause"), 200),
            "status": _text(data.get("status")),
            "status_text": GOAL_STATUS_TEXT.get(_text(data.get("status")), _text(data.get("status"))),
            "progress": _pct(data.get("progress")),
            "priority": int(data.get("priority") or 3),
            "next_step": _text(data.get("next_step"), 160),
            "last_action": _text(data.get("last_action"), 160),
            "obstacles": [_text(x, 80) for x in (data.get("obstacles") or [])[:6]],
            "evidence": [_text(x, 80) for x in (data.get("evidence") or [])[:8]],
            "created": _clock(data.get("created_at")),
            "updated": _clock(data.get("updated_at")),
            "history": [
                {"at": _clock(h.get("at")), "action": _text(h.get("action"), 40), "note": _text(h.get("note"), 120)}
                for h in (data.get("history") or [])[-6:]
                if isinstance(h, dict)
            ],
        }

    def goals_payload(self, role_id: str) -> Dict[str, Any]:
        core = self._core(role_id)
        if core is None:
            return {"available": False, "reason": f"角色 {role_id} 没有活着的实例"}
        store = getattr(core, "goals_store", None)
        if store is None:
            return {"available": False, "reason": "目标存储还没启动"}
        try:
            book = store.book()
        except Exception as exc:
            return {"available": False, "reason": f"{type(exc).__name__}: {exc}"}
        active = [self._goal(x) for x in book.active()]
        paused = [self._goal(x) for x in book.paused()]
        return {
            "available": True,
            "role_id": role_id,
            "active": active,
            "paused": paused,
            "lines": list(book.render_panel()),
            "counts": {"active": len(active), "paused": len(paused)},
        }

    # ───────────────────────── 记忆 ─────────────────────────

    def memory_payload(
        self,
        role_id: str,
        *,
        q: str = "",
        limit: int = MEMORY_PAGE_DEFAULT,
        offset: int = 0,
        kind: str = "",
    ) -> Dict[str, Any]:
        """经历、决策与生活日志。

        经历存储是只追加的 jsonl，一次最多读 MEMORY_SCAN_MAX 条再在内存里按
        关键词/类型过滤——「300 条经历只能滚」就是从这里来的，过滤放在后端做，
        前端只拿到一页。
        """
        core = self._core(role_id)
        if core is None:
            return {"available": False, "reason": f"角色 {role_id} 没有活着的实例"}
        out: Dict[str, Any] = {"available": True, "role_id": role_id, "q": str(q or ""), "kind": str(kind or "")}
        needle = str(q or "").strip().lower()
        kind_filter = str(kind or "").strip().lower()

        exp = getattr(core, "experience_store", None)
        if exp is None:
            out["experience"] = {"available": False, "reason": "经历存储还没启动"}
        else:
            try:
                # 经历存储按 jsonl 读出来是 dict，但换成带 get 的记录对象也照样能用
                raw_scan = [x for x in (exp.read(limit=MEMORY_SCAN_MAX) or []) if hasattr(x, "get")]
                scan = list(raw_scan)
                if kind_filter:
                    scan = [x for x in scan if str(x.get("kind") or "").strip().lower() == kind_filter]
                if needle:
                    scan = [
                        x for x in scan
                        if needle in " ".join(str(x.get(key) or "") for key in ("what", "who", "kind", "source")).lower()
                    ]
                # 下拉要用到的真实类型：从全量经历里收，不从代码里猜
                kinds = sorted({str(x.get("kind") or "").strip() for x in raw_scan if str(x.get("kind") or "").strip()})
                matched = len(scan)
                try:
                    step = max(1, min(MEMORY_PAGE_MAX, int(limit)))
                except (TypeError, ValueError):
                    step = MEMORY_PAGE_DEFAULT
                try:
                    start = max(0, int(offset))
                except (TypeError, ValueError):
                    start = 0
                rows = scan[start:start + step]
                out["experience"] = {
                    "available": True,
                    "count": int(exp.count()),
                    "kinds": kinds,
                    "matched": matched,
                    "shown": len(rows),
                    "offset": start,
                    "limit": step,
                    "has_more": start + len(rows) < matched,
                    "items": [
                        {
                            "kind": _text(x.get("kind"), 24),
                            "what": _text(x.get("what"), 240),
                            "who": _text(x.get("who"), 40),
                            "at": _clock(x.get("at")),
                            "source": _text(x.get("source"), 24),
                        }
                        for x in rows
                        if hasattr(x, "get")
                    ],
                }
            except Exception as exc:
                out["experience"] = {"available": False, "reason": f"{type(exc).__name__}: {exc}"}

        dec = getattr(core, "decision_store", None)
        if dec is None:
            out["decisions"] = {"available": False, "reason": "决策存储还没启动"}
        else:
            try:
                rows = [d.to_dict() for d in (dec.recent(200) or []) if hasattr(d, "to_dict")]
                if needle:
                    rows = [
                        x for x in rows
                        if needle in " ".join(str(x.get(key) or "") for key in ("kind", "context", "chosen", "outcome")).lower()
                    ]
                pending = []
                book = dec.log_book()
                for item in book.pending(5) or []:
                    pending.append(
                        {
                            "id": _text(getattr(item, "id", "")),
                            "kind": _text(getattr(item, "kind", ""), 24),
                            "context": _text(getattr(item, "context", ""), 180),
                            "chosen": _text(getattr(item, "chosen", ""), 180),
                            "at": _clock(getattr(item, "at", 0)),
                        }
                    )
                out["decisions"] = {
                    "available": True,
                    "matched": len(rows),
                    "items": [
                        {
                            "id": _text(x.get("id")),
                            "kind": _text(x.get("kind"), 24),
                            "context": _text(x.get("context"), 200),
                            "chosen": _text(x.get("chosen"), 200),
                            "outcome": _text(x.get("outcome"), 160),
                            "settled": bool(x.get("settled")),
                            "at": _clock(x.get("at")),
                        }
                        for x in rows
                        if hasattr(x, "get")
                    ],
                    "pending": pending,
                }
            except Exception as exc:
                out["decisions"] = {"available": False, "reason": f"{type(exc).__name__}: {exc}"}

        return out

    # ───────────────────────── 一天 ─────────────────────────

    def day_payload(self, role_id: str) -> Dict[str, Any]:
        core = self._core(role_id)
        if core is None:
            return {"available": False, "reason": f"角色 {role_id} 没有活着的实例"}
        schedule = getattr(core, "schedule", None)
        if schedule is None:
            return {"available": False, "reason": "日程服务还没启动"}
        out: Dict[str, Any] = {"available": True, "role_id": role_id}
        for key, getter in (
            ("status", lambda: schedule.status()),
            ("display", lambda: schedule.display_segments()),
            ("suspended", lambda: schedule.suspended_info()),
            ("full_day", lambda: schedule.full_day_view()),
            ("structure", lambda: schedule.structure_report()),
        ):
            try:
                value = getter()
            except Exception as exc:
                out[key] = {"_error": f"{type(exc).__name__}: {exc}"}
                continue
            out[key] = value if isinstance(value, (dict, list)) else {"value": value}
        for key, getter in (
            ("active", lambda: schedule.current_activity()),
            ("current", lambda: schedule.current_slot()),
        ):
            try:
                out[key] = getter()
            except Exception as exc:
                out[key] = f"{type(exc).__name__}: {exc}"
        # source_text 是 ScheduleService 的 @property（services/schedule.py:2856），
        # 当方法调用会拿到 str 再被调用一次，报 "'str' object is not callable"。
        # 这里两种形态都接受，避免以后改成方法又坏一次。
        try:
            src = getattr(schedule, "source_text", "")
            out["source_text"] = src() if callable(src) else src
        except Exception as exc:
            out["source_text"] = f"{type(exc).__name__}: {exc}"
        return out

    def relations_payload(
        self,
        role_id: str,
        *,
        limit: int = RELATION_PAGE_DEFAULT,
        offset: int = 0,
        q: str = "",
        sort: str = "affection",
        show_all: bool = False,
    ) -> Dict[str, Any]:
        """这个角色名下的所有人：称呼、三条情绪轴、相处回合、最后互动。

        只读 state 与 mood 里已经存在的字段——不调 `mood.profile()`（会给没档案
        的用户建新记录并标脏），也不走 `scope.user_state()`（坏条目会被就地重写）。
        面板看一眼不该写盘。

        分页在服务端做：四个角色一共 4503 条用户，一次全量就是几百 KB 的 JSON
        加几千个 DOM 节点，页面会直接卡住。这里先把轻量行算完，再排序、过滤、
        切片，响应只回一页。
        """
        core = self._core(role_id)
        if core is None:
            return {"available": False, "role_id": role_id, "rows": [], "reason": f"角色 {role_id} 没有活着的实例"}
        scope = getattr(core, "_scope", None)
        ids: List[str] = []
        if scope is not None:
            try:
                ids = [str(item) for item in scope.peek_user_ids()]
            except Exception:
                ids = []
        mood = getattr(core, "mood", None)
        cfg = getattr(core, "config", None)
        override_for = getattr(cfg, "affection_override_for", None)
        all_rows: List[Dict[str, Any]] = []
        for uid in ids:
            record: Dict[str, Any] = {}
            try:
                # 用 peek_user 而不是 user_state：后者遇到坏条目（int/str/None）
                # 会就地重写成空档案并 mark_dirty——面板只是列一下，不该改数据。
                raw = scope.peek_user(uid, "mood", None) if scope is not None else None
                if isinstance(raw, dict):
                    record = raw
            except Exception:
                record = {}
            nickname = ""
            try:
                if mood is not None:
                    nickname = _text(mood.nickname(uid), 40)
            except Exception:
                nickname = ""
            pinned = None
            try:
                pinned = override_for(uid) if callable(override_for) else None
            except Exception:
                pinned = None
            all_rows.append({
                "user_id": uid,
                "nickname": nickname,
                "affection": _num_or_none(record.get("affection")),
                "libido": _num_or_none(record.get("libido")),
                "aggression": _num_or_none(record.get("aggression")),
                "turns": int(_num_or_none(record.get("turn_count")) or 0),
                "first_met": _clock(record.get("first_met")) if record.get("first_met") else "",
                "last_interaction": _clock(record.get("last_interaction")) if record.get("last_interaction") else "",
                "has_record": bool(record),
                "pinned": _num_or_none(pinned),
                # 排序用的原始时间戳，出页面前会摘掉，不往响应里带
                "_ts": _num_or_none(record.get("last_interaction")) or 0.0,
            })
        stats = self._relation_stats(all_rows)
        needle = str(q or "").strip().lower()
        if needle:
            picked = [
                row for row in all_rows
                if needle in row["user_id"].lower() or needle in (row["nickname"] or "").lower()
            ]
        else:
            picked = all_rows
        mode = str(sort or "affection").strip().lower()
        if mode == "recent":
            picked.sort(key=lambda row: (-(row["_ts"] or 0.0), row["user_id"]))
        elif mode == "turns":
            picked.sort(key=lambda row: (-(int(row["turns"] or 0)), row["user_id"]))
        else:
            picked.sort(key=lambda row: (row["affection"] is None, -(row["affection"] or 0.0), row["user_id"]))
        total = len(picked)
        if show_all:
            # 用户主动点「显示全部」时才走这条：上限放宽到 RELATION_ALL_MAX，
            # 一次返回匹配到的全部行，不再切片。
            step = max(1, min(RELATION_ALL_MAX, total or 1))
        else:
            try:
                step = max(1, min(RELATION_PAGE_MAX, int(limit)))
            except (TypeError, ValueError):
                step = RELATION_PAGE_DEFAULT
        try:
            start = max(0, int(offset))
        except (TypeError, ValueError):
            start = 0
        page_rows = picked[start:start + step]
        for row in page_rows:
            row.pop("_ts", None)
        return {
            "available": True,
            "role_id": role_id,
            "generated_at": _clock(time.time()),
            "count": total,
            "total_all": stats["count"],
            "shown": len(page_rows),
            "offset": start,
            "limit": step,
            "has_more": start + len(page_rows) < total,
            "q": str(q or ""),
            "all": bool(show_all),
            "sort": mode if mode in ("affection", "recent", "turns") else "affection",
            "stats": stats,
            # 三个旧字段保留：老页面/测试还在读它们
            "pinned_count": stats["pinned_count"],
            "avg_affection": stats["avg_affection"],
            "max_affection": stats["max_affection"],
            "rows": page_rows,
        }

    @staticmethod
    def _relation_stats(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
        """统计条用的四个数：总人数、有档案、没档案、平均与最高好感。

        用全量算，不受搜索词影响——搜到一个人时也要能看见「这个角色名下总共多少人」。
        """
        values = [row["affection"] for row in rows if row["affection"] is not None]
        count = len(rows)
        with_record = sum(1 for row in rows if row["has_record"])
        return {
            "count": count,
            "with_record": with_record,
            "without_record": count - with_record,
            "pinned_count": sum(1 for row in rows if row["pinned"] is not None),
            # 平均/最高只对「有数值的人」成立，分母必须跟着一起给，
            # 否则「平均好感 66.3」会被读成整个名册的平均。
            "with_value": len(values),
            "avg_affection": round(sum(values) / len(values), 1) if values else None,
            "max_affection": round(max(values), 1) if values else None,
        }
    # ───────────────────────── 导出 ─────────────────────────

    def export_payload(self, role_id: str) -> Dict[str, Any]:
        core = self._core(role_id)
        if core is None:
            return {"available": False, "reason": f"角色 {role_id} 没有活着的实例"}
        bundle: Dict[str, Any] = {
            "meta": {
                "plugin": self._api.plugin_name,
                "version": self._api._plugin_version(),
                "role_id": role_id,
                "char_name": self._name_of(core),
                "exported_at": _clock(time.time()),
                "exported_ts": time.time(),
            }
        }
        for key, getter in (
            ("snapshot", lambda: core.snapshot(None, False)),
            ("self", lambda: self.self_payload(role_id)),
            ("goals", lambda: self.goals_payload(role_id)),
            ("memory", lambda: self.memory_payload(role_id)),
            ("day", lambda: self.day_payload(role_id)),
        ):
            try:
                bundle[key] = getter()
            except Exception as exc:
                bundle[key] = {"_error": f"{type(exc).__name__}: {exc}"}
        try:
            raw = getattr(getattr(self._plugin, "_config_box", None), "raw", None)
            if isinstance(raw, dict):
                bundle["settings"], masked = _mask_secrets(raw)
                bundle["meta"]["masked_keys"] = masked
            else:
                bundle["settings"] = {}
        except Exception as exc:
            bundle["settings"] = {"_error": f"{type(exc).__name__}: {exc}"}
        return bundle

    # ───────────────────────── handlers ─────────────────────────

    def _role_from(self, payload: Dict[str, Any]) -> tuple[str, str]:
        try:
            return self._api._resolve_role(payload)
        except Exception as exc:
            return "", f"{type(exc).__name__}: {exc}"

    async def h_roles(self, **_kw: Any):
        return self._ok(self.roles_payload())

    async def h_roles_attach(self, **_kw: Any):
        payload = await self._api._json_body()
        result = self.attach_role(_text(payload.get("role_id"), 128))
        if result.get("ok"):
            self._api._audit.note("roles:attach", {"role_id": result.get("role_id")}, self._api._who())
            return self._ok(result)
        return self._fail(str(result.get("message") or "接入失败"))

    async def h_self(self, **_kw: Any):
        req = self._api._request()
        query = getattr(req, "query", {}) if req is not None else {}
        rid, err = self._role_from({"role_id": query.get("role_id", "")})
        if err:
            return self._fail(err)
        return self._ok(self.self_payload(rid))

    async def h_self_act(self, **_kw: Any):
        payload = await self._api._json_body()
        rid, err = self._role_from(payload)
        if err:
            return self._fail(err)
        result = self.self_act(rid, payload)
        if not result.get("ok"):
            return self._fail(str(result.get("message") or "没改成"))
        self._api._audit.note(
            "self:" + _text(payload.get("op")),
            {"role_id": rid, "entry_id": _text(payload.get("entry_id")), "user_id": _text(payload.get("user_id"))},
            self._api._who(),
        )
        return self._ok(result)

    async def h_goals(self, **_kw: Any):
        req = self._api._request()
        query = getattr(req, "query", {}) if req is not None else {}
        rid, err = self._role_from({"role_id": query.get("role_id", "")})
        if err:
            return self._fail(err)
        return self._ok(self.goals_payload(rid))

    async def h_memory(self, **_kw: Any):
        req = self._api._request()
        query = getattr(req, "query", {}) if req is not None else {}
        rid, err = self._role_from({"role_id": query.get("role_id", "")})
        if err:
            return self._fail(err)
        return self._ok(
            self.memory_payload(
                rid,
                q=str(query.get("q") or ""),
                limit=_int_query(query.get("limit"), MEMORY_PAGE_DEFAULT),
                offset=_int_query(query.get("offset"), 0),
                kind=str(query.get("kind") or ""),
            )
        )

    async def h_day(self, **_kw: Any):
        req = self._api._request()
        query = getattr(req, "query", {}) if req is not None else {}
        rid, err = self._role_from({"role_id": query.get("role_id", "")})
        if err:
            return self._fail(err)
        return self._ok(self.day_payload(rid))

    async def h_relations(self, **_kw: Any):
        req = self._api._request()
        query = getattr(req, "query", {}) if req is not None else {}
        rid, err = self._role_from({"role_id": query.get("role_id", "")})
        if err:
            return self._fail(err)
        return self._ok(
            self.relations_payload(
                rid,
                limit=_int_query(query.get("limit"), RELATION_PAGE_DEFAULT),
                offset=_int_query(query.get("offset"), 0),
                q=str(query.get("q") or ""),
                sort=str(query.get("sort") or "affection"),
                show_all=str(query.get("all") or "").strip().lower() in ("1", "true", "yes", "on"),
            )
        )


    def relationship_payload(self, role_id: str, user_id: str = "") -> Dict[str, Any]:
        """单个用户的关系画像、理解与情绪动力学；纯读不建档。"""
        core = self._core(role_id)
        if core is None:
            return {"available": False, "role_id": role_id, "user_id": user_id,
                    "reason": f"角色 {role_id} 没有活着的实例"}
        uid = _text(user_id, 128)
        if not uid:
            return {"available": False, "role_id": role_id, "user_id": "",
                    "reason": "先在右上角填用户 ID，再刷新这一页"}
        scope = getattr(core, "_scope", None)
        if scope is None:
            return {"available": False, "role_id": role_id, "user_id": uid,
                    "reason": "这个角色还没有作用域账本"}
        from .services import relationships
        now = time.time()
        getter = getattr(core, "now_epoch", None)
        if callable(getter):
            try:
                now = float(getter())
            except Exception:
                pass
        try:
            data = relationships.panel_payload(scope, uid, now)
        except Exception as exc:
            return {"available": False, "role_id": role_id, "user_id": uid,
                    "reason": f"{type(exc).__name__}: {exc}"}
        data.update({
            "available": True,
            "role_id": role_id,
            "user_id": uid,
            "char_name": self._name_of(core),
        })
        return data

    async def h_relationship(self, **_kw: Any):
        req = self._api._request()
        query = getattr(req, "query", {}) if req is not None else {}
        rid, err = self._role_from({"role_id": query.get("role_id", "")})
        if err:
            return self._fail(err)
        uid = str(query.get("user_id") or query.get("user") or "").strip()
        return self._ok(self.relationship_payload(rid, uid))

    async def h_relationship_set(self, **_kw: Any):
        """面板写关系：记住/忘记/改资料/采用或撤回理解，全部记审计。"""
        payload = await self._api._json_body()
        rid, err = self._role_from(payload)
        if err:
            return self._fail(err)
        uid = _text(payload.get("user_id") or payload.get("user"), 128)
        if not uid:
            return self._fail("先填用户 ID")
        core = self._core(rid)
        if core is None:
            return self._fail(f"角色 {rid} 没有活着的实例")
        scope = getattr(core, "_scope", None)
        if scope is None:
            return self._fail("这个角色还没有作用域账本")
        action = _text(payload.get("action"))
        from .services import relationships
        now = time.time()
        getter = getattr(core, "now_epoch", None)
        if callable(getter):
            try:
                now = float(getter())
            except Exception:
                pass
        audit = {"role_id": rid, "user_id": uid, "action": action}
        if action == "remember":
            content = _text(payload.get("content"), 240)
            if not content:
                return self._fail("内容不能为空")
            row = relationships.remember_by_user(scope, uid, content, now)
            if row is None:
                return self._fail("没记住：内容为空或账本不可写")
            audit["memory_id"] = _text(row.get("id"), 64)
        elif action == "forget":
            selector = _text(payload.get("selector") or payload.get("id"), 64)
            if not relationships.forget_memory(scope, uid, selector):
                return self._fail("没找到这条理解")
            audit["selector"] = selector
        elif action == "profile":
            field = _text(payload.get("field"), 32)
            value = _text(payload.get("value"), 300)
            out = relationships.set_profile_field(scope, uid, field, value)
            if out is None:
                return self._fail(f"不认识资料字段：{field}")
            audit["field"] = field
        elif action == "review":
            mid = _text(payload.get("id"), 64)
            state = _text(payload.get("state"))
            if state not in ("proposed", "reviewed", "adopted", "retracted"):
                return self._fail(f"不认识的状态：{state}")
            if not relationships.review_memory(scope, uid, mid, state):
                return self._fail("没找到这条理解")
            audit["memory_id"] = mid
            audit["state"] = state
        else:
            return self._fail(f"未知动作 {action}")
        self._api._audit.note("relationship:" + action, audit, self._api._who())
        return self._ok(self.relationship_payload(rid, uid))

    async def h_export(self, **_kw: Any):
        req = self._api._request()
        query = getattr(req, "query", {}) if req is not None else {}
        rid, err = self._role_from({"role_id": query.get("role_id", "")})
        if err:
            return self._fail(err)
        self._api._audit.note("export", {"role_id": rid}, self._api._who())
        return self._ok(self.export_payload(rid))
