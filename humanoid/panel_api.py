"""网页面板后端（市场版）。

宿主 4.30 的插件页通过 /api/v1/plugins/extensions/<插件名>/<路由> 调用插件自己
注册的 web api。这里把门面的只读数据与**少量受审计的写入口**注册成 panel/*。

三条设计约束（都来自宿主实现，不是偏好）：

* 路由必须自己带插件名前缀。dashboard/api/plugins.py:204 的
  _match_registered_web_api 拿 "/" + subpath 去 re.fullmatch 注册路由，
  所以 register_web_api("panel/state") 永远匹配不上。
* 处理函数只拿到 **path_values，query/body 走 astrbot.api.web.request 代理。
* 面板写入**不能**自己造一份配置解析：一律调用 plugin.apply_setting()，
  与 /拟人 设置 共用同一套钳制、校验与回执。

写入口全部记审计（内存环形 + panel_audit.jsonl 追加），因为这是「用户绕过模型
直接改她的状态」的通道，出问题要能回溯是哪一次面板操作改的。
"""

from __future__ import annotations

import inspect
import json
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .panel_pages import PanelPages

try:  # 4.27.5 起有这一层；老宿主上整块面板降级为「只注册路由、返回 503」
    from astrbot.api.web import json_response as _json_response
    from astrbot.api.web import request as _web_request
except Exception:  # pragma: no cover - 老宿主
    _json_response = None  # type: ignore[assignment]
    _web_request = None  # type: ignore[assignment]

LOG_PREFIX = "[humanoid]"
SCHEMA_NAME = "_conf_schema.json"
AUDIT_NAME = "panel_audit.jsonl"
AUDIT_MEMORY_MAX = 200
#: 审计文件单份上限与保留份数。面板写入是一条一条追加的，不轮转就会一直涨；
#: 2 MB 差不多是一年高频操作量，保留 3 份足够回溯，再老的没有诊断价值。
AUDIT_MAX_BYTES = 2 * 1024 * 1024
AUDIT_KEEP = 3
#: 审计里的操作人截断长度：完整 username 会带出会话标识，32 字符够定位。
AUDIT_WHO_MAX = 32

#: 设置页分组。顺序即面板展示顺序；prefixes 里任一前缀命中的键归这组。
#: 只描述「怎么分组」，不复制键的默认值/范围——那些永远从 _conf_schema.json 现读，
#: 免得面板和宿主页各说一套。
SETTING_GROUPS: Tuple[Tuple[str, str, Tuple[str, ...], str], ...] = (
    (
        "role",
        "角色与人格",
        ("timezone", "auto_", "preset", "environment", "admin", "greeting", "enable_chat",
         "use_llm", "opportunity", "soma", "body", "species", "role", "holiday"),
        "她是按哪个人格、哪种身份被认出来的：时区、称呼、参与环境、管理员。",
    ),
    (
        "outfit",
        "穿搭",
        ("outfit",),
        "她此刻穿什么：开关、手写预设、随场景自己换。",
    ),
    (
        "schedule",
        "日程",
        ("schedule", "max_slot", "inject_activity"),
        "她一天怎么排。间隔是 min<=max 的一对，写反会被挡下。",
    ),
    (
        "mood",
        "情绪与好感",
        ("mood", "psyche", "desire", "cooling", "closing"),
        "情绪波动、牵挂、冷却；好感度在自由台单独可写。",
    ),
    (
        "night",
        "夜间与睡眠",
        ("night", "sleep", "sitting", "meal", "max_sleep"),
        "她的作息边界。夜里不打扰、睡多久、什么时候算醒。",
    ),
    (
        "energy",
        "身体与能量",
        ("energy", "max_energy", "cycle", "stale", "state", "contract", "enable_energy",
         "enable_cycle"),
        "精力上限、恢复速度、生理周期与状态落盘。",
    ),
    (
        "social",
        "社交与输入",
        ("social", "input", "sibling", "process", "show_", "last_", "goals", "decisions",
         "experience", "llm_", "mind"),
        "群聊里的社交电量、输入状态动画、兄弟 bot 互聊护栏。",
    ),
    (
        "self",
        "自我模型与认主",
        ("self", "master", "prompt", "inject"),
        "她的自我认知注入与认主（默认关，开了才生效）。",
    ),
    (
        "weather",
        "天气与调试",
        ("weather", "debug"),
        "天气源与调试日志。",
    ),
    (
        "learning",
        "表达与学习",
        ("jargon", "style", "reply_echo"),
        "群黑话学习、表达偏好与回复避重：从真实聊天里学说法，采用后才生效。",
    ),
)

#: 面板写入动作 -> 处理方法。写错动作名不该静默成功。
FREE_HANDLERS: Dict[str, str] = {
    "affection": "_free_affection",
    "energy": "_free_energy",
    "mood": "_free_mood",
    "note": "_free_note",
    "policy": "_free_policy",
    "schedule": "_free_schedule",
    "body": "_free_body",
    "body_reset": "_free_body_reset",
    "psyche": "_free_psyche",
    "social": "_free_social",
    "affection_batch": "_free_affection_batch",
    "outfit": "_free_outfit",
    "process_refresh": "_free_process_refresh",
    "clear_events": "_free_clear_events",
    "weather_refresh": "_free_weather_refresh",
}
FREE_ACTIONS = tuple(FREE_HANDLERS)

#: 自由台写入区间。越界一律拒绝，不静默钳制——面板写的必须就是用户看到的那个数。
MOOD_RANGES: Dict[str, Tuple[float, float]] = {
    "affection": (0.0, 100.0),
    "libido": (0.0, 50.0),
    "aggression": (0.0, 100.0),
}
BODY_RANGE: Tuple[float, float] = (0.0, 100.0)
#: 诊断页「注入预览」展示哪些块、按什么顺序、叫什么名字。
#: 只列门面 brief() 真会返回的键，不自己拼文案——拼出来的就不是预览了。
INJECT_BLOCKS: Tuple[Tuple[str, str], ...] = (
    ("her", "她是谁"),
    ("outfit", "此刻穿着"),
    ("weather", "天气"),
    ("holiday", "节日"),
    ("routine", "作息"),
    ("persona_framing", "人设框架句"),
    ("self_state", "她的身体与情绪"),
    ("self_view", "她怎么看自己"),
    ("day", "今天在做什么"),
    ("wake", "醒来状态"),
    ("ongoing", "未完成事项"),
    ("relationship", "与这个人的关系"),
    ("user", "这个人"),
    ("events", "近期事件"),
)

#: 对接状态的人话解释。键与 link.SocialSignals.status() 的 state 一一对应，
#: 这里只做翻译，不新增状态——遇到没见过的 state 就原样显示。
LINK_STATE_TEXT: Dict[str, str] = {
    "fresh": "读到了：对方在写信号，这边正在用",
    "stale": "文件在但过期了：对方停了、被禁用或卡住",
    "never_written": "对方装了，但还没写过信号文件",
    "not_installed": "没装主动社交（不影响本插件独立运行）",
    "unreadable": "文件在但读不出来：JSON 坏了、编码不对或没权限",
    "no_data_root": "拿不到数据目录",
}


def _yaml_scalar(text: str, key: str) -> str:
    """从 metadata.yaml 里抠一个顶层标量。只为读版本号，不引 yaml 依赖。"""
    match = re.search(rf"^{re.escape(key)}\s*:\s*(.+)$", text, re.MULTILINE)
    if not match:
        return ""
    return match.group(1).strip().strip('"').strip("'")


def _now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    if out != out or out in (float("inf"), float("-inf")):
        return default
    return out


def _is_inside(path: Path, root: Path) -> bool:
    """path 是否落在 root 里（相等也算）。用于挡住「审计写进插件包」这类事故。"""
    try:
        inner = Path(path).resolve(strict=False)
        outer = Path(root).resolve(strict=False)
    except Exception:
        return False
    return inner == outer or outer in inner.parents


