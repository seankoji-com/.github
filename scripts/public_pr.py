"""Consume an authenticated public PR projection. No dispatch or file entry point."""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol


DEPENDABOT = {"id": 49699333, "login": "dependabot[bot]", "type": "Bot"}
REPOSITORY = r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+"
SHA = r"[0-9a-f]{40}"
DIGEST = r"[0-9a-f]{64}"
DELIVERY = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"


@dataclass(frozen=True)
class Target:
    """Independent deployment pins, never taken from an event."""

    repository: str
    repository_id: int
    installation_id: int


class Source(Protocol):
    """Trusted transport. Authentication must cover the entire returned message."""

    def receive_authenticated(self) -> bytes: ...

    def claim(self, delivery_id: str, body_sha256: str) -> bool:
        """Durably reserve both keys atomically. Either prior key rejects the pair.

        The authenticated producer hashes the original signed webhook bytes.
        Delivery headers and receipt timestamps must never enter that digest.
        """
        ...

    def current(self, delivery_id: str) -> bool:
        """Check latest PR claim ownership independently of event freshness."""
        ...


class Repository(Protocol):
    target: Target

    def pull(self, number: int) -> dict: ...
    def seed(self, head: str) -> None: ...
    def commits(self, number: int) -> list[dict]: ...
    def update_type(self, pull: dict) -> str: ...
    def disable(self, node_id: str) -> None: ...
    def enable(self, node_id: str, expected_head: str) -> None: ...


class Rejected(Exception):
    """Only fixed diagnostics may cross the consumer boundary."""


def require(condition):
    if not condition:
        raise Rejected("Public PR validation failed")


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def positive(value):
    return type(value) is int and 0 < value <= 2**53 - 1


def actor(value):
    require(set(value) == {"id", "login", "type"})
    require(positive(value["id"]) and value["type"] in ("Bot", "User", "Organization", "Mannequin"))
    require(re.fullmatch(r"[A-Za-z0-9_-]+(?:\[bot\])?", value["login"]))


def fresh(event, now):
    for name in ("received_at", "updated_at"):
        require(positive(event[name]) and -30 <= now - event[name] <= 300)
    require(-30 <= event["received_at"] - event["updated_at"] <= 300)


def parse(raw: bytes, target: Target, now: int) -> dict:
    """Validate the wire shape and deployment binding. This cannot authenticate it."""
    require(type(raw) is bytes and 0 < len(raw) <= 16384)
    event = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    require(set(event) == {
        "schema", "audience", "delivery_id", "body_sha256", "received_at", "updated_at",
        "installation_id", "repository_id", "repository", "number", "action", "draft",
        "base", "head", "author", "sender", "metadata_sha256",
    })
    require(event["schema"] == "public-pr.v1" and event["audience"] == "public-pr-reconciler")
    require(re.fullmatch(DELIVERY, event["delivery_id"]))
    for name in ("body_sha256", "metadata_sha256"):
        require(re.fullmatch(DIGEST, event[name]))
    fresh(event, now)
    require(positive(target.repository_id) and positive(target.installation_id))
    require(positive(event["repository_id"]) and event["repository_id"] == target.repository_id)
    require(positive(event["installation_id"]) and event["installation_id"] == target.installation_id)
    require(event["repository"] == target.repository and positive(event["number"]))
    require(event["action"] in ("opened", "synchronize", "reopened") and type(event["draft"]) is bool)
    actor(event["author"])
    if event["sender"] is not None:
        actor(event["sender"])
    for side in (event["base"], event["head"]):
        require(set(side) == {"repository", "repository_id", "ref", "sha"})
        require(positive(side["repository_id"]) and re.fullmatch(REPOSITORY, side["repository"]))
        require((side["repository_id"] == target.repository_id) == (side["repository"] == target.repository))
        require(re.fullmatch(r"[^\x00-\x20\x7f]+", side["ref"]) and re.fullmatch(SHA, side["sha"]))
    require(event["base"]["repository_id"] == target.repository_id)
    return event


