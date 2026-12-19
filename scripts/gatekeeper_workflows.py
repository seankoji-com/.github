"""Workflow evidence collection, check-run selection and gate report formatting.

Split out of `pr-gatekeeper.py` so the aggregator's decision logic and this
supporting logic each stay under the size budget. The two HTTP seams it needs
(`get`, `batch_fn`) are injected by the aggregator, which keeps ownership of
retry, authentication and monkeypatching; nothing here reads the network on its
own or imports the aggregator back.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from functools import wraps
import html
import json
import os
import re
import time
import urllib.error
import urllib.parse

# The gate's own caller workflow. Its run must never be inventoried or required.
GATE_WORKFLOW_PATH = ".github/workflows/call-reusable-pr-gatekeeper.yml"
EVALUATED_MARKER = "<!-- gatekeeper-evaluated -->"
REVIEW_SIGNAL_WORKFLOW_PATHS = frozenset({
    GATE_WORKFLOW_PATH,
    ".github/workflows/call-reusable-review-event.yml",
})
# Notification-only callers, by path and the events that caller declares. The
# greenkeeper signal checks no code and its steps stay green on any dispatch
# failure, so its runs only go red when concurrency cancels them, a runner is
# missing or the job times out. Its per-PR group cancels on every workflow or
# review completion, and the canceller is a workflow_run indexed on the default
# branch, so no newer run on the PR head ever supersedes the cancelled one.
# These runs, whatever their state, leave the inventory with any suite no gated
# run shares. A run from any other event at the same path, such as a
# pull_request CI job, is still gated under the coalescing rule below. None of
# these events can be declared in `required_workflows`.
ADVISORY_WORKFLOWS = {
    ".github/workflows/call-reusable-opencode-greenkeeper.yml":
        frozenset({"pull_request_target", "pull_request_review", "workflow_run"}),
}

# Coalescing control signals (#4469). The OpenCode greenkeeper caller keeps only
# the newest signal per pull request (`cancel-in-progress: true` on a
# PR-numbered group), so every superseded signal ends as `cancelled` by design.
# That workflow validates nothing: it checks out no code, every step is
# `continue-on-error`, the controller re-reads the pull request when it acts and
# the private schedule reconciles whatever a signal missed. Counting the
# cancellation reported an otherwise valid head as failing - permanently, since
# a cancelled run is the last word for its event key.
#
# Eligibility is exact and fail-closed. Only a `cancelled` conclusion of one of
# these paths, or of the job check run composed from the reusable's workflow and
# job name, is treated as superseded. Any other conclusion (`failure`,
# `timed_out`, `action_required`, a missing conclusion), any other path and any
# other app still blocks. Outside `ADVISORY_WORKFLOWS` events the run stays in
# the inventory, so a caller that declares the workflow in `required_workflows`
# still has it evaluated.
COALESCING_SIGNAL_PATHS = frozenset({
    ".github/workflows/call-reusable-opencode-greenkeeper.yml",
})
COALESCING_SIGNAL_CHECK = "OpenCode greenkeeper signal / signal"
COALESCING_SIGNAL_CHECKS = frozenset({COALESCING_SIGNAL_CHECK})
COALESCING_SIGNAL_HINT = "Superseded by a newer coalescing signal; not required here"


def is_coalescing_signal_path(path) -> bool:
    """True when `path` names a workflow this gate treats as a control signal."""
    return isinstance(path, str) and path.split("@", 1)[0] in COALESCING_SIGNAL_PATHS


def _latest_key(run: dict) -> tuple:
    """Ordering used to pick the surviving run of a duplicated (app, name).

    `filter=latest` is meant to do this server-side, but it is pinned rather
    than relied on: the re-run case is the one that pins the gate red.
    """
    return (
        run.get("started_at") or "",
        run.get("completed_at") or "",
        run.get("id") or 0,
    )


def dedupe_check_runs(check_runs: list[dict], gate_check_name: str, actions_app_id: int,
                      advisory_names: frozenset) -> list[dict]:
    """Drop the gate's own and advisory runs, then keep one run per (app.id, name)."""
    latest: dict[tuple, dict] = {}
    for run in check_runs:
        name = run.get("name") or ""
        if name == gate_check_name:
            continue
        app = run.get("app") or {}
        if name in advisory_names and app.get("id") == actions_app_id:
            continue
        # A superseded coalescing control signal (#4469): the producer cancels
        # every signal a newer one replaces, so `cancelled` here records a lost
        # queue position, not a failed check. Only that exact conclusion is
        # excused; a failure, timeout or any other conclusion on the same job
        # still blocks, and every other check is unaffected.
        if (name in COALESCING_SIGNAL_CHECKS and app.get("id") == actions_app_id
                and run.get("conclusion") == "cancelled"):
            continue
        key = (app.get("id"), (run.get("check_suite") or {}).get("id"), name)
        current = latest.get(key)
        if current is None or _latest_key(run) >= _latest_key(current):
            latest[key] = run
    return sorted(latest.values(), key=lambda r: (r.get("name") or "", r.get("id") or 0))


