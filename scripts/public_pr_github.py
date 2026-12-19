"""GitHub adapters for public_pr.consume. No workflow trigger or default credentials."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import urllib.request

from public_pr import Target, require

FETCH_METADATA = "25dd0e34f4fe68f24cc83900b1fe3fe149efef98"  # v3.1.0
BUNDLE = f"https://raw.githubusercontent.com/dependabot/fetch-metadata/{FETCH_METADATA}/dist/index.js"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def read(url, token=None, body=None):
    headers = {"Accept": "application/vnd.github+json"} if token else {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, headers=headers, data=json.dumps(body).encode() if body else None)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(request, timeout=20) as response:
        require(response.status == 200)
        return response.read()


def update_output(output):
    # Toolkit file commands use a random delimiter per output. Never search a
    # multiline dependency value for something resembling an update-type line.
    lines = iter(output.split("\n"))
    updates = []
    for line in lines:
        if not line:
            continue
        name, sep, end = line.partition("<<")
        require(name and sep and end)
        value = []
        for part in lines:
            if part == end:
                break
            value.append(part)
        else:
            raise ValueError("Incomplete metadata output")
        if name == "update-type":
            require(len(value) == 1)
            updates.append(value[0])
    require(len(updates) == 1)
    return updates[0]


class GitHub:
    """Stage beside the evaluator at one trusted immutable revision.

    Use the caller's Actions token for reads and Gatekeeper. Only the two
    auto-merge mutations receive the separate repository-scoped App token.
    """

    def __init__(self, target: Target, actions_token: str, app_token: str):
        self.target = target
        self.actions_token = actions_token
        self.app_token = app_token

    def pull(self, number):
        url = f"https://api.github.com/repos/{self.target.repository}/pulls/{number}"
        return json.loads(read(url, self.actions_token))

    def commits(self, number):
        url = f"https://api.github.com/repos/{self.target.repository}/pulls/{number}/commits"
        result = []
        for page in range(1, 4):
            batch = json.loads(read(f"{url}?per_page=100&page={page}", self.actions_token))
            require(type(batch) is list and len(batch) <= 100)
            result.extend(batch)
            if len(batch) < 100:
                break
        return result

    def seed(self, head):
        env = {key: os.environ[key] for key in (
            "GITHUB_RUN_ID", "PERSONA_REVIEW_REQUIRED", "GATEKEEPER_REQUIRED_WORKFLOWS",
            "GATEKEEPER_PERMITTED_PULL_REQUEST_ID",
        ) if key in os.environ}
        env["GITHUB_TOKEN"] = self.actions_token
        subprocess.run(
            [sys.executable, "-I", str(Path(__file__).with_name("pr-gatekeeper.py")),
             "--repo", self.target.repository, "--sha", head, "--seed", "--require-ci"],
            env=env, check=True, timeout=540, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    def update_type(self, pull):
        # The action reads context.payload.pull_request, which dispatch lacks.
        # Supply verified API fields only. Its ordinary stdout includes metadata.
        node = shutil.which("node")
        require(node and os.path.isabs(node))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bundle, event, output = root / "index.js", root / "event.json", root / "output"
            bundle.write_bytes(read(BUNDLE))
            event.write_text(json.dumps({"pull_request": {
                "number": pull["number"], "user": {"login": pull["user"]["login"]},
                "title": pull["title"], "body": pull["body"],
                "base": {"ref": pull["base"]["ref"]}, "head": {"ref": pull["head"]["ref"]},
            }}), encoding="utf-8")
            output.touch()
            env = {
                "GITHUB_REPOSITORY": self.target.repository,
                "GITHUB_EVENT_PATH": str(event), "GITHUB_OUTPUT": str(output),
                "INPUT_GITHUB-TOKEN": self.actions_token,
                "INPUT_SKIP-VERIFICATION": "false", "INPUT_SKIP-COMMIT-VERIFICATION": "false",
            }
            subprocess.run([node, str(bundle)], cwd=root, env=env, check=True, timeout=60,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return update_output(output.read_text(encoding="utf-8"))

    def mutate(self, query, variables, field):
        require(self.app_token)
        response = json.loads(read("https://api.github.com/graphql", self.app_token,
                                   {"query": query, "variables": variables}))
        require(not response.get("errors"))
        pull = response["data"][field]["pullRequest"]
        require(pull["id"] == variables["id"])
        return pull

    def disable(self, node_id):
        self.mutate("""
            mutation($id: ID!) {
              disablePullRequestAutoMerge(input: {pullRequestId: $id}) { pullRequest { id } }
            }""", {"id": node_id}, "disablePullRequestAutoMerge")

    def enable(self, node_id, expected_head):
        pull = self.mutate("""
            mutation($id: ID!, $head: GitObjectID!) {
              enablePullRequestAutoMerge(input: {
                pullRequestId: $id, expectedHeadOid: $head, mergeMethod: SQUASH
              }) { pullRequest { id headRefOid autoMergeRequest { mergeMethod } } }
            }""", {"id": node_id, "head": expected_head}, "enablePullRequestAutoMerge")
        require(pull["headRefOid"] == expected_head and pull["autoMergeRequest"]["mergeMethod"] == "SQUASH")
