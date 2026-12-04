"""经历（LifeExperience）：确实发生过的事，追加写、不进 state.json。

存储：experience.<sha256(role_id)[:24]>.jsonl（与 psyche 同目录），一行一条。
为什么不塞 state.json：经历是只增的流水，塞进状态会让 2MB 的状态文件每次落盘都
重写全部历史；追加写只加一行，且不会被人格桶收拢改写。

五类必须分开（报告验收 7）：
- actual       真的发生了（有对话/动作做依据）
- attempt      她试过，但结果还没定
- failure      试过、没成
- observation  她观察到的（别人的事，不是她的经历）
- change       她自己身上的变化（换了做法、想法变了）
另有 planned / hypothesis / generated 三种「不是经历」的标注，只能用于「她打算 /
她猜 / 生成的设定」，绝不会被反思当成发生过的事（SelfWriter 会过滤掉）。

隐私：每条都带 who（哪个用户）与 private 标记；读取时按 who 过滤，
让 A 的私事永远进不到 B 的上下文（验收 2）。
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

LOG_PREFIX_EXP = "[experience]"

KIND_ACTUAL = "actual"
KIND_ATTEMPT = "attempt"
KIND_FAILURE = "failure"
KIND_OBSERVATION = "observation"
KIND_CHANGE = "change"
KINDS_REAL: Sequence[str] = (
    KIND_ACTUAL, KIND_ATTEMPT, KIND_FAILURE, KIND_OBSERVATION, KIND_CHANGE,
)

# 不是经历，只是标注：反思不能用它们当「发生过」的证据
KIND_PLANNED = "planned"
KIND_HYPOTHESIS = "hypothesis"
KIND_GENERATED = "generated"
KINDS_UNREAL: Sequence[str] = (KIND_PLANNED, KIND_HYPOTHESIS, KIND_GENERATED)
KINDS: Sequence[str] = KINDS_REAL + KINDS_UNREAL

DEFAULT_MAX_LINES = 4000
DEFAULT_KEEP_LINES = 2000

# 来源
SRC_CHAT = "chat"
SRC_DECISION = "decision"
SRC_ACTION = "action"
SRC_MANUAL = "manual"


def _now_or(now: Optional[float]) -> float:
    try:
        return float(now) if now is not None else time.time()
    except (TypeError, ValueError):
        return time.time()


def _text(value: Any, limit: int = 160) -> str:
    s = " ".join(str(value or "").split())
    if len(s) > limit:
        s = s[: max(1, limit - 1)] + "…"
    return s


def owner_tag(role_id: str) -> str:
    return hashlib.sha256(str(role_id or "").encode("utf-8")).hexdigest()[:24]


class ExperienceStore:
    """角色级经历流水（按角色一个文件，跨用户共享文件但按 who 过滤）。"""

    def __init__(self, data_dir: Any, role_id: str, *,
                 config_provider: Optional[Callable[[], Any]] = None,
                 logger: Any = None,
                 time_source: Optional[Callable[[], float]] = None):
        self._dir = str(data_dir or ".")
        self.role_id = str(role_id or "")
        self._config_provider = config_provider
        self.log = logger
        self._time = time_source or time.time
        self._tag = owner_tag(self.role_id)
        self.path = os.path.join(self._dir, f"experience.{self._tag}.jsonl")

    # ── 配置 ──
    def _cfg(self, name: str, default: Any) -> Any:
        provider = self._config_provider
        if provider is None:
            return default
        try:
            cfg = provider() if callable(provider) else provider
        except Exception:
            return default
        if cfg is None:
            return default
        if isinstance(cfg, dict):
            return cfg.get(name, default)
        return getattr(cfg, name, default)

    # ── 写 ──
    def add(self, kind: str, what: str, *, who: str = "", source: str = SRC_CHAT,
            refs: Optional[Sequence[str]] = None, private: bool = True,
            when: Optional[float] = None, when_text: str = "",
            detail: str = "") -> Optional[Dict[str, Any]]:
        kind = str(kind or KIND_ACTUAL)
        if kind not in KINDS:
            kind = KIND_ACTUAL
        what = _text(what, 160)
        if not what:
            return None
        now = _now_or(when)
        record = {
            "id": hashlib.sha256(
                f"{self._tag}|{now}|{kind}|{what}".encode("utf-8")
            ).hexdigest()[:12],
            "at": float(now),
            "when_text": _text(when_text, 24) or time.strftime("%m-%d %H:%M", time.localtime(now)),
            "kind": kind,
            "what": what,
            "detail": _text(detail, 200),
            "who": str(who or "")[:64],
            "role_id": self.role_id,
            "source": str(source or SRC_CHAT)[:16],
            "refs": [r for r in (refs or []) if _text(r, 80)][:8],
            "private": bool(private),
            "real": kind in KINDS_REAL,
        }
        try:
            os.makedirs(self._dir, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as exc:
            if self.log:
                self.log.warning(f"{LOG_PREFIX_EXP} 追加失败：{exc}")
            return None
        self._maybe_compact()
        return record

    # ── 读 ──
    def read(self, *, limit: int = 20, kinds: Optional[Iterable[str]] = None,
             who: Optional[str] = None, include_private: bool = False,
             since: Optional[float] = None, exclude_who: Optional[str] = None,
             real_only: bool = False) -> List[Dict[str, Any]]:
        """按时间倒序返回最近若干条。

        who 给了就只返回「这个人的」+ 不标记 private 的公共记录；
        exclude_who 用来防串人（A 的私事不进给 B 的上下文）。
        """
        items = self._tail(limit=0)
        want_kinds = set(kinds) if kinds else None
        out: List[Dict[str, Any]] = []
        for rec in reversed(items):
            if not isinstance(rec, dict):
                continue
            kind = str(rec.get("kind") or "")
            if want_kinds is not None and kind not in want_kinds:
                continue
            if real_only and kind in KINDS_UNREAL:
                continue
            if since is not None and float(rec.get("at") or 0.0) < float(since):
                continue
            rec_who = str(rec.get("who") or "")
            if exclude_who and rec_who and rec_who == str(exclude_who):
                continue
            if who is not None:
                if rec_who and rec_who != str(who) and bool(rec.get("private", True)):
                    continue
                if not rec_who and bool(rec.get("private", True)) and not include_private:
                    continue
            out.append(rec)
            if len(out) >= max(1, int(limit)):
                break
        return out

    def recent(self, limit: int = 8, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.read(limit=limit, **kwargs)

    def count(self) -> int:
        return len(self._tail(limit=0))

    def _tail(self, limit: int = 0) -> List[Dict[str, Any]]:
        if not os.path.exists(self.path):
            return []
        rows: List[Dict[str, Any]] = []
        try:
            with open(self.path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except (ValueError, TypeError):
                        continue
                    if isinstance(rec, dict):
                        rows.append(rec)
        except OSError:
            return []
        if limit and limit > 0:
            return rows[-int(limit):]
        return rows

    # ── 压缩：只保留最近 N 行，原子替换 ──
    def _maybe_compact(self) -> None:
        max_lines = int(self._cfg("experience_max_lines", DEFAULT_MAX_LINES) or DEFAULT_MAX_LINES)
        if max_lines <= 0:
            return
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return
        if size < 32 * 1024:
            return
        rows = self._tail(limit=0)
        if len(rows) <= max_lines:
            return
        keep = rows[-int(self._cfg("experience_keep_lines", DEFAULT_KEEP_LINES) or DEFAULT_KEEP_LINES):]
        tmp_path = ""
        try:
            fd, tmp_path = tempfile.mkstemp(dir=self._dir, prefix=".exp-", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                for rec in keep:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            os.replace(tmp_path, self.path)
        except OSError as exc:
            if self.log:
                self.log.warning(f"{LOG_PREFIX_EXP} 压缩失败：{exc}")
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    # ── 面板 ──
    def panel_lines(self, *, limit: int = 12, who: Optional[str] = None) -> List[str]:
        rows = self.read(limit=limit, who=who)
        if not rows:
            return ["还没有记录到经历。"]
        label = {
            KIND_ACTUAL: "真的发生", KIND_ATTEMPT: "试过", KIND_FAILURE: "没成",
            KIND_OBSERVATION: "看到", KIND_CHANGE: "变化",
            KIND_PLANNED: "只是打算", KIND_HYPOTHESIS: "只是猜测",
            KIND_GENERATED: "生成设定",
        }
        lines: List[str] = []
        for rec in rows:
            kind = str(rec.get("kind") or "")
            lines.append(
                f"[{rec.get('id')}] {rec.get('when_text')}｜{label.get(kind, kind)}｜"
                f"{rec.get('what')}"
            )
        return lines


__all__ = [
    "KIND_ACTUAL", "KIND_ATTEMPT", "KIND_FAILURE", "KIND_OBSERVATION", "KIND_CHANGE",
    "KIND_PLANNED", "KIND_HYPOTHESIS", "KIND_GENERATED", "KINDS", "KINDS_REAL",
    "KINDS_UNREAL", "SRC_CHAT", "SRC_DECISION", "SRC_ACTION", "SRC_MANUAL",
    "ExperienceStore", "owner_tag",
]
