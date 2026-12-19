"""Non-atomic, operator-supervised Recovery Lab release."""
import http.client
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import time

NAME = "gatekeeper / all-checks-passed"
APP = 15368


class Hold(Exception):
    pass


def require(ok):
    if not ok:
        raise Hold("manual gate held")


def canonical(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


def authenticate(approved, context):
    """Only the pinned operator can publish or revoke. No emergency substitute."""
    binding = context["binding"]
    require(canonical(binding) == canonical(approved["binding"]))
    require(binding["event"] == "pull_request_target" and binding["number"] == 20)
    for field in ("run","actor","operator","repo","pr"):
        require(type(binding[field]) is int and binding[field] > 0)
    require(binding["actor_type"] == binding["operator_type"] == "User")
    for field in ("workflow","caller"):
        require(re.fullmatch("[0-9a-f]{40}",binding[field]))


def validate(api, approved, clock):
    evidence = api.evidence()
    require(canonical(evidence) == canonical(approved["evidence"]))
    for field in ("repo","pr","number"):
        require(evidence[field] == approved["binding"][field])
    require(evidence["head"] == approved["head"] and evidence["merge"] == approved["merge"])
    require(evidence["parents"] == [evidence["base"],approved["head"]])
    require(evidence["base"] == approved["binding"]["caller"])
    require(evidence["author"] == approved["binding"]["actor"])
    require(evidence["human"] is True and evidence["verified"] is True)
    require(evidence["auto"] is False and evidence["repo_auto"] is False)
    require(evidence["open"] == [20] and evidence["draft"] is False)
    require(evidence["reviews"] == ["approved"] and evidence["drill"] == "success")
    require(evidence["steps"] == ["unit:success","replay:success","failure-drill:success"])
    require(evidence["evaluated"] == {approved["head"]:"success",approved["merge"]:"success"})
    now = clock()
    require(type(approved["deadline"]) is int and type(now) is int and 0 <= now < approved["deadline"])


def check_row(row, ref, ident, conclusion):
    require(type(ident) is int and ident > 0)
    require(type(row["id"]) is int and row["id"] == ident)
    require(type(row["app"]["id"]) is int and row["app"]["id"] == APP)
    require(row["head_sha"] == ref and row["name"] == NAME)
    require(row["status"] == ("completed" if conclusion else "in_progress"))
    require(row["conclusion"] == conclusion)
    if ref == MERGE:
        require(row.get("external_id") == RECEIPT)


PAGE_SIZE = 100
MAX_CHECKS = 10_000


def inventory(api, ref):
    # Never infer a winner from ID ordering. Require a single matching context.
    rows, seen, total = [], set(), None
    for page in range(1, MAX_CHECKS // PAGE_SIZE + 1):
        data = api.all_checks(ref, page)  # filter=all, per_page=100
        count = data["total_count"]
        require(type(count) is int and count >= 0)
        if count > MAX_CHECKS:
            raise Hold("Check inventory exceeds the verification limit")
        if total is None:
            total = count
        if count != total:
            raise Hold("Check inventory changed during pagination")
        batch = data["check_runs"]
        require(type(batch) is list and len(batch) == min(PAGE_SIZE, total-len(seen)))
        for row in batch:
            require(type(row["id"]) is int and row["id"] > 0 and row["id"] not in seen)
            seen.add(row["id"])
            require(type(row["name"]) is str)
            if row["name"].casefold() == NAME.casefold():
                rows.append(row)
        if len(seen) == total:
            break
    require(len(seen) == total)
    return rows


def inspect(api, ref, ident, conclusion):
    rows = inventory(api, ref)
    require(len(rows) == 1)
    check_row(rows[0], ref, ident, conclusion)


def prepare(api, approved, context, clock):
    """Pending only. Never continue directly into publication or retry a lost receipt."""
    authenticate(approved, context)
    require(type(context["attempt"]) is int and context["attempt"] >= 2)
    require(type(approved["publish_attempt"]) is int and context["attempt"] == approved["publish_attempt"]-1)
    require(re.fullmatch("[0-9a-f]{40}", approved["head"]))
    ref = approved["merge"]
    require(re.fullmatch("[0-9a-f]{40}",ref) and ref != approved["head"])
    inspect(api, approved["head"], approved["head_check"], None)
    require(not inventory(api, ref))
    validate(api,approved,clock)
    code, row = api.create_pending(ref)
    require(code == 201)
    require(row["id"] != approved["head_check"])
    check_row(row, ref, row["id"], None)
    inspect(api, ref, row["id"], None)
    return row["id"]


def update(api, ref, ident, result):
    current = api.get_check(ident)
    prior = current["conclusion"]
    require(prior is None or (result == "failure" and prior in ("success", "failure")))
    check_row(current, ref, ident, prior)
    if prior == result:
        inspect(api, ref, ident, result)
        return
    code, row = api.patch(ident, result)  # exact reviewed check ID, no redirect or retry
    require(code == 200)
    check_row(row, ref, ident, result)
    inspect(api, ref, ident, result)


def revoke(api, targets):
    complete = True
    for ref, ident in reversed(targets):
        try:
            update(api, ref, ident, "failure")
        except Exception:
            complete = False
    for ref, ident in targets:
        try:
            inspect(api, ref, ident, "failure")
        except Exception:
            complete = False
    return "revoked" if complete else "quarantine"


def execute(api, approved, context, clock):
    # Trusted, independently reviewed external manifest. No caller-provided overrides.
    authenticate(approved, context)
    attempt, first = context["attempt"], approved["publish_attempt"]
    require(type(attempt) is int and type(first) is int and 3 <= first <= attempt <= first+5)
    targets = [(approved[k], approved[k+"_check"]) for k in ("merge", "head")]
    require(len({ref for ref, _ in targets}) == len({i for _, i in targets}) == 2)
    for ref, ident in targets:
        require(re.fullmatch("[0-9a-f]{40}",ref) and type(ident) is int and ident > 0)
    if attempt > first:
        return revoke(api, targets)

    def fresh():
        validate(api,approved,clock)

    fresh()
    for ref, ident in targets:
        inspect(api, ref, ident, None)
    try:
        for ref, ident in targets:
            fresh()
            update(api, ref, ident, "success")
        for ref, ident in targets:
            inspect(api, ref, ident, "success")
        fresh()
    except Exception:
        compensation = revoke(api, targets)
        # Even successful compensation cannot rule out a delayed original request.
        return "quarantine-revoked" if compensation == "revoked" else "quarantine-incomplete"
    return "manual-verification-required"


def evaluated_evidence(gate, head, merge, reviews, inventories):
    """Evaluate both inventories without publishing."""
    require(head != merge and set(inventories) == {head, merge})
    require(gate.persona_verdict(reviews, head) == ("completed", "success"))
    results = {}
    for ref in (head, merge):
        runs, statuses, suites = inventories[ref]
        require(type(runs) is list and type(suites) is list)
        require(type(statuses["total_count"]) is int and type(statuses["statuses"]) is list)
        require(statuses["total_count"] == len(statuses["statuses"]))
        if ref == head:
            require(gate.dedupe_check_runs(runs))
        status, conclusion, _, _ = gate.evaluate(runs, statuses, suites)
        require((status, conclusion) == ("completed", "success"))
        results[ref] = conclusion
    return {"reviews": ["approved"], "evaluated": results}


DRILL_STEPS = (
    "Run uv run python -m unittest discover -s tests -v",
    "Run uv run recovery-lab run .demo/manifest.json --receipt receipts/replay.json",
    "Run uv run python tests/failure_drill.py",
)


def drill_evidence(run, jobs, expected):
    """Bind the reviewed drill job and its three required steps to one attempt."""
    for key in ("id", "workflow_id", "run_attempt", "check_suite_id"):
        require(type(expected[key]) is int and expected[key] > 0)
        require(type(run[key]) is int and run[key] == expected[key])
    require(run["event"] == "pull_request" and run["path"] == ".github/workflows/test.yml")
    require(run["head_sha"] == expected["head"])
    for key in ("repository", "head_repository"):
        require(type(run[key]["id"]) is int and run[key]["id"] == expected["repo"])
    require(run["status"] == "completed" and run["conclusion"] == "success")
    matches = [job for job in jobs if job["name"].casefold() == "drill"]
    require(len(matches) == 1)
    job = matches[0]
    require(job["name"] == "drill" and job["head_sha"] == expected["head"])
    for key, source in (("id", "job"), ("run_attempt", "run_attempt"), ("run_id", "id")):
        require(type(job[key]) is int and job[key] > 0 and job[key] == expected[source])
    require(job["status"] == "completed" and job["conclusion"] == "success")
    previous = 0
    for name in DRILL_STEPS:
        steps = [step for step in job["steps"] if step["name"] == name]
        require(len(steps) == 1)
        step = steps[0]
        require(type(step["number"]) is int and step["number"] > previous)
        require(step["status"] == "completed" and step["conclusion"] == "success")
        previous = step["number"]
    return {"drill": "success", "steps": ["unit:success", "replay:success", "failure-drill:success"]}


REPO = "seankoji-com/recovery-lab"
REPO_ID = 1376516423
PR_ID = 5915648946
RUN = 50397124918
HEAD = "c7548c5b5f3b702070ae938160a6315d8dbe26fe"
BASE = "da77c7b5325da6e7987f4183589c0ce8a7e2fd96"
MERGE = "49257cfd21442a62f8be4e0e18bfeafca2c8a4d5"
PREPARE_ATTEMPT = 3
PUBLISH_ATTEMPT = PREPARE_ATTEMPT + 1
RECEIPT = f"gatekeeper:{REPO_ID}:{RUN}:{PREPARE_ATTEMPT}:{MERGE}"
EXPECTED_HISTORY = {
    39901854997: "mentioned",
    39901855077: "subscribed",
    39928522177: "added_to_project_v2",
    39928524035: "project_v2_item_status_changed",
}


def verify_history(events):
    """Only this reviewed #20 history is eligible, including its two Projects events."""
    require(type(events) is list and len(events) == len(EXPECTED_HISTORY))
    observed = {}
    for event in events:
        ident = event["id"]
        require(type(ident) is int and ident not in observed)
        observed[ident] = event["event"]
    require(observed == EXPECTED_HISTORY)


DRILL = dict(id=50397124376, workflow_id=361760542, run_attempt=1,
             check_suite_id=136199190569, job=155489890759, head=HEAD, repo=REPO_ID)
CALLER = ".github/workflows/call-reusable-pr-gatekeeper.yml"


def distinct(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


class RetryRead(Exception):
    pass


class Repository:
    def __init__(self, token, gate, manifest):
        self.token = token
        self.gate = gate
        self.manifest = manifest
        self.write_attempted = False

    def request(self, method, path, body=None):
        conn = http.client.HTTPSConnection("api.github.com", timeout=15)
        try:
            if method != "GET":
                self.write_attempted = True
            conn.request(method, f"/repos/{REPO}" + ("/" + path if path else ""), None if body is None else canonical(body),
                         {"Authorization": "Bearer " + self.token, "User-Agent": "gatekeeper",
                          "Content-Type": "application/json", "Accept": "application/vnd.github+json"})
            with conn.getresponse() as response:
                if method == "GET" and response.status in (429, 500, 502, 503, 504):
                    delay = response.getheader("Retry-After", "1")
                    # Hold for dates, malformed values or waits beyond our budget.
                    require(re.fullmatch(r"[0-9]{1,2}", delay) and int(delay) <= 10)
                    raise RetryRead(max(1, int(delay)))
                require(response.status == (201 if method == "POST" else 200))
                return response.status, json.loads(response.read(), object_pairs_hook=distinct)
        finally:
            conn.close()

    def get(self, path):
        return self.request("GET", path)[1]

    def get_check(self, ident):
        return self.get(f"check-runs/{ident}")

    def all_checks(self, ref, page):
        return self.get(f"commits/{ref}/check-runs?filter=all&per_page={PAGE_SIZE}&page={page}")

    def create_pending(self, ref):
        require(ref == MERGE)
        return self.request("POST", "check-runs", dict(name=NAME, head_sha=ref,
                                                       external_id=RECEIPT, status="in_progress"))

    def patch(self, ident, result):
        require(result in ("success", "failure"))
        return self.request("PATCH", f"check-runs/{ident}", dict(status="completed", conclusion=result))

    def read_attempt(self, attempt):
        path = f"actions/runs/{RUN}/attempts/{attempt}"
        try:
            return self.get(path)
        except RetryRead as exc:
            time.sleep(exc.args[0])
        except (TimeoutError, ConnectionError, http.client.IncompleteRead):
            time.sleep(1)
        return self.get(path)

    def context(self, env):
        attempt = int(env["GITHUB_RUN_ATTEMPT"])
        require(PREPARE_ATTEMPT <= attempt <= 8 and env["INPUT_HEAD"] == HEAD)
        run = self.read_attempt(attempt)
        require(run["id"] == RUN and run["run_attempt"] == attempt and run["status"] == "in_progress")
        require(run["repository"]["id"] == run["head_repository"]["id"] == REPO_ID)
        require(run["path"] == CALLER and run["head_sha"] == HEAD)
        require(env["GITHUB_WORKFLOW_SHA"] == BASE)
        original = self.read_attempt(1)
        require(original["id"] == RUN and original["run_attempt"] == 1)
        require(original["event"] == "pull_request_target" and original["path"] == CALLER)
        require(original["repository"]["id"] == REPO_ID and original["head_sha"] == HEAD)
        require(original["actor"]["type"] == original["triggering_actor"]["type"] == "User")
        require(original["actor"]["id"] == original["triggering_actor"]["id"] == run["actor"]["id"])
        require(run["actor"]["id"] == run["triggering_actor"]["id"] == int(env["GITHUB_ACTOR_ID"]))
        require(run["triggering_actor"]["login"] == env["GITHUB_TRIGGERING_ACTOR"])
        binding = dict(run=RUN, repo=REPO_ID, pr=PR_ID, number=20, event=run["event"],
                       workflow=env["JOB_WORKFLOW_SHA"], caller=BASE, actor=run["actor"]["id"],
                       operator=run["triggering_actor"]["id"], actor_type=run["actor"]["type"],
                       operator_type=run["triggering_actor"]["type"])
        approved = self.manifest
        require(approved["head"] == HEAD and approved["head_check"] == 155489977414)
        require(approved["merge"] == MERGE)
        require(approved["publish_attempt"] == PUBLISH_ATTEMPT)
        if attempt <= PUBLISH_ATTEMPT:
            previous = self.read_attempt(2)
            require(previous["id"] == RUN and previous["run_attempt"] == 2)
            require(previous["status"] == "completed" and previous["conclusion"] == "failure")
            require(previous["head_sha"] == HEAD and previous["repository"]["id"] == REPO_ID)
            require(type(approved["deadline"]) is int and approved["deadline"] <= int(time.time()) + 3600)
        return dict(attempt=attempt, binding=binding)

    def evidence(self):
        approved = self.manifest
        merge = approved["merge"]
        require(re.fullmatch("[0-9a-f]{40}", merge))
        run = self.get("actions/runs/50397124376")
        jobs = self.get("actions/runs/50397124376/jobs?filter=latest&per_page=100")
        require(jobs["total_count"] == len(jobs["jobs"]) < 100)
        evidence = drill_evidence(run, jobs["jobs"], DRILL)
        inventories = {ref: self.gate._collect_for_ref(REPO, ref, self.token) for ref in (HEAD, merge)}
        reviews = self.get("pulls/20/reviews?per_page=100")
        require(type(reviews) is list and len(reviews) < 100)
        evidence.update(evaluated_evidence(self.gate, HEAD, merge, reviews, inventories))
        commit = self.get(f"commits/{merge}")
        require(commit["sha"] == merge)
        require(self.get("git/ref/heads/main")["object"]["sha"] == BASE)
        opened = self.get("pulls?state=open&per_page=100")
        require(len(opened) == 1 and opened[0]["id"] == PR_ID)
        pr = self.get("pulls/20")
        require(pr["id"] == PR_ID and pr["number"] == 20 and pr["state"] == "open")
        require(pr["head"]["repo"]["id"] == pr["base"]["repo"]["id"] == REPO_ID)
        require(pr["base"]["ref"] == "main" and pr["base"]["sha"] == BASE)
        require(pr["head"]["sha"] == HEAD and pr["merge_commit_sha"] == merge)
        require(pr["mergeable"] is True and pr["merged"] is False)
        # Retain the shared identity checks, with stricter single-PR and exact history bounds.
        def identity(item):
            return self.gate.workflows._pr_identity(item, str(PR_ID), REPO_ID, "main", set(inventories))

        expected = identity(pr)
        require(identity(opened[0]) == expected)
        require(pr["author_association"] in ("MEMBER", "OWNER"))
        verify_history(self.get("issues/20/events?per_page=100&page=1"))
        branch = self.get("branches/main")
        require(branch["name"] == "main" and branch["commit"]["sha"] == BASE)
        latest = self.get("pulls?state=open&per_page=100")
        require(len(latest) == 1 and identity(latest[0]) == expected)
        detail = self.get("pulls/20")
        require(identity(detail) == expected and detail["author_association"] == pr["author_association"])
        require(detail["mergeable"] is True and detail["merged"] is False)
        repo = self.get("")
        require(repo["id"] == REPO_ID and repo["full_name"] == REPO and repo["private"] is False)
        require(repo["default_branch"] == "main")
        evidence.update(pr=PR_ID, repo=REPO_ID, number=20, open=[20], head=HEAD, merge=merge,
                        base=BASE, parents=[p["sha"] for p in commit["parents"]],
                        author=pr["user"]["id"], human=pr["user"]["type"] == "User",
                        verified=pr["user"]["id"] == approved["binding"]["actor"],
                        draft=pr["draft"], auto=pr["auto_merge"] is not None,
                        repo_auto=repo["allow_auto_merge"])
        return evidence


def release(api, approved, env):
    context = api.context(env)
    clock = lambda: int(time.time())
    if context["attempt"] == PREPARE_ATTEMPT:
        require("merge_check" not in approved)
        receipt = prepare(api, approved, context, clock)
        require(type(receipt) is int and 0 < receipt < 2**64)
        return f"prepared check {receipt}; verify independently"
    return execute(api, approved, context, clock)


def configure():
    env = os.environ
    require(env["GITHUB_API_URL"] == "https://api.github.com")
    require(env["GITHUB_REPOSITORY"] == REPO and env["GITHUB_REPOSITORY_ID"] == str(REPO_ID))
    require(env["GITHUB_RUN_ID"] == str(RUN) and env["GITHUB_EVENT_NAME"] == "pull_request_target")
    require(env["GITHUB_REF"] == "refs/heads/main" and env["GITHUB_SHA"] == BASE)
    approved = json.loads(env["MANIFEST"], object_pairs_hook=distinct)
    directory = Path(__file__).resolve().parent
    sys.path.insert(0, str(directory))
    spec = importlib.util.spec_from_file_location("gate", directory / "pr-gatekeeper.py")
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    api = Repository(env["GITHUB_TOKEN"], gate, approved)
    return api, approved, env


def main():
    api = None
    try:
        api, approved, env = configure()
        result = release(api, approved, env)
    except Exception:
        if api is not None and api.write_attempted:
            sys.exit("Write outcome unknown. Hold merge and verify both receipts. Do not retry.")
        sys.exit("Held before writes in this attempt. Verify prior receipts before further action.")
    if result == "quarantine-revoked":
        sys.exit("Quarantined. Both failures confirmed after compensation. Recheck for delayed writes.")
    if result in ("quarantine-incomplete", "quarantine"):
        sys.exit("Quarantined. Revocation incomplete. A check may still pass. Hold merge.")
    if result not in ("revoked", "manual-verification-required") and not re.fullmatch(
            r"prepared check [1-9][0-9]{0,19}; verify independently", result):
        sys.exit("Unknown result. Hold merge and verify both receipts.")
    print(result)


if __name__ == "__main__":
    main()