class PanelAudit:
    """面板写操作审计：内存环形 + 追加 jsonl。

    为什么不写进 state.json：面板审计是**运维证据**，不属于角色数据。混进 state
    会被 /拟人 重置状态 一起清掉，也会让状态体积统计失真。
    """

    def __init__(
        self,
        data_dir: Optional[Path],
        logger: Any = None,
        guard_dir: Optional[Path] = None,
    ) -> None:
        target = Path(data_dir) if data_dir is not None else None
        self._path = (target / AUDIT_NAME) if target is not None else None
        # 审计是运行时产物，绝不能落进插件包目录：测试、误传路径都会把它写进
        # 源码树，然后被一起打进发布包（已经发生过三次）。宁可只留内存环形。
        if self._path is not None and guard_dir is not None and _is_inside(target, guard_dir):
            self._path = None
        self._log = logger
        self._ring: List[Dict[str, Any]] = []

    def note(self, action: str, detail: Dict[str, Any], who: str = "") -> Dict[str, Any]:
        entry = {
            "at": _now_text(),
            "action": str(action),
            "who": str(who or "")[:AUDIT_WHO_MAX],
            "detail": detail,
        }
        self._ring.append(entry)
        if len(self._ring) > AUDIT_MEMORY_MAX:
            del self._ring[: len(self._ring) - AUDIT_MEMORY_MAX]
        if self._path is not None:
            self._rotate_if_needed()
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with self._path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            except Exception as exc:  # 审计写失败不该让面板操作失败
                if self._log is not None:
                    try:
                        self._log.warning(f"{LOG_PREFIX} 面板审计写入失败: {exc}")
                    except Exception:
                        pass
        return entry

    def recent(self, limit: int = 20) -> List[Dict[str, Any]]:
        if limit <= 0:
            return []
        return list(self._ring[-limit:])[::-1]

    def _audit_path(self, index: int) -> Optional[Path]:
        if self._path is None:
            return None
        return self._path if index == 0 else self._path.with_name(f"{self._path.name}.{index}")

    def _rotate_if_needed(self) -> None:
        """超过上限就把当前文件顶成 .1，.1→.2，最老的一份删掉。

        轮转失败只记日志、继续追加：审计写不进去是运维问题，不能让面板的写入
        跟着失败（写入本身已经落盘了，审计只是旁证）。
        """
        path = self._path
        if path is None:
            return
        try:
            if not path.exists() or path.stat().st_size < AUDIT_MAX_BYTES:
                return
        except OSError:
            return
        try:
            oldest = self._audit_path(AUDIT_KEEP)
            if oldest is not None and oldest.exists():
                oldest.unlink()
            for index in range(AUDIT_KEEP - 1, 0, -1):
                src = self._audit_path(index)
                dst = self._audit_path(index + 1)
                if src is not None and dst is not None and src.exists():
                    src.replace(dst)
            path.replace(self._audit_path(1))
        except OSError as exc:
            if self._log is not None:
                try:
                    self._log.warning(f"{LOG_PREFIX} 面板审计轮转失败: {exc}")
                except Exception:
                    pass

    def stats(self) -> Dict[str, Any]:
        """诊断页要看的审计现状：体积、份数、最早/最晚一条的时间。"""
        out: Dict[str, Any] = {
            "path": str(self._path) if self._path is not None else "",
            "max_bytes": AUDIT_MAX_BYTES,
            "keep": AUDIT_KEEP,
            "memory_entries": len(self._ring),
            "files": [],
            "total_bytes": 0,
        }
        total = 0
        for index in range(0, AUDIT_KEEP + 1):
            path = self._audit_path(index)
            if path is None or not path.exists():
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue
            total += size
            out["files"].append(
                {
                    "name": path.name,
                    "bytes": size,
                    "first": self._edge_time(path, first=True),
                    "last": self._edge_time(path, first=False),
                }
            )
        out["total_bytes"] = total
        return out

    @staticmethod
    def _edge_time(path: Path, first: bool) -> str:
        """读文件首/末行拿时间戳；只读一小段，不把 2 MB 审计整个读进内存。"""
        try:
            with path.open("rb") as fh:
                if first:
                    line = fh.readline(4096)
                else:
                    size = path.stat().st_size
                    fh.seek(max(0, size - 4096))
                    chunks = fh.read().splitlines()
                    line = chunks[-1] if chunks else b""
            payload = json.loads(line.decode("utf-8", "replace"))
            return str(payload.get("at") or "")
        except Exception:
            return ""


def _respond(payload: Dict[str, Any], status_code: int = 200):
    if _json_response is None:  # pragma: no cover - 老宿主
        return payload
    return _json_response(payload, status_code=status_code)


def ok(data: Any = None, **extra: Any):
    body: Dict[str, Any] = {"status": "ok", "data": data}
    body.update(extra)
    return _respond(body)


def fail(message: str, code: str = "error", status_code: int = 200, **extra: Any):
    body: Dict[str, Any] = {"status": "error", "code": code, "message": str(message)}
    body.update(extra)
    return _respond(body, status_code=status_code)


def group_of(key: str) -> str:
    """键 -> 分组 id。命中不到就落到 other。"""
    low = str(key or "").lower()
    for gid, _title, prefixes, _note in SETTING_GROUPS:
        for pref in prefixes:
            if low == pref or low.startswith(pref):
                return gid
    return "other"


