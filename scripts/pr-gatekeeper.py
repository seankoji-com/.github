#!/usr/bin/env python3
"""Aggregator gate: one check run that blocks on ANY red check.

Each repo once listed its own required checks, a hand-maintained subset of what
actually runs. That design lets an unlisted failing check be ignored. This
posts the single check run, `gatekeeper / all-checks-passed`, that the org
`PR gatekeeper` ruleset requires everywhere.

The decision lives in `evaluate()`, which is pure: it takes the three API
payloads and returns the check-run fields to post. All I/O is in `main()`, so
the tests need no network.

Four payloads are read, and each is load-bearing:

  * `/commits/{sha}/check-runs?filter=latest` — the checks themselves. Also
    de-duplicated here by `(app.id, name)`: without that, "Re-run failed jobs"
    leaves the stale `failure` sitting beside the new `success` and the gate is
    pinned red forever.
  * `/commits/{sha}/status` — commit statuses (Vercel, Codecov and friends, if
    they ever appear). GitHub reports `state: "pending"` on an EMPTY response,
    so `total_count == 0` means "nothing", never "pending".
  * `/commits/{sha}/check-suites` — quiescence only, and only for suites with
    `latest_check_runs_count > 0`. Some app suites (`vercel`, `claude`) sit at
    `queued` with zero runs permanently; requiring every suite to be completed
    would block every PR in the org forever.
  * `/actions/runs?head_sha={sha}` — workflows can be queued before any jobs
    exist. Their latest runs must finish too; zero-job external app suites
    remain ignored. The gate, advisory workflows and review notifications
    are excluded.

`conclusion` is None unless `status == "completed"`. `in_progress` is a check
run *status*; supplying any conclusion forces `status: completed`, so
`conclusion: "in_progress"` is a 422 on every still-running PR.

Usage:
    pr-gatekeeper.py --repo owner/name --sha <head sha> [--dry-run]

Reads the token from $GITHUB_TOKEN.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gatekeeper_workflows as workflows

API = "https://api.github.com"


def api_base() -> str:
    return os.getenv("GITHUB_API_URL", API).rstrip("/")


# The check-run name, verbatim. The org ruleset matches this string exactly;
# any variation here is an unsatisfiable required context on 33 repos.
GATE_CHECK_NAME = "gatekeeper / all-checks-passed"
GATE_APP_ID = 15368  # GitHub Actions app; the only summary we trust for dispatch state
# The evaluator job's own check run is `gatekeeper / evaluate-gate`, never
# GATE_CHECK_NAME (see reusable-pr-gatekeeper.yml). It still never gates itself.
GATE_JOB_NAME = "evaluate-gate"
GATE_JOB_CHECK_NAME = GATE_CHECK_NAME.split(" / ")[0] + " / " + GATE_JOB_NAME
# Advisory jobs inside the gate's own workflow. Their result never gates a
# merge; left in, a slow run holds the gate pending and a job-level failure
# (timeout, no hosted runner) pins it red with nothing to re-run it. Matched
# by exact name and the Actions app, not by the gate's check suite, so an
# unrelated job can never be skipped by sharing a suite with the gate.
ADVISORY_CHECK_NAMES = frozenset({"recover-persona / request", "review-event / signal"})
# The coalescing control signal's job check-run name (#4469). Its cancelled
# conclusion is superseded by design, so it never blocks.
COALESCING_SIGNAL_CHECK = workflows.COALESCING_SIGNAL_CHECK
PERSONA_USER_ID = 283599686  # bot-grumpy-engineer[bot]
PERSONA_CHECK_NAME = "persona / grumpy-engineer"
PERSONA_STATE_RE = re.compile(
    r"^<!-- grumpy-dispatch:(\d+):([0-9a-f]{40}):(waiting|running|failed):(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})) -->$",
    re.MULTILINE)
DISPATCH_ALERT_MINUTES = 10
REVIEW_ALERT_MINUTES = 120
GATE_WORKFLOW_PATH = workflows.GATE_WORKFLOW_PATH
EVALUATED_MARKER = workflows.EVALUATED_MARKER

# Allowlist, deliberately. A denylist of failure values would let a conclusion
# GitHub adds tomorrow pass silently; anything unrecognised must block.
PASSING_CONCLUSIONS = frozenset({"success", "skipped", "neutral"})

# Commit-status states that pass / are still running. Everything else blocks.
PASSING_STATUS_STATES = frozenset({"success"})
PENDING_STATUS_STATES = frozenset({"pending"})


def is_gate_run(run: dict) -> bool:
    """The gate's posted verdicts and its evaluator job's own Actions check run, by exact name."""
    name = run.get("name")
    return name == GATE_CHECK_NAME or (
        name == GATE_JOB_CHECK_NAME and (run.get("app") or {}).get("id") == GATE_APP_ID)


def dedupe_check_runs(check_runs: list[dict]) -> list[dict]:
    """Drop the gate's own and advisory runs, then keep one run per (app.id, name)."""
    return workflows.dedupe_check_runs([run for run in check_runs if not is_gate_run(run)],
                                       GATE_CHECK_NAME, GATE_APP_ID, ADVISORY_CHECK_NAMES)


