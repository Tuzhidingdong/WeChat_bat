import unittest

from scripts.worker_orchestrator import (
    _authorization_context_equivalent,
    _reviewer_reattach_signature,
)


class AuthorizationContextEquivalenceTests(unittest.TestCase):
    def test_equal_snapshots_are_equivalent(self):
        ctx = {"allowed_model_ids": ["a"], "catalog_fetched_at": "t1", "policy_fingerprint": "p"}
        self.assertTrue(_authorization_context_equivalent(ctx, dict(ctx)))

    def test_only_catalog_fetched_at_difference_is_equivalent(self):
        left = {"allowed_model_ids": ["a"], "catalog_fetched_at": "t1", "policy_fingerprint": "p"}
        right = {"allowed_model_ids": ["a"], "catalog_fetched_at": "t2", "policy_fingerprint": "p"}
        self.assertTrue(_authorization_context_equivalent(left, right))

    def test_authorization_decision_difference_is_not_equivalent(self):
        left = {"allowed_model_ids": ["a"], "catalog_fetched_at": "t1", "policy_fingerprint": "p"}
        right = {"allowed_model_ids": ["b"], "catalog_fetched_at": "t1", "policy_fingerprint": "p"}
        self.assertFalse(_authorization_context_equivalent(left, right))

    def test_policy_fingerprint_difference_is_not_equivalent(self):
        left = {"allowed_model_ids": ["a"], "catalog_fetched_at": "t1", "policy_fingerprint": "p1"}
        right = {"allowed_model_ids": ["a"], "catalog_fetched_at": "t2", "policy_fingerprint": "p2"}
        self.assertFalse(_authorization_context_equivalent(left, right))

    def test_non_dict_inputs_are_not_equivalent(self):
        self.assertFalse(_authorization_context_equivalent(None, {}))
        self.assertFalse(_authorization_context_equivalent({}, None))


class ReviewerReattachSignatureTests(unittest.TestCase):
    def test_running_job_uses_saved_signature_after_output_retry(self):
        job = {"state": "running", "input_signature": "saved-sig"}
        self.assertEqual(_reviewer_reattach_signature(job, "new-sig"), "saved-sig")

    def test_starting_and_outcome_unknown_jobs_also_reattach(self):
        for state in ("starting", "outcome_unknown"):
            job = {"state": state, "input_signature": "saved-sig"}
            self.assertEqual(_reviewer_reattach_signature(job, "new-sig"), "saved-sig")

    def test_completed_job_is_not_reattached(self):
        job = {"state": "completed", "input_signature": "saved-sig"}
        self.assertIsNone(_reviewer_reattach_signature(job, "new-sig"))

    def test_missing_signature_is_not_reattached(self):
        job = {"state": "running", "input_signature": None}
        self.assertIsNone(_reviewer_reattach_signature(job, "new-sig"))


class ReviewerWorkerScopeTests(unittest.TestCase):
    def test_reviewer_worker_does_not_reference_writer_attempt_output_file(self):
        import ast
        from pathlib import Path
        import scripts.worker_orchestrator as orchestrator

        source = Path(orchestrator.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        function = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "run_free_reviewer_worker"
        )
        names = {node.id for node in ast.walk(function) if isinstance(node, ast.Name)}
        self.assertNotIn("attempt_output_file", names)
        self.assertIn("report_file", names)


if __name__ == "__main__":
    unittest.main()
