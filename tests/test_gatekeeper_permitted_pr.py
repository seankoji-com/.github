"""Offline CLI and publication tests for the optional single-PR restriction."""

from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from email.message import Message
from io import BytesIO, StringIO
import json
import os
import unittest
from unittest.mock import mock_open, patch
import urllib.error
import urllib.request
import urllib.response

import yaml

import test_gatekeeper_workflows as workflows
from test_pr_gatekeeper import FAILED, PASSED, PENDING, EMPTY_STATUSES, pr_gatekeeper as gate

HEAD, MERGE, BASE, OTHER = (c * 40 for c in "abcd")
ENV = "GATEKEEPER_PERMITTED_PULL_REQUEST_ID"
OPEN = "/pulls?state=open&per_page=100&page=1"
DETAIL = "/pulls/7"
EVENTS = "/issues/7/events?per_page=100&page=1"
BRANCH = "/branches/main"
RUN = "/actions/runs/1"
JOBS = RUN + "/attempts/1/jobs?per_page=100&page=1"
LINK = {"number": 7, "head": {"sha": HEAD}, "base": {"sha": BASE, "ref": "main"}}
BLOCKED = "Passing publication disabled"
PR = {
    "number": 7, "id": 123, "state": "open", "draft": False, "auto_merge": None,
    "user": {"type": "User", "id": 31}, "author_association": "MEMBER",
    "head": {"sha": HEAD, "ref": "feature", "repo": {"id": 42}},
    "base": {"sha": BASE, "ref": "main", "repo": {"id": 42}},
    "merge_commit_sha": MERGE,
}