def evaluate(
    check_runs: list[dict],
    statuses: dict | None,
    suites: list[dict],
) -> tuple[str, str | None, str, str]:
    """Return (status, conclusion, title, summary) for the gate check run.

    Pure. `conclusion` is None whenever `status != "completed"`.
    """
    failing: list[str] = []
    pending: list[str] = []
    gate_suite_ids = {
        suite.get("id")
        for run in check_runs
        if is_gate_run(run)
        for suite in [run.get("check_suite")]
        if isinstance(suite, dict) and suite.get("id") is not None
    }

    for run in dedupe_check_runs(check_runs):
        name = workflows.evidence_label(run, run.get("name") or "(unnamed check)")
        if run.get("status") != "completed":
            pending.append(f"{name} ({workflows.safe_text(run.get('status') or 'unknown')})")
            continue
        conclusion = run.get("conclusion")
        if conclusion not in PASSING_CONCLUSIONS:
            failing.append(f"{name} ({workflows.safe_text(conclusion or 'no conclusion')})")

    # Commit statuses. An empty response reports state "pending" — read the
    # count, not the state.
    statuses = statuses or {}
    if int(statuses.get("total_count") or 0) > 0:
        for status in statuses.get("statuses") or []:
            context = workflows.evidence_label(status, status.get("context") or "(unnamed status)")
            state = status.get("state")
            if state in PASSING_STATUS_STATES:
                continue
            if state in PENDING_STATUS_STATES:
                pending.append(f"{context} (pending)")
            else:
                failing.append(f"{context} ({workflows.safe_text(state or 'no state')})")

    # Quiescence: a suite that has produced no check runs is not a suite that
    # is going to. Only suites with runs outstanding hold the gate open. The
    # gate's own Actions suite is excluded: otherwise it waits for itself.
    for suite in suites or []:
        if suite.get("id") in gate_suite_ids:
            continue
        if int(suite.get("latest_check_runs_count") or 0) <= 0:
            continue
        if suite.get("status") != "completed":
            app = workflows.safe_text((suite.get("app") or {}).get("slug") or "unknown app")
            pending.append(f"check suite {workflows.safe_text(suite.get('id'))} ({app}) not finished")

    if failing:
        title = f"{len(failing)} check{'s' if len(failing) != 1 else ''} failing"
        summary = "These checks are not passing:\n\n" + "\n".join(
            f"- {item}" for item in failing
        )
        if pending:
            summary += "\n\nStill running:\n\n" + "\n".join(
                f"- {item}" for item in pending
            )
        return "completed", "failure", title, summary

    if pending:
        title = f"Waiting on {len(pending)} check{'s' if len(pending) != 1 else ''}"
        summary = "Still running:\n\n" + "\n".join(f"- {item}" for item in pending)
        return "in_progress", None, title, summary

    return (
        "completed",
        "success",
        "All checks passed",
        "Every check run and commit status on this commit passed, was skipped, "
        "or was neutral.",
    )


def _request_json(req: urllib.request.Request) -> object:
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            retryable = exc.code >= 500 or exc.code == 429 or (
                exc.code == 403 and (exc.headers.get("Retry-After") or exc.headers.get("X-RateLimit-Remaining") == "0")
            )
            exc.close()
            if not retryable or attempt == 2:
                raise
        except (urllib.error.URLError, OSError):
            if attempt == 2:
                raise
        time.sleep(2 ** attempt)
    raise RuntimeError("request retry exhausted")


def _get(path: str, token: str) -> object:
    req = urllib.request.Request(
        f"{api_base()}{path}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "seankoji-pr-gatekeeper",
        },
    )
    try:
        return _request_json(req)
    except urllib.error.HTTPError as exc:
        exc.request_path = path
        raise