def load_schema(plugin_dir: Optional[Path]) -> Dict[str, Any]:
    if plugin_dir is None:
        return {}
    try:
        raw = json.loads((Path(plugin_dir) / SCHEMA_NAME).read_text(encoding="utf-8-sig"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    # 三种可能的落盘形态，按优先级认：
    # 1) {"plugin_config_schema": {"items": {...}}}（AstrBot 部分版本的包装结构）
    # 2) {"items": {...}}（同样的包装，少一层）
    # 3) 顶层直接就是 key -> {"type","default","description"}（本插件实际用的扁平结构）
    nested = raw.get("plugin_config_schema")
    if isinstance(nested, dict) and isinstance(nested.get("items"), dict):
        return nested["items"]
    inner = raw.get("items")
    if isinstance(inner, dict) and inner and all(isinstance(v, dict) for v in inner.values()):
        return inner
    return raw


class PanelApi:
    """把插件的门面能力暴露成面板接口。实例由 main.py 在 __init__ 里建。"""

    def __init__(self, plugin: Any, logger: Any = None, data_dir: Optional[Path] = None) -> None:
        self._plugin = plugin
        self._log = logger
        self._data_dir = Path(data_dir) if data_dir is not None else None
        self._plugin_dir = Path(__file__).resolve().parent.parent
        self._audit = PanelAudit(data_dir, logger, guard_dir=self._plugin_dir)
        self._pages = PanelPages(self, ok, fail)

    @property
    def plugin_name(self) -> str:
        """必须与 metadata.yaml 的 name 一致，否则路由匹配不上。

        Star.__init__ 并不写 self.name（它只拿 star_map 里的 metadata 建专用 logger），
        所以这里先查 star_map，再退回类属性，最后才是常量兜底。
        """
        try:
            from astrbot.core.star.star import star_map  # 宿主内部表，取不到就兜底

            metadata = star_map.get(type(self._plugin).__module__)
            name = str(getattr(metadata, "name", "") or "").strip()
            if name:
                return name
        except Exception:  # noqa: BLE001 - 老框架没有这个模块也不该拖垮面板
            pass
        name = str(getattr(self._plugin, "name", "") or "").strip()
        return name or "astrbot_plugin_humanoid_life"

    def routes(self) -> List[Tuple[str, str, List[str]]]:
        """(handler 名, 子路径, 方法) —— 注册与自检共用同一张表。"""
        return [
            ("h_bootstrap", "bootstrap", ["GET"]),
            ("h_state", "state", ["GET"]),
            ("h_settings", "settings", ["GET"]),
            ("h_settings_set", "settings/set", ["POST"]),
            ("h_settings_reset", "settings/reset", ["POST"]),
            ("h_free", "free", ["POST"]),
            ("h_diagnostics", "diagnostics", ["GET"]),
            ("h_roles", "roles", ["GET"]),
            ("h_roles_attach", "roles/attach", ["POST"]),
            ("h_self", "self", ["GET"]),
            ("h_self_act", "self/act", ["POST"]),
            ("h_goals", "goals", ["GET"]),
            ("h_expression", "expression", ["GET"]),
            ("h_expression_set", "expression/set", ["POST"]),
            ("h_day", "day", ["GET"]),
            ("h_relations", "relations", ["GET"]),
            ("h_relationship", "relationship", ["GET"]),
            ("h_relationship_set", "relationship/set", ["POST"]),
            ("h_export", "export", ["GET"]),
        ]

    def register(self, context: Any) -> List[str]:
        """注册全部路由，返回注册成功的子路径。"""
        done: List[str] = []
        register = getattr(context, "register_web_api", None)
        if not callable(register):
            if self._log is not None:
                # 老宿主没有这个 API 属于预期降级（它们也没有插件页面入口），
                # 不该在日志里刷 warning；用 info 留一行线索即可。
                self._log.info(f"{LOG_PREFIX} 宿主没有 register_web_api，面板接口未注册")
            return done
        for handler_name, sub, methods in self.routes():
            route = f"{self.plugin_name}/panel/{sub}"
            handler = getattr(self, handler_name, None)
            if handler is None:
                handler = getattr(getattr(self, "_pages", None), handler_name, None)
            if handler is None:
                continue
            try:
                register(route, handler, methods, f"humanoid pro 面板: {sub}")
                done.append(sub)
            except Exception as exc:  # 单条失败不影响其余接口
                if self._log is not None:
                    self._log.warning(f"{LOG_PREFIX} 注册面板接口 {sub} 失败: {exc}")
        return done

    def unregister(self, context: Any) -> int:
        """停用插件时把本实例注册的路由从宿主表里摘掉，返回摘掉的条数。

        宿主 4.30 的 `registered_web_apis` 不会因为插件停用而清空，只在重载时
        按 route+methods 原地覆盖。于是「禁用插件」之后，旧 handler 仍留在表里、
        指向已经 terminate 的实例。这里按 handler 的归属摘：只删绑定在**本实例**
        （或它的 PanelPages）上的条目，重载时新实例注册的同名路由不会被误删。
        """
        apis = getattr(context, "registered_web_apis", None)
        if not isinstance(apis, list):
            return 0
        prefix = f"{self.plugin_name}/panel/"
        removed = 0
        keep: List[Any] = []
        for item in apis:
            route = item[0] if isinstance(item, (tuple, list)) and len(item) >= 2 else None
            handler = item[1] if isinstance(item, (tuple, list)) and len(item) >= 2 else None
            owner = getattr(handler, "__self__", None)
            mine = owner is self or (self._pages is not None and owner is self._pages)
            if isinstance(route, str) and route.startswith(prefix) and mine:
                removed += 1
                continue
            keep.append(item)
        if removed:
            apis[:] = keep
        return removed

    def _plugin_version(self) -> str:
        """插件版本。humanoid/__init__.py 是唯一真源（main.py 从那里 import）。

        先试插件根，再试 humanoid 子包：两者都可能导出，但只有一个是真有值的。
        """
        try:
            from .. import __version__ as version  # noqa: PLC0415 - 避免循环导入，用到才读

            if str(version or ""):
                return str(version)
        except Exception:
            pass
        try:
            from . import __version__ as version  # noqa: PLC0415

            return str(version or "")
        except Exception:
            return ""

    def _host_version(self) -> str:
        try:
            import astrbot  # type: ignore  # noqa: PLC0415

            return str(getattr(astrbot, "__version__", "") or "")
        except Exception:
            return ""

    def _request(self) -> Any:
        return _web_request

    async def _json_body(self) -> Dict[str, Any]:
        req = self._request()
        if req is None:
            return {}
        try:
            data = await req.json(default={})
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _who(self) -> str:
        req = self._request()
        name = getattr(req, "username", None) if req is not None else None
        return str(name or "")

    # ---------------- 角色解析 ----------------

    def _status(self) -> Dict[str, Any]:
        """不依赖角色实例的插件状态。

        面板最容易被打开的时刻恰恰是「还没有任何角色」——刚装完、刚换号、刚重启。
        这时候整页留白既不解释原因也不给证据，用户只能猜。这里把「装的是哪一版、
        数据在哪个目录、盘上到底有几个桶」一次给全，空页面也能自解释。
        """
        info: Dict[str, Any] = {
            "astrbot_version": "",
            "data_dir": str(self._data_dir) if self._data_dir is not None else "",
            "state_path": "",
            "state_bytes": 0,
            "buckets": [],
            "bucket_users": 0,
            "preset_ids": [],
        }
        try:  # 宿主版本：装在哪个 AstrBot 上，排查时第一个要说清的
            import astrbot as _astrbot

            info["astrbot_version"] = str(getattr(_astrbot, "__version__", "") or "")
        except Exception:
            pass
        try:
            preset = getattr(getattr(self._plugin, "_config", None), "preset_role_ids", None)
            if isinstance(preset, (list, tuple)):
                info["preset_ids"] = [str(item).strip() for item in preset if str(item).strip()]
        except Exception:
            pass
        store = getattr(self._plugin, "_state_store", None)
        state_path = None
        try:
            state_path = getattr(store, "path", None)
        except Exception:
            state_path = None
        if state_path is not None:
            info["state_path"] = str(state_path)
            try:
                path = Path(str(state_path))
                info["state_bytes"] = path.stat().st_size if path.exists() else 0
            except Exception:
                info["state_bytes"] = 0
        data = None
        try:
            data = getattr(store, "data", None)
        except Exception:
            data = None
        buckets: List[Dict[str, Any]] = []
        total = 0
        roles = data.get("roles") if isinstance(data, dict) else None
        if isinstance(roles, dict):
            for rid, bucket in roles.items():
                if not isinstance(bucket, dict):
                    continue
                users = bucket.get("users")
                count = len(users) if isinstance(users, dict) else 0
                total += count
                name = ""
                basics = bucket.get("basics")
                if isinstance(basics, dict):
                    name = str(basics.get("name") or "")
                inner = bucket.get("self")
                if not name and isinstance(inner, dict) and isinstance(inner.get("basics"), dict):
                    name = str(inner["basics"].get("name") or "")
                buckets.append({"role_id": str(rid), "users": count, "char_name": name})
        buckets.sort(key=lambda item: (-int(item["users"]), str(item["role_id"])))
        info["buckets"] = buckets
        info["bucket_users"] = total
        return info

    def _role_ids(self) -> List[str]:
        """角色 id 表。

        RoleManager 没有 role_ids()：已建实例在 get_all() 里，还没开口的号只在
        _preset_role_ids() / _known_role_ids() 里。两种都要列——否则「预置了但还没
        说过话」的角色在面板上完全看不到，用户会以为面板坏了。实例排前面，
        因为它们才可写。
        """
        ids: List[str] = []
        rm = getattr(self._plugin, "role_manager", None)
        try:
            for core in (getattr(rm, "get_all", lambda: [])() or []):
                rid = str(getattr(core, "role_id", "") or "").strip()
                if rid and rid not in ids:
                    ids.append(rid)
        except Exception:
            pass
        for name in ("_preset_role_ids", "_known_role_ids"):
            fn = getattr(rm, name, None)
            if not callable(fn):
                continue
            try:
                for rid in fn() or []:
                    text = str(rid or "").strip()
                    if text and text not in ids:
                        ids.append(text)
            except Exception:
                continue
        return ids

    def _core(self, role_id: str) -> Any:
        try:
            rm = getattr(self._plugin, "role_manager", None)
            get = getattr(rm, "get_existing", None)
            if callable(get) and role_id:
                return get(role_id)
        except Exception:
            pass
        return None

    def _facade(self) -> Any:
        builder = getattr(self._plugin, "facade", None)
        if callable(builder):
            try:
                return builder()
            except Exception:
                return None
        try:
            from .api import get_core_facade

            return get_core_facade(getattr(self._plugin, "role_manager", None), self._log)
        except Exception:
            return None

    @staticmethod
    def _value_of(owner: Any, name: str, default: Any = None) -> Any:
        """读一个「可能是属性、也可能是方法」的值。

        CoreFacade 的 api_version / capabilities 是普通方法（api.py 里没有
        @property），直接 getattr 拿到的是绑定方法：塞进响应会 JSON 序列化失败，
        list(方法) 更是直接 TypeError，bootstrap 一挂页面就全空。这里统一判一次
        callable 并调掉，读不到的返回 default。
        """
        try:
            value = getattr(owner, name, default)
        except Exception:
            return default
        if callable(value):
            try:
                return value()
            except Exception:
                return default
        return value

    def _resolve_role(self, payload: Dict[str, Any]) -> Tuple[str, Optional[str]]:
        """返回 (role_id, error)。空就不猜：面板必须自己选一个角色。"""
        rid = str(payload.get("role_id") or "").strip()
        ids = self._role_ids()
        if rid and (not ids or rid in ids):
            return rid, None
        if rid and ids:
            return "", f"角色 {rid} 不在当前角色表里"
        if len(ids) == 1:
            return ids[0], None
        if not ids:
            return "", "还没有任何角色：先让 bot 收到一条消息，插件建好实例再来"
        return "", "有多个角色，请在面板里先选一个"

    # ---------------- 只读接口 ----------------

    async def h_bootstrap(self, **_kw: Any):
        facade = self._facade()
        roles: List[Dict[str, Any]] = []
        for rid in self._role_ids():
            core = self._core(rid)
            name = ""
            getter = getattr(core, "char_name", None)
            if callable(getter):
                try:
                    name = str(getter() or "")
                except Exception:
                    name = ""
            roles.append({"role_id": rid, "char_name": name, "live": core is not None})
        try:
            from . import __version__ as _v

            version = str(_v)
        except Exception:
            version = ""
        providers: List[Dict[str, Any]] = []
        try:
            lister = getattr(getattr(self._plugin, "context", None), "get_all_providers", None)
            for prov in (lister() if callable(lister) else []) or []:
                cfg = getattr(prov, "provider_config", None)
                if not isinstance(cfg, dict):
                    continue
                pid = str(cfg.get("id") or "")
                if not pid:
                    continue
                providers.append({"id": pid, "label": f"{pid}（{cfg.get('type') or 'provider'}）"})
        except Exception:
            providers = []
        return ok(
            {
                "plugin": self.plugin_name,
                "version": version,
                "providers": providers,
                "roles": roles,
                "api_version": self._value_of(facade, "api_version", None) if facade is not None else None,
                "capabilities": list(self._value_of(facade, "capabilities", []) or []) if facade is not None else [],
                "audit": self._audit.recent(10),
                "status": self._status(),
            }
        )

    async def h_state(self, **_kw: Any):
        req = self._request()
        query = getattr(req, "query", {}) if req is not None else {}
        payload = {"role_id": query.get("role_id", ""), "user_id": query.get("user_id", "")}
        rid, err = self._resolve_role(payload)
        if err:
            return fail(err)
        user_id = str(payload.get("user_id") or "").strip()
        facade = self._facade()
        core = self._core(rid)
        data: Dict[str, Any] = {"role_id": rid, "user_id": user_id}
        if facade is not None:
            for key, call in (
                ("brief", lambda: facade.brief(rid, user_id, task="status")),
                ("psyche", lambda: facade.psyche(rid, user_id)),
                ("events", lambda: facade.events(rid, user_id, limit=20)),
            ):
                try:
                    data[key] = call()
                except Exception as exc:
                    data[key] = {"error": f"{type(exc).__name__}: {exc}"}
            try:
                data["fingerprint"] = facade.state_fingerprint(rid)
            except Exception:
                data["fingerprint"] = ""
        if core is not None:
            energy = getattr(core, "energy", None)
            getter = getattr(energy, "energy", None)
            if getter is not None:
                try:
                    data["energy_now"] = float(getter) if not callable(getter) else float(getter())
                except Exception:
                    pass
            scope = getattr(core, "_scope", None)
            if scope is not None:
                try:
                    data["panel_free_enabled"] = bool(scope.get_self("panel_free_enabled", True))
                except Exception:
                    pass
            # 自由台要看的身体与日程真值。读不到就留空：页面按「没有这一块」显示，
            # 不填占位数字——面板上的每个数都必须是插件真有的。
            try:
                data["soma"] = core.soma.snapshot()
            except Exception:
                data["soma"] = {}
            try:
                data["suspended"] = core.schedule.suspended_info()
            except Exception:
                data["suspended"] = {}
            try:
                # value / text 都是 SocialEnergyService 的 @property，按属性读。
                data["social"] = {
                    "value": float(core.social.value),
                    "text": str(core.social.text or ""),
                }
            except Exception:
                data["social"] = {}
            try:
                data["outfit"] = str(core.outfit_override() or "")
            except Exception:
                pass
            try:
                st = core.schedule.status()
                data["schedule"] = {
                    "date": st.get("date"),
                    "slots": st.get("slots"),
                    "active": st.get("active"),
                    "activity": st.get("activity"),
                    "wake_at": st.get("wake_at"),
                    "source": st.get("source_text"),
                }
            except Exception:
                data["schedule"] = {}
        try:
            from .psyche import NEED_LABELS

            data["psyche_needs"] = [{"key": k, "label": v} for k, v in NEED_LABELS.items()]
        except Exception:
            data["psyche_needs"] = []
        if core is not None:
            # 更细的状态：社交电量、天气、过程、注意力、当前穿搭。
            # 每块单独兜底——读不到就不给这个键，页面按「没有这一块」渲染。
            social = getattr(core, "social", None)
            if social is not None:
                try:
                    data["social"] = {"value": float(social.value()), "text": str(social.text() or "")}
                except Exception:
                    pass
            weather = getattr(core, "weather", None)
            if weather is not None:
                try:
                    snap = weather.snapshot()
                    view = dict(snap) if isinstance(snap, dict) else {"value": snap}
                    view["stale"] = bool(weather.is_stale())
                    view["location"] = str(weather.effective_location() or "")
                    data["weather"] = view
                except Exception:
                    pass
            process = getattr(core, "process", None)
            if process is not None:
                try:
                    data["process"] = process.current()
                except Exception:
                    pass
                try:
                    data["process_recent"] = list(process.recent(8) or [])
                except Exception:
                    pass
            behavior = getattr(core, "behavior", None)
            if behavior is not None and user_id:
                try:
                    data["attention"] = behavior.compute_attention(user_id, time.time())
                except Exception:
                    pass
            outfit_getter = getattr(core, "current_outfit", None)
            if callable(outfit_getter):
                try:
                    data["outfit"] = outfit_getter()
                except Exception:
                    pass
        if facade is not None:
            for key, call in (
                ("opportunities", lambda: facade.opportunities(rid)),
                ("materials", lambda: facade.materials(rid)),
            ):
                try:
                    data[key] = call()
                except Exception:
                    pass
        return ok(data)

    # ---------------- 设置 ----------------

    async def h_settings(self, **_kw: Any):
        schema = load_schema(self._plugin_dir)
        raw = None
        try:
            raw = getattr(getattr(self._plugin, "_config_box", None), "raw", None)
        except Exception:
            raw = None
        groups: Dict[str, Dict[str, Any]] = {}
        for key, meta in schema.items():
            if not isinstance(meta, dict):
                continue
            gid = group_of(key)
            group = groups.setdefault(
                gid,
                {
                    "id": gid,
                    "title": next((t for g, t, _p, _n in SETTING_GROUPS if g == gid), "其他"),
                    "note": next((n for g, _t, _p, n in SETTING_GROUPS if g == gid), ""),
                    "items": [],
                },
            )
            desc = str(meta.get("description", "") or "")
            group["items"].append(
                {
                    "key": key,
                    "type": str(meta.get("type", "string")),
                    "title": desc.split("\n", 1)[0][:40],
                    "desc": desc,
                    "default": meta.get("default"),
                    "hint": str(meta.get("hint", "") or "")[:200],
                    "collapsed": bool(meta.get("collapsed")),
                    "invisible": bool(meta.get("invisible")),
                    # select_provider 这类宿主 _special：原生页是下拉框，面板要照做，
                    # 否则只能手打 provider id，打错就是静默失效。
                    "special": str(meta.get("_special", "") or ""),
                    "value": raw.get(key) if isinstance(raw, dict) and key in raw else meta.get("default"),
                }
            )
        order = [g for g, _t, _p, _n in SETTING_GROUPS] + ["other"]
        ordered = [groups[g] for g in order if g in groups]
        return ok(
            {
                "groups": ordered,
                "count": sum(len(g["items"]) for g in ordered),
                "hidden_count": sum(1 for g in ordered for it in g["items"] if it["invisible"]),
            }
        )

    async def h_settings_set(self, **_kw: Any):
        payload = await self._json_body()
        key = str(payload.get("key") or "").strip()
        if not key:
            return fail("缺少 key")
        apply_setting: Optional[Callable[..., Any]] = getattr(self._plugin, "apply_setting", None)
        if not callable(apply_setting):
            return fail("插件没有 apply_setting：面板写入通道不可用", code="no_channel")
        result = apply_setting(key, payload.get("value"))
        if not isinstance(result, dict):
            return fail("写入回执格式异常")
        self._audit.note(
            "setting",
            {"key": key, "value": payload.get("value"), "effective": result.get("effective")},
            self._who(),
        )
        if not result.get("ok"):
            return fail(str(result.get("message") or "写入失败"), code="rejected",
                        effective=result.get("effective"))
        return ok(result)

    # ---------------- 自由台（写） ----------------

    async def h_settings_reset(self, **_kw: Any):
        """把一项或一组配置写回 schema 里的默认值。

        默认值只有一个来源：_conf_schema.json。不在这里维护第二份「出厂值」，
        否则 schema 改了默认、面板还按旧值重置，两边对不上。
        """
        payload = await self._json_body()
        apply_setting: Optional[Callable[..., Any]] = getattr(self._plugin, "apply_setting", None)
        if not callable(apply_setting):
            return fail("插件没有 apply_setting：面板写入通道不可用", code="no_channel")
        schema = load_schema(self._plugin_dir)
        key = str(payload.get("key") or "").strip()
        group = str(payload.get("group") or "").strip()
        if key:
            meta = schema.get(key)
            if not isinstance(meta, dict):
                return fail(f"schema 里没有这一项：{key}")
            result = apply_setting(key, meta.get("default"))
            if not isinstance(result, dict):
                return fail("写入回执格式异常")
            self._audit.note(
                "setting:reset",
                {"key": key, "effective": result.get("effective")},
                self._who(),
            )
            if not result.get("ok"):
                return fail(str(result.get("message") or "重置失败"), code="rejected")
            return ok(result)
        if not group:
            return fail("缺少 key 或 group")
        keys = [name for name, meta in schema.items() if isinstance(meta, dict) and group_of(name) == group]
        if not keys:
            return fail(f"分组 {group} 里没有可重置的项")
        done: List[str] = []
        failed: List[Dict[str, str]] = []
        for name in keys:
            result = apply_setting(name, schema[name].get("default"))
            if isinstance(result, dict) and result.get("ok"):
                done.append(name)
            else:
                failed.append({"key": name, "message": str((result or {}).get("message") or "写入失败")})
        self._audit.note(
            "setting:reset",
            {"group": group, "reset": len(done), "failed": len(failed)},
            self._who(),
        )
        return ok({"group": group, "reset": len(done), "failed": failed, "keys": done})

    async def h_free(self, **_kw: Any):
        payload = await self._json_body()
        action = str(payload.get("action") or "").strip()
        if action not in FREE_ACTIONS:
            return fail(f"未知动作 {action}", code="bad_action")
        rid, err = self._resolve_role(payload)
        if err:
            return fail(err)
        core = self._core(rid)
        if core is None:
            return fail(f"角色 {rid} 没有活着的实例", code="no_core")
        scope = getattr(core, "_scope", None)
        if scope is not None and action not in ("policy",):
            try:
                if not bool(scope.get_self("panel_free_enabled", True)):
                    return fail("自由台写入已关闭 —— 到「自由台」页顶部把「写入总闸」拨开即可", code="frozen")
            except Exception:
                pass
        handler = getattr(self, FREE_HANDLERS.get(action, ""), None)
        if handler is None:
            return fail(f"动作 {action} 未实现", code="unimplemented")
        try:
            result = handler(core, payload)
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:
            return fail(f"{type(exc).__name__}: {exc}", code="exception")
        if not isinstance(result, dict) or result.get("error"):
            message = (result or {}).get("error") if isinstance(result, dict) else "写入失败"
            return fail(str(message), code="rejected")
        self._audit.note(
            f"free:{action}",
            {"role_id": rid, **{k: v for k, v in payload.items() if k != "role_id"}},
            self._who(),
        )
        return ok(result)

    def _free_body(self, core: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
        """身体七项：区间内改，任一项越界就整体拒绝（不做部分写入）。

        面板给的就是 snapshot() 里能看见的那些量；`asleep` 不在可写表里——
        它不是数值，是睡眠状态算出来的结果。
        """
        changes = payload.get("values")
        if not isinstance(changes, dict) or not changes:
            return {"error": 'values 必须是 {字段: 数值}，例如 {"hunger": 70}'}
        from .services.soma import SOMA_WRITABLE

        soma = getattr(core, "soma", None)
        setter = getattr(soma, "set_values", None)
        if not callable(setter):
            return {"error": "身体服务没有 set_values"}
        clean: Dict[str, float] = {}
        problems: List[str] = []
        for key, raw in changes.items():
            name = str(key)
            if name not in SOMA_WRITABLE:
                problems.append(f"{name} 不是可写的身体量（可写：{'、'.join(SOMA_WRITABLE)}）")
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError):
                problems.append(f"{name} 不是数字：{raw!r}")
                continue
            lo, hi = BODY_RANGE
            if not (lo <= value <= hi):
                problems.append(f"{name} 只收 {lo:g}~{hi:g}（给的是 {value:g}）")
                continue
            clean[name] = value
        if problems:
            return {"error": "；".join(problems)}
        snapshot = setter(clean)
        return {"action": "body", "applied": clean, "snapshot": snapshot}

    def _free_body_reset(self, core: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
        """一键回出厂身体：清空 soma 那本账，下一次 tick 从默认值重新积分。"""
        soma = getattr(core, "soma", None)
        reset = getattr(soma, "reset", None)
        if not callable(reset):
            return {"error": "身体服务没有 reset"}
        reset()
        snapshot = getattr(soma, "snapshot", None)
        return {"action": "body_reset", "snapshot": snapshot() if callable(snapshot) else {}}

    def _free_social(self, core: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
        """社交电量只有「回满」一个写入口——服务本身没有 set_value。"""
        social = getattr(core, "social", None)
        reset = getattr(social, "reset", None)
        if not callable(reset):
            return {"error": "社交服务没有 reset"}
        reset()
        try:
            value = float(social.value())
        except Exception:
            value = 0.0
        return {"action": "social", "value": value}

    def _free_affection_batch(self, core: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
        """批量改好感。逐条走 set_affection，不依赖批量方法的存在与签名。"""
        pairs = payload.get("pairs")
        if not isinstance(pairs, dict) or not pairs:
            return {"error": "pairs 必须是 {用户ID: 好感度}"}
        mood = getattr(core, "mood", None)
        setter = getattr(mood, "set_affection", None)
        if not callable(setter):
            return {"error": "情绪服务没有 set_affection"}
        lo, hi = MOOD_RANGES["affection"]
        clean: List[Tuple[str, float]] = []
        problems: List[str] = []
        for uid, raw in pairs.items():
            name = str(uid or "").strip()
            if not name:
                problems.append("有一个空的用户 ID")
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError):
                problems.append(f"{name} 不是数字：{raw!r}")
                continue
            if not (lo <= value <= hi):
                problems.append(f"{name} 只收 {lo:g}~{hi:g}（给的是 {value:g}）")
                continue
            clean.append((name, value))
        if problems:
            return {"error": "；".join(problems)}
        applied: List[Dict[str, Any]] = []
        for name, value in clean:
            got = setter(name, value)
            applied.append({"user_id": name, "value": float(got)})
        return {"action": "affection_batch", "applied": applied}

    def _free_outfit(self, core: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
        """写这一轮的穿搭覆盖。传空串表示清掉覆盖、回到按日程生成。"""
        value = str(payload.get("value") or "").strip()
        setter = getattr(core, "set_outfit_override", None)
        if not callable(setter):
            return {"error": "这个版本没有 set_outfit_override"}
        setter(value)
        return {"action": "outfit", "value": value}

    def _free_process_refresh(self, core: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
        """强制重算一次「正在做什么」，日程与过程模型当场刷新。"""
        process = getattr(core, "process", None)
        force = getattr(process, "force_update", None)
        if not callable(force):
            return {"error": "过程服务没有 force_update"}
        force()
        return {"action": "process_refresh"}

    def _free_clear_events(self, core: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
        """清掉这个用户最近事件的记忆（行为服务按人存的那一摞）。"""
        user_id = str(payload.get("user_id") or "").strip()
        if not user_id:
            return {"error": "缺少 user_id：事件是按人记的"}
        behavior = getattr(core, "behavior", None)
        clearer = getattr(behavior, "clear_user_events", None)
        if not callable(clearer):
            return {"error": "行为服务没有 clear_user_events"}
        clearer(user_id)
        return {"action": "clear_events", "user_id": user_id, "cleared": True}

    async def _free_weather_refresh(self, core: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
        """强制拉一次天气。天气接口是异步的，这里 await 完再回执。"""
        weather = getattr(core, "weather", None)
        refresh = getattr(weather, "refresh_async", None)
        if not callable(refresh):
            return {"error": "天气服务没有 refresh_async"}
        try:
            fetched = bool(await refresh(force=True))
        except Exception as exc:
            return {"error": f"取天气失败：{type(exc).__name__}: {exc}"}
        snap: Dict[str, Any] = {}
        status: Dict[str, Any] = {}
        try:
            snap = weather.snapshot() or {}
            status = weather.status() or {}
        except Exception:
            pass
        text = str(snap.get("text") or snap.get("summary") or "").strip()
        if not fetched and not text:
            return {"error": "这次没取到天气（可能没开、没 Key、城市认不出，或还在退避）"}
        return {"action": "weather_refresh", "fetched": fetched, "text": text, "snapshot": snap, "status": status}

    def _free_affection(self, core: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
        user_id = str(payload.get("user_id") or "").strip()
        if not user_id:
            return {"error": "缺少 user_id：好感度是按人记的"}
        value = _safe_float(payload.get("value"), -1.0)
        if value < 0:
            return {"error": "value 必须是 0~100 的数"}
        mood = getattr(core, "mood", None)
        setter = getattr(mood, "set_affection", None)
        if not callable(setter):
            return {"error": "情绪服务没有 set_affection"}
        effective = setter(user_id, value)
        return {"action": "affection", "user_id": user_id, "effective": _safe_float(effective, value)}

    def _free_energy(self, core: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
        svc = getattr(core, "energy", None)
        value = _safe_float(payload.get("value"), -1.0)
        if value < 0:
            return {"error": "value 必须是非负数"}
        reset = getattr(svc, "reset", None)
        if not callable(reset):
            return {"error": "能量服务没有 reset"}
        effective = reset(value)
        return {"action": "energy", "effective": _safe_float(effective, value)}

    def _free_mood(self, core: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
        """情绪微调：只动该人 mood 记录里的三条轴。"""
        user_id = str(payload.get("user_id") or "").strip()
        axis = str(payload.get("axis") or "").strip()
        if not user_id:
            return {"error": "缺少 user_id"}
        if axis not in ("affection", "libido", "aggression"):
            return {"error": f"未知轴 {axis}：只支持 affection / libido / aggression"}
        mood = getattr(core, "mood", None)
        profile = getattr(mood, "profile", None)
        if not callable(profile):
            return {"error": "情绪服务没有 profile"}
        record = profile(user_id)
        lo, hi = MOOD_RANGES[axis]
        value = _safe_float(payload.get("value"), float("nan"))
        if not (lo <= value <= hi):
            return {"error": f"{axis} 只收 {lo:g}~{hi:g}（给的是 {payload.get('value')!r}）"}
        # 轴和它的基线一起改：只改现值，下一次 decay 会立刻把它拉回基线，
        # 用户会以为「写了但没生效」。
        record[axis] = value
        record[f"base_{axis}"] = value
        scope = getattr(core, "_scope", None)
        if scope is None:
            return {"error": "拿不到角色作用域"}
        scope.user_state(user_id)["mood"] = record
        scope.mark_dirty()
        return {"action": "mood", "axis": axis, "user_id": user_id, "effective": value}

    def _free_psyche(self, core: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
        """心事：满足一个需求 / 加一件惦记的事 / 清空惦记 / 清掉误读。

        这里**没有**「直接设压力」的入口，也不要造一个：pressure 是按需求欠缺、
        反刍与误判现算出来的，能改的只有它的输入。面板不伪造一个设不动的滑杆。
        """
        op = str(payload.get("op") or "").strip()
        user_id = str(payload.get("user_id") or "").strip()
        if not user_id:
            return {"error": "缺少 user_id：心事是按人记的"}
        store = getattr(core, "psyche_store", None)
        if store is None:
            return {"error": "这个角色没有心理层（psyche_store 不存在）"}
        from .psyche import Concern, NEED_LABELS

        state = store.state(user_id)
        if op == "need":
            name = str(payload.get("name") or payload.get("need") or "").strip()
            if name not in NEED_LABELS:
                return {"error": f"未知需求 {name}（可选：{'、'.join(NEED_LABELS)}）"}
            try:
                amount = float(payload.get("amount", 1.0))
            except (TypeError, ValueError):
                return {"error": "amount 必须是数字"}
            if not (0.0 < amount <= 1.0):
                return {"error": "amount 只收 (0, 1]，1 表示完全满足"}
            state.satisfy_need(name, amount)
        elif op == "concern_add":
            text = str(payload.get("text") or "").strip()
            if not text:
                return {"error": "text 不能为空"}
            state.add_concern(Concern(key=f"panel-{int(time.time())}", text=text[:120], significance=0.9))
        elif op == "concern_clear":
            for concern in list(state.active_concerns()):
                state.resolve_concern(concern.key)
        elif op == "misread_clear":
            state.view.misread = ""
        else:
            return {"error": f"未知心事操作 {op}"}
        saved = store.save_state()
        return {"action": "psyche", "op": op, "saved": bool(saved)}

    def _free_note(self, core: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
        """往她下一轮注入一段话（一次性）。"""
        text = str(payload.get("text") or "").strip()
        if not text:
            return {"error": "text 不能为空"}
        scope = getattr(core, "_scope", None)
        if scope is None:
            return {"error": "拿不到角色作用域"}
        queue = scope.get_self("panel_notes", [])
        if not isinstance(queue, list):
            queue = []
        # 顺手清掉半小时前的：注入侧只读不写盘，清理只能在这里做。
        now = time.time()
        kept: List[Dict[str, Any]] = []
        for item in queue:
            if not isinstance(item, dict):
                continue
            try:
                ts = float(item.get("ts") or 0)
            except (TypeError, ValueError):
                ts = 0.0
            if ts and now - ts > 1800:
                continue
            kept.append(item)
        entry = {"at": _now_text(), "ts": now, "text": text[:600], "from": self._who()}
        kept.append(entry)
        scope.set_self("panel_notes", kept[-20:])
        scope.mark_dirty()
        return {"action": "note", "queued": len(kept[-20:]), "entry": entry}

    def _free_policy(self, core: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
        """自由台写入总闸（默认开）。关掉后写入全部拒绝。"""
        enabled = bool(payload.get("enabled", True))
        scope = getattr(core, "_scope", None)
        if scope is None:
            return {"error": "拿不到角色作用域"}
        scope.set_self("panel_free_enabled", enabled)
        scope.mark_dirty()
        return {"action": "policy", "enabled": enabled}

    def _free_schedule(self, core: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
        """日程操作只走服务自己的公开入口，不直接改 slots。

        schedule 没有 reset_today()/interrupt(text)：重排今天是
        request_refresh(force=True, ignore_cooldown=True)（与 /拟人 日程 重排 同一条路），
        打断是 interrupt_now()（与 /拟人 日程 打断 同一个入口）。
        """
        op = str(payload.get("op") or "").strip()
        svc = getattr(core, "schedule", None)
        if svc is None:
            return {"error": "没有日程服务"}
        if op == "reset":
            refresh = getattr(svc, "request_refresh", None)
            if not callable(refresh):
                return {"error": "日程服务没有 request_refresh"}
            started = bool(refresh(force=True, ignore_cooldown=True))
            return {"action": "schedule", "op": op, "started": started}
        if op == "interrupt":
            interrupt = getattr(svc, "interrupt_now", None)
            if not callable(interrupt):
                return {"error": "日程服务没有 interrupt_now"}
            return {"action": "schedule", "op": op, "interrupted": bool(interrupt())}
        if op == "next":
            fn = getattr(svc, "continue_now", None)
            if not callable(fn):
                return {"error": "日程服务没有 continue_now"}
            return {"action": "schedule", "op": op, "continued": bool(fn())}
        if op == "seed":
            fn = getattr(svc, "seed_first_segment", None)
            if not callable(fn):
                return {"error": "日程服务没有 seed_first_segment"}
            return {"action": "schedule", "op": op, "seeded": bool(fn())}
        return {"error": f"未知日程操作 {op}"}

    # ---------------- 诊断 ----------------

    async def h_diagnostics(self, **_kw: Any):
        """诊断页数据：六块都来自**当场真读**，没有一块是写给页面看的常量。

        * overview —— 版本、宿主、数据目录、落盘健康（失败次数/最后错误/体积/耗时）
        * health —— 每个角色的精力、身体、日程一眼看穿，带红黄绿结论
        * inject —— 门面 brief() 的真实返回，按块摊开
        * flow —— 日程决策、事件流水、LLM 用量、面板审计
        * config_check —— schema 与代码字段的差集、配置里的未知键
        * link —— 与「主动社交」的对接：信号文件状态、契约能否生成、对方版本

        每块自己兜底：某一块读不到只让那一块报错，整页不塌。
        """
        req = self._request()
        query = getattr(req, "query", {}) if req is not None else {}
        rid, err = self._resolve_role({"role_id": query.get("role_id", "")})
        user_id = str(query.get("user_id") or "").strip()
        core = self._core(rid) if rid else None
        data: Dict[str, Any] = {
            "role_id": rid,
            "user_id": user_id,
            "error": err or "",
            "audit": self._audit.recent(30),
            "audit_stats": self._safe_block("audit_stats", lambda: self._audit.stats()),
            "overview": self._safe_block("overview", lambda: self._diag_overview(core)),
            "health": self._safe_block("health", self._diag_health),
            "inject": self._safe_block("inject", lambda: self._diag_inject(rid, user_id)),
            "flow": self._safe_block("flow", lambda: self._diag_flow(core, rid, user_id)),
            "config_check": self._safe_block("config_check", self._diag_config),
            "link": self._safe_block("link", lambda: self._diag_link(core, rid)),
        }
        bundle = getattr(self._plugin, "diagnostics_bundle", None)
        if callable(bundle):
            try:
                payload = bundle(rid)
                if isinstance(payload, dict):
                    data["text"] = str(payload.get("text") or "")
                    data["banner"] = str(payload.get("banner") or "")
                    data["state_size"] = payload.get("state_size") or ""
            except Exception as exc:
                data["text"] = f"诊断生成失败：{type(exc).__name__}: {exc}"
        else:
            data["text"] = "插件没有 diagnostics_bundle：这一版面板拿不到诊断报告。"
        return ok(data)

    @staticmethod
    def _safe_block(name: str, fn: Callable[[], Any]) -> Any:
        """一块坏掉不该让整页报错：把异常原文放进这一块，其余照常显示。"""
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            return {"_error": f"{name}: {type(exc).__name__}: {exc}"}

    def _diag_overview(self, core: Any) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "plugin": self.plugin_name,
            "plugin_version": self._plugin_version(),
            "host_version": self._host_version(),
            "data_dir": str(self._data_dir or ""),
            "roles": len(self._role_ids()),
        }
        store = getattr(self._plugin, "_state_store", None)
        if store is not None:
            path = getattr(store, "path", None)
            out["state_path"] = str(path or "")
            if path:
                try:
                    p = Path(path)
                    if p.exists():
                        st = p.stat()
                        out["state_bytes"] = int(st.st_size)
                        out["state_mtime"] = time.strftime(
                            "%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)
                        )
                except Exception as exc:
                    out["state_error"] = f"{type(exc).__name__}: {exc}"
            for name, key in (
                ("flush_failures", "flush_failures"),
                ("consecutive_write_failures", "consecutive_failures"),
                ("last_write_error", "last_write_error"),
                ("last_payload_bytes", "last_payload_bytes"),
                ("last_serialize_ms", "last_serialize_ms"),
                ("dirty", "dirty"),
                ("writes", "writes"),
            ):
                try:
                    out[key] = getattr(store, name)
                except Exception:
                    pass
        if core is not None:
            out["services"] = {
                "clock": getattr(core, "clock", None) is not None,
                "schedule": getattr(core, "schedule", None) is not None,
                "soma": getattr(core, "soma", None) is not None,
                "energy": getattr(core, "energy", None) is not None,
                "mood": getattr(core, "mood", None) is not None,
                "psyche": getattr(core, "psyche_store", None) is not None,
                "signals": getattr(core, "signals", None) is not None,
            }
            try:
                out["clock_now"] = core.clock.now().strftime("%Y-%m-%d %H:%M:%S")
                out["city"] = str(core.clock.city or "")
            except Exception:
                pass
        return out

    def _diag_health(self) -> List[Dict[str, Any]]:
        """每个角色一行：精力、身体、日程，外加人话结论。

        阈值不是配置项，只是「要不要提醒你」的分界；页面照原样显示数值，
        红黄绿只是让人一眼扫到该看哪一行。
        """
        rows: List[Dict[str, Any]] = []
        for rid in self._role_ids():
            core = self._core(rid)
            flags: List[Dict[str, Any]] = []
            row: Dict[str, Any] = {"role_id": rid, "live": core is not None, "flags": flags}
            if core is None:
                flags.append({"level": "warn", "text": "没有活实例：这个号还没收到过消息"})
                rows.append(row)
                continue
            try:
                row["char_name"] = str(core.char_name() or "")
            except Exception:
                row["char_name"] = ""
            try:
                energy = float(core.energy.energy)
                row["energy"] = round(energy, 1)
                if energy < 15:
                    flags.append({"level": "bad", "text": f"精力只剩 {energy:.0f}"})
                elif energy < 35:
                    flags.append({"level": "warn", "text": f"精力偏低（{energy:.0f}）"})
            except Exception:
                pass
            try:
                soma = core.soma.snapshot()
                row["soma"] = soma
                if soma.get("asleep"):
                    flags.append({"level": "info", "text": "此刻睡着"})
                if float(soma.get("hunger", 0) or 0) > 85:
                    flags.append({"level": "warn", "text": f"很饿（{soma.get('hunger'):.0f}）"})
                if float(soma.get("sleep_debt", 0) or 0) > 80:
                    flags.append({"level": "warn", "text": f"睡眠债很重（{soma.get('sleep_debt'):.0f}）"})
                if float(soma.get("discomfort", 0) or 0) > 80:
                    flags.append({"level": "warn", "text": f"很不舒服（{soma.get('discomfort'):.0f}）"})
            except Exception:
                pass
            try:
                st = core.schedule.status()
                row["schedule"] = {
                    "slots": st.get("slots"),
                    "activity": st.get("activity"),
                    "wake_at": st.get("wake_at"),
                    "source": st.get("source_text"),
                    "stored_date": st.get("stored_date"),
                }
                if not st.get("slots"):
                    flags.append({"level": "warn", "text": "今天还没有日程分段"})
            except Exception as exc:
                row["schedule"] = {"error": f"{type(exc).__name__}: {exc}"}
            try:
                suspended = core.schedule.suspended_info()
                if suspended:
                    row["suspended"] = suspended
            except Exception:
                pass
            if not flags:
                flags.append({"level": "ok", "text": "没发现异常"})
            rows.append(row)
        return rows

    def _diag_inject(self, rid: str, user_id: str) -> Dict[str, Any]:
        """注入预览：门面 brief() 的原文，按块摊开。

        这不是最终提示词的成品——成品还要过提示词构建与各钩子。这里给的是
        「她此刻拿到的情境事实」，调人格时最先要看的就是它有没有值、值对不对。
        """
        facade = self._facade()
        if facade is None:
            return {"available": False, "reason": "门面还没就绪（插件刚启动或没有活实例）"}
        try:
            brief = facade.brief(rid, user_id, task="status")
        except Exception as exc:
            return {"available": False, "reason": f"{type(exc).__name__}: {exc}"}
        if not isinstance(brief, dict) or not brief:
            return {"available": False, "reason": f"门面拿不到角色 {rid} 的情境"}
        blocks: List[Dict[str, str]] = []
        for key, label in INJECT_BLOCKS:
            value = brief.get(key)
            if value in (None, "", {}, []):
                continue
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=1)
            blocks.append({"key": key, "label": label, "text": str(text)[:2000]})
        return {
            "available": True,
            "task": str(brief.get("task") or "status"),
            "generated_at": brief.get("generated_at"),
            "fingerprint": brief.get("fingerprint"),
            "blocks": blocks,
            "note": "这是门面 brief() 的原文，不是最终送进模型的成品。",
        }

    def _diag_flow(self, core: Any, rid: str, user_id: str) -> Dict[str, Any]:
        """运行流水：日程决策、事件、LLM 用量、面板审计。"""
        out: Dict[str, Any] = {}
        gate = getattr(self._plugin, "call_gate", None)
        if gate is not None:
            llm: Dict[str, Any] = {}
            for name in ("used_today", "last_interaction"):
                fn = getattr(gate, name, None)
                if not callable(fn):
                    continue
                try:
                    llm[name] = fn()
                except Exception:
                    pass
            try:
                llm["budget"] = int(getattr(self._plugin._config, "llm_daily_call_budget"))
            except Exception:
                pass
            out["llm"] = llm
        if core is not None:
            try:
                out["schedule"] = core.schedule.status()
            except Exception as exc:
                out["schedule"] = {"error": f"{type(exc).__name__}: {exc}"}
            for name, key in (("_interrupt_status", "interrupt"), ("suspended_info", "suspended")):
                fn = getattr(core.schedule, name, None)
                if not callable(fn):
                    continue
                try:
                    out[key] = fn()
                except Exception:
                    pass
            facade = self._facade()
            if facade is not None:
                try:
                    out["events"] = facade.events(rid, user_id, limit=10)
                except Exception:
                    pass
                if user_id:
                    try:
                        out["intimacy"] = facade.intimacy(rid, user_id)
                    except Exception:
                        pass
        out["audit"] = self._audit.recent(20)
        return out

    def _diag_config(self) -> Dict[str, Any]:
        """配置体检：schema 与代码字段的差集 + 配置文件里的未知键。

        差集不是「错误」：schema 决定宿主页显示什么，代码决定能读到什么，
        两者本来就允许有意的不同步。列出来是让人自己判断哪边多写了。
        """
        schema = load_schema(self._plugin_dir)
        from .config import HumanoidConfig

        fields = set(HumanoidConfig.__dataclass_fields__)
        schema_keys = set(schema)
        out: Dict[str, Any] = {
            "schema_count": len(schema_keys),
            "field_count": len(fields),
            "schema_only": sorted(schema_keys - fields)[:60],
            "code_only": sorted(fields - schema_keys)[:60],
        }
        raw = getattr(getattr(self._plugin, "_config_box", None), "raw", None)
        if isinstance(raw, dict):
            out["config_count"] = len(raw)
            out["unknown_keys"] = sorted(set(raw) - schema_keys)[:60]
        return out

    def _diag_link(self, core: Any, rid: str) -> Dict[str, Any]:
        """联动插件对接：每一条都是当场读出来的，没有一个是写死的「已连接」。

        三个来源各自独立：
        1. 对方插件的目录与版本（读 data/plugins 下的 metadata.yaml / 包内 __version__）；
        2. 信号文件状态（core.signals.status()：fresh / stale / never_written / ...）；
        3. 契约能不能真的生成（当场调 link.build_contract，记耗时与异常原文）。
        """
        out: Dict[str, Any] = {
            "peer": self._peer_info(),
            "signals": {},
            "contract": {},
            "contract_enabled": None,
        }
        out["peer_installed"] = bool(out["peer"].get("installed"))
        if core is None:
            out["reason"] = "没有活实例：对接状态挂在角色上，先让 bot 收到一条消息"
            return out
        try:
            out["contract_enabled"] = bool(getattr(core.config, "contract_enabled", True))
        except Exception:
            pass
        signals = getattr(core, "signals", None)
        if signals is not None:
            try:
                st = signals.status()
                state = str(st.get("state") or "")
                out["signals"] = {
                    "state": state,
                    "state_text": LINK_STATE_TEXT.get(state, state),
                    "path": str(st.get("path") or ""),
                    "age_seconds": st.get("age"),
                }
            except Exception as exc:
                out["signals"] = {"error": f"{type(exc).__name__}: {exc}"}
            try:
                out["fresh"] = bool(signals.is_fresh())
            except Exception:
                pass
            for name in ("last_proactive_text", "ignored_streak", "open_items"):
                fn = getattr(signals, name, None)
                if not callable(fn):
                    continue
                try:
                    out[name] = fn(rid)
                except Exception:
                    pass
        try:
            from .link import build_contract

            started = time.perf_counter()
            contract = build_contract(core)
            elapsed = round((time.perf_counter() - started) * 1000, 2)
            body = contract.get("body") if isinstance(contract, dict) else None
            out["contract"] = {
                "ok": isinstance(contract, dict),
                "keys": len(contract) if isinstance(contract, dict) else 0,
                "ms": elapsed,
                "body_available": bool(body.get("available")) if isinstance(body, dict) else None,
                "fields_hash": str((contract or {}).get("fields_hash") or ""),
            }
        except Exception as exc:
            out["contract"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return out

    def _peer_info(self) -> Dict[str, Any]:
        """对方插件装没装、什么版本：真读 plugins 目录，不猜。

        AstrBot 的插件根就是本插件的父目录，所以同一个部署里对方一定在它旁边。
        """
        plugins_dir = self._plugin_dir.parent
        out: Dict[str, Any] = {"plugins_dir": str(plugins_dir), "installed": False}
        target = plugins_dir / "astrbot_plugin_proactive_social"
        out["dir"] = str(target)
        out["installed"] = target.is_dir()
        if not out["installed"]:
            return out
        for meta in ("metadata.yaml", "metadata.yml"):
            path = target / meta
            if not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except Exception as exc:
                out["error"] = f"{type(exc).__name__}: {exc}"
                break
            out["version"] = _yaml_scalar(text, "version")
            out["plugin_name"] = _yaml_scalar(text, "name")
            break
        init = target / "social" / "__init__.py"
        if init.is_file():
            try:
                text = init.read_text(encoding="utf-8", errors="replace")
                match = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', text)
                if match:
                    out["package_version"] = match.group(1)
            except Exception:
                pass
        return out
