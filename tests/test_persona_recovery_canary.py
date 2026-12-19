"""Offline checks for the isolated routing probe."""

import subprocess
import unittest
from pathlib import Path

import yaml


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/reusable-persona-recovery-canary.yml"
CALLER = "seankoji-com/fixture/.github/workflows/call-persona-recovery-canary.yml@refs/heads/main"
ENV = {
    "GITHUB_EVENT_NAME": "workflow_dispatch",
    "GITHUB_REPOSITORY_ID": "1261125387",
    "GITHUB_REPOSITORY": "seankoji-com/fixture",
    "GITHUB_REF_TYPE": "branch",
    "GITHUB_REF": "refs/heads/main",
    "GITHUB_REF_PROTECTED": "true",
    "GITHUB_WORKFLOW_REF": CALLER,
    "GITHUB_WORKFLOW_SHA": "a" * 40,
    "GITHUB_SHA": "a" * 40,
    "GITHUB_RUN_ID": "739",
    "GITHUB_RUN_ATTEMPT": "1",
    "GITHUB_ACTOR_ID": "42",
    "GITHUB_ACTOR": "tester",
    "GITHUB_TRIGGERING_ACTOR": "tester",
    "RUNNER_ENVIRONMENT": "self-hosted",
}


class CanaryTests(unittest.TestCase):
    def setUp(self):
        self.workflow = yaml.safe_load(WORKFLOW.read_text())
        self.job = self.workflow["jobs"]["request"]
        self.step, = self.job["steps"]

    def test_sealed_routing(self):
        self.assertEqual(set(self.workflow), {"name", True, "permissions", "jobs"})
        self.assertEqual(self.workflow[True], {"workflow_call": None})
        self.assertEqual(self.workflow["permissions"], {})
        self.assertEqual(list(self.workflow["jobs"]), ["request"])
        self.assertEqual(set(self.job), {"if", "runs-on", "timeout-minutes", "steps"})
        self.assertEqual(self.job["timeout-minutes"], 2)
        self.assertEqual(self.job["runs-on"], {
            "group": "persona-recovery-canary",
            "labels": "persona-canary-1261125387-${{ github.run_id }}-${{ github.run_attempt }}",
        })
        self.assertEqual(set(self.step), {"name", "shell", "run"})
        self.assertEqual(self.step["shell"], "bash")
        self.assertNotIn("${{", self.step["run"])

    def test_required_admission_clauses(self):
        guard = self.job["if"].strip()
        self.assertNotIn("||", guard)
        clauses = guard.split(" && ")
        for clause in (
            "github.event_name == 'workflow_dispatch'",
            "github.repository_id == '1261125387'",
            "toJSON(github.event.repository.private) == 'true'",
            "github.ref_type == 'branch'",
            "github.ref == 'refs/heads/main'",
            "toJSON(github.ref_protected) == 'true'",
            "github.workflow_ref == format('{0}/.github/workflows/call-persona-recovery-canary.yml@refs/heads/main', github.repository)",
            "github.workflow_sha == github.sha",
            "github.run_attempt == '1'",
            "github.actor_id == toJSON(github.event.sender.id)",
            "github.actor == github.triggering_actor",
            "toJSON(github.event.pull_request) == 'null'",
        ):
            self.assertIn(clause, clauses)

    def probe(self, env, allowed=False):
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-c", self.step["run"]],
            env=env, capture_output=True, text=True, timeout=3,
        )
        self.assertEqual(result.returncode == 0, allowed, result.stderr)
        self.assertEqual(result.stdout, "Isolated runner probe completed\n" if allowed else "")

    def test_valid_and_missing_context(self):
        self.probe(ENV, allowed=True)
        for key in ENV:
            with self.subTest(key=key):
                self.probe({k: v for k, v in ENV.items() if k != key})
                self.probe({**ENV, key: ""})

    def test_reject_wrong_context(self):
        for key, values in {
            "GITHUB_EVENT_NAME": ["pull_request_target", "workflow_call", "repository_dispatch"],
            "GITHUB_REPOSITORY_ID": ["1261125388"],
            "GITHUB_REF_TYPE": ["tag"],
            "GITHUB_REF": ["refs/tags/main", "refs/heads/MAIN"],
            "GITHUB_REF_PROTECTED": ["false"],
            "GITHUB_WORKFLOW_REF": [CALLER.replace("call-", "CALL-"), CALLER.replace("@refs/heads/main", "@main")],
            "GITHUB_SHA": ["b" * 40],
            "GITHUB_RUN_ID": ["0", "123;exit 0"],
            "GITHUB_RUN_ATTEMPT": ["01", "2"],
            "GITHUB_ACTOR_ID": ["0"],
            "GITHUB_TRIGGERING_ACTOR": ["Tester", "somebody"],
            "RUNNER_ENVIRONMENT": ["github-hosted"],
        }.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    self.probe({**ENV, key: value})
        for sha in ("0" * 40, "A" * 40):
            self.probe(dict(ENV, GITHUB_SHA=sha, GITHUB_WORKFLOW_SHA=sha))