def _post(path: str, token: str, body: dict) -> object:
    req = urllib.request.Request(
        f"{api_base()}{path}",
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "seankoji-pr-gatekeeper",
        },
    )
    return _request_json(req)


def _batch(payload: object, key: str) -> list[dict]:
    if not isinstance(payload, dict) or not isinstance(payload.get(key), list):
        raise ValueError(f"invalid {key} response")
    batch = payload[key]
    if not all(isinstance(item, dict) for item in batch):
        raise ValueError(f"invalid {key} item")
    return batch


WorkflowInventoryDrift = workflows.WorkflowInventoryDrift


def collect_workflow_checks(repo: str, sha: str, token: str,
                            inventory: dict | None = None) -> tuple[list[dict], set[int]]:
    """Inventory workflow runs through this module's injected HTTP seams."""
    checks, superseded_suites, _ = workflows.collect_workflow_checks(_get, _batch, repo, sha, token, inventory)
    return checks, superseded_suites


def _collect_for_ref(repo: str, ref: str, token: str, *, workflow_sha: str | None = None,
                     inventory: dict | None = None) -> tuple[list, dict, list]:
    return workflows.collect_for_ref(_get, _batch, repo, ref, token,
                                     workflow_sha=workflow_sha, inventory=inventory)


def _open_pr_ref(repo: str, sha: str, token: str) -> str | None:
    return workflows.open_pr_ref(_get, repo, sha, token)


def collect(repo: str, sha: str, token: str, *, inventory: dict | None = None) -> tuple[list, dict, list]:
    """Fetch the three payloads, falling back to the matching open PR ref.

    GitHub occasionally rejects a head SHA on the checks endpoints while it
    accepts its branch name. The check run remains attached to the exact SHA.
    """
    try:
        return _collect_for_ref(repo, sha, token, inventory=inventory)
    except urllib.error.HTTPError as exc:
        if exc.code not in (404, 422):
            raise
        missing_ref_error = exc
    ref = _open_pr_ref(repo, sha, token)
    if ref is None:
        raise missing_ref_error
    return _collect_for_ref(repo, ref, token, workflow_sha=sha, inventory=inventory)


parse_required_workflows = workflows.parse_required_workflows


def required_workflow_checks(repo: str, entries: list[dict], prs: list[dict], inventory: dict,
                             token: str, metadata: dict) -> list[dict]:
    """Verify caller-declared workflows through this module's injected seams."""
    return workflows.required_workflow_checks(
        _get, _batch, repo, entries, prs, inventory, token, metadata)


def persona_verdict(reviews: list[dict], sha: str) -> tuple[str, str | None]:
    """Only a submitted verdict from Grumpy on this exact head can satisfy us."""
    matching = [r for r in reviews
                if (r.get("user") or {}).get("id") == PERSONA_USER_ID
                and (r.get("user") or {}).get("type") == "Bot"
                and r.get("commit_id") == sha and r.get("submitted_at")
                and r.get("state") != "PENDING"]
    latest = max(matching, key=lambda r: (r["submitted_at"], r["id"]), default={})
    if latest.get("state") == "APPROVED":
        return "completed", "success"
    if latest.get("state") == "CHANGES_REQUESTED":
        return "completed", "failure"
    return "in_progress", None


def persona_marker(number: int, verdict: tuple[str, str | None]) -> str:
    return f"<!-- grumpy-review:{number}:{verdict[0]}:{verdict[1] or 'waiting'} -->"


def _list_all(path: str, token: str, key: str = "") -> list[dict]:
    return workflows.list_all(_get, _batch, path, token, key=key)


def open_pull_requests(repo: str, token: str) -> list[dict]:
    """Every open PR, or none when the repository has Pull Requests disabled.

    GitHub answers 404 for /pulls on a repository whose Pull Requests feature is
    off. Such a repository has no PR head to gate, and the gate still evaluates
    its push heads, so that 404 reads as an empty list instead of failing the
    evaluation. Every other 404 keeps failing closed: repository metadata must
    confirm `has_pull_requests: false` before the 404 is trusted.
    """
    try:
        return _list_all(f"/repos/{repo}/pulls?state=open", token)
    except urllib.error.HTTPError as exc:
        if exc.code != 404 or not workflows.pull_requests_disabled(_get, repo, token):
            raise
        return []