class PermittedPullRequestTests(unittest.TestCase):
    def setUp(self):
        # Extend the Actions inventory, jobs and publication fixtures.
        self.api = workflows.RequiredWorkflowTests()
        self.api.setUp()
        self.addCleanup(self.api.doCleanups)
        self.api.prs = [deepcopy(PR)]
        self.api.install(self.api.required_run(HEAD, pull_requests=[deepcopy(LINK)]))
        self.routes = {
            "": {"id": 42, "default_branch": "main"},
            DETAIL: PR, BRANCH: {"name": "main", "commit": {"sha": BASE}},
            EVENTS: [{"id": 1, "event": "labeled"}],
        }
        self.overrides = {}
        self.original_get = self.api.get
        self.api.get = self.get
        self.enterContext(patch.dict(os.environ, {
            ENV: "123", "GATEKEEPER_REQUIRED_WORKFLOWS": self.api.manifest(), "GITHUB_STEP_SUMMARY": "",
        }))

    def get(self, path, token):
        route = path.removeprefix("/repos/org/repo")
        self.reads.append(route)
        key = (route, self.reads.count(route))
        if key in self.overrides:
            result = self.overrides[key]
        elif route in self.routes:
            result = self.routes[route]
        else:
            return self.original_get(path, token)
        if isinstance(result, Exception):
            raise result
        return deepcopy(result)

    def invoke(self, state=FAILED, *, code=2, refs=(HEAD, MERGE), trigger=HEAD, contained=False, **kwargs):
        self.api.bodies.clear()
        self.api.reads.clear()
        self.reads = []
        log = StringIO()
        with redirect_stdout(log), redirect_stderr(log):
            actual = self.api.invoke(trigger=trigger, **kwargs)
        self.log = log.getvalue()
        self.assertEqual(actual, code, log.getvalue())
        self.assertNotIn("sensitive-fixture", log.getvalue() + str(self.api.bodies))
        self.assertCountEqual([body["head_sha"] for body in self.api.bodies], refs, log.getvalue())
        for body in self.api.bodies:
            self.assertEqual((body["status"], body.get("conclusion")), state, log.getvalue())
            self.assertEqual(body["output"]["title"] == BLOCKED, contained, log.getvalue())
        return deepcopy(self.api.bodies)

    def test_only_evaluation_step_receives_optional_string(self):
        workflow = yaml.safe_load(workflows.REUSABLE_GATEKEEPER.read_text())
        self.assertEqual(set(workflow[True]), {"workflow_call"})
        spec = workflow[True]["workflow_call"]["inputs"]["permitted_pull_request_id"]
        self.assertEqual((spec["type"], spec["default"], spec.get("required", False)), ("string", "", False))
        stage, evaluate, manual = workflow["jobs"]["all-checks-passed"]["steps"]
        self.assertNotIn(ENV, str(manual))
        self.assertNotIn(ENV, str(stage))
        self.assertEqual(evaluate["env"][ENV], "${{ inputs.permitted_pull_request_id }}")
        self.assertNotIn(ENV, evaluate["run"])
        self.assertNotIn("${{", evaluate["run"])

    def test_default_and_omitted_have_identical_reads_and_posts(self):
        self.api.details[1]["pull_requests"] = []
        with patch.object(gate.time, "time", return_value=12345), patch.object(gate.time, "monotonic", return_value=10):
            for manifest in ("", "[]", self.api.manifest()):
                with self.subTest(manifest=manifest), patch.dict(os.environ, {"GATEKEEPER_REQUIRED_WORKFLOWS": manifest}):
                    os.environ.pop(ENV, None)
                    previous = self.invoke(PASSED, code=0)
                    reads = Counter(self.reads)
                    os.environ[ENV] = ""
                    self.assertEqual(previous, self.invoke(PASSED, code=0))
                    self.assertEqual(reads, Counter(self.reads))
                    self.assertEqual(reads[OPEN], 1)
                    self.assertTrue(reads.keys().isdisjoint(self.routes))

    def test_bad_input_resolves_destinations_before_failure_without_logging(self):
        for value in ("0", "-1", "01", "+1", " 123", "123\n", "１２３", "1" * 21, "sensitive-fixture"):
            with self.subTest(value=value), patch.dict(os.environ, {ENV: value}):
                self.invoke()
                self.assertNotIn(DETAIL, self.reads)
        for manifest in ("", " ", "[]", "{", "[" * 2000, "null", "[{}]", self.api.manifest(event="push"),
                         self.api.manifest("merge"), self.api.manifest(path=gate.GATE_WORKFLOW_PATH),
                         self.api.manifest(path=".github/workflows/call-reusable-review-event.yml")):
            with self.subTest(manifest=manifest), patch.dict(os.environ, {"GATEKEEPER_REQUIRED_WORKFLOWS": manifest}):
                self.invoke()
                self.assertNotIn(DETAIL, self.reads)

    def test_valid_evidence_is_checked_twice_but_never_published_as_passing(self):
        for trigger in (HEAD, MERGE):
            bodies = self.invoke(contained=True, trigger=trigger)
            for body in bodies:
                summary = body["output"]["summary"]
                self.assertIn(gate.EVALUATED_MARKER, summary)
                self.assertIn("<!-- gatekeeper-refs-complete -->", summary)
                self.assertIn(json.dumps([HEAD, MERGE]), summary)
                self.assertLessEqual(len(summary.encode()), 60000)
            self.assertEqual([p for p in self.reads if p in {OPEN, DETAIL, EVENTS, BRANCH, RUN, JOBS}],
                             [OPEN, OPEN, DETAIL, EVENTS, BRANCH, RUN, JOBS, RUN, OPEN, DETAIL, EVENTS, BRANCH])

    def test_membership_and_identity_are_required_on_both_reads(self):
        for key, values in {
            "author_association": ["CONTRIBUTOR", "COLLABORATOR", "NONE", None, "OWNER"],
            "id": [True, 123.0, "123", 124], "number": [False, 7.0, 8],
            "draft": [True, None, 0], "state": ["closed"], "auto_merge": [False, {}],
            "merge_commit_sha": [None, [], "bad", OTHER, HEAD],
            "user": [{"id": 31, "type": "Bot"}, {"id": 32, "type": "User"}, {"type": "User", "id": True}],
            "head": [dict(PR["head"], **change) for change in
                     ({"ref": ""}, {"ref": "changed"}, {"repo": None}, {"repo": {"id": 43}}, {"sha": OTHER})],
            "base": [dict(PR["base"], **change) for change in
                     ({"ref": "release"}, {"repo": {"id": 43}}, {"sha": OTHER})],
        }.items():
            for nth in (1, 2):
                for value in values:
                    with self.subTest(key=key, value=value, read=nth):
                        self.overrides = {(DETAIL, nth): dict(PR, **{key: value})}
                        self.invoke()
                self.overrides = {(DETAIL, nth): {k: v for k, v in PR.items() if k != key}}
                self.invoke()
        self.overrides = {}
        self.routes[DETAIL] = dict(PR, author_association="OWNER")
        self.invoke(contained=True)

    def test_stale_list_and_other_pr_sharing_either_destination(self):
        other = dict(PR, id=124, number=8, head=dict(PR["head"], sha=OTHER))
        for nth in (2, 3):
            for rows in ([], [PR, PR], [dict(PR, id=124)], [dict(PR, merge_commit_sha=OTHER)],
                         [PR, other], [PR, dict(other, merge_commit_sha=HEAD)],
                         [PR, dict(other, head=PR["head"], merge_commit_sha=OTHER)],
                         [PR, dict(other, head=dict(PR["head"], sha=MERGE), merge_commit_sha=OTHER)],
                         [PR, dict(other, merge_commit_sha="bad")], [PR, {}]):
                with self.subTest(nth=nth, rows=rows):
                    self.overrides = {(OPEN, nth): rows}
                    self.invoke()
        self.overrides = {}
        self.api.prs.append(other)
        self.invoke(trigger=MERGE, refs=(HEAD, MERGE, OTHER))
        self.api.prs = []
        self.invoke(refs=(HEAD,))

    def test_only_explicit_null_is_safe_for_an_unrelated_merge(self):
        other = dict(PR, id=124, number=8, head=dict(PR["head"], sha=OTHER), merge_commit_sha=None)
        self.api.prs.append(other)
        self.invoke(contained=True)
        missing = other.copy()
        del missing["merge_commit_sha"]
        for nth in (2, 3):
            for row in (missing, dict(other, merge_commit_sha=[]), dict(other, head=PR["head"]),
                        dict(other, head=dict(PR["head"], sha=MERGE))):
                with self.subTest(nth=nth, row=row):
                    self.overrides = {(OPEN, nth): [PR, row]}
                    self.invoke()

    def test_policy_denial_is_visible_in_check_summary_and_log(self):
        with patch.dict(os.environ, {ENV: "124"}):
            bodies = self.invoke(reconcile=True)
        for body in bodies:
            self.assertIn("PullRequestNotPermitted", body["output"]["summary"])
        self.assertIn("This pull request is outside the permitted scope", self.log)

    def test_opt_in_never_substitutes_a_branch_for_unreadable_sha_evidence(self):
        for code in (404, 422):
            route = f"/commits/{HEAD}/check-runs?filter=latest&per_page=100&page=1"
            with urllib.error.HTTPError(route, code, "sensitive-fixture", {}, None) as error:
                self.overrides = {(route, 1): error}
                self.invoke()
            self.assertEqual(self.reads.count(OPEN), 1)
            self.assertFalse(any("/commits/feature/" in path for path in self.reads))

    def test_malformed_report_refs_and_inventory_cannot_pass(self):
        for value in (None, {}, [MERGE], "bad", 55):
            self.api.prs = [dict(PR, merge_commit_sha=value)]
            self.invoke(refs=(HEAD,))
        self.api.prs = [dict(PR, head={})]
        self.invoke(refs=(HEAD,))
        self.api.prs = [PR]
        original = gate.required_workflow_checks

        def corrupt(repo, entries, prs, inventory, token, metadata):
            inventory[OTHER] = []
            return original(repo, entries, prs, inventory, token, metadata)

        with patch.object(gate, "required_workflow_checks", side_effect=corrupt):
            self.invoke()

    def test_current_default_tip_and_repo_checked_twice(self):
        for nth in (1, 2):
            for route, response in (("", {"id": 43, "default_branch": "main"}),
                                    ("", {"id": 42, "default_branch": "release"}),
                                    (BRANCH, {"name": "main", "commit": {"sha": OTHER}})):
                self.overrides = {(route, nth): response}
                self.invoke()

    def test_collision_on_second_page_of_closing_list(self):
        others = [dict(PR, number=i, id=i, head=dict(PR["head"], sha=OTHER), merge_commit_sha=BASE)
                  for i in range(200, 299)]
        self.routes[OPEN] = [PR, *others]
        second = OPEN[:-1] + "2"
        self.routes[second] = []
        self.overrides = {(second, 3): [dict(PR, number=300, id=300)]}
        self.invoke()
        self.assertEqual(self.reads.count(second), 3)

    def test_evidence_ids_cannot_use_numeric_aliases(self):
        for route in ((RUN, 1), (RUN, 2)):
            for field in ("id", "workflow_id", "run_attempt"):
                original = self.api.details[1]
                self.overrides = {route: dict(original, **{field: float(original[field])})}
                self.invoke()
        self.overrides = {}
        self.api.jobs[1][0]["run_id"] = True
        self.invoke()

    def test_history_is_fully_paged_stable_and_unique(self):
        self.routes[EVENTS] = [{"id": i, "event": "mentioned"} for i in range(1, 101)]
        second = EVENTS[:-1] + "2"
        self.routes[second] = [{"id": 101, "event": "review_requested"}]
        self.invoke(contained=True)
        self.assertEqual(self.reads.count(second), 2)
        for data in ([], [None], [1], [{}], {}, [{"id": True, "event": "assigned"}],
                     [{"id": 1, "event": "mentioned"}], [{"id": 0, "event": "mentioned"}],
                     [{"id": 101, "event": "subscribed"}], [{"id": 102, "event": "review_requested"}],
                     RuntimeError("sensitive-fixture")):
            self.overrides = {(second, 2): data}
            self.invoke()
        self.overrides = {}
        for event in ("closed", "reopened", "head_ref_force_pushed", "head_ref_deleted", "head_ref_restored",
                      "base_ref_changed", "auto_merge_enabled", "transferred", "unknown", None):
            with self.subTest(event=event):
                self.routes[second] = [{"id": 101, "event": event}]
                self.invoke()
                self.assertNotIn(JOBS, self.reads)

    def test_read_errors_are_sanitized_and_previous_destinations_recovered(self):
        for route in (OPEN, DETAIL, BRANCH, EVENTS, RUN, JOBS, "", "/actions/workflows/test.yml",
                      f"/actions/runs?head_sha={HEAD}&per_page=100&page=1"):
            with self.subTest(route=route):
                self.overrides = {(route, 1): RuntimeError("sensitive-fixture")}
                with patch.object(gate, "previous_publication_refs", return_value={HEAD, MERGE, OTHER}):
                    self.invoke(refs=(HEAD, MERGE, OTHER))

    def validation_failure(self):
        self.reads = []
        entries = gate.parse_required_workflows(self.api.manifest())
        with patch.object(gate, "_get", side_effect=self.get), self.assertRaises(ValueError) as caught:
            gate.required_workflow_checks("org/repo", entries, [PR], {HEAD: [], MERGE: []}, "", {})
        return caught.exception

    def test_nested_read_failures_keep_the_cause_private(self):
        with urllib.error.HTTPError(EVENTS, 403, "sensitive-fixture", {}, None) as forbidden:
            for error, category in (
                (forbidden, "HTTP error"),
                (urllib.error.URLError("sensitive-fixture"), "network error"),
                (OSError("sensitive-fixture"), "I/O error"),
                (ValueError("sensitive-fixture"), "invalid data"),
                (RuntimeError("sensitive-fixture"), "unexpected error"),
            ):
                with self.subTest(category=category):
                    self.routes[EVENTS] = error
                    failure = self.validation_failure()
                    self.assertIs(failure.__cause__, error)
                    self.assertIsNotNone(error.__traceback__)
                    self.assertNotIn("sensitive-fixture", str(failure))
                    self.invoke()
                    self.assertIn(category, self.log)
                    self.assertNotIn("Traceback", self.log)

    def test_null_merge_is_a_validation_failure_on_both_destinations(self):
        self.routes[DETAIL] = dict(PR, merge_commit_sha=None)
        cause = self.validation_failure().__cause__
        self.assertIs(type(cause), ValueError)
        self.assertEqual(str(cause), "invalid commit")
        self.invoke()
        self.assertIn("invalid data", self.log)
        self.assertNotIn("Traceback", self.log)

    def test_required_pr_link_is_exact_in_inventory_and_both_detail_reads(self):
        original = self.api.details[1]
        drift = dict(LINK, base={"sha": OTHER, "ref": "main"})
        for links in ([], None, {}, [None], [dict(LINK, number=8)], [dict(LINK, number=7.0)],
                      [dict(LINK, head={"sha": OTHER})], [dict(LINK, base={})], [drift],
                      [dict(LINK, base={"sha": BASE, "ref": "other"})], [LINK, drift], [LINK, LINK], [LINK, None]):
            for read in (0, 1, 2):
                with self.subTest(links=links, read=read):
                    bad = dict(original, pull_requests=links)
                    self.api.inventories[HEAD] = [original if read else bad]
                    self.overrides = {(RUN, read): bad} if read else {}
                    self.invoke()
                    self.assertIn("PullRequestValidationError", self.log)

    def test_canary_specific_evidence_cannot_enable_a_live_pass(self):
        job = self.api.jobs[1][0]
        steps = [{"name": name, "status": "completed", "conclusion": "success"}
                 for name in ("unit tests", "replay", "failure drill")]
        for case in ("missing steps", "renamed job", "unrelated PR"):
            with self.subTest(case=case):
                job.update(name="drill", steps=steps)
                if case == "missing steps":
                    job["steps"] = []
                elif case == "renamed job":
                    job["name"] = "other"
                else:
                    self.api.prs.append(dict(PR, id=124, number=8, head=dict(PR["head"], sha=OTHER),
                                             merge_commit_sha="e" * 40))
                # These are not generic workflow requirements. The final write guard still applies.
                self.invoke(contained=True)
                self.assertIn(JOBS, self.reads)

    def test_ci_and_persona_still_control_outcome(self):
        self.api.jobs[1][0]["conclusion"] = "skipped"
        self.invoke(PENDING, code=0)
        self.api.jobs[1][0]["conclusion"] = "failure"
        self.invoke(FAILED, code=0)
        self.api.jobs[1][0]["conclusion"] = "success"
        self.api.statuses = {"total_count": 1, "statuses": [{"context": "other", "state": "failure"}]}
        self.invoke(FAILED, code=0)
        self.api.statuses = EMPTY_STATUSES
        with patch.dict(os.environ, {"PERSONA_REVIEW_REQUIRED": "true"}):
            reviews = DETAIL + "/reviews?per_page=100&page=1"
            self.routes[reviews] = []
            self.invoke(PENDING, code=0)
            self.invoke(FAILED, code=0, extra=("--persona-state", "failed", "--persona-pr", "7"))
            self.routes[reviews] = [{"user": {"id": gate.PERSONA_USER_ID, "type": "Bot"}, "commit_id": HEAD,
                                     "state": "CHANGES_REQUESTED", "submitted_at": "2026-01-01T00:00:00Z", "id": 1}]
            self.invoke(FAILED, code=0)
        self.api.inventories.clear()
        self.invoke(PENDING, code=0)

    def test_late_seed_review_retarget_and_stale_sweep(self):
        self.invoke(PENDING, code=0, seed=True, refs=(HEAD,))
        self.routes[f"/commits/{HEAD}/check-runs?filter=all&per_page=100&page=1"] = {"check_runs": [{
            "name": gate.GATE_CHECK_NAME, "app": {"id": gate.GATE_APP_ID},
            "output": {"summary": gate.EVALUATED_MARKER}}]}
        self.invoke(contained=True, seed=True)
        self.routes["/actions/runs/99"] = {"event": "pull_request_review", "pull_requests": [{"number": 7}]}
        self.invoke(contained=True, trigger=OTHER, extra=("--review-run", "99"))
        with patch.dict(os.environ, {ENV: "124"}):
            self.invoke(seed=True)
            self.invoke(trigger=OTHER, extra=("--review-run", "99"))
        self.routes["/actions/runs/99"]["pull_requests"] = []
        self.overrides = {(OPEN, 3): [dict(PR, merge_commit_sha=OTHER)]}
        self.invoke(trigger=OTHER, reconcile=True, extra=("--review-run", "99"))

    def test_review_lookup_errors_are_sanitized_and_block_the_fallback_sha(self):
        for error in (urllib.error.URLError("sensitive-fixture"), RuntimeError("sensitive-fixture")):
            self.routes["/actions/runs/99"] = error
            for sweep in (False, True):
                with self.subTest(error=type(error).__name__, sweep=sweep), patch.dict(os.environ, {ENV: "124"}):
                    bodies = self.invoke(trigger=OTHER, extra=("--review-run", "99"), reconcile=sweep,
                                         refs=(OTHER, HEAD, MERGE) if sweep else (OTHER,))
                    self.assertEqual(bodies[0]["output"]["title"], "Gate preparation failed")
                    self.assertNotIn("signal is stale", self.log)
            with patch.object(gate, "_get", side_effect=error), self.assertRaises(
                    gate.workflows.PullRequestValidationError) as caught:
                gate.resolve_review_heads("org/repo", 99, "fixture", [PR])
            self.assertIs(caught.exception.__cause__, error)

    def test_partial_failure_posts_every_known_destination_and_returns_error(self):
        self.api.post_error = HEAD
        self.invoke(contained=True)
        self.routes[EVENTS] = [{"id": 1, "event": "reopened"}]
        self.invoke()

    def test_seed_lookup_errors_never_read_a_branch_or_expose_raw_errors(self):
        path = f"/commits/{HEAD}/check-runs?filter=all&per_page=100&page=1"
        for code in (404, 422):
            with urllib.error.HTTPError(path, code, "sensitive-fixture", {}, None) as error, \
                    patch.object(gate, "_open_pr_ref", return_value="feature") as fallback:
                self.overrides = {(path, 1): error}
                self.invoke(seed=True, refs=(HEAD,))
                fallback.assert_not_called()

    def test_dry_run_marks_diagnostics_in_both_outputs_and_does_not_write(self):
        for seed in (False, True):
            file = mock_open()
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": "summary"}), patch("builtins.open", file):
                self.invoke(seed=seed, extra=("--dry-run",), refs=(), code=0)
            self.assertIn("Diagnostic only", self.log)
            self.assertIn("Diagnostic only", file().write.call_args_list[0].args[0])

    def test_publisher_rejects_any_other_state_even_if_evaluation_is_bypassed(self):
        for state in (PASSED, ("completed", "neutral"), ("completed", "skipped"),
                      ("completed", None), ("in_progress", "success"), ("unknown", None)):
            with self.subTest(state=state), patch.object(gate, "_post") as post, \
                    redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                self.assertEqual(gate.publish("org/repo", {HEAD}, "", *state, "test", "", False), 2)
                post.assert_not_called()

    def transport(self, respond, *, seed=False, location="/unexpected"):
        """Run main through serialization and the real redirect/error handlers without sockets."""
        self.reads = []
        requests = []
        responses = []
        log = StringIO()

        def send(request):
            requests.append((request.get_method(), json.loads(request.data) if request.data else {}))
            body = requests[-1][1]
            receipt = dict(body, id=len(requests), app={"id": gate.GATE_APP_ID})
            receipt.setdefault("conclusion", None)
            status, data = respond(len(requests), receipt)
            headers = Message()
            if 300 <= status < 400:
                headers["Location"] = location
            if status in (403, 429):
                headers["Retry-After"] = "1"
            payload = data if isinstance(data, bytes) else json.dumps(data).encode()
            response = urllib.response.addinfourl(BytesIO(payload), headers, request.full_url, status)
            responses.append(response)
            self.addCleanup(response.close)
            response.msg = "sensitive-fixture"
            return response

        env = {"GITHUB_API_URL": "https://fixture.invalid", "GITHUB_TOKEN": "fixture"}
        args = ["--repo", "org/repo", "--sha", HEAD, "--require-ci"]
        with patch.dict(os.environ, env), patch.object(gate, "_get", side_effect=self.get), \
                patch.object(urllib.request.HTTPSHandler, "https_open", side_effect=send), \
                patch.object(urllib.request, "urlopen", urllib.request.build_opener().open), \
                redirect_stdout(log), redirect_stderr(log):
            code = gate.main(args + (["--seed"] if seed else []))
        self.assertNotIn("sensitive-fixture", log.getvalue())
        self.assertEqual([m for m, _ in requests], ["POST"] * len(requests))
        for response in responses:
            self.assertTrue(response.closed, f"unclosed HTTP {response.code} response")
        return code, [body for _, body in requests]

    def test_protected_post_closes_errors_before_parsing_redirect_locations(self):
        for status in (301, 302, 303, 307, 308, 404, 422):
            with self.subTest(status=status):
                code, bodies = self.transport(lambda n, receipt: (status, {}), seed=True,
                                              location="https://[invalid")
                self.assertEqual((code, len(bodies)), (2, 1))

    def test_rejected_write_and_lost_ack_never_leave_a_new_pass_or_retry(self):
        for fault in (403, 422, 429, 503, "lost ack", "timeout", "reset"):
            for index in (1, 2):
                accepted = []

                def respond(n, receipt):
                    if n == index and isinstance(fault, int):
                        return fault, {}
                    accepted.append(receipt)
                    if n == index:
                        raise {"lost ack": urllib.error.URLError, "timeout": TimeoutError,
                               "reset": ConnectionResetError}[fault]("sensitive-fixture")
                    return 201, receipt

                with self.subTest(fault=fault, index=index):
                    code, bodies = self.transport(respond)
                    self.assertEqual(code, 2)
                    self.assertEqual([b["head_sha"] for b in bodies], [HEAD, MERGE])
                    self.assertEqual([b["conclusion"] for b in bodies], ["failure", "failure"])
                    self.assertTrue(accepted)
                    self.assertTrue(all(b["conclusion"] == "failure" for b in accepted))

    def test_protected_post_requires_exact_receipt_and_never_follows_redirects(self):
        # A seed normally returns 0, so transport errors cannot hide behind containment's exit 2.
        for status, change in [(code, {}) for code in (200, 301, 302, 303, 307, 308, 403, 429, 500)] + [
            (201, {"id": True}), (201, {"id": 0}), (201, {"app": None}), (201, {"app": {"id": 1}}),
            (201, {"app": {"id": float(gate.GATE_APP_ID)}}), (201, {"name": "other"}),
            (201, {"head_sha": MERGE}), (201, {"status": "completed"}), (201, {"conclusion": "success"}),
            (201, b"{}"), (201, b"{"), (201, b"null"), (201, b"[]"),
        ]:
            with self.subTest(status=status, change=change):
                code, bodies = self.transport(lambda n, r: (status, change if isinstance(change, bytes)
                                                            else dict(r, **change)), seed=True)
                self.assertEqual((code, len(bodies)), (2, 1))
        for field in ("id", "app", "name", "head_sha", "status", "conclusion"):
            with self.subTest(missing=field):
                code, bodies = self.transport(lambda n, r: (201, {k: v for k, v in r.items() if k != field}),
                                              seed=True)
                self.assertEqual((code, len(bodies)), (2, 1))
        self.assertEqual(self.transport(lambda n, r: (201, r), seed=True)[0], 0)

    def test_second_receipt_failure_overrides_pending_exit_code(self):
        self.api.inventories[HEAD] = []
        self.assertEqual(self.transport(lambda n, r: (201, r))[0], 0)
        code, bodies = self.transport(lambda n, r: (201, r if n == 1 else {}))
        self.assertEqual(code, 2)
        self.assertEqual([b["head_sha"] for b in bodies], [HEAD, MERGE])
        self.assertTrue(all(b["status"] == "in_progress" and "conclusion" not in b for b in bodies))

    def test_empty_input_preserves_legacy_retry_and_success(self):
        with patch.dict(os.environ, {ENV: ""}):
            code, bodies = self.transport(lambda n, r: (503 if n == 1 else 201, r))
        self.assertEqual(code, 0)
        self.assertEqual([b["head_sha"] for b in bodies], [HEAD, HEAD, MERGE])
        self.assertEqual([b["conclusion"] for b in bodies], ["success"] * 3)
