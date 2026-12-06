"""启动自检（humanoid/state_audit.py）：旧 BOT 桶残留的判定与告警。

覆盖：人格键不算旧桶、没有别名指向的 BOT 桶不报（它是自己的读取路径）、有别名但
空壳不报、用户数与旧身份单项命中、别名写成字符串 / 列表 / 含非人格值 / 重复 / 自指、
标签缺失时的回退写法、按 role_id 排序、日志前缀与逐条投递、log 抛异常与自检自身异常
都不外溢，以及自检不修改传入的状态。
"""

from __future__ import annotations

import copy
import unittest

from humanoid import state_audit as sa


def _state(roles=None, aliases=None, labels=None):
    return {
        "roles": dict(roles or {}),
        "persona_role_aliases": dict(aliases or {}),
        "persona_core_labels": dict(labels or {}),
    }


def _role(users=0, name=""):
    role = {"users": {str(i): {} for i in range(users)}}
    role["self"] = {"basics": {"name": name} if name else {}}
    return role


class PersonaKeyTest(unittest.TestCase):
    def test_persona_key_recognised(self):
        self.assertTrue(sa.is_persona_key("persona-id:娜莉灵"))

    def test_bare_prefix_is_not_a_persona_key(self):
        self.assertFalse(sa.is_persona_key("persona-id:"))
        self.assertFalse(sa.is_persona_key("3989477337"))
        self.assertFalse(sa.is_persona_key(None))
        self.assertFalse(sa.is_persona_key(123))


class AuditTest(unittest.TestCase):
    def test_empty_state_reports_nothing(self):
        self.assertEqual(sa.audit_legacy_role_buckets(_state()), [])

    def test_non_mapping_state_is_tolerated(self):
        self.assertEqual(sa.audit_legacy_role_buckets(None), [])
        self.assertEqual(sa.audit_legacy_role_buckets("x"), [])

    def test_persona_buckets_are_not_legacy(self):
        state = _state(
            roles={"persona-id:娜莉灵": _role(users=3, name="娜莉灵")},
            aliases={"persona-id:娜莉灵": ["persona-id:娜莉灵"]},
        )
        self.assertEqual(sa.audit_legacy_role_buckets(state), [])

    def test_bucket_without_alias_is_not_reported(self):
        # 单 bot、未接人格的部署里，BOT 桶就是它自己的读取路径，不是残留。
        state = _state(roles={"3989477337": _role(users=4, name="阿莉娜")})
        self.assertEqual(sa.audit_legacy_role_buckets(state), [])

    def test_alias_with_empty_shell_is_not_reported(self):
        state = _state(
            roles={"3989477337": _role()},
            aliases={"3989477337": ["persona-id:娜莉灵"]},
        )
        self.assertEqual(sa.audit_legacy_role_buckets(state), [])

    def test_users_alone_is_reported(self):
        state = _state(
            roles={"3989477337": _role(users=4)},
            aliases={"3989477337": ["persona-id:娜莉灵"]},
        )
        found = sa.audit_legacy_role_buckets(state)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].role_id, "3989477337")
        self.assertEqual(found[0].users, 4)
        self.assertEqual(found[0].legacy_name, "")
        self.assertEqual(found[0].personas, ("persona-id:娜莉灵",))

    def test_legacy_name_alone_is_reported(self):
        state = _state(
            roles={"3989477337": _role(name="阿莉娜")},
            aliases={"3989477337": ["persona-id:娜莉灵"]},
        )
        found = sa.audit_legacy_role_buckets(state)
        self.assertEqual([(f.role_id, f.users, f.legacy_name) for f in found],
                         [("3989477337", 0, "阿莉娜")])

    def test_alias_as_bare_string(self):
        state = _state(
            roles={"3989477337": _role(users=1)},
            aliases={"3989477337": "persona-id:娜莉灵"},
        )
        self.assertEqual(sa.audit_legacy_role_buckets(state)[0].personas, ("persona-id:娜莉灵",))

    def test_alias_filters_self_and_non_persona_values(self):
        state = _state(
            roles={"3989477337": _role(users=1)},
            aliases={"3989477337": ["3989477337", "webchat", "persona-id:娜莉灵", ""]},
        )
        self.assertEqual(sa.audit_legacy_role_buckets(state)[0].personas, ("persona-id:娜莉灵",))

    def test_alias_duplicates_are_collapsed(self):
        state = _state(
            roles={"3989477337": _role(users=1)},
            aliases={"3989477337": ["persona-id:娜莉灵", "persona-id:娜莉灵"]},
        )
        self.assertEqual(len(sa.audit_legacy_role_buckets(state)[0].personas), 1)

    def test_multiple_personas_are_all_listed(self):
        state = _state(
            roles={"3989477337": _role(users=1)},
            aliases={"3989477337": ["persona-id:娜莉灵", "persona-id:露娜"]},
        )
        self.assertEqual(
            sa.audit_legacy_role_buckets(state)[0].personas,
            ("persona-id:娜莉灵", "persona-id:露娜"),
        )

    def test_findings_are_sorted_by_role_id(self):
        aliases = {"9001": ["persona-id:a"], "1002": ["persona-id:b"]}
        state = _state(
            roles={"9001": _role(users=1), "1002": _role(users=1)},
            aliases=aliases,
        )
        self.assertEqual([f.role_id for f in sa.audit_legacy_role_buckets(state)], ["1002", "9001"])

    def test_bad_basics_and_bad_users_do_not_crash(self):
        state = _state(
            roles={"3989477337": {"users": "oops", "self": {"basics": []}}},
            aliases={"3989477337": ["persona-id:娜莉灵"]},
        )
        self.assertEqual(sa.audit_legacy_role_buckets(state), [])

    def test_audit_does_not_mutate_state(self):
        state = _state(
            roles={"3989477337": _role(users=4, name="阿莉娜"), "persona-id:娜莉灵": _role(users=9)},
            aliases={"3989477337": ["persona-id:娜莉灵"]},
            labels={"persona-id:娜莉灵": "娜莉灵"},
        )
        before = copy.deepcopy(state)
        sa.log_legacy_role_buckets(state, lambda _m: None)
        self.assertEqual(state, before)