def matching_prs(prs: list[dict], sha: str) -> list[dict]:
    """A shared head gate must enforce every PR that can use that gate."""
    heads = {pr["head"]["sha"] for pr in prs
             if sha in (pr["head"]["sha"], pr.get("merge_commit_sha"))}
    return [pr for pr in prs if pr["head"]["sha"] in heads]


def collect_persona_checks(repo: str, sha: str, token: str, prs: list[dict] | None = None) -> list[dict]:
    """Central Actions runs are invisible on target commits; read actual reviews.

    No draft, fork, author or skip-review exemption. Every open PR sharing the
    commit must have its own review. Non-PR workflow commits keep normal gating.
    API errors propagate to report(), which posts a blocking diagnostic.
    """
    checks = []
    if prs is None:
        prs = open_pull_requests(repo, token)
    for pr in matching_prs(prs, sha):
        reviews = _list_all(f"/repos/{repo}/pulls/{pr['number']}/reviews", token)
        status, conclusion = persona_verdict(reviews, pr["head"]["sha"])
        checks.append({"name": f"{PERSONA_CHECK_NAME} (PR #{pr['number']})",
                       "number": pr["number"], "updated_at": pr.get("updated_at"),
                       "status": status, "conclusion": conclusion,
                       "marker": persona_marker(pr['number'], (status, conclusion)),
                       "head_sha": pr["head"]["sha"], "merge_sha": pr.get("merge_commit_sha"),
                       "html_url": f"https://github.com/{repo}/pull/{pr['number']}#pullrequestreview"})
    return checks


def _parse_stamp(stamp: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, TypeError):
        return None


def persona_progress(checks: list[dict], prior_runs: list[dict],
                     signal_state: str = "", signal_pr: int = 0,
                     signal_sha: str = "") -> list[str]:
    """Describe exact-head dispatch state carried by previous gate summaries."""
    prior = {}
    for run in prior_runs:
        if run.get("name") != GATE_CHECK_NAME or (run.get("app") or {}).get("id") != GATE_APP_ID:
            continue
        run_id = int(run.get("id") or 0)
        summary = (run.get("output") or {}).get("summary") or ""
        for number, sha, state, stamp in PERSONA_STATE_RE.findall(summary):
            parsed = _parse_stamp(stamp)
            if parsed is None:
                continue
            key = (int(number), sha)
            if key not in prior or (parsed, run_id) > (prior[key][2], prior[key][3]):
                prior[key] = (state, stamp, parsed, run_id)
    now = datetime.now(timezone.utc)
    descriptions = []
    for check in checks:
        if check["status"] == "completed":
            continue
        key = (check["number"], check["head_sha"])
        if key in prior:
            state, stamp, since, _ = prior[key]
        else:
            default_stamp = check.get("updated_at") or ""
            parsed = _parse_stamp(default_stamp)
            if parsed is not None:
                state, stamp, since = "waiting", default_stamp, parsed
            else:
                state = "waiting"
                stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
                since = now

        if signal_state and signal_pr == check["number"] and signal_sha == check["head_sha"]:
            state = signal_state
            stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            since = now

        age = max(0, (now - since).total_seconds() / 60)
        if state == "failed":
            check["status"], check["conclusion"] = "completed", "failure"
            message = f"PR #{check['number']}: review dispatch or job failed. Check recovery status on the PR"
        elif state == "running":
            message = f"PR #{check['number']}: review running"
            if age >= REVIEW_ALERT_MINUTES:
                message += f"; alert: running for {int(age)} minutes"
        else:
            message = f"PR #{check['number']}: waiting for review dispatch"
            if age >= DISPATCH_ALERT_MINUTES:
                message += f"; alert: undispatched for {int(age)} minutes"
        check["dispatch_marker"] = (
            f"<!-- grumpy-dispatch:{check['number']}:{check['head_sha']}:{state}:{stamp} -->")
        descriptions.append(message)
    return descriptions


class StaleReviewSignal(ValueError):
    """A review signal that matched no open PR.

    A review event can sit in the workflow_run queue long enough for its PR to
    close or merge first, so the signal then belongs to no open PR and there is
    nothing left to publish. Subclasses ValueError so a caller that does not
    handle it fails closed. The single-head path re-evaluates any open PR its
    previous gate published to (see stale_signal_heads).
    """


