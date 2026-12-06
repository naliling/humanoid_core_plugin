"""启动自检：旧 BOT 角色桶在被路由到人格之后是否还留着读不到的数据。

v6 起，角色一旦绑定人格，`RoleScope._users()` 一律读
`persona_relations[<persona>]["users"]`（humanoid/role_scope.py:218-247），
`roles[<bot id>]` 里的 `users` 与 `self.basics` 从此没有任何读取路径会碰。
迁移（`role_scope.bind_persona`）把用户搬进人格桶，但旧桶本身留在 state.json：
只要有一个用户条目或一条旧身份没搬走，文件里就会出现「角色叫 A、别名却指向 B」
这种自相矛盾的记录——排查时极易被当成数据串了或丢了。

这里只做**只读**自检：命中就打一条警告，不删除、不改写、不标脏。旧桶是否还有用
属于用户对历史数据的所有权，插件不替他决定；但静默不报会让人以为出了故障。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

PERSONA_PREFIX = "persona-id:"


def is_persona_key(value: Any) -> bool:
    """是否为稳定人格键（`persona-id:<id>`）；空 id 不算。"""
    return (
        isinstance(value, str)
        and value.startswith(PERSONA_PREFIX)
        and len(value) > len(PERSONA_PREFIX)
    )


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _alias_targets(state: Mapping[str, Any], role_id: str) -> tuple[str, ...]:
    """这个旧 BOT 键在别名表里被指向的人格键（已过滤非人格值、自身与重复）。"""
    raw = _mapping(state.get("persona_role_aliases")).get(role_id)
    values: Iterable[Any] = raw if isinstance(raw, (list, tuple, set)) else (raw,)
    targets: list[str] = []
    for value in values:
        target = str(value or "").strip()
        if is_persona_key(target) and target != role_id and target not in targets:
            targets.append(target)
    return tuple(targets)


def _legacy_name(role: Mapping[str, Any]) -> str:
    """旧桶自己的身份名（`self.basics.name`）；没有就不编造。"""
    basics = _mapping(_mapping(role.get("self")).get("basics"))
    return str(basics.get("name") or "").strip()


def _user_count(role: Mapping[str, Any]) -> int:
    users = role.get("users")
    return len(users) if isinstance(users, Mapping) else 0


def persona_display(state: Mapping[str, Any], persona: str) -> str:
    """人格键的可读写法：有标签就「标签（persona-id:…）」，没有就只用键。"""
    label = str(_mapping(state.get("persona_core_labels")).get(persona) or "").strip()
    return f"{label}（{persona}）" if label else persona


@dataclass(frozen=True)
class LegacyBucketFinding:
    """一条「旧桶还有残留、且已被别名指向某个人格」的记录。"""

    role_id: str
    users: int
    legacy_name: str
    personas: tuple[str, ...]

    def describe(self, state: Mapping[str, Any]) -> str:
        detail: list[str] = []
        if self.legacy_name:
            detail.append(f"旧身份「{self.legacy_name}」")
        if self.users:
            detail.append(f"{self.users} 个用户条目")
        targets = "、".join(persona_display(state, p) for p in self.personas)
        return (
            f"旧角色桶残留：{self.role_id}（{('，'.join(detail)) or '空壳'}）"
            f"已被别名表指向{targets}；现行读取只走人格桶，这些残留不会被采信。"
            "插件不自动删除，确认无用可手动清理。"
        )


def audit_legacy_role_buckets(state: Any) -> list[LegacyBucketFinding]:
    """找出「非人格键的旧桶 + 已有别名指向人格 + 仍有用户或旧身份」的角色。

    只报有别名指向的桶：没有被别名指向的 BOT 桶（单 bot、未接人格的部署）仍是它
    自己的读取路径，里面的用户不是残留，报出来就是噪音。
    """
    top = _mapping(state)
    roles = _mapping(top.get("roles"))
    findings: list[LegacyBucketFinding] = []
    for raw_id, raw_role in roles.items():
        role_id = str(raw_id or "").strip()
        if not role_id or is_persona_key(role_id) or not isinstance(raw_role, Mapping):
            continue
        personas = _alias_targets(top, role_id)
        if not personas:
            continue
        users = _user_count(raw_role)
        name = _legacy_name(raw_role)
        if users == 0 and not name:
            continue
        findings.append(
            LegacyBucketFinding(
                role_id=role_id,
                users=users,
                legacy_name=name,
                personas=personas,
            )
        )
    findings.sort(key=lambda item: item.role_id)
    return findings


def log_legacy_role_buckets(
    state: Any,
    log: Callable[[str], Any] | None = None,
    prefix: str = "",
) -> list[LegacyBucketFinding]:
    """启动时调用一次：逐条把残留警告交给 log，返回命中的记录。

    自检本身出错绝不能让插件起不来：异常一律吞掉并返回空列表。log 抛异常也只跳过
    这一条，不影响其余条目与启动流程。
    """
    try:
        findings = audit_legacy_role_buckets(state)
    except Exception:
        return []
    for finding in findings:
        try:
            message = finding.describe(_mapping(state))
            if prefix:
                message = f"{prefix}{message}"
            if log is not None:
                log(message)
        except Exception:
            continue
    return findings


__all__ = [
    "LegacyBucketFinding",
    "PERSONA_PREFIX",
    "audit_legacy_role_buckets",
    "is_persona_key",
    "log_legacy_role_buckets",
    "persona_display",
]