class WorkflowInventoryDrift(ValueError):
    """A paginated run inventory changed or was incomplete during the read."""


def collect_workflow_checks(get, batch_fn, repo: str, sha: str, token: str,
                            inventory: dict | None = None) -> tuple[list[dict], set[int], set[int]]:
    for attempt in range(3):
        try:
            return _collect_workflow_checks(get, batch_fn, repo, sha, token, inventory)
        except WorkflowInventoryDrift:
            if attempt == 2:
                raise
            time.sleep(1)


def _collect_workflow_checks(get, batch_fn, repo: str, sha: str, token: str,
                             inventory: dict | None = None) -> tuple[list[dict], set[int], set[int]]:
    """Include registered workflows before they create their first check run."""
    latest = {}
    known_suites = set()
    advisory_suites = set()
    review_signal_suites = set()
    seen_runs = set()
    expected_count = None
    page = 1
    while True:
        payload = get(f"/repos/{repo}/actions/runs?head_sha={urllib.parse.quote(sha, safe='')}&per_page=100&page={page}", token)
        batch = batch_fn(payload, "workflow_runs")
        count = payload.get("total_count")
        if not isinstance(count, int) or count < 0 or count > 1000:
            raise ValueError("invalid or truncated workflow run inventory")
        if expected_count is not None and count != expected_count:
            raise WorkflowInventoryDrift("workflow run inventory changed during pagination; retry")
        expected_count = count
        for run in batch:
            if permitted_id():
                _run_ids(run)
            if not run.get("id"):
                raise ValueError("missing workflow run identity")
            if run["id"] in seen_runs:
                raise WorkflowInventoryDrift("duplicate workflow run identity; retry")
            seen_runs.add(run["id"])
            if not run.get("head_sha"):
                raise ValueError("workflow run missing head SHA")
            if run["head_sha"] != sha:
                continue
            path = run.get("path")
            if not isinstance(path, str) or not path or not run.get("workflow_id") or not run.get("id"):
                raise ValueError("workflow run missing identity")
            path = path.split("@", 1)[0]
            if path in REVIEW_SIGNAL_WORKFLOW_PATHS and run.get("event") == "pull_request_review":
                # The notification can keep the suite open before its job even
                # exists. Ignore the suite's status but keep sibling job results.
                if isinstance(run.get("check_suite_id"), int):
                    review_signal_suites.add(run["check_suite_id"])
                continue
            if (str(run["id"]) == os.environ.get("GITHUB_RUN_ID")
                    or path == GATE_WORKFLOW_PATH):
                continue
            if run.get("event") in ADVISORY_WORKFLOWS.get(path, ()):
                # Drop its job check runs and suite too, not only the run.
                if isinstance(run.get("check_suite_id"), int):
                    advisory_suites.add(run["check_suite_id"])
                continue
            if isinstance(run.get("check_suite_id"), int):
                known_suites.add(run["check_suite_id"])
            key = (run["workflow_id"], run.get("event"), run.get("head_branch"))
            order = (run["id"], run.get("run_attempt") or 1)
            if key not in latest or order > latest[key][0]:
                latest[key] = (order, run)
        if len(batch) < 100:
            if len(seen_runs) != expected_count:
                raise WorkflowInventoryDrift("incomplete workflow run inventory; retry")
            break
        page += 1
    selected_suites = {run.get("check_suite_id") for _, run in latest.values()}
    if inventory is not None:
        inventory[sha] = [run for _, run in latest.values()]
    def label(value):
        return " ".join(str(value).split())[:100]

    def published_check(key, run):
        """Report the surviving run, normalising a superseded control signal.

        A coalescing signal that lost its place carries no verdict, so it is
        published as `skipped` (passing) with the reason in its label rather
        than as `cancelled`, which the conclusion allowlist blocks. Every other
        conclusion is reported exactly as GitHub recorded it.
        """
        hint = "Resolve pending execution/approval or rerun unsuccessful runs"
        conclusion = run.get("conclusion")
        if conclusion == "cancelled" and is_coalescing_signal_path(run["path"]):
            conclusion = "skipped"
            hint = COALESCING_SIGNAL_HINT
        return {"id": run["id"],
                "name": (f"Workflow {label(run['path'])} ({label(key[1])}, {label(key[2])}); run {run['id']}. "
                         f"{hint}"),
                "html_url": f"https://github.com/{repo}/actions/runs/{run['id']}",
                "status": run.get("status"), "conclusion": conclusion}

    checks = [published_check(key, run) for key, (_, run) in latest.items()]
    # A suite any gated run still selects is never dropped.
    return checks, (known_suites | advisory_suites) - selected_suites, review_signal_suites - selected_suites