def resolve_review_heads(repo: str, run_id: int, token: str, open_prs: list[dict] | None = None) -> list[str]:
    """Resolve fork review signals using trusted GitHub run and PR metadata.

    Raises StaleReviewSignal when the signal matches no open PR. An unreadable
    run or PR list still raises its own error, so unreadable check state keeps
    failing closed instead of being mistaken for a stale signal.
    """
    run = _get(f"/repos/{repo}/actions/runs/{run_id}", token)
    if run.get("event") != "pull_request_review":
        raise ValueError("not a review event workflow run")
    linked = {p["number"] for p in run.get("pull_requests", [])}
    heads = set()
    for pr in (open_prs if open_prs is not None else open_pull_requests(repo, token)):
        head = pr["head"]
        same_branch = ((run.get("head_repository") or {}).get("id") is not None
                       and (head.get("repo") or {}).get("id") == run["head_repository"]["id"]
                       and head.get("ref") == run.get("head_branch"))
        same_commit = bool(run.get("head_sha")) and run["head_sha"] in (head["sha"], pr.get("merge_commit_sha"))
        if pr["number"] in linked or same_branch or same_commit:
            heads.add(head["sha"])
    if not heads:
        raise StaleReviewSignal("could not associate review event with an open PR")
    return sorted(heads)


def stale_signal_heads(repo: str, sha: str, token: str, open_prs: list[dict]) -> list[str]:
    """Open heads an unassociated review signal's previous gate still covers.

    A deleted fork loses branch identity and base movement replaces the run's
    merge SHA, so re-evaluate every open PR among the destinations last gated
    for the signal SHA. Read failures propagate to the blocking fallback.
    """
    refs = previous_publication_refs(repo, sha, token)
    return sorted({pr["head"]["sha"] for pr in open_prs
                   if refs & {pr["head"]["sha"], pr.get("merge_commit_sha")}})


def previous_publication_refs(repo: str, sha: str, token: str) -> set[str]:
    """Recover destinations from our last gate if PR metadata is unavailable."""
    refs = set()
    for check in _list_all(f"/repos/{repo}/commits/{sha}/check-runs?filter=all", token, "check_runs"):
        if check.get("name") != GATE_CHECK_NAME or (check.get("app") or {}).get("id") != GATE_APP_ID:
            continue
        summary = (check.get("output") or {}).get("summary") or ""
        if "<!-- gatekeeper-refs-complete -->" not in summary:
            continue
        match = re.search(r"<!-- gatekeeper-refs:(\[.*?\]) -->", summary)
        if not match:
            continue
        previous = json.loads(match[1])
        if not isinstance(previous, list) or not all(isinstance(ref, str) and re.fullmatch(r"[0-9a-f]{40}", ref) for ref in previous):
            raise ValueError("invalid previous gate destinations")
        refs.update(previous)
    return refs


def has_evaluated_gate(repo: str, sha: str, token: str) -> bool:
    """A delayed seed must refresh an evaluated gate, not erase its verdict."""
    page = 1
    ref = sha
    while True:
        try:
            payload = _get(f"/repos/{repo}/commits/{ref}/check-runs?filter=all&per_page=100&page={page}", token)
        except urllib.error.HTTPError as exc:
            if exc.code not in (404, 422) or ref != sha:
                raise
            alternate = _open_pr_ref(repo, sha, token)
            if alternate is None or alternate == sha:
                raise
            ref, page = alternate, 1
            continue
        batch = _batch(payload, "check_runs")
        for check in batch:
            if ref != sha and check.get("head_sha") != sha:
                continue
            if check.get("name") != GATE_CHECK_NAME or (check.get("app") or {}).get("id") != GATE_APP_ID:
                continue
            output = check.get("output") or {}
            summary = output.get("summary") or ""
            title = output.get("title") or ""
            if (EVALUATED_MARKER in summary or
                    ("<!-- gatekeeper-refs-complete -->" in summary and title
                     and title != "Gate seeded, awaiting CI")):
                return True
        if len(batch) < 100:
            return False
        page += 1


