"""Synthetic producer compatibility and fail-closed consumer tests."""

import contextlib
import copy
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import public_pr as consumer

TARGET = consumer.Target("example/project", 101, 901)
EVENT = {
    "schema": "public-pr.v1", "audience": "public-pr-reconciler",
    "delivery_id": "11111111-2222-4333-8444-555555555555",
    "body_sha256": "5bfbc3809c4908ce051556e8609916d761f5bfb7453f8b563d490ee4add8667b",
    "received_at": 1800000010, "updated_at": 1800000000, "installation_id": 901,
    "repository_id": 101, "repository": "example/project", "number": 42,
    "action": "reopened", "draft": True,
    "base": {"repository_id": 101, "repository": "example/project", "ref": "main", "sha": "a" * 40},
    "head": {"repository_id": 101, "repository": "example/project",
             "ref": "dependabot/npm/pkg-2", "sha": "b" * 40},
    "author": {"id": 49699333, "login": "dependabot[bot]", "type": "Bot"}, "sender": None,
    "metadata_sha256": "a426f2f72a3443231b1cb59b4e8511a7500b83644876d3ca3688e3c69724ee8a",
}
HUMAN = {"id": 22, "login": "example-user", "type": "User"}
HEAD = EVENT["head"]["sha"]


def branch(side):
    return {"repo": {"id": side["repository_id"], "full_name": side["repository"], "private": False},
            "ref": side["ref"], "sha": side["sha"]}


def commit(sha):
    return {"sha": sha, "author": EVENT["author"].copy(), "committer": {"login": "web-flow"},
            "commit": {"verification": {"verified": True}}}


class Source:
    def __init__(self):
        self.event = copy.deepcopy(EVENT)
        self.seen = set()

    def receive_authenticated(self):
        return json.dumps(self.event, separators=(",", ":")).encode()

    def claim(self, delivery_id, body_sha256):
        keys = {delivery_id, body_sha256}
        if self.seen & keys:
            return False
        self.seen.update(keys)
        return True

    def current(self, delivery_id):
        return delivery_id in self.seen


class Repository:
    target = TARGET

    def __init__(self):
        self.live = {
            "number": 42, "node_id": "pr-node", "state": "open", "draft": True,
            "base": branch(EVENT["base"]), "head": branch(EVENT["head"]),
            "user": EVENT["author"].copy(), "updated_at": "2027-01-15T08:00:00Z",
            "title": "Synthetic update", "body": "Synthetic body", "commits": 2,
            "auto_merge": {"merge_method": "squash"},
        }
        self.rows = [commit("c" * 40), commit(HEAD)]
        self.update = "version-update:semver-patch"
        self.calls = []

    def pull(self, number):
        assert number == 42
        self.calls.append("pull")
        return copy.deepcopy(self.live)

    def seed(self, head):
        self.calls.append(("seed", head))

    def commits(self, number):
        self.calls.append("commits")
        return self.rows

    def update_type(self, pull):
        self.calls.append("metadata")
        return self.update

    def disable(self, node):
        self.calls.append(("disable", node))
        self.live["auto_merge"] = None

    def enable(self, node, head):
        self.calls.append(("enable", node, head))