def _check_runs(get, batch_fn, repo, ref, token):
    runs: list = []
    page = 1
    while True:
        payload = get(
            f"/repos/{repo}/commits/{ref}/check-runs"
            f"?filter=latest&per_page=100&page={page}",
            token,
        )
        batch = batch_fn(payload, "check_runs")
        runs.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return runs


def _statuses(get, batch_fn, repo, ref, token):
    statuses = None
    page = 1
    while True:
        payload = get(f"/repos/{repo}/commits/{ref}/status?per_page=100&page={page}", token)
        batch = batch_fn(payload, "statuses")
        if not isinstance(payload.get("total_count"), int) or payload["total_count"] < 0:
            raise ValueError("invalid status count")
        if statuses is None:
            statuses = dict(payload, statuses=[])
        statuses["statuses"].extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return statuses


def _suites(get, batch_fn, repo, ref, token):
    suites: list = []
    page = 1
    while True:
        payload = get(
            f"/repos/{repo}/commits/{ref}/check-suites?per_page=100&page={page}", token
        )
        batch = batch_fn(payload, "check_suites")
        suites.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return suites


def permitted_id():
    return os.environ.get("GATEKEEPER_PERMITTED_PULL_REQUEST_ID", "")


def blocking_verdict(status, conclusion):
    return (status, conclusion) in (("in_progress", None), ("completed", "failure"))


def verify_receipt(receipt, body, app_id):
    """A missing or mismatched receipt leaves acceptance unknown. Never replay it."""
    if (not isinstance(receipt, dict) or not isinstance(receipt.get("app"), dict)
            or not _positive(receipt.get("id")) or not _positive(receipt["app"].get("id"))
            or receipt["app"]["id"] != app_id or receipt["name"] != body["name"]
            or receipt["head_sha"] != body["head_sha"] or receipt["status"] != body["status"]
            or receipt["conclusion"] != body.get("conclusion")):
        raise ValueError("invalid check run receipt")
    return receipt


class PullRequestValidationError(ValueError):
    """A safe diagnostic for report(), with the original failure as its cause."""


class PullRequestNotPermitted(PullRequestValidationError):
    """report includes the exception type in the published failure summary."""


def guard_opt_in(fn):
    """Keep opt-in errors safe to report while preserving the original cause."""
    @wraps(fn)
    def guarded(*args, **kwargs):
        if not permitted_id():
            return fn(*args, **kwargs)
        try:
            return fn(*args, **kwargs)
        except PullRequestValidationError:
            raise  # Keep the original cause across nested guards.
        except Exception as exc:
            # report() must catch even unexpected errors to replace prior passes.
            # It logs the outer message, so never include exception text or URLs.
            if isinstance(exc, urllib.error.HTTPError):
                category = "HTTP error"
            elif isinstance(exc, (urllib.error.URLError, ConnectionError, TimeoutError)):
                category = "network error"
            elif isinstance(exc, OSError):
                category = "I/O error"
            elif isinstance(exc, (ValueError, TypeError, KeyError, AttributeError)):
                category = "invalid data"
            else:
                category = "unexpected error"
            raise PullRequestValidationError(f"{category} in {fn.__name__}") from exc
    return guarded


