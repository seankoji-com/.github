#!/usr/bin/env python3
"""Exercise the recovery request with synthetic events and scripted HTTP responses."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/reusable-persona-recovery-request.yml"
# Callers use the dedicated, workflow-restricted, ephemeral persona-recovery
# runner group named by the org variable; an unset or invalid variable falls
# back to a fresh GitHub-hosted runner.
PERSONA_RUNS_ON = ("${{ vars.PERSONA_RECOVERY_RUNS_ON == '[\"self-hosted\",\"persona-recovery\"]' && "
                   "fromJSON(vars.PERSONA_RECOVERY_RUNS_ON) || 'ubuntu-latest' }}")


class RecoveryRequestTests(unittest.TestCase):
    def test_per_head_requests_are_opt_in_before_a_runner_is_allocated(self):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        self.assertEqual(workflow['jobs']['request']['if'],
                         "vars.PERSONA_RECOVERY_REQUEST_ENABLED == 'true'")

    def test_all_recovery_jobs_use_isolated_runners(self):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        # This workflow accepts the App key. Keep every job off the shared
        # persistent pool, including future jobs and reusable-workflow
        # delegations. The only accepted form is the dedicated
        # persona-recovery group named by the org variable, with a
        # GitHub-hosted fallback while it is unset or invalid. New labels or
        # forms require a trust review.
        for name, job in workflow["jobs"].items():
            with self.subTest(job=name):
                self.assertNotIn("uses", job)
                self.assertEqual(job.get("runs-on"), PERSONA_RUNS_ON,
                                 "recovery jobs must use the dedicated runner group or a hosted fallback")

    def test_caller_uses_only_pr_identity_and_is_advisory(self):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        caller = yaml.safe_load((ROOT / ".github/workflows/call-reusable-pr-gatekeeper.yml").read_text())
        recovery = caller["jobs"]["recover-persona"]
        self.assertEqual(recovery["uses"],
                         "seankoji-com/.github/.github/workflows/reusable-persona-recovery-request.yml@main")
        self.assertEqual(recovery["secrets"],
                         {"SEANKOJI_CI_PRIVATE_KEY": "${{ secrets.SEANKOJI_CI_PRIVATE_KEY }}"})
        # Both keys are invalid on a reusable-workflow caller job; see
        # test_gatekeeper_workflows.WorkflowSyntaxTests.
        self.assertNotIn("continue-on-error", recovery)
        self.assertNotIn("secrets.", recovery["if"])
        self.assertEqual(recovery["if"], "github.event_name == 'pull_request_target'")
        self.assertEqual(recovery["with"], {
            "target_repository": "${{ github.repository }}",
            "pr_number": "${{ format('{0}', github.event.pull_request.number) }}",
            "head_sha": "${{ github.event.pull_request.head.sha }}",
        })
        job = workflow["jobs"]["request"]
        # The App private key stays off persistent PR execution runners.
        self.assertEqual(job["runs-on"], PERSONA_RUNS_ON)
        self.assertEqual(job["timeout-minutes"], 10)
        self.assertEqual(job["permissions"], {"contents": "read", "pull-requests": "read"})
        self.assertFalse(any(s.get("uses", "").startswith("actions/checkout") for s in job["steps"]))
        self.assertTrue(all(s.get("continue-on-error") for s in job["steps"] if s.get("id")))
        self.assertEqual(workflow[True]["workflow_call"]["secrets"]["SEANKOJI_CI_PRIVATE_KEY"]["required"], False)
        self.assertEqual(list(workflow["jobs"]), ["request"])
        self.assertNotIn("name", job)
        validate, token, dispatch, warning = job["steps"][1:]
        self.assertEqual(validate["if"], "steps.credentials.outcome == 'success' && "
                         "steps.credentials.outputs.configured == 'true'")
        ready = "steps.validate.outcome == 'success' && steps.validate.outputs.proceed == 'true'"
        self.assertEqual(token["if"], ready)
        self.assertEqual(dispatch["if"], ready + " && steps.token.outcome == 'success' && "
                         "steps.token.outputs.token != ''")
        self.assertEqual(token["uses"], "actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc")
        self.assertEqual(token["with"], {
            "client-id": "${{ vars.SEANKOJI_CI_APP_ID }}",
            "private-key": "${{ secrets.SEANKOJI_CI_PRIVATE_KEY }}",
            "owner": "seankoji-com", "repositories": ".github-private",
            "permission-actions": "read", "permission-contents": "write",
        })
        self.assertEqual([s["timeout-minutes"] for s in (validate, token, dispatch)], [1, 2, 5])
        shared = {"TARGET_REPO": "${{ inputs.target_repository }}",
                  "TARGET_PR": "${{ inputs.pr_number }}",
                  "TARGET_SHA": "${{ inputs.head_sha }}",
                  "CALLER_TOKEN": "${{ github.token }}"}
        self.assertEqual(validate["env"], shared)
        self.assertEqual(dispatch["env"], dict(shared, WORK="${{ steps.validate.outputs.work }}",
                                               APP_TOKEN="${{ steps.token.outputs.token }}",
                                               APP_SLUG="${{ steps.token.outputs.app-slug }}"))
        for step in (validate, dispatch):
            self.assertNotIn("${{", step["run"])
        self.assertEqual(validate["run"].splitlines()[-1], "echo 'proceed=true' >> \"$GITHUB_OUTPUT\"")
        self.assertEqual(warning["if"], "always() && (steps.credentials.outcome != 'success' || "
                         "(steps.credentials.outputs.configured == 'true' && "
                         "(steps.validate.outcome != 'success' || (steps.validate.outputs.proceed != 'false' && "
                         "(steps.validate.outputs.proceed != 'true' || steps.token.outcome != 'success' || "
                         "steps.dispatch.outcome != 'success')))))")

    def test_mint_and_dispatch_require_success_and_explicit_permission(self):
        steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["request"]["steps"]
        for step in steps[2:4]:
            # Both guards are conjunctions of string comparisons. Missing
            # outputs evaluate to an empty string in the steps context.
            for outcome, proceed, allowed in (
                ("failure", "", False), ("failure", "false", False), ("failure", "true", False),
                ("success", "", False), ("success", "false", False), ("success", "true", True),
            ):
                with self.subTest(step=step["id"], outcome=outcome, proceed=proceed):
                    values = {"steps.validate.outcome": outcome, "steps.validate.outputs.proceed": proceed,
                              "steps.token.outcome": "success", "steps.token.outputs.token": "test"}
                    checks = []
                    for comparison in step["if"].split(" && "):
                        key, operator, literal = comparison.split()
                        self.assertIn(operator, ("==", "!="))
                        checks.append((values[key] == literal.strip("'")) == (operator == "=="))
                    self.assertEqual(all(checks), allowed)


REPO = "seankoji-com/example"
SHA = "a" * 40
BASE = {"id": 17, "full_name": REPO}
PR = {"id": 512, "number": 42, "state": "open", "draft": False,
      "base": {"repo": BASE}, "head": {"sha": SHA, "repo": None}}
EVENT = {"repository": BASE, "number": 42, "pull_request": PR}
RUN = {"id": 102, "display_title": f"Persona recovery {REPO}#42 @ {SHA}",
       "created_at": "2026-01-01T00:00:00Z", "status": "completed",
       "event": "repository_dispatch", "actor": {"login": "example-app[bot]"}}
ACTIVE = ["requested", "waiting", "pending", "queued", "in_progress"]
API = "https://api.github.com/repos/"
PULL = API + REPO + "/pulls/42"
PRIVATE = API + "seankoji-com/.github-private/"
RUNS = PRIVATE + "actions/workflows/persona-review-reconcile.yml/runs?event=repository_dispatch&per_page=100"
POST = PRIVATE + "dispatches"
URLS = [PULL, *(RUNS + "&status=" + s for s in ACTIVE), RUNS, PULL, POST, *([RUNS] * 6)]


def page(*runs):
    return {"total_count": len(runs), "workflow_runs": list(runs)}


# Each response has a fixed position in the expected request sequence. Capture
# arguments and stdin separately so a token in argv or on the wrong URL fails.
CURL = r"""#!/bin/bash
set -eu
n=$(wc -l < calls)
printf '%s\n' "${!#}" >> calls
printf '%s\n' "$@" > "$n.args"
cat > "$n.auth"
[[ ! -v APP_TOKEN && ! -v CALLER_TOKEN ]] || exit 88
while (( $# )); do
  case "$1" in
    --output) cp "$n.body" "$2" ;;
    --dump-header) cp "$n.headers" "$2" ;;
  esac
  shift