class ConsumerTests(unittest.TestCase):
    def setUp(self):
        self.source, self.repo = Source(), Repository()
        self.event, self.live = self.source.event, self.repo.live
        self.now = 1800000020

    def consume(self):
        return consumer.consume(self.source, self.repo, lambda: self.now)

    def eligible(self):
        self.live["draft"] = self.event["draft"] = False
        self.event["sender"] = self.event["author"].copy()
        self.live["auto_merge"] = None

    def test_producer_fixture_seeds_draft_and_revokes_missing_sender(self):
        self.assertEqual(self.consume(), "disabled")
        self.assertEqual(self.repo.calls, ["pull", ("seed", HEAD), "pull", ("disable", "pr-node"), "pull"])

    def test_either_replay_key_rejects_but_new_reopen_at_same_head_runs(self):
        self.event["action"] = "opened"
        self.consume()
        self.repo.calls.clear()
        self.assertRaises(consumer.Rejected, self.consume)
        self.event["delivery_id"] = "21111111-2222-4333-8444-555555555555"
        self.assertRaises(consumer.Rejected, self.consume)
        new_body = "f" * 64
        self.event.update(delivery_id=EVENT["delivery_id"], body_sha256=new_body)
        self.assertRaises(consumer.Rejected, self.consume)
        self.assertFalse(self.repo.calls)
        self.event.update(action="reopened", delivery_id="31111111-2222-4333-8444-555555555555",
                          updated_at=1800000011, received_at=1800000012)
        self.live["updated_at"] = "2027-01-15T08:00:11Z"
        self.consume()
        self.assertIn(("seed", HEAD), self.repo.calls)

    def test_rejects_auth_failure_duplicate_keys_unknown_fields_and_unavailable_claim(self):
        raw = self.source.receive_authenticated()
        for data in (None, b'{"number":42,' + raw[1:], b'{"extra":0,' + raw[1:], raw[:-1]):
            with patch.object(self.source, "receive_authenticated", return_value=data):
                self.assertRaises(consumer.Rejected, self.consume)
        with patch.object(self.source, "claim", return_value=None):
            self.assertRaises(consumer.Rejected, self.consume)
        self.assertFalse(self.repo.calls)

    def test_invalid_pins_types_and_freshness_never_claim(self):
        for key, bad in (
            ("schema", "other"), ("audience", "elsewhere"), ("repository", "example/other"),
            ("repository_id", 102), ("installation_id", 902), ("number", True), ("draft", 1),
            ("delivery_id", ""), ("body_sha256", "bad"), ("metadata_sha256", "bad"),
            ("action", "edited"), ("sender", {}), ("received_at", 1799999719),
            ("updated_at", 1799999719), ("received_at", 1800000051), ("updated_at", 1800000051),
            ("installation_id", 901.0), ("author", dict(EVENT["author"], id=True)),
        ):
            with self.subTest(key=key, bad=bad), patch.dict(self.event, {key: bad}):
                self.assertRaises(consumer.Rejected, self.consume)
        self.assertFalse(self.source.seen)
        self.assertFalse(self.repo.calls)

    def test_live_mismatches_never_seed_or_enable(self):
        self.eligible()
        for path, bad in (
            ("state", "closed"), ("draft", True), ("number", 43), ("updated_at", "2027-01-15T08:00:01Z"),
            ("user.login", "example"), ("user.id", 42), ("user.type", "User"),
            ("title", "other"), ("body", None), ("base.repo.private", True),
            ("base.repo.id", 102), ("base.repo.full_name", "example/other"),
            ("head.repo.id", 102), ("head.repo.full_name", "example/other"),
            ("base.ref", "other"), ("head.ref", "other"), ("base.sha", HEAD), ("head.sha", "d" * 40),
        ):
            row = self.live
            *keys, key = path.split(".")
            for item in keys:
                row = row[item]
            with self.subTest(path=path), patch.dict(row, {key: bad}):
                self.source.seen.clear()
                self.assertRaises(consumer.Rejected, self.consume)
        self.assertEqual(set(self.repo.calls), {"pull"})

    def test_draft_fork_and_human_author_gate_without_app_mutations(self):
        self.event["head"].update(repository_id=202, repository="fork/project")
        self.live["head"] = branch(self.event["head"])
        self.assertEqual(self.consume(), "seeded")
        self.assertEqual(self.repo.calls, ["pull", ("seed", HEAD)])
        self.setUp()
        self.live["user"] = self.event["author"] = HUMAN
        self.event["sender"] = EVENT["author"]
        self.assertEqual(self.consume(), "seeded")
        self.assertEqual(self.repo.calls, ["pull", ("seed", HEAD)])

    def test_only_bot_sender_and_non_draft_can_enable(self):
        for sender in (None, HUMAN, dict(EVENT["author"], id=22), dict(EVENT["author"], type="User"),
                       dict(EVENT["author"], login="other[bot]"), EVENT["author"]):
            with self.subTest(sender=sender):
                self.setUp()
                self.live["draft"] = self.event["draft"] = sender == EVENT["author"]
                self.event["sender"] = sender
                self.assertEqual(self.consume(), "disabled")
                self.assertIsNone(self.live["auto_merge"])
                self.assertNotIn("metadata", self.repo.calls)

    def test_only_patch_and_minor_enable_exact_head(self):
        for kind in ("patch", "minor"):
            self.setUp()
            self.eligible()
            self.event["action"] = "synchronize"
            self.repo.update = "version-update:semver-" + kind
            self.assertEqual(self.consume(), "enabled")
            self.assertEqual(self.repo.calls, ["pull", ("seed", HEAD), "commits", "metadata", "pull",
                                               ("enable", "pr-node", HEAD)])

    def test_unverified_or_foreign_intermediate_commit_and_major_revoke(self):
        for change in ({"author": HUMAN}, {"committer": HUMAN}, {"author": None},
                       {"commit": {"verification": {"verified": 1}}}, {}):
            self.setUp()
            self.eligible()
            self.live["auto_merge"] = {}
            self.repo.rows[0].update(change)
            if not change:
                self.repo.update = "version-update:semver-major"
            self.assertEqual(self.consume(), "disabled")
            self.assertIsNone(self.live["auto_merge"])

    def test_incomplete_duplicate_moved_or_unknown_metadata_fail_after_revocation(self):
        for count, shas, update in ((0, [], ""), (251, [HEAD], ""), (2, [HEAD], ""),
                                    (2, [HEAD, HEAD], ""), (1, ["c" * 40], ""), (1, [HEAD], "unknown")):
            self.setUp()
            self.eligible()
            self.live.update(commits=count, auto_merge={})
            self.repo.rows = [commit(sha) for sha in shas]
            self.repo.update = update
            self.assertRaises(consumer.Rejected, self.consume)
            self.assertIsNone(self.live["auto_merge"])

    def test_recheck_after_metadata_and_before_mutation(self):
        for change in ("moved", "expired", "superseded", "edited"):
            self.setUp()
            self.eligible()

            def classify(pull):
                if change == "moved":
                    self.live["head"]["sha"] = "d" * 40
                if change == "expired":
                    self.now += 301
                if change == "superseded":
                    self.source.seen.clear()
                if change == "edited":
                    self.live["body"] = "other"
                return self.repo.update

            self.repo.update_type = classify
            self.assertRaises(consumer.Rejected, self.consume)
            self.assertNotIn(("enable", "pr-node", HEAD), self.repo.calls)

    def test_slow_seed_or_changed_metadata_cannot_keep_stale_auto_merge(self):
        for change in ("expired", "updated", "edited"):
            with self.subTest(change=change):
                self.setUp()
                self.live["draft"] = self.event["draft"] = False
                self.event["sender"] = HUMAN

                def seed(head):
                    if change == "expired":
                        self.now += 301
                    elif change == "updated":
                        self.live["updated_at"] = "2027-01-15T08:00:22Z"
                    else:
                        self.live["body"] = "Edited while waiting"

                self.repo.seed = seed
                self.assertEqual(self.consume(), "disabled")
                self.assertEqual(self.repo.calls[-2:], [("disable", "pr-node"), "pull"])
                self.assertIsNone(self.live["auto_merge"])

    def test_expiry_or_head_change_during_classification_rejects_and_revokes(self):
        for change in ("expired", "moved"):
            with self.subTest(change=change):
                self.setUp()
                self.eligible()
                self.live["auto_merge"] = {"merge_method": "squash"}

                def classify(pull):
                    if change == "expired":
                        self.now += 301
                    else:
                        self.live["head"]["sha"] = "d" * 40
                    return self.repo.update

                self.repo.update_type = classify
                self.assertRaises(consumer.Rejected, self.consume)
                self.assertNotIn(("enable", "pr-node", HEAD), self.repo.calls)
                self.assertEqual(self.repo.calls[-2:], [("disable", "pr-node"), "pull"])
                self.assertIsNone(self.live["auto_merge"])

    def test_revocation_needs_the_same_pr_and_current_claim(self):
        for change in ("number", "node", "superseded"):
            with self.subTest(change=change):
                self.setUp()

                def seed(head):
                    if change == "number":
                        self.live["number"] = 43
                    elif change == "node":
                        self.live["node_id"] = "another-node"
                    else:
                        self.source.seen.clear()

                self.repo.seed = seed
                self.assertRaises(consumer.Rejected, self.consume)
                self.assertIsNotNone(self.live["auto_merge"])
                self.assertNotIn(("disable", "pr-node"), self.repo.calls)

    def test_failure_to_confirm_disable_is_an_error(self):
        with patch.object(self.repo, "disable"):
            self.assertRaises(consumer.Rejected, self.consume)

    def test_errors_are_redacted_and_revoke(self):
        self.eligible()
        self.live["auto_merge"] = {}
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            with patch.object(self.repo, "seed", side_effect=ValueError("Synthetic body")):
                with self.assertRaises(consumer.Rejected) as error:
                    self.consume()
        self.assertNotIn("Synthetic", output.getvalue() + str(error.exception))
        self.assertIsNone(self.live["auto_merge"])
