"""群黑话学习（v5.1.0）。

参考 self_learning 的黑话挖掘与 novira 的专属词义学习，按本插件自己的数据目录
独立存放，不改 state.json，也不依赖外部插件：

1. 只在群聊里收集候选，统计出现次数与不同说话人；
2. 达到门槛后请模型判断是不是黑话、含义是什么；
3. 回复时只对当前消息里出现的词补一句解释，不把词库整段塞进提示词。
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Optional

from astrbot.api import logger as _logger

PURPOSE_JARGON = "黑话学习"

_URL_RE = re.compile(r"https?://\S+|@\S+|\[CQ:[^\]]+\]")
_CN_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,6}")
_EN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{1,15}")

# 常见词/语气词不进入候选。只挡明显不是黑话的，真正的判断交给模型。
_STOP = frozenset("""
今天 明天 昨天 现在 刚才 刚刚 时候 时间 什么 怎么 为什么 哪个 哪里 这个 那个 这些 那些 这里 那里
我们 你们 他们 她们 它们 大家 自己 别人 一个 一些 一下 一点 没有 不是 就是 还是 但是 因为 所以
如果 然后 而且 或者 可以 可能 应该 需要 知道 觉得 感觉 喜欢 讨厌 希望 想要 已经 正在 准备 开始
结束 真的 确实 其实 当然 不过 只是 还有 这样 那样 这么 那么 很多 好多 非常 特别 比较 有点
哈哈 哈哈哈 呵呵 嘿嘿 嗯嗯 好的 好吧 行吧 是的 对的 谢谢 感谢 对不起 没关系 没事 在吗 在不在
早上 中午 晚上 上午 下午 后天 前天 周末 上班 下班 上学 放学 吃饭 睡觉 起床 回家
""".split())
_STOP_CHARS = frozenset("的了呢吧啊吗哦嗯呀哈嘛啦呗么着过地得")
_EN_STOP = frozenset(
    "the and for you are this that with have not but can all http https com www".split()
)


def _clean(text: str) -> str:
    return _URL_RE.sub(" ", str(text or ""))


def extract_terms(text: str, limit: int = 24) -> list[str]:
    """从一条消息里取候选词。优先用 jieba（AstrBot 自带），没有就退回连续汉字段。"""
    body = _clean(text)
    if not body.strip():
        return []
    try:
        import jieba  # type: ignore

        words = list(jieba.cut(body))
    except Exception:
        words = _CN_RUN_RE.findall(body) + _EN_WORD_RE.findall(body)
    out: list[str] = []
    seen: set[str] = set()
    for raw in words:
        w = str(raw).strip()
        if len(w) < 2 or len(w) > 6 or w in seen:
            continue
        if w in _STOP or w.isdigit() or any(ch in _STOP_CHARS for ch in w):
            continue
        if re.fullmatch(r"[A-Za-z]+", w) and w.lower() in _EN_STOP:
            continue
        seen.add(w)
        out.append(w)
        if len(out) >= limit:
            break
    return out


def _parse_reply(raw: str) -> Optional[dict[str, Any]]:
    """从模型回复里取 JSON（允许 Markdown 代码块包裹）。"""
    text = str(raw or "").strip()
    if not text:
        return None
    if "```" in text:
        text = re.sub(r"```(?:json)?", "", text).replace("```", "")
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(value or "default"))[:60] or "default"


def _build_prompt(term: str, samples: list[str]) -> str:
    lines = "\n".join("- " + s[:120] for s in samples[:3])
    return (
        "你在帮一个群聊机器人学习群里的说法。下面这个词在群里反复出现，"
        "请判断它是不是黑话/俚语/圈内用语，并给出简短含义。\n"
        f"词：{term}\n"
        f"出现过的消息：\n{lines}\n"
        "只输出一个 JSON，不要解释："
        '{"is_slang": true/false, "meaning": "不超过60字的含义", "confidence": 0.0到1.0}'
        "。如果不是黑话或无法判断，is_slang 填 false，meaning 留空。"
    )


class JargonStore:
    """按角色保存群黑话词库与候选统计。"""

    def __init__(
        self,
        data_dir: Any,
        role_id: str,
        *,
        config_provider=None,
        gateway=None,
        spawn=None,
        logger=None,
        time_source=None,
    ):
        self._dir = Path(data_dir)
        self.role_id = str(role_id or "")
        self._config_provider = config_provider
        self._gateway = gateway
        self._spawn = spawn
        self._log = logger or _logger
        self._time = time_source or time.time
        self.path = self._dir / f"jargon_{_safe_name(self.role_id)}.json"
        self._data = self._load()
        self._busy = False

    # ---------- 配置 ----------
    def _cfg(self, name: str, default: Any) -> Any:
        try:
            cfg = self._config_provider() if self._config_provider else None
            return getattr(cfg, name, default) if cfg is not None else default
        except Exception:
            return default

    def enabled(self) -> bool:
        return bool(self._cfg("jargon_enabled", True))

    # ---------- 存储 ----------
    def _load(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                raw.setdefault("version", 1)
                raw.setdefault("terms", {})
                raw.setdefault("candidates", {})
                raw.setdefault("queued", [])
                raw.setdefault("rejected", [])
                raw.setdefault("daily", {"day": "", "count": 0})
                return raw
        except Exception:
            pass
        return {
            "version": 1,
            "terms": {},
            "candidates": {},
            "queued": [],
            "rejected": [],
            "daily": {"day": "", "count": 0},
        }

    def _save(self) -> None:
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self._data, ensure_ascii=False, indent=1), encoding="utf-8"
            )
            os.replace(tmp, self.path)
        except Exception as exc:
            self._log.debug(f"[humanoid_life] 黑话词库保存失败: {exc}")

    # ---------- 采集 ----------
    def observe(self, text: str, user_id: str = "", umo: str = "") -> None:
        if not self.enabled():
            return
        terms = extract_terms(text)
        if not terms:
            return
        now = self._time()
        candidates = self._data["candidates"]
        for term in terms:
            row = candidates.get(term)
            if not isinstance(row, dict):
                row = {"count": 0, "users": [], "samples": [], "last_seen": 0.0}
                candidates[term] = row
            row["count"] = int(row.get("count", 0) or 0) + 1
            row["last_seen"] = now
            users = row.get("users")
            if not isinstance(users, list):
                users = []
                row["users"] = users
            if user_id and str(user_id) not in users and len(users) < 50:
                users.append(str(user_id))
            samples = row.get("samples")
            if not isinstance(samples, list):
                samples = []
                row["samples"] = samples
            sample = str(text or "").strip()[:80]
            if sample and sample not in samples:
                samples.append(sample)
                if len(samples) > 3:
                    del samples[0]
        # 候选封顶：按最近出现保留 600 个
        if len(candidates) > 600:
            keep = sorted(
                candidates.items(),
                key=lambda kv: float(kv[1].get("last_seen", 0) or 0),
                reverse=True,
            )[:600]
            self._data["candidates"] = dict(keep)
        # 达门槛的进待释义队列
        min_occ = max(2, int(self._cfg("jargon_min_occurrences", 4) or 4))
        min_users = max(1, int(self._cfg("jargon_min_users", 2) or 2))
        terms_map = self._data["terms"]
        rejected = set(self._data.get("rejected") or [])
        queued = self._data.setdefault("queued", [])
        for term, row in list(candidates.items()):
            if term in terms_map or term in rejected or term in queued:
                continue
            if (
                int(row.get("count", 0) or 0) >= min_occ
                and len(row.get("users") or []) >= min_users
            ):
                queued.append(term)
        self._save()
        self._kick()

    def _kick(self) -> None:
        if self._busy or not self._data.get("queued"):
            return
        if self._gateway is None or self._spawn is None:
            return
        try:
            self._spawn(self._learn_loop(), "jargon_learn")
        except Exception as exc:
            self._log.debug(f"[humanoid_life] 黑话释义任务启动失败: {exc}")

    async def _learn_loop(self) -> None:
        if self._busy:
            return
        self._busy = True
        try:
            while self._data.get("queued"):
                limit = int(self._cfg("jargon_daily_limit", 6) or 0)
                today = time.strftime("%Y-%m-%d")
                daily = self._data.setdefault("daily", {"day": "", "count": 0})
                if daily.get("day") != today:
                    daily["day"] = today
                    daily["count"] = 0
                if limit > 0 and int(daily.get("count", 0) or 0) >= limit:
                    break
                term = self._data["queued"].pop(0)
                row = self._data["candidates"].get(term) or {}
                samples = [str(s) for s in (row.get("samples") or []) if str(s).strip()]
                if not samples:
                    self._data.setdefault("rejected", []).append(term)
                    self._data["candidates"].pop(term, None)
                    self._save()
                    continue
                result = await self._call(_build_prompt(term, samples))
                if result is None:
                    # 网络/模型失败：放回队列头部，等下次群消息再试
                    self._data["queued"].insert(0, term)
                    self._save()
                    break
                if result.get("is_slang") and str(result.get("meaning") or "").strip():
                    meaning = str(result.get("meaning") or "").strip()[:120]
                    self._data["terms"][term] = {
                        "term": term,
                        "meaning": meaning,
                        "status": "active",
                        "count": int(row.get("count", 0) or 0),
                        "users": len(row.get("users") or []),
                        "samples": samples,
                        "updated_at": self._time(),
                        "source": "llm",
                    }
                    self._data["candidates"].pop(term, None)
                    self._data["rejected"] = [
                        x for x in self._data.get("rejected", []) if x != term
                    ]
                else:
                    self._data["rejected"] = list(
                        self._data.get("rejected", [])
                    ) + [term]
                    self._data["candidates"].pop(term, None)
                daily["count"] = int(daily.get("count", 0) or 0) + 1
                self._save()
        finally:
            self._busy = False

    async def _call(self, prompt: str) -> Optional[dict[str, Any]]:
        cfg = self._cfg
        try:
            result = await self._gateway.generate(
                prompt=prompt,
                chain=self._chain(),
                allow_global=bool(cfg("jargon_allow_global_fallback", True)),
                timeout=float(cfg("jargon_llm_timeout_seconds", 30) or 30),
                attempts_per_provider=1,
                retry_interval=1.0,
                purpose=PURPOSE_JARGON,
                role_label=self.role_id,
            )
        except Exception as exc:
            self._log.debug(f"[humanoid_life] 黑话释义调用失败: {exc}")
            return None
        if str(getattr(result, "outcome", "") or "") != "ok":
            return None
        return _parse_reply(str(getattr(result, "text", "") or ""))

    def _chain(self) -> tuple[tuple[str, str], ...]:
        cfg = self._cfg
        chain: list[tuple[str, str]] = []
        seen: set[str] = set()
        for label, key in (
            ("黑话模型", "jargon_provider_name"),
            ("黑话备用", "jargon_fallback_provider_name"),
        ):
            pid = str(cfg(key, "") or "")
            if pid and pid not in seen:
                seen.add(pid)
                chain.append((label, pid))
        if chain:
            return tuple(chain)
        # 没单独配就跟随日程模型链
        for label, key in (
            ("首选模型", "schedule_provider_name"),
            ("备用模型", "schedule_fallback_provider_name"),
        ):
            pid = str(cfg(key, "") or "")
            if pid and pid not in seen:
                seen.add(pid)
                chain.append((label, pid))
        return tuple(chain)

    # ---------- 注入与查询 ----------
    def inject_block(self, text: str) -> str:
        if not self.enabled():
            return ""
        body = str(text or "")
        if not body:
            return ""
        matched: list[tuple[int, str, str]] = []
        for term, row in (self._data.get("terms") or {}).items():
            if not isinstance(row, dict) or row.get("status") != "active":
                continue
            if term and term in body:
                matched.append((len(term), term, str(row.get("meaning") or "").strip()))
        if not matched:
            return ""
        matched.sort(reverse=True)
        max_items = max(1, int(self._cfg("jargon_max_inject", 3) or 3))
        lines: list[str] = []
        used = 0
        for _, term, meaning in matched:
            if len(lines) >= max_items:
                break
            line = f"群里的「{term}」是指：{meaning[:80]}"
            if used + len(line) > 320:
                break
            lines.append(line)
            used += len(line)
        if not lines:
            return ""
        return "群里有些说法你大概听得懂，别解释：" + "；".join(lines) + "。"

    def terms_list(self, limit: int = 30) -> list[dict[str, Any]]:
        rows = [r for r in (self._data.get("terms") or {}).values() if isinstance(r, dict)]
        rows.sort(key=lambda r: float(r.get("updated_at", 0) or 0), reverse=True)
        return rows[: max(1, limit)]

    def pending_count(self) -> int:
        return len(self._data.get("queued") or [])

    def add(self, term: str, meaning: str) -> bool:
        term = str(term or "").strip()[:32]
        meaning = str(meaning or "").strip()[:120]
        if not term or not meaning:
            return False
        self._data["terms"][term] = {
            "term": term,
            "meaning": meaning,
            "status": "active",
            "count": 0,
            "users": 0,
            "samples": [],
            "updated_at": self._time(),
            "source": "manual",
        }
        self._data["rejected"] = [
            x for x in self._data.get("rejected", []) if x != term
        ]
        self._data["candidates"].pop(term, None)
        self._data["queued"] = [x for x in self._data.get("queued", []) if x != term]
        self._save()
        return True

    def update_term(
        self, term: str, meaning: str, *, new_term: Optional[str] = None
    ) -> bool:
        """改已有词条的含义或词本身；词已存在或内容为空时返回 False。"""
        old = str(term or "").strip()
        terms = self._data.setdefault("terms", {})
        row = terms.get(old)
        if not isinstance(row, dict):
            return False
        new = str(new_term if new_term is not None else old).strip()[:32]
        body = str(meaning if meaning is not None else row.get("meaning", "")).strip()[:120]
        if not new or not body:
            return False
        if new != old and new in terms:
            return False
        updated = dict(row)
        updated["term"] = new
        updated["meaning"] = body
        updated["updated_at"] = self._time()
        updated["source"] = "manual"
        if new != old:
            terms.pop(old, None)
            self._data["queued"] = [
                x for x in self._data.get("queued", []) if x not in (old, new)
            ]
            self._data["candidates"].pop(new, None)
            self._data["rejected"] = [
                x for x in self._data.get("rejected", []) if x != new
            ]
        terms[new] = updated
        self._save()
        return True

    def queued_details(self, limit: int = 50) -> list[dict[str, Any]]:
        """待释义队列（带出现次数/说话人数/样例），给面板展示。"""
        out: list[dict[str, Any]] = []
        candidates = self._data.get("candidates") or {}
        for term in (self._data.get("queued") or [])[: max(1, int(limit))]:
            row = candidates.get(term) if isinstance(candidates, dict) else None
            row = row if isinstance(row, dict) else {}
            out.append(
                {
                    "term": str(term),
                    "count": int(row.get("count", 0) or 0),
                    "users": len(row.get("users") or []),
                    "samples": [str(x) for x in (row.get("samples") or [])[:3]],
                }
            )
        return out

    def top_candidates(self, limit: int = 20) -> list[dict[str, Any]]:
        """还没进队列的观察中候选（按出现次数），只读展示。"""
        terms = set((self._data.get("terms") or {}).keys())
        queued = set(self._data.get("queued") or [])
        rejected = set(self._data.get("rejected") or [])
        rows: list[dict[str, Any]] = []
        for term, row in (self._data.get("candidates") or {}).items():
            if term in terms or term in queued or term in rejected or not isinstance(row, dict):
                continue
            rows.append(
                {
                    "term": str(term),
                    "count": int(row.get("count", 0) or 0),
                    "users": len(row.get("users") or []),
                }
            )
        rows.sort(key=lambda r: (-r["count"], r["term"]))
        return rows[: max(1, int(limit))]

    def remove(self, term: str) -> bool:
        term = str(term or "").strip()
        removed = False
        if term in (self._data.get("terms") or {}):
            self._data["terms"].pop(term, None)
            removed = True
        if term in (self._data.get("candidates") or {}):
            self._data["candidates"].pop(term, None)
            removed = True
        if term in (self._data.get("queued") or []):
            self._data["queued"] = [x for x in self._data["queued"] if x != term]
            removed = True
        if term in (self._data.get("rejected") or []):
            self._data["rejected"] = [x for x in self._data["rejected"] if x != term]
            removed = True
        if removed:
            self._save()
        return removed

    def summary(self) -> dict[str, int]:
        return {
            "active": len(
                [
                    r
                    for r in (self._data.get("terms") or {}).values()
                    if isinstance(r, dict) and r.get("status") == "active"
                ]
            ),
            "queued": len(self._data.get("queued") or []),
            "candidates": len(self._data.get("candidates") or {}),
        }