@guard_opt_in
def collect_for_ref(get, batch_fn, repo: str, ref: str, token: str, *,
                    workflow_sha: str | None = None,
                    inventory: dict | None = None) -> tuple[list, dict, list]:
    """Fetch the three payloads for a commit SHA or URL-encoded branch ref."""
    # Each inventory retains its own pagination, retries and validation. Reads
    # share no cache and all four must succeed before any verdict is published.
    # Workflow inventory stays LAST: a rerun registered during check reads must
    # still hold the gate pending even before it has any check runs or suites.
    # Keep reports/publications serialized: concurrent heads can share refs.
    with ThreadPoolExecutor(max_workers=3) as pool:
        tasks = [(name, pool.submit(reader, get, batch_fn, repo, ref, token))
                 for name, reader in (("check-runs", _check_runs), ("statuses", _statuses), ("check-suites", _suites))]
        results, first_error = [], None
        for name, task in tasks:
            try:
                results.append(task.result())
            except Exception as exc:
                # Retrieve every future so simultaneous endpoint failures stay
                # visible. Default callers keep the error type for SHA fallback.
                print(f"::warning::Gate inventory {name} failed ({type(exc).__name__})", flush=True)
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error
        runs, statuses, suites = results
    workflow_checks, superseded_suites, review_signal_suites = collect_workflow_checks(
        get, batch_fn, repo, workflow_sha or ref, token, inventory)
    # A new workflow run on the same SHA can replace a canceled older suite.
    # Keep suites from distinct workflows, even when their job names match.
    # Some advisory callers have only notification jobs. Review callers also
    # have gate jobs, so keep their results and drop only skipped placeholders.
    retained_runs = []
    for run in runs:
        suite_id = (run.get("check_suite") or {}).get("id")
        if suite_id in superseded_suites:
            continue
        if suite_id in review_signal_suites and run.get("conclusion") == "skipped":
            continue
        retained_runs.append(run)
    ignored_suites = superseded_suites | review_signal_suites
    suites = [suite for suite in suites if suite.get("id") not in ignored_suites]
    return retained_runs + workflow_checks, statuses, suites


def pull_requests_disabled(get, repo: str, token: str) -> bool:
    """True only when repository metadata confirms the Pull Requests feature is off."""
    metadata = get(f"/repos/{repo}", token)
    return isinstance(metadata, dict) and metadata.get("has_pull_requests") is False


@guard_opt_in
def list_all(get, batch_fn, path: str, token: str, key: str = "") -> list[dict]:
    """Every page of a paginated list endpoint."""
    items, page = [], 1
    separator = "&" if "?" in path else "?"
    while True:
        batch = get(f"{path}{separator}per_page=100&page={page}", token)
        batch = batch_fn(batch, key) if key else batch
        if not isinstance(batch, list) or not all(isinstance(i, dict) for i in batch):
            raise ValueError("invalid paginated list response")
        if permitted_id() and (len(batch) > 100 or page > 100):
            raise ValueError("unbounded list response")
        if permitted_id() and path.endswith("/pulls?state=open"):
            # report builds its publication set before checking eligibility.
            # Never let a malformed merge ref poison sorting or reach a POST.
            batch = [_publication_pr(pr) for pr in batch]
        items.extend(batch)
        if len(batch) < 100:
            return items
        page += 1


def open_pr_ref(get, repo: str, sha: str, token: str) -> str | None:
    """Return the URL-encoded branch ref for an open PR at `sha`, if any."""
    page = 1
    while True:
        try:
            prs = get(f"/repos/{repo}/pulls?state=open&per_page=100&page={page}", token)
        except urllib.error.HTTPError as exc:
            # A repository that takes no PRs has no branch ref to offer; the
            # caller keeps its original check-run error instead of this 404.
            if exc.code == 404 and pull_requests_disabled(get, repo, token):
                return None
            raise
        if not isinstance(prs, list):
            raise ValueError("invalid open PR response")
        for pr in prs:
            head = pr.get("head") if isinstance(pr, dict) else None
            if not isinstance(head, dict):
                raise ValueError("invalid open PR head")
            if head.get("sha") == sha and isinstance(head.get("ref"), str):
                return urllib.parse.quote(head["ref"], safe="")
        if len(prs) < 100:
            return None
        page += 1


