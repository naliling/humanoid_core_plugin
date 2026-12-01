"""角色管理器：管理所有 AI/机器人 的独立 Core 实例。"""

from __future__ import annotations

import asyncio
import copy
import time
from typing import Any

from .core_instance import HumanoidCoreInstance
from .persona import persona_relation_identity
from .state import StateStore

LOG_PREFIX = "[humanoid_core]"

#: 启动失败后隔多久再试一次。太短会在「日程服务还没就绪」时反复重建循环，
#: 太长则一个偶发失败要等一整个间隔。
RETRY_SECONDS = 30.0

#: 巡检间隔：多久查一次「该起的角色没起」「循环死了没」。
#: 取和 RETRY_SECONDS 一样的值，让失败重试最迟半分钟一次。
SUPERVISE_SECONDS = 30.0


class RoleManager:
    """管理所有角色实例。"""

    def __init__(
        self,
        state_store: StateStore,
        config_provider,
        logger: Any,
        resolver,
        gateway,
        fetch_json=None,
        data_root=None,
        persona_source=None,
    ):
        self._state_store = state_store
        self._config_provider = config_provider
        self._log = logger
        self._resolver = resolver
        self._gateway = gateway
        self._fetch_json = fetch_json
        self._data_root = data_root
        self._persona_source = persona_source
        self._instances: dict[str, HumanoidCoreInstance] = {}
        self._stop_event = asyncio.Event()
        self._started = False
        self._start_tasks: set[asyncio.Task] = set()
        # 启动失败的实例留在 _instances 里（消息还得能用它读状态），但后台循环没跑：
        # 这里记下失败时刻，下一次 get_or_create 在退避期后重试 start()。
        self._failed_at: dict[str, float] = {}
        # 巡检协程：进程活着、插件也活着，但角色循环悄悄死掉时，只有它能兜住。
        self._supervisor: asyncio.Task | None = None

    def _new_instance(self, role_id: str) -> HumanoidCoreInstance:
        """建一个角色实例并放进缓存（**不启动**）。"""
        instance = HumanoidCoreInstance(
            role_id=role_id,
            state_store=self._state_store,
            config_provider=self._config_provider,
            logger=self._log,
            stop_event=self._stop_event,
            resolver=self._resolver,
            gateway=self._gateway,
            fetch_json=self._fetch_json,
            data_root=self._data_root,
            persona_source=self._persona_source,
        )
        self._instances[role_id] = instance
        if str(role_id).startswith("persona-id:"):
            _, _, labels = self._persona_maps()
            label = str(labels.get(str(role_id)) or role_id)
            self._log.info(f"{LOG_PREFIX} 创建人格实例: {role_id}（人格：{label}）")
        else:
            self._log.info(f"{LOG_PREFIX} 创建非规范角色实例: {role_id}")
        return instance

    def _known_role_ids(self) -> list[str]:
        """状态里出现过的角色 id（冷启动预热用）。"""
        try:
            roles = (self._state_store.data or {}).get("roles") or {}
        except Exception:
            return []
        ids: list[str] = []
        for rid in roles:
            rid = str(rid or "")
            if rid and rid not in ids:
                ids.append(rid)
        return ids

    def _preset_role_ids(self) -> list[str]:
        """面板里预置的角色 id（issue #11 第 4 条）。

        别的机器上的 bot 号不会往我们这里发消息，`_known_role_ids()` 永远扫不到它；
        面板填了预置号就在这里补上，插件加载时照样给她建实例、起后台循环。
        语义只到「多一份身份档案」——本插件管不到那台机器。
        """
        try:
            cfg = self._config_provider()
        except Exception:  # noqa: BLE001 - 读配置失败不该拖垮预热
            return []
        try:
            raw = cfg.preset_role_id_list()
        except Exception:  # noqa: BLE001 - 旧配置里没有这个访问器就当没配
            return []
        ids: list[str] = []
        for rid in raw:
            rid = str(rid or "").strip()
            if rid and rid not in ids:
                ids.append(rid)
        return ids

    def _persona_maps(self) -> tuple[dict, dict, dict]:
        data = self._state_store.data or {}
        keys = ("persona_core_roles", "persona_role_aliases", "persona_core_labels")
        maps = []
        changed = False
        for key in keys:
            value = data.get(key)
            if not isinstance(value, dict):
                value = {}
                data[key] = value
                changed = True
            maps.append(value)
        if changed:
            self._state_store.mark_dirty()
        return maps[0], maps[1], maps[2]

    @staticmethod
    def _identity_list(value: Any) -> list[str]:
        values = value if isinstance(value, (list, tuple, set)) else [value]
        return list(dict.fromkeys(str(item).strip() for item in values if str(item or "").strip()))

    def persona_alias_ids(self) -> list[str]:
        _, aliases, _ = self._persona_maps()
        return [str(role_id) for role_id in aliases if str(role_id or "").strip()]

    def resolve_role_alias(self, role_id: str) -> str | None:
        role_id = str(role_id or "")
        core_roles, aliases, _ = self._persona_maps()
        if role_id not in aliases:
            return role_id
        identities = self._identity_list(aliases.get(role_id))
        if len(identities) != 1:
            return None
        core_id = core_roles.get(identities[0])
        return str(core_id) if core_id else None

    def persona_route_info(self, role_id: str) -> dict[str, Any]:
        core_roles, aliases, labels = self._persona_maps()
        role_id = str(role_id or "")
        identities = self._identity_list(aliases.get(role_id))
        if not identities:
            identities = [
                identity for identity, core_id in core_roles.items()
                if str(core_id or "") == role_id
            ]
        if not identities:
            return {}
        if len(identities) != 1:
            return {"ambiguous": True, "identities": identities}
        identity = identities[0]
        return {
            "ambiguous": False,
            "identity": identity,
            "instance_id": str(core_roles.get(identity) or ""),
            "name": str(labels.get(identity) or ""),
        }

    @staticmethod
    def _canonical_identity(identity: Any) -> str:
        value = str(identity or "").strip()
        if not value:
            return ""
        return value if value.startswith("persona-id:") else f"persona-id:{value}"

    def get_or_create_for_persona(
        self, role_id: str, identity: str, name: str = ""
    ) -> HumanoidCoreInstance:
        role_id = str(role_id or "")
        identity = self._canonical_identity(identity)
        if not identity:
            raise ValueError("persona identity is required to create a Core instance")
        core_roles, aliases, labels = self._persona_maps()
        changed = core_roles.get(identity) != identity
        core_roles[identity] = identity
        if role_id and role_id != identity:
            current = self._identity_list(aliases.get(role_id))
            if identity not in current:
                current.append(identity)
                aliases[role_id] = current
                changed = True
        if name and labels.get(identity) != name:
            labels[identity] = name
            changed = True
        if changed:
            self._state_store.mark_dirty()
        return self.get_or_create(identity)

    def persona_legacy_role_owners(self, identity: str) -> dict[str, tuple[str, str]]:
        identity = self._canonical_identity(identity)
        core_roles, aliases, labels = self._persona_maps()
        roles = (self._state_store.data or {}).get("roles") or {}
        name = str(labels.get(identity) or "")
        result: dict[str, tuple[str, str]] = {}
        for alias, raw_identities in aliases.items():
            owners = self._identity_list(raw_identities)
            if alias != core_roles.get(identity) and alias in roles and owners == [identity]:
                result[str(alias)] = (identity, name)
        return result

    @staticmethod
    def _merge_missing_fields(target: dict[str, Any], source: dict[str, Any], prefix: str = "") -> list[str]:
        conflicts: list[str] = []
        for key, value in list(source.items()):
            path = f"{prefix}.{key}" if prefix else str(key)
            if key not in target:
                target[key] = copy.deepcopy(value)
                del source[key]
            elif isinstance(target[key], dict) and isinstance(value, dict):
                conflicts.extend(RoleManager._merge_missing_fields(target[key], value, path))
                if not value:
                    source.pop(key, None)
            elif target[key] == value:
                source.pop(key, None)
            else:
                conflicts.append(path)
        return conflicts

    def finalize_persona_legacy(self, identity: str) -> None:
        identity = self._canonical_identity(identity)
        if not identity:
            return
        state = self._state_store.data or {}
        roles = state.get("roles") or {}
        migrations = state.get("persona_core_migrations") or {}
        core_roles, _, _ = self._persona_maps()
        target_id = str(core_roles.get(identity) or identity)
        target_bucket = roles.get(target_id)
        if not isinstance(target_bucket, dict):
            return
        target_self = target_bucket.setdefault("self", {})
        if not isinstance(target_self, dict):
            target_bucket["self"] = target_self = {}
        changed = False
        for source_id in self.persona_legacy_role_owners(identity):
            source_bucket = roles.get(source_id)
            if not isinstance(source_bucket, dict):
                continue
            source_self = source_bucket.setdefault("self", {})
            if not isinstance(source_self, dict):
                source_bucket["self"] = source_self = {}
            conflicts = self._merge_missing_fields(target_self, source_self)
            source_users = source_bucket.get("users")
            users_pending = bool(source_users) if isinstance(source_users, dict) else bool(source_users)
            extras = [key for key in source_bucket if key not in ("self", "users")]
            if not source_self and not users_pending and not extras:
                roles.pop(source_id, None)
                migrations.pop(source_id, None)
                changed = True
                continue
            marker = {"target": target_id, "conflicts": sorted(set(conflicts)), "users_pending": users_pending, "extra_fields": extras}
            if migrations.get(source_id) != marker:
                migrations[source_id] = marker
                changed = True
        if changed:
            state["persona_core_migrations"] = migrations
            self._state_store.mark_dirty()

    def legacy_role_inventory(self) -> list[dict[str, Any]]:
        state = self._state_store.data or {}
        roles = state.get("roles") or {}
        migrations = state.get("persona_core_migrations") or {}
        core_roles, aliases, _ = self._persona_maps()
        canonical_ids = {str(value) for value in core_roles.values() if value}
        rows = []
        for role_id, bucket in roles.items():
            role_id = str(role_id)
            if role_id in canonical_ids:
                continue
            bucket = bucket if isinstance(bucket, dict) else {}
            self_data = bucket.get("self") if isinstance(bucket.get("self"), dict) else {}
            users = bucket.get("users") if isinstance(bucket.get("users"), dict) else {}
            marker = migrations.get(role_id) if isinstance(migrations.get(role_id), dict) else {}
            rows.append({"role_id": role_id, "last_umo": str(self_data.get("last_umo") or ""), "self_fields": sorted(k for k in self_data if k != "last_umo"), "user_count": len(users), "personas": self._identity_list(aliases.get(role_id)), "conflicts": list(marker.get("conflicts") or []), "users_pending": bool(marker.get("users_pending", bool(users))), "extra_fields": list(marker.get("extra_fields") or [])})
        return sorted(rows, key=lambda row: row["role_id"])

    async def _deduplicate_persona_warmup(self, role_ids: list[str]) -> list[str]:
        source = self._persona_source
        core_roles, aliases, labels = self._persona_maps()
        selected = [str(core) for identity, core in core_roles.items() if self._canonical_identity(identity) == str(core)]
        if source is None:
            return list(dict.fromkeys(selected))
        roles = (self._state_store.data or {}).get("roles") or {}
        groups: dict[str, list[tuple[str, str, Any]]] = {}
        for role_id in role_ids:
            role_id = str(role_id or "")
            role_data = roles.get(role_id)
            self_data = role_data.get("self") if isinstance(role_data, dict) else None
            umo = str(self_data.get("last_umo") or "").strip() if isinstance(self_data, dict) else ""
            if not umo:
                continue
            try:
                persona = await source.persona_for_umo(umo)
            except Exception:
                persona = None
            identity = self._canonical_identity(persona_relation_identity(persona))
            if not identity:
                self._log.info(f"{LOG_PREFIX} 跳过未解析人格的旧角色桶预热: {role_id}")
                continue
            groups.setdefault(identity, []).append((role_id, umo, persona))
        changed = False
        for identity, members in groups.items():
            core_roles[identity] = identity
            name = str(getattr(members[0][2], "name", "") or labels.get(identity) or "")
            if name and labels.get(identity) != name:
                labels[identity] = name
                changed = True
            for alias, _umo, _persona in members:
                current = self._identity_list(aliases.get(alias))
                if identity not in current:
                    current.append(identity)
                    aliases[alias] = current
                    changed = True
            canonical_umo = members[0][1]
            source.restore(identity, canonical_umo)
            warm = getattr(source, "persona_for_event", None)
            if callable(warm):
                try:
                    await warm(identity, canonical_umo)
                except Exception as exc:
                    self._log.debug(f"{LOG_PREFIX} 人格实例预热失败 {identity}: {exc!r}")
            selected.append(identity)
        if changed:
            self._state_store.mark_dirty()
        return list(dict.fromkeys(selected))

    def get_or_create(self, role_id: str) -> HumanoidCoreInstance:
        if role_id not in self._instances:
            self._new_instance(role_id)
            # AstrBot 启动插件时可能尚未出现任何消息，因此 start() 运行时
            # 实例列表为空。后续首次收到消息创建角色后，也必须启动该角色的
            # 日程/过程/天气/社交后台循环，否则这些功能会“看起来存在但不运行”。
            if self._started:
                self._try_start(role_id)
        elif role_id in self._failed_at:
            # 上一次启动失败了：实例还在缓存里（消息仍能读到她的状态），但后台循环
            # 一个都没跑。退避期过后重试——**不清实例**，调用方不需要处理 None。
            # 原来这里什么都不做：失败一次之后这个角色永远不再尝试启动，
            # 日程/身体/过程循环直到插件重载都不会跑，日志里也只有一条 warning。
            if time.monotonic() - self._failed_at[role_id] >= RETRY_SECONDS:
                del self._failed_at[role_id]
                self._try_start(role_id)
        return self._instances[role_id]

    def get_existing(self, role_id: str) -> HumanoidCoreInstance | None:
        return self._instances.get(str(role_id or ""))

    def _try_start(self, role_id: str) -> None:
        """起一个角色的启动任务（失败会被记进 _failed_at，等下次重试）。"""
        instance = self._instances.get(role_id)
        if instance is None:  # pragma: no cover - 只在 stop() 与 get_or_create 交错时发生
            return
        task = asyncio.create_task(
            instance.start(),
            name=f"humanoid-role-start-{role_id}",
        )
        self._start_tasks.add(task)
        task.add_done_callback(lambda done, rid=role_id: self._on_start_task_done(done, rid))

    def failed_roles(self) -> dict[str, float]:
        """启动失败、正在等重试的角色（诊断页用）：{role_id: 失败时刻(monotonic)}。"""
        return dict(self._failed_at)

    def _on_start_task_done(self, task: asyncio.Task, role_id: str | None = None) -> None:
        """启动任务退出时读一次结局。

        原来只挂 `self._start_tasks.discard`：`instance.start()` 抛出的任何异常都没人
        取用，于是「新角色起来了」和「根本起不来」在日志里长得一模一样。
        """
        self._start_tasks.discard(task)
        if task.cancelled():
            return
        try:
            exc = task.exception()
        except asyncio.CancelledError:  # pragma: no cover - 竞态：取消落在 cancelled() 之后
            return
        if exc is not None:
            self._log.warning(
                f"{LOG_PREFIX} 角色启动任务 {task.get_name()} 异常退出: {exc!r}"
            )
            if role_id is not None:
                self._failed_at[role_id] = time.monotonic()
            return
        try:
            started = task.result()
        except Exception:  # pragma: no cover - 上面已经取过 exception()
            return
        if started is False:
            # `HumanoidCoreInstance.start()` 在已收到停止信号时明确返回 False。
            self._log.warning(
                f"{LOG_PREFIX} 角色启动任务 {task.get_name()} 未能启动（已收到停止信号）"
            )
            if role_id is not None:
                self._failed_at[role_id] = time.monotonic()
            return
        if role_id is not None:
            self._failed_at.pop(role_id, None)

    def get_all(self) -> list[HumanoidCoreInstance]:
        return list(self._instances.values())

    async def _supervise(self) -> None:
        """定期巡检：该起没起的角色重试启动，死掉的后台循环重新拉起来。

        原来这两件事都只发生在「恰好又收到这个角色的消息」时：启动失败要等
        下一条消息才重试，循环异常退出则**永远**不重启。进程活着、插件活着、
        状态文件正常，但没有任何循环在跑——而且没有任何东西会把它修好。
        """
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=SUPERVISE_SECONDS)
                return
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                raise
            try:
                self._sweep()
            except Exception as exc:
                self._log.warning(f"{LOG_PREFIX} 角色巡检出错: {exc!r}")

    def _sweep(self) -> None:
        """跑一轮巡检（同步、不 await：只做 create_task 级别的重启）。"""
        if not self._started:
            return
        now = time.monotonic()
        for role_id, failed_at in list(self._failed_at.items()):
            if now - failed_at < RETRY_SECONDS:
                continue
            if role_id not in self._instances:
                self._failed_at.pop(role_id, None)
                continue
            self._failed_at.pop(role_id, None)
            self._log.info(f"{LOG_PREFIX} 重试启动角色 {role_id}")
            self._try_start(role_id)
        for role_id, instance in list(self._instances.items()):
            try:
                restarted = instance.restart_dead_loops()
            except Exception as exc:
                self._log.warning(
                    f"{LOG_PREFIX} 角色 {role_id} 检查后台循环时出错: {exc!r}"
                )
                continue
            if restarted:
                self._log.warning(
                    f"{LOG_PREFIX} 角色 {role_id} 的后台循环异常退出，已重新拉起: "
                    + "、".join(restarted)
                )

    async def start(self):
        self._stop_event.clear()
        self._started = True
        # 冷启动预热（v3.1.12）：后台循环原来只有一个启动入口——「收到该角色的消息」
        # （`main._core` → `get_or_create`）。插件加载时 `_instances` 是空的，于是
        # 重启之后只要没人在这几个角色下说过话，她的日程/身体/过程/天气/社交循环
        # 一个都不会跑：`last_tick` 冻在关机那一刻，`today_date` 停在前天，
        # `schedule_source` 永远是 template。实测线上一个角色就这样静了 4 天，
        # 还被误判成「一直在睡」。状态里出现过的角色都是真实在用的角色，加载时
        # 就该把循环起起来，而不是等人来敲一下。
        # 面板预置号排在前面（issue #11 第 4 条）：别的机器上的 bot 不会往这里发
        # 消息，只靠 state 里出现过的角色，永远等不到她。
        warmup_ids: list[str] = []
        for role_id in [*self._preset_role_ids(), *self._known_role_ids()]:
            if role_id and role_id not in warmup_ids:
                warmup_ids.append(role_id)
        warmup_ids = await self._deduplicate_persona_warmup(warmup_ids)
        for role_id in warmup_ids:
            if role_id not in self._instances:
                self._new_instance(role_id)
        core_roles, _, labels = self._persona_maps()
        for identity, canonical in list(core_roles.items()):
            if str(canonical) != self._canonical_identity(identity):
                continue
            core = self._instances.get(str(canonical))
            if core is None:
                continue
            owners = self.persona_legacy_role_owners(identity)
            core.bind_persona_relation(identity, str(labels.get(identity) or ""), owners)
            self.finalize_persona_legacy(identity)
        for inst in list(self._instances.values()):
            try:
                await inst.start()
            except Exception as exc:
                # 一个角色起不来不该拖垮整排角色：记下失败时刻交给巡检重试，
                # 其余角色照常跑。（原来这里直接上抛，`initialize()` 整体回滚，
                # 于是所有角色一起不跑。）
                self._failed_at[str(inst.role_id)] = time.monotonic()
                self._log.warning(
                    f"{LOG_PREFIX} 角色 {inst.role_id} 启动失败，稍后重试: {exc!r}"
                )
        if self._supervisor is None or self._supervisor.done():
            self._supervisor = asyncio.create_task(
                self._supervise(), name="humanoid-role-supervisor"
            )

    async def stop(self):
        """停掉所有角色实例。

        顺序有讲究，**先落状态再 await**：`get_or_create` 是同步的，只可能在这些
        await 之间插进来。只要它看到 `_started` 为假，就不会再 create_task 启动新实例——
        否则那个实例既不在被停的名单里、又已经跑起了 5 个后台循环，会一直写 state.json
        （实测过的卸载竞态）。
        """
        self._started = False
        self._stop_event.set()
        pending = list(self._instances.values())
        self._instances.clear()
        # 实例都没了，失败记录也没意义：留着会让下次 get_or_create 误以为要退避重试。
        self._failed_at.clear()
        # 巡检协程必须在这里停：它还持有 `_instances` 的引用，晚一步就可能对着
        # 正在被停的实例拉新循环。
        if self._supervisor is not None:
            self._supervisor.cancel()
            try:
                await self._supervisor
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                self._log.warning(f"{LOG_PREFIX} 角色巡检任务退出时出错: {exc!r}")
            self._supervisor = None
        # 「正在启动」的角色任务不在 `_instances` 的遍历范围里，必须单独取消并 await，
        # 否则 stop() 返回后它们还在启动。
        starting = [t for t in self._start_tasks if not t.done()]
        for task in starting:
            task.cancel()
        if starting:
            results = await asyncio.gather(*starting, return_exceptions=True)
            # `return_exceptions=True` 是为了不让一个角色的失败拖住其余角色，但**不能
            # 顺手把异常丢掉**：停止阶段出的错（写盘失败、取消超时）本该有人知道。
            for task, result in zip(starting, results):
                if isinstance(result, BaseException) and not isinstance(
                    result, asyncio.CancelledError
                ):
                    self._log.warning(
                        f"{LOG_PREFIX} 取消启动任务 {task.get_name()} 时出错: {result!r}"
                    )
        self._start_tasks.clear()
        if pending:
            results = await asyncio.gather(
                *[inst.stop() for inst in pending], return_exceptions=True
            )
            for inst, result in zip(pending, results):
                if isinstance(result, BaseException) and not isinstance(
                    result, asyncio.CancelledError
                ):
                    self._log.warning(
                        f"{LOG_PREFIX} 角色 {inst.role_id} 停止时出错: {result!r}"
                    )
        # 角色停了就不该还有未落盘的状态。调用方随后还会 stop 一次 StateStore，
        # 多这一次 flush 代价为零，却保证单独用 RoleManager 的代码也不丢数据。
        await self._state_store.flush()