done
echo PRIVATE_RESPONSE >&2
cat "$n.status"
exit "$(cat "$n.exit")"
"""


class RecoveryShellTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.steps = {s["id"]: s["run"] for s in yaml.safe_load(WORKFLOW.read_text())
                     ["jobs"]["request"]["steps"] if "run" in s and "id" in s}

    def exercise(self, *, responses=None, event=EVENT, env=None, expected="success", calls=10,
                 status=None, transport=None, missing_date=None):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, script in (("curl", CURL), ("sleep", '#!/bin/bash\n[[ "$*" == 10 ]]\n')):
                (root / name).write_text(script)
                (root / name).chmod(0o700)
            (root / "event").write_text(json.dumps(event))
            (root / "calls").touch()
            for i, url in enumerate(URLS):
                default = PR if url == PULL else page(RUN) if i >= 9 else page()
                body = (responses or {}).get(i, default)
                (root / f"{i}.body").write_text(body if isinstance(body, str) else json.dumps(body))
                code = (status or {}).get(i, 204 if url == POST else 200)
                (root / f"{i}.status").write_text(str(code))
                (root / f"{i}.exit").write_text("28" if transport == i else "0")
                date = "" if i == missing_date else "Date: Thu, 01 Jan 2026 00:00:00 GMT\r\n"
                (root / f"{i}.headers").write_text(date)

            variables = dict(PATH=f"{root}:{os.defpath}", TARGET_REPO=REPO, TARGET_PR="42",
                             TARGET_SHA=SHA, RUNNER_TEMP=tmp,
                             GITHUB_REPOSITORY=REPO, GITHUB_REPOSITORY_ID="17",
                             GITHUB_EVENT_NAME="pull_request_target", GITHUB_EVENT_PATH=str(root / "event"),
                             GITHUB_API_URL="https://invalid.example", CALLER_TOKEN="CALLER_SECRET")
            # Use only the intended jq, including on hosts with a non-system install.
            (root / "jq").symlink_to(shutil.which("jq"))
            variables.update(env or {})
            for phase in ("validate", "dispatch"):
                output = root / f"{phase}.output"
                output.touch()
                variables["GITHUB_OUTPUT"] = str(output)
                if phase == "dispatch":
                    variables.update(WORK=outputs["work"], APP_TOKEN="APP_SECRET", APP_SLUG="example-app")
                    variables.update(env or {})
                result = subprocess.run(["bash", "-e", "-c", self.steps[phase]], cwd=root, env=variables,
                                        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
                logs = result.stdout + result.stderr
                self.assertNotRegex(logs, "PRIVATE_RESPONSE|CALLER_SECRET|APP_SECRET")
                outputs = dict(s.split("=", 1) for s in output.read_text().splitlines())
                if result.returncode:
                    self.assertIn("::error::", logs)
                    self.assertEqual(output.read_text(), "proceed=false\n")
                    outcome = "blocked"
                    break
                if phase == "dispatch" or outputs.get("proceed") != "true":
                    outcome = "skip" if "::notice::" in logs else "success"
                    if phase == "validate":
                        self.assertEqual(outputs, {"proceed": "false"})
                    break
            self.assertEqual(outcome, expected, logs)
            urls = (root / "calls").read_text().splitlines()
            self.assertEqual(urls, URLS[:calls], logs)
            self.assertEqual(urls.count(POST), int(calls > 8))
            for i, url in enumerate(urls):
                auth = "CALLER_SECRET" if url == PULL else "APP_SECRET"
                self.assertEqual((root / f"{i}.auth").read_text(), f"Authorization: Bearer {auth}\n")
                args = (root / f"{i}.args").read_text().splitlines()
                self.assertEqual(args[:14], ["-q", "--silent", "--connect-timeout", "4", "--max-time",
                                            "10", "--retry", "0", "--max-redirs", "0", "--max-filesize",
                                            "16777216", "--header", "@-"])
                self.assertNotRegex(" ".join(args), "SECRET|--location|-L")
                if url == POST:
                    self.assertEqual(json.loads(args[args.index("--data") + 1]), {
                        "event_type": "persona-review-reconcile-requested",
                        "client_payload": {"repository": REPO, "pull_number": 42, "head_sha": SHA},
                    })
            return logs

    def test_completed_or_queued_receipt_and_deleted_or_live_fork(self):
        self.exercise()
        fork = dict(PR, head={"sha": SHA, "repo": {"id": 777, "full_name": "fork/example"}})
        self.exercise(event=dict(EVENT, pull_request=fork),
                      responses={0: fork, 7: fork, 9: page(), 10: page(dict(RUN, status="queued"))}, calls=11)

    def test_untrusted_target_or_event_never_reads_or_mints(self):
        for key, value in (("TARGET_REPO", "evil/example"), ("TARGET_REPO", "seankoji-com/other"),
                           ("TARGET_PR", "042"), ("TARGET_PR", "0"), ("TARGET_PR", "42; exit"),
                           ("TARGET_SHA", "abc"), ("TARGET_SHA", "b" * 40),
                           ("GITHUB_EVENT_NAME", "pull_request"), ("GITHUB_REPOSITORY_ID", "18"),
                           ("GITHUB_REPOSITORY", "seankoji-com/other")):
            with self.subTest(key=key, value=value):
                self.exercise(env={key: value}, expected="blocked", calls=0)
        for event in ({}, dict(EVENT, number=43), dict(EVENT, repository=dict(BASE, id=18)),
                      dict(EVENT, pull_request=dict(PR, id=None)), dict(EVENT, pull_request=dict(PR, number=44)),
                      dict(EVENT, pull_request=dict(PR, base={"repo": dict(BASE, full_name="other")}))):
            with self.subTest(event=event):
                self.exercise(event=event, expected="blocked", calls=0)

    def test_both_live_reads_refuse_invalid_identity_and_skip_superseded_prs(self):
        for i in (0, 7):
            for change in ({"id": 513}, {"number": 43}, {"base": {"repo": dict(BASE, id=23)}},
                           {"base": {"repo": dict(BASE, full_name="other")}}, {"draft": None},
                           {"state": "unknown"}, {"head": {"sha": ""}}, {"id": "512"}):
                with self.subTest(i=i, change=change):
                    self.exercise(responses={i: dict(PR, **change)}, expected="blocked", calls=i+1)
            for change in ({"state": "closed"}, {"draft": True}, {"head": {"sha": "b" * 40}}):
                with self.subTest(i=i, change=change):
                    self.exercise(responses={i: dict(PR, **change)}, expected="skip", calls=i+1)

    def test_transport_http_and_malformed_bodies_are_never_permission_to_proceed(self):
        for i in (0, 1, 6, 7, 8, 9):
            with self.subTest(i=i):
                self.exercise(transport=i, expected="blocked", calls=i+1)
                for code in (200 if i == 8 else 204, 302, 403, 429, 503):
                    self.exercise(status={i: code}, expected="blocked", calls=i+1)
                if i != 8:
                    for body in ("PRIVATE_RESPONSE", "", "{} {}", {}):
                        self.exercise(responses={i: body}, expected="blocked", calls=i+1)

    def test_every_active_state_and_latest_page_suppress_duplicates(self):
        for i, status in enumerate(ACTIVE, 1):
            with self.subTest(status=status):
                self.exercise(responses={i: page(dict(RUN, status=status))}, expected="skip", calls=7)
        self.exercise(responses={6: page(dict(RUN, status="queued"))}, expected="skip", calls=7)
        other = dict(RUN, display_title="other", id=101)
        self.exercise(responses={4: page(dict(other, status="queued")), 5: page(dict(other, status="in_progress"))})

    def test_uncertain_inventory_blocks_dispatch(self):
        run = dict(RUN, status="requested", display_title="PRIVATE_RESPONSE")
        for body in (dict(page(), total_count=1), dict(page(), total_count="0"),
                     dict(page(), workflow_runs={}), page(run, run), page(dict(run, id=1.5)),
                     page(*(dict(run, id=n+1) for n in range(100))),
                     page(dict(run, status="completed")), page(dict(run, actor=None)),
                     page(dict(run, event="push")), page(dict(run, created_at="bad"))):
            with self.subTest(count=body["total_count"]):
                self.exercise(responses={1: body}, expected="blocked", calls=2)
        self.exercise(env={"APP_SLUG": ""}, expected="blocked", calls=1)

    def test_missing_ambiguous_or_old_receipt_never_resends(self):
        for receipt in (page(), page(dict(RUN, id=101)), page(dict(RUN, actor={"login": "other[bot]"})),
                        page(dict(RUN, display_title="PRIVATE_RESPONSE")),
                        page(dict(RUN, created_at="2025-12-31T23:59:54Z")),
                        page(dict(RUN, created_at="2026-01-01T00:00:06Z"))):
            with self.subTest(receipt=receipt):
                responses = {6: page(dict(RUN, id=101)), **dict.fromkeys(range(9, 15), receipt)}
                logs = self.exercise(responses=responses, expected="blocked", calls=15)
                self.assertIn("no matching workflow run appeared", logs)
        self.exercise(responses={9: page(dict(RUN, event="push"))}, expected="blocked", calls=10)
        self.exercise(missing_date=8, expected="blocked", calls=9)


if __name__ == "__main__":
    unittest.main()
