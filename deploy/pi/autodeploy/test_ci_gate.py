import importlib.util
import pathlib
import subprocess
import unittest
import urllib.error
from unittest import mock


spec = importlib.util.spec_from_file_location("ci_gate", pathlib.Path(__file__).with_name("ci_gate.py"))
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)

SHA = "a" * 40
REPO = "example/app"
INFO = {"id": 10, "name": "Tests", "state": "active"}
RUN = {
    "id": 123, "workflow_id": 10, "head_sha": SHA, "head_branch": "main",
    "event": "push", "status": "completed", "conclusion": "success",
    "head_repository": {"full_name": REPO},
}
JOB = {"name": "unittest", "status": "completed", "conclusion": "success"}


class GateTests(unittest.TestCase):
    def api(self, runs=None, jobs=None, info=None):
        def response(path, query=None):
            if path.endswith("/runs"):
                return {"workflow_runs": [RUN] if runs is None else runs}
            if path.endswith("/jobs"):
                return {"jobs": [JOB] if jobs is None else jobs}
            return INFO if info is None else info
        return mock.patch.object(gate, "api", side_effect=response)

    def test_exact_push_and_job_pass(self):
        with self.api():
            self.assertTrue(gate.passed(REPO, "main", SHA))

    def test_wrong_or_incomplete_runs_wait(self):
        for change in (
            {"head_sha": "b" * 40}, {"event": "pull_request"},
            {"head_branch": "other"}, {"status": "in_progress"},
            {"conclusion": "failure"}, {"conclusion": "skipped"},
            {"workflow_id": 11}, {"head_repository": {"full_name": "other/app"}},
        ):
            with self.subTest(change=change), self.api(runs=[dict(RUN, **change)]):
                self.assertFalse(gate.passed(REPO, "main", SHA))

    def test_unsuccessful_or_missing_job_waits(self):
        for jobs in ([], [dict(JOB, conclusion="cancelled")],
                     [dict(JOB, name="different")], [JOB, JOB]):
            with self.subTest(jobs=jobs), self.api(jobs=jobs):
                self.assertFalse(gate.passed(REPO, "main", SHA))

    def test_inactive_or_wrong_workflow_fails_closed(self):
        for info in (dict(INFO, state="disabled_manually"), dict(INFO, name="Other"),
                     dict(INFO, id=None)):
            with self.subTest(info=info), self.api(info=info):
                with self.assertRaises(gate.GateError):
                    gate.passed(REPO, "main", SHA)

    def test_pagination_checks_later_page(self):
        def response(path, query=None):
            if path.endswith("/runs"):
                return {"workflow_runs": [dict(RUN, event="other")] * 100
                        if query["page"] == 1 else [RUN]}
            if path.endswith("/jobs"):
                return {"jobs": [JOB]}
            return INFO
        with mock.patch.object(gate, "api", side_effect=response):
            self.assertTrue(gate.passed(REPO, "main", SHA))

    def test_pagination_limit_is_not_success(self):
        with mock.patch.object(gate, "api", return_value={"jobs": [{}] * 100}):
            with self.assertRaises(gate.GateError):
                list(gate.pages("/jobs", "jobs"))

    def test_rate_limit_fails_closed(self):
        with mock.patch.object(gate, "api", side_effect=gate.GateError("rate limited")):
            with self.assertRaises(gate.GateError):
                gate.passed(REPO, "main", SHA)

    def test_http_rate_limit_records_retry_delay(self):
        error = urllib.error.HTTPError(
            "https://api.github.com/public", 429, "limited", {"Retry-After": "1800"}, None)
        with mock.patch.object(gate.urllib.request, "urlopen", side_effect=error):
            with self.assertRaises(gate.GateError) as raised:
                gate.api("/repos/example/app")
        self.assertEqual(raised.exception.retry_after, 1800)

    def test_branch_resolution_and_invalid_output(self):
        result = subprocess.CompletedProcess([], 0, f"{SHA}\trefs/heads/main\n", "")
        with mock.patch.object(gate.subprocess, "run", return_value=result):
            self.assertEqual(gate.branch_head(REPO, "main"), SHA)
            result.stdout = f"{SHA}\trefs/heads/other\n"
            with self.assertRaises(gate.GateError):
                gate.branch_head(REPO, "main")
        with self.assertRaises(gate.GateError):
            gate.branch_head(REPO, "../main")

    def test_changed_branch_does_not_pass(self):
        with mock.patch.object(gate, "branch_head", side_effect=[SHA, "b" * 40]), \
                mock.patch.object(gate, "passed", return_value=True):
            self.assertEqual(gate.main([REPO]), 1)


if __name__ == "__main__":
    unittest.main()
