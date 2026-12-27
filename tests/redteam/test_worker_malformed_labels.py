"""Malformed executor-denial labels must never bypass stop or audit."""
from __future__ import annotations

import unittest

from residual.factory.worker_contract import AttemptGuard, ContractViolation, WorkerContract


class UnhashableString(str):
    __hash__ = None


class HostileFormatString(UnhashableString):
    def __format__(self, format_spec):
        raise RuntimeError("hostile format")


class WorkerMalformedLabelTests(unittest.TestCase):
    @staticmethod
    def _contract() -> WorkerContract:
        return WorkerContract(
            task_id="task-1", worker_id="worker-1", swarm_id="backend",
            execution_plan_hash="a" * 64, attempt_id="attempt-1",
            lease_id="lease-1", lease_generation=1, input_commit="b" * 40,
            workspace_root="/tmp/residual/attempt-1",
            inputs=("src/",), allowed_outputs=("out/",), forbidden=(),
            requirements=("REQ-1",), acceptance=("unit",), dependencies=(),
            allowed_tools=("read_file",), forbidden_tools=("shell",),
            token_budget=100, wall_clock_budget_s=10,
            max_tool_calls=2, max_file_writes=2, memory_limit_mb=16,
        )

    def _deny(self, boundary, field, *, stop_fails=False, audit_fails=False):
        observations = []
        stops = []

        def terminate():
            stops.append(True)
            if stop_fails:
                raise RuntimeError("stop failed")

        def observe(event):
            observations.append(event.copy())
            if audit_fails and event.get("event") == "ContractViolation":
                raise RuntimeError("audit failed")

        guard = AttemptGuard(
            self._contract(), observe=observe, terminate=terminate,
            clock=lambda: 1.0,
        )
        guard.start()
        with self.assertRaises(ContractViolation) as caught:
            guard.fail(boundary, field, {"probe": "malformed-executor-denial"})
        event = caught.exception.observation
        self.assertEqual(guard.state, "VIOLATED")
        self.assertEqual(stops, [True])
        violations = [item for item in observations if item.get("event") == "ContractViolation"]
        self.assertEqual(len(violations), 1)
        self.assertEqual(event["stop_hook"], "failed" if stop_fails else "returned")
        self.assertEqual(event.get("audit_failed", False), audit_fails)
        if not audit_fails:
            self.assertEqual(violations[0], event)
        return event

    def test_malformed_labels_preserve_stop_audit_and_violation(self):
        malformed = ([], {}, UnhashableString("tool"))
        cases = [(boundary, field) for boundary in malformed for field in ("allowed_tools",)] + [
            (boundary, field) for boundary in ("tool",) for field in malformed
        ]
        for boundary, field in cases:
            for stop_fails in (False, True):
                for audit_fails in (False, True):
                    with self.subTest(
                        boundary=type(boundary).__name__, field=type(field).__name__,
                        stop_fails=stop_fails, audit_fails=audit_fails,
                    ):
                        event = self._deny(
                            boundary, field, stop_fails=stop_fails, audit_fails=audit_fails,
                        )
                        self.assertNotIn("code", event)
                        self.assertNotIn("fail_closed_state", event)

    def test_hostile_field_format_preserves_stop_audit_and_violation(self):
        for stop_fails in (False, True):
            for audit_fails in (False, True):
                with self.subTest(stop_fails=stop_fails, audit_fails=audit_fails):
                    event = self._deny(
                        "tool", HostileFormatString("allowed_tools"),
                        stop_fails=stop_fails, audit_fails=audit_fails,
                    )
                    self.assertEqual(event["field"], "allowed_tools")
                    self.assertNotIn("code", event)
                    self.assertNotIn("fail_closed_state", event)

    def test_plain_string_auth_labels_keep_bounded_diagnostic_metadata(self):
        for boundary, field in (
            ("tool", "allowed_tools"),
            ("filesystem", "allowed_outputs"),
            ("filesystem", "inputs"),
        ):
            with self.subTest(boundary=boundary, field=field):
                event = self._deny(boundary, field)
                self.assertEqual(event["code"], "UNRESOLVED_AUTHORITY")
                self.assertEqual(event["fail_closed_state"], "NO_AUTHORITY_CHANGE")


if __name__ == "__main__":
    unittest.main()