def _require_head_ci(entries, permitted):
    if (not re.fullmatch(r"[1-9][0-9]{0,19}", permitted)
            or not any(e["event"] == "pull_request" and e["ref"] == "head"
                       and e["path"] not in REVIEW_SIGNAL_WORKFLOW_PATHS | COALESCING_SIGNAL_PATHS
                       for e in entries)):
        raise ValueError("invalid pull request restriction or missing head CI")


@guard_opt_in
def parse_required_workflows(value: str) -> list[dict]:
    """Caller-owned JSON, never workflow discovery or shell source.

    Each entry is {"path": ".github/workflows/ci.yml", "event": "pull_request",
    "ref": "head"}. ref binds Actions REST head_sha, not a job's checkout:
    PR runs commonly report the source head even when checkout tests the merge.
    Use merge only for runs actually indexed by the current merge SHA.
    """
    if len(value) > 16384:
        raise ValueError("required_workflows exceeds input limit")
    entries = json.loads(value or "[]")
    if not isinstance(entries, list) or len(entries) > 50:
        raise ValueError("required_workflows must be a JSON array of at most 50 entries")
    seen = set()
    for entry in entries:
        if (not isinstance(entry, dict) or set(entry) != {"path", "event", "ref"}
                or not all(isinstance(v, str) for v in entry.values())
                or not re.fullmatch(r"\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml", entry["path"])
                or entry["path"] == GATE_WORKFLOW_PATH
                or entry["event"] not in {"pull_request", "push", "workflow_dispatch"}
                or entry["ref"] not in {"head", "merge"}):
            raise ValueError("invalid required_workflows entry: expected path, event, and head/merge ref")
        key = (entry["path"], entry["event"], entry["ref"])
        if key in seen:
            raise ValueError("duplicate required_workflows entry")
        seen.add(key)
    if permitted := permitted_id():
        _require_head_ci(entries, permitted)
    return entries


def _required_run_matches(run: dict, entry: dict, pr: dict, sha: str, prs: list[dict]) -> bool:
    """Bind evidence to this PR/ref, including fork runs with no PR array."""
    head = pr["head"]
    if (run.get("head_sha") != sha or run.get("event") != entry["event"]
            or run.get("head_branch") != head.get("ref")):
        return False
    repository = run.get("head_repository") or {}
    if not head.get("repo", {}).get("id") or repository.get("id") != head["repo"]["id"]:
        return False
    linked = run.get("pull_requests")
    permitted = permitted_id()
    if permitted and not _positive(repository["id"]):
        return False
    if permitted and entry["event"] == "pull_request":
        # A malformed or ambiguous run must not fall through to an older pass.
        if not isinstance(linked, list) or len(linked) != 1:
            raise ValueError("expected one linked pull request")
        link = linked[0]
        if (not _positive(link["number"]) or link["number"] != pr["number"]
                or link["head"]["sha"] != head["sha"]
                or link["base"]["sha"] != pr["base"]["sha"]
                or link["base"]["ref"] != pr["base"]["ref"]):
            raise ValueError("linked pull request changed")
        return True
    if not isinstance(linked, list):
        return False
    if linked:
        return any(p.get("number") == pr.get("number")
                   and (p.get("head") or {}).get("sha") == head["sha"] for p in linked)
    # Empty fork associations must identify only one current PR. A shared
    # branch/head targeting different bases cannot borrow another PR's run.
    return sum(p["head"].get("ref") == head.get("ref")
               and (p["head"].get("repo") or {}).get("id") == repository["id"]
               and (p["head"]["sha"] if entry["ref"] == "head" else p.get("merge_commit_sha")) == sha
               for p in prs) == 1