def verify_pull(event, pull):
    require(positive(pull["number"]) and pull["number"] == event["number"])
    require(pull["state"] == "open" and pull["draft"] is event["draft"])
    require(pull["base"]["repo"]["private"] is False)
    for name in ("base", "head"):
        live, side = pull[name], event[name]
        require(positive(live["repo"]["id"]) and live["repo"]["id"] == side["repository_id"])
        require(live["repo"]["full_name"] == side["repository"])
        require(live["sha"] == side["sha"] and live["ref"] == side["ref"])
    require(positive(pull["user"]["id"]))
    require(all(pull["user"][key] == value for key, value in event["author"].items()))
    stamp = datetime.fromtimestamp(event["updated_at"], timezone.utc)
    require(pull["updated_at"] == stamp.strftime("%Y-%m-%dT%H:%M:%SZ"))
    require(isinstance(pull["title"], str) and isinstance(pull["body"], (str, type(None))))
    metadata = json.dumps([pull["title"], pull["body"] or ""], ensure_ascii=False, separators=(",", ":"))
    require(hashlib.sha256(metadata.encode("utf-8")).hexdigest() == event["metadata_sha256"])


def own_commits(pull, commits):
    count = pull["commits"]
    require(positive(count) and count <= 250 and count == len(commits))
    require(all(re.fullmatch(SHA, row["sha"]) for row in commits))
    require(len({row["sha"] for row in commits}) == count)
    require(commits[-1]["sha"] == pull["head"]["sha"])
    return all(
        all((row["author"] or {}).get(key) == value for key, value in DEPENDABOT.items())
        and (row["committer"] or {}).get("login") == "web-flow"
        and row["commit"]["verification"]["verified"] is True
        for row in commits
    )


def revoke(repo, source, event, node):
    # Once bound to a verified Dependabot PR, a slow seed or a changed head
    # must prevent enabling without leaving an older auto-merge armed.
    number = event["number"]
    pull = repo.pull(number)
    require(pull["node_id"] == node and pull["number"] == number)
    require(source.current(event["delivery_id"]) is True)
    if pull["auto_merge"] is not None:
        repo.disable(node)
        pull = repo.pull(number)
        require(pull["node_id"] == node and pull["number"] == number)
    require(pull["auto_merge"] is None)


def reconcile(source, repo, clock):
    event = parse(source.receive_authenticated(), repo.target, int(clock()))
    number = event["number"]
    delivery = event["delivery_id"]
    require(source.claim(delivery, event["body_sha256"]) is True)

    def current_pull():
        pull = repo.pull(number)
        verify_pull(event, pull)
        require(source.current(delivery) is True)
        fresh(event, int(clock()))
        return pull

    pull = current_pull()
    head = event["head"]["sha"]
    if event["author"] != DEPENDABOT or event["head"]["repository_id"] != repo.target.repository_id:
        repo.seed(head)
        return "seeded"

    node = pull["node_id"]
    require(isinstance(node, str) and node)
    enabled = False
    try:
        repo.seed(head)
        if event["draft"] or event["sender"] != DEPENDABOT:
            return "disabled"
        if not own_commits(pull, repo.commits(number)):
            return "disabled"
        update = repo.update_type(pull)
        if update == "version-update:semver-major":
            return "disabled"
        require(update in ("version-update:semver-patch", "version-update:semver-minor"))
        latest = current_pull()
        require(latest["node_id"] == node and positive(latest["commits"]))
        require(latest["commits"] == pull["commits"])
        if latest["auto_merge"] is None:
            repo.enable(node, head)
        else:
            require(latest["auto_merge"]["merge_method"] == "squash")
        enabled = True
        return "enabled"
    finally:
        if not enabled:
            revoke(repo, source, event, node)


def consume(source: Source, repo: Repository, clock=time.time) -> str:
    """Run under the caller's serialized Gatekeeper writer and per-PR claim."""
    try:
        return reconcile(source, repo, clock)
    except Exception:
        raise Rejected("Public PR reconciliation failed") from None