def publish(repo, refs, token, status, conclusion, title, summary, dry_run, result=0):
    """Publish the same seed or verdict to every destination, retaining failures."""
    print(f"{status} / {conclusion or '-'}: {workflows.safe_text(title)}", flush=True)
    # Indent every line so event data cannot introduce Actions log commands.
    print("\n".join("  " + line for line in summary.splitlines()), flush=True)
    workflows.write_job_summary(refs, status, conclusion, title, summary)
    if dry_run:
        return 0
    body = {"name": GATE_CHECK_NAME, "status": status,
            "output": {"title": title, "summary": summary}}
    if status == "completed":
        body["conclusion"] = conclusion
    for ref in sorted(refs):
        try:
            _post(f"/repos/{repo}/check-runs", token, dict(body, head_sha=ref))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            if isinstance(exc, urllib.error.HTTPError) and exc.code == 403:
                print(f"::error::could not post the gate check run for {ref}: 403 Forbidden "
                      f"(check GITHUB_TOKEN checks:write permission or fork review token restriction)",
                      file=sys.stderr)
            else:
                print(f"::error::could not post the gate check run for {ref}: {exc}", file=sys.stderr)
            result = 2
    return result


def report(repo: str, sha: str, token: str, dry_run: bool = False, error: str | None = None,
           seed: bool = False, persona_state: str = "", persona_pr: int = 0,
           open_prs: list[dict] | None = None, require_ci: bool = False,
           required_workflows: str = "", workflow_metadata: dict | None = None) -> int:
    started = time.monotonic()
    print(f"Evaluating {workflows.safe_text(sha)}: check runs, commit statuses, "
          "active suites, workflow runs, and configured current-head review requirements; "
          "publishing to head and matching merge refs", flush=True)
    if seed:
        try:
            if has_evaluated_gate(repo, sha, token):
                return report(repo, sha, token, dry_run=dry_run, require_ci=require_ci,
                              **({"required_workflows": required_workflows} if required_workflows else {}))
        except (urllib.error.URLError, OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
            return report(repo, sha, token, dry_run=dry_run, error=str(exc))
        title = "Gate seeded, awaiting CI"
        summary = (
            "Gate seeded on PR event. Awaiting workflow runs.\n\n"
            f'<!-- gatekeeper-refs:{json.dumps([sha])} -->\n'
            "<!-- gatekeeper-refs-complete -->"
        )
        return publish(repo, {sha}, token, "in_progress", None, title, summary, dry_run)

    publish_refs = {sha}
    refs_complete = False  # A supplied SHA alone does not resolve PR destinations.
    result = 0
    awaiting_ci = False
    try:
        if error:
            raise ValueError(error)
        try:
            entries = parse_required_workflows(required_workflows)
        except ValueError:
            entries = None  # Resolve destinations before reporting bad input.
        persona_checks = []
        # Ship disabled, validate the fleet, then enable the org Actions variable.
        # An absent review must hold the existing required gate pending.
        persona_required = os.environ.get("PERSONA_REVIEW_REQUIRED") == "true"
        prs = []
        if open_prs is not None or persona_required or require_ci or entries or entries is None:
            prs = matching_prs(open_prs if open_prs is not None else
                               open_pull_requests(repo, token), sha)
            # Resolve both destinations before reading reviews, so an API
            # failure also replaces any earlier green merge gate.
            publish_refs.update(ref for pr in prs
                                for ref in (pr["head"]["sha"], pr.get("merge_commit_sha")) if ref)
            refs_complete = True
            # A malformed manifest still resolves destinations first and then
            # re-raises below; its review reads would be discarded, so skip them.
            if persona_required and entries is not None:
                persona_checks = collect_persona_checks(repo, sha, token, prs)
        if entries is None:
            parse_required_workflows(required_workflows)
        inventory = {} if entries else None
        collect_args = {"inventory": inventory} if entries else {}
        runs, statuses, suites = collect(repo, sha, token, **collect_args)
        # CI registration is per shared PR head, not per destination SHA.
        # Head-only and merge-only CI are valid; require one real inventory,
        # then evaluate every registered inventory. Empty across all refs stays
        # pending; our seed/advisory checks do not establish CI registration.
        def has_ci(checks, commit_statuses):
            return bool(dedupe_check_runs(checks) or int((commit_statuses or {}).get("total_count") or 0))

        ci_registered = has_ci(runs, statuses)
        progress = persona_progress(persona_checks, runs, persona_state, persona_pr, sha)
        runs = runs + persona_checks
        extra_summaries = []
        for ref in sorted(publish_refs - {sha}):
            other_runs, other_statuses, other_suites = collect(repo, ref, token, **collect_args)
            ci_registered |= has_ci(other_runs, other_statuses)
            other_status, other_conclusion, _, other_summary = evaluate(
                other_runs, other_statuses, other_suites)
            runs = runs + [{"name": f"Checks on {ref}", "status": other_status,
                            "conclusion": other_conclusion}]
            extra_summaries.append(other_summary)
        if entries:
            runs += required_workflow_checks(repo, entries, prs, inventory, token,
                                              workflow_metadata if workflow_metadata is not None else {})
        awaiting_ci = (open_prs is not None or require_ci) and not ci_registered
        if awaiting_ci:
            runs = runs + [{"name": "Awaiting CI registration", "status": "queued", "conclusion": None}]
        status, conclusion, title, summary = evaluate(runs, statuses, suites)
        summary += (f"\n\nAggregated {len(dedupe_check_runs(runs))} check/workflow/review entries, "
                    f"{int((statuses or {}).get('total_count') or 0)} head commit statuses, "
                    f"and {len(suites)} head suites. Matching merge-ref verdicts are included when available.")
        if extra_summaries:
            summary += "\n\n" + "\n\n".join(extra_summaries)
        if persona_checks:
            summary += "\n\nGrumpy Engineer review of the current PR head is required.\n"
            summary += "\n".join(c["marker"] for c in persona_checks)
            if progress:
                summary += "\n\n" + "\n".join(progress)
                summary += "\n" + "\n".join(c["dispatch_marker"] for c in persona_checks if c.get("dispatch_marker"))
                if status == "in_progress":
                    title = ("Grumpy Engineer · " + progress[0] if len(progress) == 1
                             else f"Waiting for Grumpy Engineer on {len(progress)} PRs")
                if any("alert:" in item for item in progress):
                    print("::warning::" + "; ".join(item for item in progress if "alert:" in item))
            if conclusion == "failure":
                # A failed dispatch and an actual request for changes need different actions.
                # Keep the aggregate count and the full CI diagnosis in the report.
                for check in persona_checks:
                    if check["conclusion"] == "failure":
                        reason = ("Grumpy review unavailable" if check.get("dispatch_marker")
                                  else "Grumpy requested changes")
                        title = f"{reason} on PR #{check['number']} · {title}"
                        break
    except (urllib.error.URLError, OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
        # Recover independently of the failed PR-list/review-run request.
        # Every published verdict records its destinations for this purpose.
        result = 2
        try:
            recovered = previous_publication_refs(repo, sha, token)
            publish_refs.update(recovered)
            refs_complete |= bool(recovered)
        except (urllib.error.URLError, OSError, ValueError, TypeError, AttributeError, KeyError):
            print("::error::could not recover all previous gate destinations; retry required", file=sys.stderr)
        # The job lives on main, so put read/shape failures on the PR too.
        status, conclusion = "completed", "failure"
        title = "Could not read check state"
        summary = f"Gate evaluation failed: {type(exc).__name__}. See the gatekeeper job log and retry."
        path = getattr(exc, "request_path", "unknown endpoint")
        print(f"::error::{title} at {path}: {exc}", file=sys.stderr)
    status, conclusion, title, summary, result = workflows.finalize_report(
        status, conclusion, title, summary, refs=publish_refs, refs_complete=refs_complete,
        awaiting_ci=awaiting_ci, elapsed=time.monotonic() - started, result=result)
    return publish(repo, publish_refs, token, status, conclusion, title, summary, dry_run, result)


def reconcile_open(repo: str, token: str, dry_run: bool, sha: str | None = None,
                   review_run: int | None = None, persona_state: str = "", persona_pr: int = 0,
                   required_workflows: str = "", require_ci: bool = False) -> int:
    """Handle the event and current PRs once per destination inventory.

    Tracking lasts only for this invocation. A fresh PR snapshot after the
    event catches changed heads/merge refs and shared-head review membership.
    SHA-only tracking would incorrectly suppress those current destinations.
    """
    evaluated = set()
    result = 0
    contract_args = {"required_workflows": required_workflows, "workflow_metadata": {}} if required_workflows else {}

    def refresh(target, prs, *, signal=False):
        nonlocal result
        matches = matching_prs(prs, target)
        # Merge events use the same head inventory as the subsequent refresh.
        head = matches[0]["head"]["sha"] if matches else target
        destinations = tuple(sorted((pr.get("number", 0), pr["head"]["sha"],
                                     pr.get("merge_commit_sha") or "") for pr in matches))
        key = (head, destinations)
        if key in evaluated:
            return
        result = max(result, report(repo, head, token, dry_run, open_prs=prs, require_ci=require_ci,
                                    persona_state=persona_state if signal and head == sha else "",
                                    persona_pr=persona_pr if signal and head == sha else 0, **contract_args))
        # Failed reads/publications still count as attempts and keep result=2.
        evaluated.add(key)

    if sha:
        try:
            prs = open_pull_requests(repo, token)
            try:
                heads = resolve_review_heads(repo, review_run, token, prs) if review_run else [sha]
            except StaleReviewSignal as exc:
                # The reviewed PR closed or merged while its review event sat in
                # the queue. Nothing is left to publish for the signal, and the
                # sweep below still evaluates every open PR, so a stale signal
                # cannot suppress a gate. A read failure is not this case; it
                # propagates to the blocking fallback instead.
                print(f"::notice::{exc}; signal is stale, reconciling open PRs only", file=sys.stderr)
                heads = []
            for head in heads:
                refresh(head, prs, signal=True)
        except (urllib.error.URLError, OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
            result = max(result, report(repo, sha, token, dry_run, error=str(exc),
                                        require_ci=require_ci, **contract_args))
    try:
        prs = open_pull_requests(repo, token)
        for head in sorted({pr["head"]["sha"] for pr in prs}):
            refresh(head, prs)
    except (urllib.error.URLError, OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
        print(f"::error::could not reconcile open PRs: {exc}", file=sys.stderr)
        return 2
    return result


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--sha", help="head commit SHA")
    parser.add_argument("--reconcile-open", action="store_true", help="refresh every open PR in this repository")
    parser.add_argument("--review-run", type=int, help="resolve the current PR head from a review signal run")
    parser.add_argument("--dry-run", action="store_true", help="evaluate without posting")
    parser.add_argument("--seed", action="store_true", help="post an in-progress seed check and exit without evaluating")
    parser.add_argument("--require-ci", action="store_true", help="keep empty CI inventories pending and check PR merge commits")
    parser.add_argument("--required-workflows", default=os.environ.get("GATEKEEPER_REQUIRED_WORKFLOWS", ""),
                        help="JSON array of {path, event, ref: head|merge}; defaults to no mandatory workflows")
    parser.add_argument("--persona-state", choices=("running", "failed"), default="")
    parser.add_argument("--persona-pr", type=int, default=0)
    args = parser.parse_args(argv)
    contract_args = {"required_workflows": args.required_workflows} if args.required_workflows else {}
    if not args.sha and not args.reconcile_open:
        parser.error("--sha or --reconcile-open is required")
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        print("::error::GITHUB_TOKEN is not set", file=sys.stderr)
        return 2
    if args.seed:
        if args.persona_state or args.persona_pr:
            parser.error("--seed cannot be used with persona signal inputs")
        if args.review_run:
            parser.error("--seed cannot be used with --review-run")
        if args.reconcile_open:
            parser.error("--seed cannot be used with --reconcile-open")
        return report(args.repo, args.sha, token, args.dry_run, seed=True, require_ci=args.require_ci, **contract_args)
    if bool(args.persona_state) != bool(args.persona_pr) or args.persona_pr < 0:
        parser.error("--persona-state and --persona-pr must be provided together")
    if args.persona_state and (not args.sha or args.review_run):
        parser.error("persona signal inputs require a single --sha target")
    if args.review_run and not args.sha:
        parser.error("--review-run requires --sha as its blocking fallback")
    if args.reconcile_open:
        return reconcile_open(args.repo, token, args.dry_run, args.sha, args.review_run,
                              args.persona_state, args.persona_pr, **contract_args,
                              require_ci=args.require_ci)
    if args.review_run:
        try:
            prs = open_pull_requests(args.repo, token)
            try:
                heads = resolve_review_heads(args.repo, args.review_run, token, prs)
            except StaleReviewSignal as exc:
                heads = stale_signal_heads(args.repo, args.sha, token, prs)
                if not heads:
                    print(f"::notice::{exc}; no open PR uses its previous gate destinations", file=sys.stderr)
                    return 0
        except (urllib.error.URLError, OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
            return report(args.repo, args.sha, token, args.dry_run, error=str(exc), **contract_args)
        return max(report(args.repo, head, token, args.dry_run, require_ci=args.require_ci, **contract_args) for head in heads)
    return report(args.repo, args.sha, token, args.dry_run,
                  persona_state=args.persona_state, persona_pr=args.persona_pr, require_ci=args.require_ci, **contract_args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