def _attempt_jobs(get, batch_fn, repo: str, run: dict, token: str) -> list[dict]:
    """Read only this attempt, with complete pagination and identity checks."""
    jobs, seen, expected, page = [], set(), None, 1
    while True:
        payload = get(f"/repos/{repo}/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs"
                       f"?per_page=100&page={page}", token)
        batch = batch_fn(payload, "jobs")
        count = payload.get("total_count")
        if (type(count) is not int or count < 0
                or (expected is not None and count != expected)):
            raise ValueError("invalid or changed required workflow jobs inventory")
        expected = count
        for job in batch:
            if permitted_id() and not all(_positive(job[k]) for k in ("id", "run_id", "run_attempt")):
                raise ValueError("invalid required job identity")
            if (not job.get("id") or job["id"] in seen or job.get("run_id") != run["id"]
                    or job.get("run_attempt") != run["run_attempt"]
                    or job.get("head_sha") != run["head_sha"]):
                raise ValueError("required workflow job identity/ref/attempt mismatch")
            seen.add(job["id"])
            jobs.append(job)
        if len(batch) < 100:
            if len(jobs) != expected:
                raise ValueError("incomplete required workflow jobs inventory")
            return jobs
        page += 1


def _positive(value):
    return type(value) is int and value > 0


def _run_ids(run):
    if not all(_positive(run[k]) for k in ("id", "workflow_id", "run_attempt")):
        raise ValueError("invalid workflow run identity")


