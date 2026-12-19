"""Exercise GitHub boundaries with synthetic records and no external requests."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch

from test_public_pr import HEAD, TARGET, Repository, consumer
import public_pr_github as github


class GitHubTests(unittest.TestCase):
    def setUp(self):
        self.api = github.GitHub(TARGET, "actions-fixture", "app-fixture")

    def test_gate_seed_uses_actions_token_and_existing_review_contract(self):
        controls = {"PERSONA_REVIEW_REQUIRED": "true", "GATEKEEPER_REQUIRED_WORKFLOWS": "[]",
                    "GATEKEEPER_PERMITTED_PULL_REQUEST_ID": "42", "GITHUB_RUN_ID": "123"}
        with patch.dict(os.environ, controls), patch.object(subprocess, "run") as run:
            self.api.seed(HEAD)
        args, kwargs = run.call_args
        self.assertEqual(args[0][-6:], ["--repo", TARGET.repository, "--sha", HEAD, "--seed", "--require-ci"])
        self.assertEqual(Path(args[0][2]).name, "pr-gatekeeper.py")
        self.assertEqual(kwargs["env"], dict(controls, GITHUB_TOKEN="actions-fixture"))
        self.assertTrue(kwargs["check"])
        self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)

    def test_page_bound_and_read_credentials(self):
        with patch.object(github, "read", side_effect=[
                b'{"number":42}', *[json.dumps([{}] * size) for size in (100, 100, 50)]]) as read:
            self.assertEqual(self.api.pull(42)["number"], 42)
            self.assertEqual(len(self.api.commits(42)), 250)
        url = "https://api.github.com/repos/example/project/pulls/42"
        self.assertEqual([call.args for call in read.call_args_list],
                         [(url, "actions-fixture")] +
                         [(f"{url}/commits?per_page=100&page={page}", "actions-fixture") for page in (1, 2, 3)])

    def test_only_auto_merge_mutations_with_expected_head_and_squash(self):
        pull = {"id": "node", "headRefOid": HEAD, "autoMergeRequest": {"mergeMethod": "SQUASH"}}
        responses = [json.dumps({"data": {field: {"pullRequest": pull}}})
                     for field in ("enablePullRequestAutoMerge", "disablePullRequestAutoMerge")]
        with patch.object(github, "read", side_effect=responses) as read:
            self.api.enable("node", HEAD)
            self.api.disable("node")
        enable, disable = read.call_args_list
        self.assertEqual(enable.args[:2], ("https://api.github.com/graphql", "app-fixture"))
        self.assertEqual(disable.args[:2], enable.args[:2])
        self.assertEqual(enable.args[2]["variables"], {"id": "node", "head": HEAD})
        self.assertIn("expectedHeadOid: $head, mergeMethod: SQUASH", enable.args[2]["query"])
        self.assertIn("disablePullRequestAutoMerge", disable.args[2]["query"])
        self.assertEqual(disable.args[2]["variables"], {"id": "node"})

    def test_failed_or_mismatched_mutation_receipts_are_rejected(self):
        for response in ({"errors": [{}]}, {"data": {"disablePullRequestAutoMerge": {
                "pullRequest": {"id": "other"}}}}):
            with patch.object(github, "read", return_value=json.dumps(response)):
                self.assertRaises(consumer.Rejected, self.api.disable, "node")

    def test_metadata_output_is_framed_and_unambiguous(self):
        fake = "dependency-names<<a\nupdate-type<<b\nfake\nb\na\n"
        real = "update-type<<c\nversion-update:semver-major\nc\n"
        self.assertEqual(github.update_output(fake + real), "version-update:semver-major")
        for value in (fake, real + real, real[:-2], "update-type=patch", ""):
            with self.assertRaises((consumer.Rejected, ValueError)):
                github.update_output(value)

    @unittest.skipUnless(shutil.which("node"), "Node is required for the synthetic action fixture")
    def test_pinned_action_receives_live_fields_with_verification_enabled(self):
        pull = Repository().live
        pull["title"] = 'Synthetic "update" $(false)'
        pull["body"] = "line one\nline two"
        bundle = rb"""
          const fs = require('fs'), env = process.env
          const pr = JSON.parse(fs.readFileSync(env.GITHUB_EVENT_PATH)).pull_request
          if (env['INPUT_GITHUB-TOKEN'] !== 'actions-fixture' ||
              env['INPUT_SKIP-VERIFICATION'] !== 'false' ||
              env['INPUT_SKIP-COMMIT-VERIFICATION'] !== 'false' ||
              env.GITHUB_REPOSITORY !== 'example/project' ||
              pr.user.login !== 'dependabot[bot]' || pr.number !== 42 ||
              pr.head.ref !== 'dependabot/npm/pkg-2' || pr.base.ref !== 'main' ||
              pr.title !== 'Synthetic "update" $(false)' || pr.body !== 'line one\nline two')
            process.exit(1)
          fs.appendFileSync(env.GITHUB_OUTPUT, 'update-type<<d\nversion-update:semver-minor\nd\n')
        """
        with patch.object(github, "read", return_value=bundle) as read:
            self.assertEqual(self.api.update_type(pull), "version-update:semver-minor")
        read.assert_called_once_with(github.BUNDLE)
        workflow = Path(__file__).resolve().parents[1] / ".github/workflows/reusable-dependabot-automerge.yml"
        self.assertIn(f"dependabot/fetch-metadata@{github.FETCH_METADATA}", workflow.read_text())