class DescribeTest(unittest.TestCase):
    def test_describe_names_bucket_identity_and_target(self):
        state = _state(labels={"persona-id:娜莉灵": "娜莉灵"})
        finding = sa.LegacyBucketFinding("3989477337", 4, "阿莉娜", ("persona-id:娜莉灵",))
        text = finding.describe(state)
        self.assertIn("3989477337", text)
        self.assertIn("阿莉娜", text)
        self.assertIn("4 个用户条目", text)
        self.assertIn("娜莉灵（persona-id:娜莉灵）", text)
        self.assertIn("不自动删除", text)

    def test_describe_without_label_falls_back_to_key(self):
        finding = sa.LegacyBucketFinding("3989477337", 0, "", ("persona-id:娜莉灵",))
        text = finding.describe(_state())
        self.assertIn("空壳", text)
        self.assertIn("persona-id:娜莉灵", text)


class LogTest(unittest.TestCase):
    def _finding_state(self):
        return _state(
            roles={"3989477337": _role(users=4, name="阿莉娜")},
            aliases={"3989477337": ["persona-id:娜莉灵"]},
            labels={"persona-id:娜莉灵": "娜莉灵"},
        )

    def test_log_receives_one_message_per_finding_with_prefix(self):
        seen = []
        found = sa.log_legacy_role_buckets(self._finding_state(), seen.append, "[humanoid_core] ")
        self.assertEqual(len(found), 1)
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].startswith("[humanoid_core] "))
        self.assertIn("3989477337", seen[0])

    def test_quiet_when_nothing_found(self):
        seen = []
        self.assertEqual(sa.log_legacy_role_buckets(_state(), seen.append), [])
        self.assertEqual(seen, [])

    def test_log_failure_does_not_escape(self):
        def boom(_message):
            raise RuntimeError("logger down")

        found = sa.log_legacy_role_buckets(self._finding_state(), boom)
        self.assertEqual(len(found), 1)

    def test_audit_failure_is_swallowed(self):
        class BadState(dict):
            def get(self, *_args, **_kwargs):
                raise RuntimeError("corrupt")

        seen = []
        self.assertEqual(sa.log_legacy_role_buckets(BadState(), seen.append), [])
        self.assertEqual(seen, [])


if __name__ == "__main__":
    unittest.main()