def _sha(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{40}", value):
        raise ValueError("invalid commit")
    return value


def _publication_pr(pr):
    _sha(pr["head"]["sha"])
    if pr.get("merge_commit_sha") is not None:
        try:
            _sha(pr["merge_commit_sha"])
        except ValueError:
            # A missing key blocks validation. Explicit null means no merge ref.
            return {k: v for k, v in pr.items() if k != "merge_commit_sha"}
    return pr


def _ref(value):
    if not isinstance(value, str) or not value or any(c.isspace() for c in value):
        raise ValueError("invalid branch")
    return value


def _pr_identity(pr, permitted, repo_id, default, destinations):
    head, base, author = pr["head"], pr["base"], pr["user"]
    ids = (pr["id"], pr["number"], author["id"], head["repo"]["id"], base["repo"]["id"])
    head_sha, merge_sha = _sha(head["sha"]), _sha(pr["merge_commit_sha"])
    if (not all(map(_positive, ids)) or str(pr["id"]) != permitted
            or pr["state"] != "open" or pr["draft"] is not False or pr["auto_merge"] is not None
            or author["type"] != "User" or head["repo"]["id"] != repo_id
            or base["repo"]["id"] != repo_id or base["ref"] != default
            or head_sha == merge_sha or destinations != {head_sha, merge_sha}):
        raise ValueError("ineligible pull request")
    return ids, _ref(head["ref"]), head_sha, merge_sha, default, _sha(base["sha"])


def _issue_events(get, batch_fn, root, number, token):
    events = {}
    for item in list_all(get, batch_fn, f"{root}/issues/{number}/events", token):
        ident, event = item["id"], item["event"]
        if (not _positive(ident) or ident in events
                or event not in {"mentioned", "subscribed", "labeled", "assigned", "review_requested"}):
            raise ValueError("unverified pull request history")
        events[ident] = event
    return events


def _snapshot(get, batch_fn, repo, token, permitted, prs, inventory):
    """Bind report's destinations to fresh list, detail, history and base reads."""
    root = f"/repos/{repo}"
    report_pr, = prs
    if _positive(report_pr["id"]) and str(report_pr["id"]) != permitted:
        raise PullRequestNotPermitted("This pull request is outside the permitted scope")
    metadata = get(root, token)
    repo_id, default = metadata["id"], _ref(metadata["default_branch"])
    if not _positive(repo_id):
        raise ValueError("invalid repository")
    destinations = set(inventory)
    expected = _pr_identity(report_pr, permitted, repo_id, default, destinations)
    matches, numbers, ids = [], set(), set()
    for pr in list_all(get, batch_fn, f"{root}/pulls?state=open", token):
        if (not _positive(pr["number"]) or not _positive(pr["id"])
                or pr["number"] in numbers or pr["id"] in ids or pr["state"] != "open"):
            raise ValueError("invalid open pull request inventory")
        numbers.add(pr["number"])
        ids.add(pr["id"])
        refs = {_sha(pr["head"]["sha"])}
        if pr["merge_commit_sha"] is not None:
            refs.add(_sha(pr["merge_commit_sha"]))
        if destinations & refs:
            matches.append(pr)
    listed, = matches
    number = report_pr["number"]
    detail = get(f"{root}/pulls/{number}", token)
    for pr in (listed, detail):
        if _pr_identity(pr, permitted, repo_id, default, destinations) != expected:
            raise ValueError("pull request changed")
    association = detail["author_association"]
    if association not in {"MEMBER", "OWNER"}:
        raise ValueError("unverified membership")
    events = _issue_events(get, batch_fn, root, number, token)
    branch = get(f"{root}/branches/{urllib.parse.quote(default, safe='')}", token)
    if branch["name"] != default or branch["commit"]["sha"] != detail["base"]["sha"]:
        raise ValueError("stale default branch")
    return expected, association, events


@guard_opt_in
def required_workflow_checks(get, batch_fn, repo: str, entries: list[dict], prs: list[dict], inventory: dict,
                              token: str, metadata: dict) -> list[dict]:
    """Require every declared workflow on every PR sharing the published head."""
    permitted = permitted_id()
    if permitted:
        _require_head_ci(entries, permitted)
        before = _snapshot(get, batch_fn, repo, token, permitted, prs, inventory)
        metadata = {}  # Never borrow another report's workflow metadata.
    checks, verified = [], {}
    for entry in entries:
        path = entry["path"]
        if path not in metadata:
            metadata[path] = get(f"/repos/{repo}/actions/workflows/{urllib.parse.quote(path.rsplit('/', 1)[1], safe='')}", token)
        workflow = metadata[path]
        if (type(workflow.get("id")) is not int or workflow["id"] <= 0
                or workflow.get("path") != path or workflow.get("state") != "active"):
            raise ValueError("required workflow metadata does not identify an active matching path")
        for pr in prs or [{}]:
            name = f"Required workflow {path} ({entry['event']}, {entry['ref']}, PR {pr.get('number', '?')})"
            sha = ((pr.get("head") or {}).get("sha") if entry["ref"] == "head"
                   else pr.get("merge_commit_sha"))
            candidates = [r for r in inventory.get(sha, [])
                          if r.get("workflow_id") == workflow["id"]
                          and r.get("path", "").split("@", 1)[0] == path
                          and _required_run_matches(r, entry, pr, sha, prs)] if sha else []
            if not candidates:
                checks.append({"name": name + ": missing current-ref run", "status": "queued"})
                continue
            selected = max(candidates, key=lambda r: (r["id"], r.get("run_attempt") or 0))
            key = (selected["id"], selected.get("run_attempt"))
            if key not in verified:
                current = get(f"/repos/{repo}/actions/runs/{selected['id']}", token)
                if permitted:
                    _run_ids(current)
                    if not _required_run_matches(current, entry, pr, sha, prs):
                        raise ValueError("required workflow PR association changed")
                if (any(current.get(k) != selected.get(k) for k in
                        ("id", "workflow_id", "path", "head_sha", "event", "head_branch"))
                        or type(current.get("run_attempt")) is not int or current["run_attempt"] < 1
                        or current["run_attempt"] < (selected.get("run_attempt") or 1)):
                    raise ValueError("required workflow run identity/ref/attempt changed")
                jobs = _attempt_jobs(get, batch_fn, repo, current, token) if current.get("status") == "completed" and current.get("conclusion") == "success" else []
                # A rerun begun while jobs were read must not inherit success.
                if jobs:
                    after = get(f"/repos/{repo}/actions/runs/{selected['id']}", token)
                    if permitted:
                        _run_ids(after)
                        if not _required_run_matches(after, entry, pr, sha, prs):
                            raise ValueError("required workflow PR association changed")
                    if after != current:
                        raise ValueError("required workflow run changed while reading jobs; retry")
                verified[key] = current, jobs
            current, jobs = verified[key]
            if not _required_run_matches(current, entry, pr, sha, prs):
                raise ValueError("required workflow PR association changed")
            status, conclusion = current.get("status"), current.get("conclusion")
            if status == "completed" and conclusion == "success":
                if not jobs:
                    status, conclusion = "queued", None
                    name += ": empty latest attempt"
                elif any(j.get("status") != "completed" for j in jobs):
                    status, conclusion = "queued", None
                    name += ": latest-attempt jobs pending"
                elif any(j.get("conclusion") not in {"success", "skipped"} for j in jobs):
                    conclusion = "failure"
                    name += ": latest-attempt jobs unsuccessful"
                elif not any(j.get("conclusion") == "success" for j in jobs):
                    status, conclusion = "queued", None
                    name += ": no successful jobs in latest attempt"
            elif status == "completed" and conclusion != "success":
                name += f": {conclusion or 'no conclusion'}"
                conclusion = "failure"
            checks.append({"name": name, "status": status, "conclusion": conclusion})
    if permitted and before != _snapshot(get, batch_fn, repo, token, permitted, prs, inventory):
        raise ValueError("pull request changed during validation")
    return checks


def safe_text(value):
    """Render event data as text, never Markdown/HTML or hidden state markers."""
    value = " ".join(str(value).split())[:1000]
    return html.escape(value).replace("[", "&#91;").replace("]", "&#93;").replace("`", "&#96;")


def evidence_label(item, name):
    label = safe_text(name)
    url = item.get("html_url") or item.get("target_url") or ""
    if not isinstance(url, str):
        return label
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return label
    # External app target URLs are untrusted too. GitHub is the only link host;
    # no credentials, ports, relative URLs or executable schemes.
    if (parsed.scheme == "https" and parsed.netloc == "github.com" and parsed.path.startswith("/")
            and len(url) <= 2048 and not any(ord(char) < 32 for char in url)):
        return f'<a href="{html.escape(url, quote=True)}">{label}</a>'
    return label


def read_start_marker(elapsed: float) -> str:
    """Wall-clock start of this evaluation's reads, floored to the second."""
    started = time.gmtime(int(time.time() - max(0.0, elapsed)))
    return "<!-- gatekeeper-read-start:" + time.strftime("%Y-%m-%dT%H:%M:%SZ", started) + " -->"


def finalize_report(status, conclusion, title, summary, *, refs, refs_complete,
                    awaiting_ci, elapsed, result):
    """Format timing and bounded recovery metadata before publishing a verdict.

    Destination markers survive detail truncation. If the markers themselves
    exceed GitHub's output budget, return a failure without claiming a complete
    destination inventory.
    """
    # A delayed seed must still recognize an empty reconciliation as a seed,
    # rather than re-evaluating it through the legacy empty-inventory path.
    if awaiting_ci and status == "in_progress":
        title = "Gate seeded, awaiting CI"
        footer = "\n\n"
    else:
        footer = "\n\n" + EVALUATED_MARKER
    # The reconciler re-evaluates when any check moved after this instant:
    # the verdict cannot reflect changes between its first read and its post.
    read_start = read_start_marker(elapsed)
    footer += "\n" + read_start
    footer += "\n<!-- gatekeeper-refs:" + json.dumps(sorted(refs)) + " -->"
    if refs_complete:
        footer += "\n<!-- gatekeeper-refs-complete -->"
    summary += (f"\n\nEvaluation time: {elapsed:.2f}s. "
                "This gate aggregates CI and configured review evidence; it does not rerun tests. "
                "Pending work is refreshed by subsequent workflow/review events.")
    budget = 60000 - len(footer.encode("utf-8"))
    if budget < 0:
        status, conclusion, title, result = "completed", "failure", "Too many gate destinations", 2
        summary = "Gate destination metadata exceeds GitHub's output limit; operator review required."
        # A delayed seed must still re-evaluate this failure. Do not claim the
        # omitted destination inventory is complete.
        summary += "\n\n" + EVALUATED_MARKER + "\n" + read_start
    else:
        if len(summary.encode("utf-8")) > budget:
            notice = "\n\nAdditional details omitted; inspect the repository Actions runs."
            summary = summary.encode("utf-8")[:max(0, budget - len(notice))].decode("utf-8", errors="ignore") + notice
            summary = summary.encode("utf-8")[:budget].decode("utf-8", errors="ignore")
        summary += footer
    return status, conclusion, title, summary, result


def write_job_summary(refs, status, conclusion, title, summary):
    """Summary output is advisory; reporting failure cannot skip gate writes."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        if os.path.exists(path) and os.path.getsize(path) > 850000:
            return
        with open(path, "a", encoding="utf-8") as output:
            output.write(f"### {safe_text(title)}\n\n")
            output.write(f"{safe_text(status)} / {safe_text(conclusion or 'pending')}\n\n")
            output.write("Destinations: " + ", ".join(safe_text(ref) for ref in sorted(refs)) + "\n\n")
            output.write(summary + "\n\n")
    except OSError:
        print("::warning::Could not write gatekeeper job summary")
