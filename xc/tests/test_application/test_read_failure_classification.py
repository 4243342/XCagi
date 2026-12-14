import unittest

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.agent_runtime_results import (
    base_runtime_result,
    classify_runtime_result,
)


def read(state):
    return {"read_only": True, "state": state, "receipt": {"status": state, "success": False}}


class ReadFailureClassification(unittest.TestCase):
    def classify(self, rows, metadata=None):
        result = base_runtime_result("run")
        status = classify_runtime_result(result, rows, metadata or {}, "auto", "failed")
        return status, result

    def test_verified_first_read_then_timeout(self):
        request = {"tool_id": "market", "action": "overview", "params": {}}
        first = {
            **request, "read_only": True, "state": "completed",
            "child_run_id": "r", "child_task_id": "t", "fingerprint": canonical_digest(request),
            "receipt": {
                "run_id": "r", "task_id": "t", "status": "completed",
                "success": True, "verified": True, "tool_calls": [{
                    "tool_id": "market", "action": "overview",
                    "output": {"success": True, "data": {
                        "source": "market_admin_catalog", "counts": {"total": 198, "listed": 140},
                        "private": "never-show",
                    }},
                }],
                "verification": {
                    "status": "not_required", "code": "read_only_output_contract_checked",
                    "checks": [{"check_id": "output_schema", "status": "passed",
                                "source": "host_tool_contract",
                                "evidence": {"schema_sha256": "a" * 64}}],
                },
            },
        }
        status, result = self.classify([first, read("timed_out")])
        self.assertEqual(status, "failed")
        self.assertEqual(result["business_receipts"][0], first)
        self.assertNotIn("重复提交", result["output"])
        self.assertIn("市场商品 198，在架 140", result["output"])
        self.assertNotIn("never-show", result["output"])
        first["receipt"]["tool_calls"][0]["action"] = "catalog_query"
        self.assertNotIn("198", self.classify([first, read("unknown")])[1]["output"])

        request["tool_id"] = "delivery"
        first.update(request, fingerprint=canonical_digest(request))
        first["receipt"]["tool_calls"] = [{
            "tool_id": "delivery", "action": "overview",
            "output": {"success": True, "data": {
                "standard": {"source": "standard_delivery_accounts", "summary": {
                    "purchased_accounts": 3, "completed": 2, "pending_install": 1,
                }},
                "enterprise_customers": 42,
            }},
        }]
        result = self.classify([first, read("failed")])[1]
        self.assertIn("买断交付 3，完成 2，待安装 1，企业客户 42", result["output"])
        first["receipt"]["tool_calls"][0]["output"]["data"]["enterprise_customers"] = False
        self.assertNotIn("企业客户", self.classify([first, read("failed")])[1]["output"])

    def test_terminal_reads(self):
        for state in ("failed", "timed_out", "unknown"):
            status, result = self.classify([read("failed"), read(state)])
            self.assertEqual(status, "failed")
            self.assertEqual(result["error_code"], "business_read_failed")
            self.assertFalse(result["reconciliation_required"])
            self.assertFalse(result["business_completed"])
            self.assertEqual(len(result["business_receipts"]), 2)

    def test_uncertain_writes_and_incomplete_evidence(self):
        for other in ({**read("unknown"), "read_only": False}, {}, read("claimed"),
                      {**read("failed"), "state": "unknown"},
                      {"read_only": True, "state": "failed", "receipt": {}}):
            status, result = self.classify([read("unknown"), other])
            self.assertEqual(status, "blocked")
            self.assertTrue(result["reconciliation_required"])

    def test_model_usage_still_requires_reconciliation(self):
        status, result = self.classify([read("unknown")], {"model_reconciliation_required": True})
        self.assertEqual(status, "blocked")
        self.assertTrue(result["reconciliation_required"])

    def test_uncertainty_or_conflicting_verification_cannot_release_failed_read(self):
        for evidence in (
            {"reconciliation_required": True},
            {"requires_reconciliation": True},
            {"verification": {"accepted": True}},
            {"execution": {"outcome": "unknown"}},
            {"needs_user_input": True},
            {"run_id": "other", "task_id": "task"},
            {"run_id": "run", "task_id": "other"},
        ):
            with self.subTest(evidence=evidence):
                row = {**read("unknown"), "child_run_id": "run", "child_task_id": "task"}
                row["receipt"].update(run_id="run", task_id="task")
                row["receipt"].update(evidence)
                status, result = self.classify([row])
                self.assertEqual(status, "blocked")
                self.assertTrue(result["reconciliation_required"])
                self.assertFalse(result["retryable"])
