#!/usr/bin/env python3
"""Hub reconciliation, append-only release assets, finalization and ready delivery.

Only Actions calls the mutating commands. Unit/replay tests inject a fake client,
store and registry; there is deliberately no fake-success production switch.
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
import tempfile
import urllib.error
import urllib.request
from http.client import HTTPException
from pathlib import Path
from urllib.parse import quote

import release_pair as pair
import release_artifacts as artifacts
from parity_bundle import (DESCRIPTOR_NAME, DESCRIPTOR_SCHEMA, PARITY_CAPABILITY_FROM,
                           SUMS_NAME, sync_parity_bundle)
from release_artifacts import Client, PRODUCERS, SafeRedirect, command, npm, producer
from release_contract import (ASSET, CANDIDATE, COMMIT, DELIVERY_ONLY, EVENT_TYPES,
                              HUB, IMAGE, RECEIPT_ROLES, ROLES, SCHEMA, SHA, Invalid,
                              Pending, bind_facts, canonical, decode, keys, match,
                              pair_payload, payload, positive, require, sha256,
                              validate, validate_candidate, validate_parity, version)

FACTS_RECEIPTS_TAG = "facts-receipts"
REJECTED = "release-rejected.json"
BEFORE = "release-aliases-before.json"


def passes_half(name):
    """Whether a release goes on although the upload of this file broke off.

    What the finishing job lays itself, it lays anew; the next receipts run does so with a consumer's receipt. Half a
    note that a consumer has been sent to stops that one delivery (`half_note`). Of any other name nobody here can
    say what is missing, so each one is listed: a new note stops its release until it stands here, too.
    tests/test_release_half_upload.py goes through the names.
    """
    return name in (ASSET, BEFORE, "release-ready.json", *(f"delivery-{role}.json" for role in ROLES)) or name.startswith(
        ("release-status-", "delivery-attempt-", "delivery-failed-", "delivery-redelivered-", "consumer-"))


COMPLETE_STATES = ("verified", "skipped_by_policy", "superseded", "delivered")
RECEIPT_EXCLUSIONS_SCHEMA = "pineforge/receipt-exclusions/v1"
RECEIPT_EXCLUSIONS_PATH = Path(__file__).resolve().parent.parent / "facts" / "receipt-exclusions.json"
# The public consumer-<role>-<attempt>-<sequence>.json receipt that release_receipts publishes. That
# module imports this one, so these are repeated here; tests compare them with its real output.
RECEIPT_SCHEMA = "pineforge/consumer-receipt/v1"
RECEIPT_STATES = ("pending", "pr_open", "testing", "ready", "merged", "deploying", "verified", "failed",
                  "superseded", "skipped_by_policy")
RECEIPT_FIELDS = ("schema", "consumer", "attempt", "sequence", "state", "timestamp",
                  "event_id", "release_version", "evidence_sha256", "reporting_run_id")
# Delay after each reserved attempt: two retries, then an acknowledgement grace
# period before a terminal failure. Unsent reservations are released by cleanup.
DELIVERY_BACKOFF_MINUTES = (15, 60, 15)
PUBLISH_START_GRACE_MINUTES = 30


def refusal(text):
    """An error that the log names, also where the job goes on with the next release."""
    print("::error::" + text, file=sys.stderr)
    return Invalid(text)


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def age_minutes(timestamp):
    return (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))).total_seconds() / 60


class Store:
    def __init__(self, client):
        self.client, self.seen = client, {}

    def broken(self, release):
        """The files of this release whose upload didn't come to its end, by name: the one place that asks for them.

        GitHub names such a file neither in the release nor in the list of releases, only in the list of the release's
        own files. Whoever decides about a release asks here first, one request for each release that a job handles.
        Without the whole answer nothing is decided: a file is "not there" only when that list doesn't have it either.
        """
        if release["id"] not in self.seen:
            try:
                files = self.client.pages(f"repos/{HUB}/releases/{release['id']}/assets")
            except (Pending, ValueError, HTTPException) as error:
                raise refusal(f"{release['tag_name']}: GitHub didn't give the whole list of its files ({error}), "
                              "so nothing is done with this release") from error
            self.seen[release["id"]] = {asset["name"]: asset for asset in files if asset["state"] != "uploaded"}
            for name, asset in self.seen[release["id"]].items():
                print(f"::warning::{release['tag_name']}: the upload of {name} (file {asset['id']}) broke off, or it still "
                      "runs", file=sys.stderr)
        return self.seen[release["id"]]

    def get(self, tag):
        version(tag.removeprefix("v"))
        # GitHub's tags endpoint exposes only published releases. The caller
        # needs Contents: write so the paginated list includes candidate drafts.
        found = [row for row in self.releases() if row["tag_name"] == tag]
        require(len(found) <= 1, "ambiguous hub release tag")
        if not found:
            raise Pending("hub release unavailable")
        return found[0]

    def releases(self):
        return self.client.pages(f"repos/{HUB}/releases")

    def facts(self):
        """Private audit bucket, independent of any product version or event."""
        found = [row for row in self.releases() if row["tag_name"] == FACTS_RECEIPTS_TAG]
        require(len(found) <= 1, "ambiguous facts receipt storage")
        if found:
            require(found[0]["draft"], "facts receipt storage must remain draft")
            return found[0]
        return self.client.api(f"repos/{HUB}/releases", method="POST", data={
            "tag_name": FACTS_RECEIPTS_TAG, "target_commitish": "main", "name": "Facts consumer receipts",
            "body": "Append-only facts consumer audit storage; never publish as a product release.",
            "draft": True, "prerelease": False, "make_latest": "false"})

    def _asset(self, release, name):
        # Refresh every read; another job may have appended an asset.
        release = self.client.api(f"repos/{HUB}/releases/{release['id']}")
        found = [item for item in release["assets"] if item["name"] == name]
        require(len(found) <= 1, "invalid hub asset metadata")
        return found[0] if found else None

    def read(self, release, name):
        asset = self._asset(release, name)
        if asset is None:
            # Whoever began to lay the mark wanted the release stopped.
            return b"" if name == REJECTED and name in self.seen.get(release["id"], {}) else None
        require(asset["state"] == "uploaded", "invalid hub asset metadata")
        raw = self.client.request(f"https://api.github.com/repos/{HUB}/releases/assets/{asset['id']}",
                                  github=True, accept="application/octet-stream")
        if asset.get("digest"):
            require(asset["digest"] == "sha256:" + sha256(raw), "hub asset digest differs")
        return raw

    def _clear(self, release, half):
        """Delete what a broken upload left on this release. GitHub mostly lets a whole file take its place, but not
        always. Looked at once more by its number in the same second: a file that is whole by now stays, and `put`
        compares it."""
        route = f"repos/{HUB}/releases/assets/{half['id']}"
        asset = self.client.api(route)
        if asset["name"] == half["name"] and asset["state"] == "starter":  # GitHub's own word for it
            self.client.api(route, method="DELETE")
            print(f"::warning::{release['tag_name']}: deleted what the broken upload of {half['name']} (file "
                  f"{half['id']}) had left; the whole file takes its place", file=sys.stderr)

    def put(self, release, name, raw):
        """Never overwrite/delete a whole asset. Replay must preserve its exact bytes."""
        match(r"[A-Za-z0-9_.-]+\.json", name)
        half = self.seen.get(release["id"], {}).pop(name, None)
        if half is not None:
            self._clear(release, half)
        previous = self.read(release, name)
        if previous is not None:
            require(previous == raw, "immutable hub asset already exists with different bytes")
            return
        self.client.request(f"https://uploads.github.com/repos/{HUB}/releases/{release['id']}/assets?name={quote(name)}",
                            method="POST", data=raw, github=True, binary=True)
        require(self.read(release, name) == raw, "hub asset upload readback differs")

    def ensure_candidate_release(self, tag, notes):
        try:
            return self.get(tag)
        except Pending:
            self.client.tag_commit(HUB, tag)  # never silently create a tag
            return self.client.api(f"repos/{HUB}/releases", method="POST", data={
                "tag_name": tag, "name": tag, "body": notes, "draft": True,
                "prerelease": pair.parse(tag).prerelease, "make_latest": "false"})

    def publish(self, release, latest):
        return self.client.api(f"repos/{HUB}/releases/{release['id']}", method="PATCH", data={
            "draft": False, "prerelease": pair.parse(release["tag_name"]).prerelease,
            "make_latest": "true" if latest else "false"})


class Registry:
    def raw(self, ref):
        match(r"(?:sha256:[0-9a-f]{64}|[A-Za-z0-9_.-]+)", ref)
        # Public pull token, never a GitHub credential. Reading the actual OCI
        # response bytes avoids CLI pretty-printing/newline changes to digests.
        client = Client(token="")
        try:
            token = decode(client.request("https://ghcr.io/token?service=ghcr.io&scope=repository:" + HUB + ":pull"))["token"]
        except Pending:
            # Only a manifest 404 means absence; an unreadable token endpoint
            # must not authorize a missing-image incident or an alias write.
            raise Invalid("registry authentication unavailable") from None
        return client.request("https://ghcr.io/v2/" + HUB + "/manifests/" + ref,
                              accept="application/vnd.oci.image.index.v1+json,application/vnd.docker.distribution.manifest.list.v2+json,application/vnd.oci.image.manifest.v1+json,application/vnd.docker.distribution.manifest.v2+json",
                              extra_headers={"Authorization": "Bearer " + token})

    def digest(self, tag):
        match(r"[A-Za-z0-9_.-]+", tag)
        try:
            raw = self.raw(tag)
        except Pending:
            return None
        decode(raw)
        return "sha256:" + sha256(raw)

    def point(self, tag, digest, *, fixed=False):
        match("sha256:" + SHA, digest)
        current = self.digest(tag)
        if current == digest:
            return
        require(not fixed or current is None, "fixed image identity already exists with a different digest")
        command("docker", "buildx", "imagetools", "create", "--prefer-index=false", "--tag", IMAGE + ":" + tag,
                IMAGE + "@" + digest)
        require(self.digest(tag) == digest, "image alias readback differs")


def producer_preflight(client, component, pin):
    """Prepare fresh engine source proof before authorizing tags or replay."""
    if component != "engine":
        return producer(client, component, pin)
    v = pair.parse(pin)
    try:
        if v < pair.parse(PARITY_CAPABILITY_FROM):
            return producer(client, component, str(v))
        # A release event/reconciler has no publish workspace. Sync verifies the
        # complete tagged source, descriptor and SUMS in its own transient root.
        with tempfile.TemporaryDirectory(prefix="pineforge-engine-preflight-") as temporary:
            proof = sync_parity_bundle(client, "v" + str(v), Path(temporary) / "parity")
            resolved, inventory = producer(client, component, str(v))
            require(proof["engine_commit"] == resolved["commit"],
                    "parity descriptor commit differs from engine tag")
            return resolved, inventory
    except Pending as error:
        # An engine event must fail before the handler can change VERSION/tag;
        # reconciliation must not silently skip this engine and dispatch peers.
        raise Invalid("engine producer prerequisite unavailable") from error


def bindings(client, release_version, engine, codegen, hpo, hub_commit):
    pair.check(release_version, engine, codegen, hpo=hpo)
    match(COMMIT, hub_commit)
    if hpo and hpo != engine:
        require(str(artifacts.hpo_pair(client, hpo)) == engine, "hpo release names another pair")
    versions, inventories = {}, {}
    for role, pin in (("engine", engine), ("codegen", codegen), ("hpo", hpo)):
        if pin:
            versions[role], inventory = producer(client, role, pin)
            if role == "engine" and version(release_version) >= version(PARITY_CAPABILITY_FROM):
                proof = artifacts.parity_source_proof(client, pin, artifacts.PARITY_BUNDLE_ROOT)
                require(proof["engine_commit"] == versions[role]["commit"],
                        "parity descriptor commit differs from engine tag")
                versions[role]["parity"] = {"schema": DESCRIPTOR_SCHEMA, **proof}
                inventories["parity"] = {
                    **proof["payload_sha256"],
                    DESCRIPTOR_NAME: proof["descriptor_sha256"],
                    SUMS_NAME: proof["sums_sha256"],
                }
                validate_parity(versions[role], inventories)
            elif inventory:
                inventories[role] = inventory
        else:
            versions[role] = None
    return {"schema": "pineforge/release-candidate/v1", "release_version": release_version,
            "hub_commit": hub_commit, "versions": versions, "inventories": inventories}


def report_issue(client, key, title, body, *, complete=False):
    if os.environ.get("RELEASE_REPORT_TOKEN"):
        client = Client(token=os.environ["RELEASE_REPORT_TOKEN"])
    marker = "<!-- pineforge-release-chain:" + key + " -->"
    owner = os.environ.get("RELEASE_REPORT_OWNER", "")
    if owner:
        match(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", owner)
        body = "@" + owner + "\n\n" + body
    body = marker + "\n\n" + body
    issues = client.pages(f"repos/{HUB}/issues?state=all")
    found = [row for row in issues if marker in (row.get("body") or "") and "pull_request" not in row]
    require(len(found) <= 1, "duplicate release incident markers")
    if found:
        state = "closed" if complete else "open"
        if found[0]["body"] != body or found[0]["state"] != state:
            client.api(f"repos/{HUB}/issues/{found[0]['number']}", method="PATCH",
                       data={"title": title, "body": body, "state": state})
    else:
        data = {"title": title, "body": body}
        if owner:
            data["assignees"] = [owner]
        client.api(f"repos/{HUB}/issues", method="POST", data=data)


def finalized_version(store):
    ready = []
    for row in store.releases():
        try:
            v = pair.parse(row["tag_name"])
        except ValueError:
            continue
        if not v.prerelease and not row["draft"] and any(a["name"] == ASSET for a in row["assets"]):
            if store.read(row, "release-rejected.json") is None:
                ready.append(v)
    return max(ready) if ready else None


def publish_policy(store, tag, recovery):
    """Read the finalizer's ready frontier; storage errors never authorize publication."""
    require(tag.startswith("v"), "publication needs a release tag")
    v = version(tag.removeprefix("v"))
    newest = finalized_version(store)
    # Equality is allowed: recovery restores the image of the latest ready
    # version itself. A normal bump is always allowed; only recovery is ordered.
    allowed = not recovery or newest is None or v >= newest
    return allowed, newest


def release_superseded(event, rows):
    """Stable targets yield to stable releases; prereleases yield to either channel."""
    ready = []
    for row in rows:
        names = {asset["name"] for asset in row["assets"]}
        if row["draft"] or ASSET not in names or "release-rejected.json" in names:
            continue
        if event["prerelease"] or not row["prerelease"]:
            ready.append(pair.parse(row["tag_name"]))
    return bool(ready and version(event["release_version"]) < max(ready))


def finalize(client, store, registry, row):
    """No image rebuild and no alias or fan-out until every ready prerequisite exists."""
    broken = store.broken(row)
    if store.read(row, "release-rejected.json") is not None:
        if REJECTED in broken:
            print(f"::warning::{row['tag_name']}: somebody has begun to stop this release, so it counts as rejected; "
                  "start the rollback again, it lays the whole mark", file=sys.stderr)
        return None
    unknown = [f"{name} (file {asset['id']})" for name, asset in broken.items() if not passes_half(name)]
    if unknown:
        raise refusal(f"{row['tag_name']}: nothing is done with this release until the upload of "
                      + ", ".join(unknown) + " is whole or deleted")
    candidate_raw = store.read(row, CANDIDATE)
    if candidate_raw is None:
        return None  # historical release; never invent readiness for it
    candidate = validate_candidate(decode(candidate_raw))
    v = version(candidate["release_version"])
    require(row["tag_name"] == "v" + str(v), "candidate release tag differs")
    require(client.tag_commit(HUB, row["tag_name"]) == candidate["hub_commit"], "hub tag source changed")
    raw = store.read(row, ASSET)
    if raw is None:
        pins = dict(candidate["versions"])
        pins["codegen"] = npm(client, pins["codegen"], candidate["inventories"]["codegen"])
        facts_commit = client.api(f"repos/{HUB}/git/ref/heads/main")["object"]["sha"]
        facts_raw = client.file(HUB, facts_commit, "facts/facts.json")
        facts = bind_facts(facts_raw, facts_commit, str(v), pins)
        manifest = validate({"schema": SCHEMA, "release_version": str(v), "prerelease": v.prerelease,
                             "hub_commit": candidate["hub_commit"], "versions": pins, "image": candidate["image"],
                             "facts": facts, "run_id": candidate["run_id"]})
        raw = canonical(manifest)
        store.put(row, ASSET, raw)
    event = payload(raw)
    require(event["image"] == candidate["image"] and event["hub_commit"] == candidate["hub_commit"],
            "manifest does not bind this candidate")
    capable = v >= version(PARITY_CAPABILITY_FROM)
    if capable:
        require(event["versions"]["engine"]["parity"] == candidate["versions"]["engine"]["parity"],
                "parity identity differs from manifest")
    for role in ("engine", "codegen", "hpo"):
        expected = candidate["versions"][role]
        actual = event["versions"][role]
        if role == "engine" and capable:
            actual = {key: value for key, value in actual.items() if key != "parity"}
            expected = {key: value for key, value in expected.items() if key != "parity"}
        if role == "codegen":
            actual = {key: value for key, value in actual.items() if key not in ("npm_version", "npm_integrity")}
        require(actual == expected, "manifest producer identity differs from candidate")
    # An immutable manifest is the commit point. Every step below can replay.
    registry.point(str(v), event["image"]["digest"], fixed=True)
    # Preserve the existing fixed alias formats, but only after readiness.
    pins = event["versions"]
    component_tag = pair.component_tag(pins["engine"]["version"], pins["codegen"]["version"],
                                       pins["hpo"]["version"] if pins["hpo"] else "")
    registry.point(component_tag, event["image"]["digest"], fixed=True)
    registry.point("sha-" + event["hub_commit"][:7], event["image"]["digest"], fixed=True)
    newest = finalized_version(store)
    # Freshly finalized drafts participate before they become public. A later
    # ready release must never be displaced by completion of an older draft.
    moving = not v.prerelease and (newest is None or v >= newest)
    aliases = ("latest", f"{v.major}.{v.minor}") if moving else ()
    before = store.read(row, "release-aliases-before.json")
    if before is None:
        store.put(row, "release-aliases-before.json", canonical({name: registry.digest(name) for name in aliases}))
    for name in aliases:
        registry.point(name, event["image"]["digest"])
    store.publish(row, moving)
    if store.read(row, "release-ready.json") is None:
        store.put(row, "release-ready.json", canonical({"event_id": event["event_id"], "timestamp": now()}))
    return event


def configured_roles(raw):
    roles = raw.split(",") if raw else []
    require(len(roles) == len(set(roles)) and set(roles) <= set(ROLES), "invalid release consumer role configuration")
    return roles


def load_receipt_exclusions(path=None):
    path = RECEIPT_EXCLUSIONS_PATH if path is None else Path(path)
    try:
        document = decode(path.read_bytes())
    except FileNotFoundError as error:
        raise Invalid("receipt exclusion data file missing") from error
    except OSError as error:
        raise Invalid("receipt exclusion data file unavailable") from error
    keys(document, ("schema", "exclusions"))
    require(document["schema"] == RECEIPT_EXCLUSIONS_SCHEMA, "unsupported receipt exclusion schema")
    require(type(document["exclusions"]) is list, "receipt exclusions must be a list")
    result = {}
    for exclusion in document["exclusions"]:
        keys(exclusion, ("release", "roles", "reason"))
        release = exclusion["release"]
        require(type(release) is str and release.startswith("v"), "invalid receipt exclusion release")
        try:
            parsed = version(release[1:])
        except (TypeError, ValueError):
            raise Invalid("invalid receipt exclusion release") from None
        require(release == "v" + str(parsed), "invalid receipt exclusion release")
        require(release not in result, "duplicate receipt exclusion release")
        roles = exclusion["roles"]
        require(type(roles) is list and roles, "receipt exclusion roles must be nonempty")
        require(all(type(role) is str and role in ROLES for role in roles),
                "unknown receipt exclusion role")
        require(len(roles) == len(set(roles)) and roles == sorted(roles),
                "receipt exclusion roles must be unique and sorted")
        reason = exclusion["reason"]
        require(type(reason) is str and bool(reason.strip()),
                "receipt exclusion reason must be nonempty")
        result[release] = {role: reason for role in roles}
    return result


class ConfigurationError(Invalid):
    pass


def excluded_roles():
    return configured_roles(os.environ.get("RELEASE_READY_EXCLUDE", ""))


def validate_consumer_configuration():
    enabled = configured_roles(os.environ.get("RELEASE_READY_CONSUMERS", ""))
    excluded = excluded_roles()
    overlap = [role for role in ROLES if role in enabled and role in excluded]
    if overlap:
        raise ConfigurationError(
            "release consumer role listed in both RELEASE_READY_CONSUMERS and "
            "RELEASE_READY_EXCLUDE: " + ",".join(overlap))
    missing = [role for role in ROLES if role not in enabled and role not in excluded]
    if missing:
        raise ConfigurationError(
            "release consumer configuration is incomplete; missing role(s): "
            + ",".join(missing)
            + "; account for every role in RELEASE_READY_CONSUMERS or RELEASE_READY_EXCLUDE")
    return enabled, excluded


def release_roles():
    return configured_roles(os.environ.get("RELEASE_READY_CONSUMERS", ""))


def receipt_roles():
    roles = [role for role in configured_roles(os.environ.get("RELEASE_READY_CONSUMERS", ""))
             if role not in DELIVERY_ONLY]
    for role, flag in (("web", "FACTS_WEB_DISPATCH_ENABLED"), ("license", "FACTS_LICENSE_DISPATCH_ENABLED")):
        if os.environ.get(flag) == "true" and role not in roles:
            roles.append(role)
    return roles


def delivery_roles(release_version, enabled, compute_first_pair):
    """Compute is off until both role selection and the first-pair floor allow it."""
    if "compute" not in enabled:
        return enabled
    if compute_first_pair is not None and version(release_version) >= compute_first_pair:
        return enabled
    return [role for role in enabled if role != "compute"]


def candidate_exists(store, tag):
    try:
        return store.read(store.get(tag), CANDIDATE) is not None
    except Pending:
        return False


def receipts(store, row, event_id):
    result = {}
    fresh = store.get(row["tag_name"])
    for item in sorted(fresh["assets"], key=lambda a: a["id"]):
        if item["name"].startswith("consumer-"):
            obj = decode(store.read(fresh, item["name"]))
            require(obj["event_id"] == event_id and obj["consumer"] in RECEIPT_ROLES, "consumer receipt identity differs")
            old = result.get(obj["consumer"])
            if old is None or (obj["attempt"], obj["sequence"]) > (old["attempt"], old["sequence"]):
                result[obj["consumer"]] = obj
    return result


def require_consumer_unverified(store, row, event, consumer):
    """Redelivery eligibility from every receipt of one consumer, never from a selected one.

    receipts() keeps a single receipt per role and, for an equal (attempt, sequence), the lower
    asset id without comparing contents; it checks a receipt's identity but not its shape. A
    receipt without a state, or a verified one hidden by a conflicting copy or by a later
    attempt, must not authorize another delivery. Fail closed on any malformed or duplicated
    receipt of this consumer and on any verified one. Other roles keep only the identity check.
    """
    seen, verified = set(), False
    fresh = store.get(row["tag_name"])
    for item in sorted(fresh["assets"], key=lambda a: a["id"]):
        if not item["name"].startswith("consumer-"):
            continue
        obj = decode(store.read(fresh, item["name"]))
        require(obj["event_id"] == event["event_id"] and obj["consumer"] in RECEIPT_ROLES,
                "consumer receipt identity differs")
        if obj["consumer"] != consumer:
            continue
        require(set(RECEIPT_FIELDS) <= set(obj) and obj["schema"] == RECEIPT_SCHEMA
                and obj["release_version"] == event["release_version"]
                and obj["state"] in RECEIPT_STATES, "malformed consumer receipt")
        for name in ("attempt", "sequence", "reporting_run_id"):
            positive(obj[name])
        match(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", obj["timestamp"])
        try:
            # The publisher (release_receipts.validate_receipt) parses it the same way; the
            # pattern alone accepts an impossible date such as 2026-99-99T99:99:99Z.
            dt.datetime.fromisoformat(obj["timestamp"].replace("Z", "+00:00"))
        except ValueError as error:
            raise Invalid("malformed consumer receipt timestamp") from error
        match(SHA, obj["evidence_sha256"])
        identity = (obj["attempt"], obj["sequence"])
        require(identity not in seen, "duplicate consumer receipt identity")
        seen.add(identity)
        verified = verified or obj["state"] == "verified"
    require(not verified, "consumer already verified")


def confirm_redelivery_run(client, audit):
    """A public asset is evidence only when the hub confirms its trusted run."""
    try:
        run = client.api(f"repos/{HUB}/actions/runs/{audit['run_id']}")
    except Pending:
        raise Invalid("redelivery workflow run unavailable") from None
    require(type(run) is dict and type(run.get("id")) is int and run["id"] == audit["run_id"]
            and run.get("path") == ".github/workflows/release-redeliver.yml"
            and run.get("head_branch") == "main" and run.get("status") == "completed"
            and run.get("conclusion") == "success", "redelivery workflow run differs")


def delivery_accepted(store, row, event_id, role):
    """Read acceptance evidence; manual repair preserves automatic failure history."""
    name = f"delivery-{role}.json"
    raw = store.read(row, name)
    evidence = [] if raw is None else [(name, raw)]
    prefix = f"delivery-redelivered-{role}-"
    for asset in store.get(row["tag_name"])["assets"]:
        if asset["name"].startswith(prefix):
            evidence.append((asset["name"], store.read(row, asset["name"])))
    attempts, audits = [], []
    has_acceptance = raw is not None
    for asset_name, accepted in evidence:
        obj = decode(accepted)
        require(type(obj) is dict and obj.get("event_id") == event_id
                and obj.get("consumer") == role and obj.get("state") == "dispatch_accepted",
                "accepted delivery identity differs")
        if asset_name == name:
            continue
        # Match the append-only redelivery audit contract before using it to
        # complete a delivery-only role. Never infer success from its filename.
        fields = ("schema", "event_id", "consumer", "attempt", "state", "run_id", "timestamp", "actor")
        if obj.get("schema") == "pineforge/release-redelivery/v2":
            fields += ("dispatch_status",)
        keys(obj, fields)
        require(obj["schema"] in ("pineforge/release-redelivery/v1", "pineforge/release-redelivery/v2"),
                "redelivery history identity differs")
        positive(obj["attempt"])
        positive(obj["run_id"])
        if obj["schema"] == "pineforge/release-redelivery/v2":
            require(type(obj["dispatch_status"]) is int and obj["dispatch_status"] == 204,
                    "redelivery dispatch status differs")
        require(asset_name == f"{prefix}{obj['attempt']}.json" and canonical(obj) == accepted,
                "redelivery history asset differs")
        match(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}(?:\[bot\])?", obj["actor"])
        match(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", obj["timestamp"])
        dt.datetime.fromisoformat(obj["timestamp"].replace("Z", "+00:00"))
        attempts.append(obj["attempt"])
        audits.append(obj)
    require(sorted(attempts) == list(range(1, len(attempts) + 1)), "invalid redelivery attempt history")
    for audit in audits:
        confirm_redelivery_run(store.client, audit)
        # Confirmed v1 audits remain readable history, but lack a recorded
        # dispatch response and cannot establish compute completion.
        if audit["schema"] == "pineforge/release-redelivery/v2":
            has_acceptance = True
    return has_acceptance


def aggregate(store, row, event, *, enabled=(), newest=None):
    by_role = receipts(store, row, event["event_id"])
    exclusions = load_receipt_exclusions()
    release = "v" + event["release_version"]
    states = {}
    for role in ROLES:
        if role not in enabled:
            continue
        if role in exclusions.get(release, {}):
            continue
        obj = by_role.get(role)
        if role in DELIVERY_ONLY:
            # Compute records every eligible pair, including rc and older pairs.
            states[role] = "delivered" if delivery_accepted(store, row, event["event_id"], role) else "pending"
        elif newest is not None and version(event["release_version"]) < newest and (not obj or obj["state"] != "verified"):
            states[role] = "superseded"
        elif obj:
            states[role] = obj["state"]
        elif event["prerelease"] and role in ("application", "web", "data", "license"):
            states[role] = "skipped_by_policy"
        elif role == "application" and delivery_accepted(store, row, event["event_id"], role):
            # Nothing sends its verified receipt any more. Not DELIVERY_ONLY: that would send older releases and candidates too.
            states[role] = "delivered"
        else:
            states[role] = "pending"
    return {"schema": "pineforge/release-status/v1", "event_id": event["event_id"],
            "release_version": event["release_version"], "consumers": states,
            "complete": all(value in COMPLETE_STATES for value in states.values())}


def _reservation_release(row, store, name, event, role, attempt, *, run_id=None, run_attempt=None):
    raw = store.read(row, name)
    if raw is None:
        return False
    obj = decode(raw)
    require(type(obj) is dict and obj.get("event_id") == event["event_id"]
            and obj.get("consumer") == role and obj.get("attempt") == attempt
            and obj.get("state") == "released", "delivery reservation release differs")
    positive(obj.get("run_id"))
    require((run_id is None or obj["run_id"] == run_id)
            and (run_attempt is None or obj.get("run_attempt") == run_attempt),
            "delivery reservation release run differs")
    match(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", obj.get("timestamp"))
    return True


def _attempt_release_name(role, attempt, run_id, run_attempt=None):
    suffix = "" if run_attempt is None else f"-{run_attempt}"
    return f"delivery-attempt-released-{role}-{attempt}-{run_id}{suffix}.json"


def _attempt_released(row, store, event, role, reservation):
    attempt, run_id = reservation["attempt"], reservation["run_id"]
    if "run_attempt" in reservation:
        run_attempt = reservation["run_attempt"]
        positive(run_attempt)
        names = [(_attempt_release_name(role, attempt, run_id, run_attempt), run_attempt)]
    else:
        # Existing reservations can have either the original marker or a
        # marker appended by cleanup after the run-attempt format was added.
        legacy = _attempt_release_name(role, attempt, run_id)
        prefix = legacy.removesuffix(".json") + "-"
        names = [(legacy, None)]
        for asset in store.get(row["tag_name"])["assets"]:
            name = asset["name"]
            if name.startswith(prefix) and name.endswith(".json"):
                run_attempt = int(name[len(prefix):-len(".json")])
                positive(run_attempt)
                names.append((name, run_attempt))
    return any(_reservation_release(row, store, name, event, role, attempt,
                                    run_id=run_id, run_attempt=run_attempt)
               for name, run_attempt in names)


def half_note(store, row, role):
    """Why nothing is sent to this consumer again, or "". The note of a delivery to it broke off: it has been sent to,
    and only the consumer can say whether the release has arrived."""
    for name, asset in store.broken(row).items():
        if name == f"delivery-{role}.json" or name.startswith(f"delivery-redelivered-{role}-"):
            return (f"the note of a delivery to it broke off (file {asset['id']}); look there whether the release has "
                    "arrived, and start release-redeliver.yml if it hasn't")
    return ""


def plan_delivery(store, row, event, role):
    """Reserve at most three deliveries; accepted transport never retries."""
    if store.read(row, f"delivery-{role}.json") is not None:
        return None, False
    failed_name = f"delivery-failed-{role}.json"
    failed = store.read(row, failed_name)
    failed_released = False
    if failed is not None:
        failed_obj = decode(failed)
        require(failed_obj["event_id"] == event["event_id"]
                and failed_obj["consumer"] == role and failed_obj["state"] == "failed",
                "delivery failure identity differs")
        failed_released = _reservation_release(
            row, store, f"delivery-failed-release-{role}.json", event, role, failed_obj["attempts"])
    if failed is not None and not failed_released:
        return None, True
    attempts = []
    prefix = f"delivery-attempt-{role}-"
    for asset in store.get(row["tag_name"])["assets"]:
        if asset["name"].startswith(prefix):
            obj = decode(store.read(row, asset["name"]))
            require(obj["event_id"] == event["event_id"] and obj["consumer"] == role, "delivery attempt identity differs")
            positive(obj["attempt"])
            positive(obj["run_id"])
            if not _attempt_released(row, store, event, role, obj):
                attempts.append(obj)
    attempts.sort(key=lambda obj: obj["attempt"])
    require([obj["attempt"] for obj in attempts] == list(range(1, len(attempts) + 1))
            and len(attempts) <= len(DELIVERY_BACKOFF_MINUTES), "invalid delivery attempt history")
    if attempts and age_minutes(attempts[-1]["timestamp"]) < DELIVERY_BACKOFF_MINUTES[len(attempts) - 1]:
        return None, False
    # Only now: during that pause the note may still be on its way.
    half = half_note(store, row, role)
    if half:
        print(f"::warning::{row['tag_name']}: nothing is sent to {role} again: {half}", file=sys.stderr)
        return None, True
    if len(attempts) == len(DELIVERY_BACKOFF_MINUTES):
        if failed is None:
            store.put(row, failed_name, canonical({"event_id": event["event_id"], "consumer": role,
                                                 "state": "failed", "attempts": len(attempts),
                                                 "run_id": int(os.environ["GITHUB_RUN_ID"]),
                                                 "timestamp": now()}))
        return None, True
    attempt = len(attempts) + 1
    run_id = int(os.environ["GITHUB_RUN_ID"])
    run_attempt = int(os.environ["GITHUB_RUN_ATTEMPT"])
    positive(run_attempt)
    reservation_name = f"{prefix}{attempt}.json"
    if store.read(row, reservation_name) is not None:
        reservation_name = f"{prefix}{attempt}-run-{run_id}-{run_attempt}.json"
    store.put(row, reservation_name, canonical({"event_id": event["event_id"], "consumer": role,
              "attempt": attempt, "run_id": run_id, "run_attempt": run_attempt, "timestamp": now()}))
    return {"consumer": role, "tag": row["tag_name"], "attempt": attempt}, False


def release_delivery_attempts(client, store, tag=""):
    """Release reservations made by a finalizer that never reached its sender."""
    positive(int(os.environ["GITHUB_RUN_ID"]))
    rows = [store.get(tag)] if tag else store.releases()
    current_run = int(os.environ["GITHUB_RUN_ID"])
    current_attempt = int(os.environ["GITHUB_RUN_ATTEMPT"])
    positive(current_attempt)
    for row in rows:
        for role in ROLES:
            if store.read(row, f"delivery-{role}.json") is not None:
                continue
            failed_name = f"delivery-failed-{role}.json"
            failed = store.read(row, failed_name)
            if failed is not None:
                failed_obj = decode(failed)
                if failed_obj.get("run_id") == current_run:
                    release_name = f"delivery-failed-release-{role}.json"
                    if store.read(row, release_name) is None:
                        store.put(row, release_name, canonical({
                            "event_id": failed_obj["event_id"], "consumer": role,
                            "attempt": failed_obj["attempts"], "state": "released",
                            "run_id": current_run, "timestamp": now()}))
            prefix = f"delivery-attempt-{role}-"
            for asset in store.get(row["tag_name"])["assets"]:
                if not asset["name"].startswith(prefix):
                    continue
                obj = decode(store.read(row, asset["name"]))
                # Only reservations written before run attempts existed (live rows
                # of the 1.7.0 release) can be legacy; only a rerun of that same
                # run id can hit this default.
                if (obj.get("run_id") != current_run
                        or obj.get("run_attempt", current_attempt) != current_attempt):
                    continue
                release_name = _attempt_release_name(role, obj["attempt"], current_run, current_attempt)
                if store.read(row, release_name) is None:
                    store.put(row, release_name, canonical({
                        "event_id": obj["event_id"], "consumer": role,
                        "attempt": obj["attempt"], "state": "released",
                        "run_id": current_run, "run_attempt": current_attempt, "timestamp": now()}))


def redelivery_dispatch(client, target, data):
    """Keep the actual dispatch HTTP status, which Client.api discards."""
    headers = {"User-Agent": "pineforge-release-reconciler", "Accept": "application/vnd.github+json",
               "Content-Type": "application/json", "X-GitHub-Api-Version": "2022-11-28"}
    if client.token:
        headers["Authorization"] = "Bearer " + client.token
    request = urllib.request.Request(
        f"https://api.github.com/repos/pineforge-4pass/{target}/dispatches",
        data=canonical(data), headers=headers, method="POST")
    try:
        with urllib.request.build_opener(SafeRedirect()).open(request, timeout=120) as response:
            status = response.status
            require(type(status) is int and status == 204, "redelivery dispatch status differs")
            return status
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise Pending("published artifact unavailable") from None
        raise Invalid(f"artifact request failed (HTTP {error.code})") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise Invalid("artifact transport failed") from None


def redelivery_source(tag, consumer):
    """Validate eligibility and read the payload without write credentials."""
    require(consumer in configured_roles(os.environ.get("RELEASE_READY_CONSUMERS", "")),
            "redelivery consumer is not configured")
    require(tag == "v" + str(version(tag.removeprefix("v"))), "redelivery tag must be canonical vX.Y.Z")
    # The workflow runs these public checks before minting its target-only App
    # token. Redelivery repeats them before sending instead of trusting a cache.
    public = Client(token="")
    row = public.api(f"repos/{HUB}/releases/tags/{tag}")
    require(row["tag_name"] == tag and not row["draft"], "cannot redeliver a draft or different release")
    public_store = Store(public)
    broken = public_store.broken(row)
    require(REJECTED not in broken and not any(a["name"] == REJECTED for a in row["assets"]), "release rejected")
    for name, asset in broken.items():
        if name.startswith(f"consumer-{consumer}-"):  # it may say that the consumer is through
            raise refusal(f"{tag}: a receipt of {consumer} broke off (file {asset['id']}); the next receipts run lays it "
                          "anew, start this again then")
    raw = public.download(f"https://github.com/{HUB}/releases/download/{tag}/{ASSET}", {"github.com"})
    event = payload(raw)
    require(tag == "v" + event["release_version"], "redelivery release differs")
    # Mirror aggregate()'s prerelease policy role tuple.
    require(not (event["prerelease"] and consumer in ("application", "web", "data", "license")),
            "redelivery consumer is skipped by policy for a prerelease")
    if consumer in DELIVERY_ONLY:
        first = os.environ.get("RELEASE_COMPUTE_FIRST_PAIR", "")
        try:
            enabled = first and version(event["release_version"]) >= version(first)
        except ValueError:
            raise Invalid("RELEASE_COMPUTE_FIRST_PAIR value was not accepted") from None
        require(enabled, "redelivery consumer is not enabled for this pair")
    else:
        require(not release_superseded(event, public.pages(f"repos/{HUB}/releases")),
                "release superseded before redelivery")
    event_type = EVENT_TYPES[consumer]
    client_payload = event
    if event_type == "release-pair":
        candidate_raw = public.download(f"https://github.com/{HUB}/releases/download/{tag}/{CANDIDATE}", {"github.com"})
        client_payload = pair_payload(raw, candidate_raw)
    accepted = public_store.read(row, f"delivery-{consumer}.json")
    if accepted is not None:
        obj = decode(accepted)
        require(obj["event_id"] == event["event_id"] and obj["consumer"] == consumer
                and obj["state"] == "dispatch_accepted", "accepted delivery identity differs")
    # With or without delivery-<consumer>.json: any verified receipt, a malformed one or two
    # claiming the same identity refuses; a missing, failed or pending one still repairs.
    require_consumer_unverified(public_store, row, event, consumer)
    return public_store, row, event, client_payload


def redeliver(client, store, tag, consumer, output):
    """Manually resend one public event; append one audit only after acceptance."""
    public_store, row, event, client_payload = redelivery_source(tag, consumer)
    event_type = EVENT_TYPES[consumer]
    prefix = f"delivery-redelivered-{consumer}-"
    actor_pattern = r"[A-Za-z0-9][A-Za-z0-9-]{0,38}(?:\[bot\])?"
    attempts, audits = [], []
    for asset in public_store.get(tag)["assets"]:
        if not asset["name"].startswith(prefix):
            continue
        previous = public_store.read(row, asset["name"])
        obj = decode(previous)
        fields = ("schema", "event_id", "consumer", "attempt", "state", "run_id", "timestamp", "actor")
        if type(obj) is dict and obj.get("schema") == "pineforge/release-redelivery/v2":
            fields += ("dispatch_status",)
        keys(obj, fields)
        require(obj["schema"] in ("pineforge/release-redelivery/v1", "pineforge/release-redelivery/v2")
                and obj["event_id"] == event["event_id"] and obj["consumer"] == consumer
                and obj["state"] == "dispatch_accepted", "redelivery history identity differs")
        positive(obj["attempt"])
        positive(obj["run_id"])
        if obj["schema"] == "pineforge/release-redelivery/v2":
            require(type(obj["dispatch_status"]) is int and obj["dispatch_status"] == 204,
                    "redelivery dispatch status differs")
        require(asset["name"] == f"{prefix}{obj['attempt']}.json" and canonical(obj) == previous,
                "redelivery history asset differs")
        match(actor_pattern, obj["actor"])
        match(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", obj["timestamp"])
        dt.datetime.fromisoformat(obj["timestamp"].replace("Z", "+00:00"))
        attempts.append(obj["attempt"])
        audits.append(obj)
    attempts.sort()
    require(attempts == list(range(1, len(attempts) + 1)), "invalid redelivery attempt history")
    for audit in audits:
        confirm_redelivery_run(store.client, audit)
    attempt = len(attempts) + 1
    positive(attempt)
    run_id = int(os.environ["GITHUB_RUN_ID"])
    positive(run_id)
    actor = match(actor_pattern, os.environ["GITHUB_ACTOR"])
    target = os.environ.get("TARGET_REPOSITORY", "")
    match(r"[A-Za-z0-9][A-Za-z0-9_.-]*", target)
    dispatch_status = redelivery_dispatch(client, target, {"event_type": event_type, "client_payload": client_payload})
    audit = canonical({"schema": "pineforge/release-redelivery/v2", "event_id": event["event_id"],
                       "consumer": consumer, "attempt": attempt, "state": "dispatch_accepted",
                       "run_id": run_id, "dispatch_status": dispatch_status, "timestamp": now(), "actor": actor})
    # No reservation or planner/receipt updates. An unsuccessful append fails
    # this run; absent an audit asset, the next run sends the same event again.
    store.put(row, f"{prefix}{attempt}.json", audit)
    Path(output).write_bytes(audit)


def facts_freshness(client, store, roles):
    """30 minutes from the actual facts file change, independent of main's age."""
    roles = [role for role in roles if role in ("web", "license")]
    if not roles:
        return None
    changes = client.api(f"repos/{HUB}/commits?path=facts/facts.json&sha=main&per_page=1")
    require(type(changes) is list and len(changes) == 1, "missing facts change clock")
    change = changes[0]
    match(COMMIT, change["sha"])
    changed_at = change["commit"]["committer"]["date"]
    elapsed = age_minutes(changed_at)
    require(elapsed >= 0, "future facts change clock")
    facts_sha = sha256(client.file(HUB, change["sha"], "facts/facts.json"))
    latest = {}
    for row in store.releases():
        for item in row["assets"]:
            if item["name"].startswith(("consumer-", "facts-consumer-")):
                obj = decode(store.read(row, item["name"]))
                role = obj["consumer"]
                if role in roles and obj["state"] in ("verified", "failed", "deploying"):
                    previous = latest.get(role)
                    if previous is None or obj["timestamp"] > previous["timestamp"]:
                        latest[role] = obj
    states = {role: "verified" if latest.get(role, {}).get("state") == "verified"
              and latest.get(role, {}).get("deployed", {}).get("facts_sha256") == facts_sha
              else "overdue" if elapsed > 30 else "pending" for role in roles}
    report = {"schema": "pineforge/facts-freshness/v1", "commit": change["sha"], "sha256": facts_sha,
              "changed_at": changed_at, "consumers": states}
    report_issue(client, "facts-" + facts_sha, "Facts consumers: " + ("verified" if set(states.values()) == {"verified"} else "pending/overdue"),
                 "Canonical facts changed at " + changed_at + "; freshness threshold: 30 minutes.\n\n"
                 + "\n".join(f"- {role}: {state}" for role, state in states.items())
                 + "\n\nOnly verified served-state receipts count. Unrelated main commits and accepted dispatches do not reset this clock.",
                 complete=set(states.values()) == {"verified"})
    return report


def finalize_all(client, store, registry, tag, output):
    enabled, _ = validate_consumer_configuration()
    compute_first_pair = None
    compute_configuration_error = False
    if "compute" in enabled:
        first = os.environ.get("RELEASE_COMPUTE_FIRST_PAIR", "")
        if first:
            try:
                compute_first_pair = version(first)
            except ValueError:
                compute_configuration_error = True
                # Preserve the diagnostic even if later row/facts work fails.
                # The workflow reports it after sending the other roles.
                configuration_output = (
                    "compute_configuration_error=RELEASE_COMPUTE_FIRST_PAIR value was not accepted; "
                    "compute is off for this run\n")
                github_output = os.environ.get("GITHUB_OUTPUT")
                if github_output:
                    with Path(github_output).open("a", encoding="utf-8") as stream:
                        stream.write(configuration_output)
                else:
                    print(configuration_output, end="")
    rows = [store.get(tag)] if tag else store.releases()
    deliveries, failures = [], []
    # Highest semver first: old completion cannot briefly acquire latest.
    rows = [row for row in rows if any(a["name"] == CANDIDATE for a in row["assets"])]
    rows.sort(key=lambda r: pair.parse(r["tag_name"]), reverse=True)
    for row in rows:
        try:
            event = finalize(client, store, registry, row)
            if event is None:
                continue
            newest = finalized_version(store)
            planned_roles = delivery_roles(event["release_version"], enabled, compute_first_pair)
            # A typo stops compute sends, but cannot remove its completion obligation.
            status_roles = enabled if compute_configuration_error else planned_roles
            status = aggregate(store, row, event,
                               enabled=status_roles, newest=newest)
            for role, state in status["consumers"].items():
                if state == "pending":
                    if role not in planned_roles:
                        if store.read(row, f"delivery-failed-{role}.json") is not None:
                            status["consumers"][role] = "failed"
                        continue
                    delivery, failed = plan_delivery(store, row, event, role)
                    if delivery:
                        deliveries.append(delivery)
                    if failed:
                        status["consumers"][role] = "failed"
            status["complete"] = all(state in COMPLETE_STATES for state in status["consumers"].values())
            pending = [role for role, state in status["consumers"].items()
                       if state in ("pending", "pr_open", "testing", "ready", "merged", "deploying")]
            by_role = receipts(store, row, event["event_id"])
            ready_at = decode(store.read(row, "release-ready.json"))["timestamp"]
            stale = [role for role in pending if age_minutes(by_role.get(role, {}).get("timestamp", ready_at)) > int(os.environ.get(
                "RELEASE_APPLICATION_MAX_AGE_MINUTES" if role == "application" else "RELEASE_CONSUMER_MAX_AGE_MINUTES",
                "1440" if role == "application" else "180"))]
            status["stale"] = stale
            halves = {role: half_note(store, row, role) for role, state in status["consumers"].items() if state == "failed"}
            body = "Event: `" + event["event_id"] + "`\n\n" + "\n".join(
                f"- {role}: {state}" + (" (completion overdue)" if role in stale else "")
                + (f" ({halves[role]})" if halves.get(role) else "") for role, state in status["consumers"].items())
            body += "\n\nDispatch acceptance is transport only. Verified means checked consumer receipt and served-state evidence."
            if any(role in DELIVERY_ONLY for role in status["consumers"]):
                body += "\n\nDelivery-only roles complete at delivered (transport acceptance)."
            previous_status = None
            for asset in sorted(store.get(row["tag_name"])["assets"], key=lambda item: item["id"]):
                if asset["name"].startswith("release-status-"):
                    previous_status = store.read(row, asset["name"])
            if previous_status != canonical(status):
                report_issue(client, row["tag_name"], f"Release {event['release_version']}: " + ("complete" if status["complete"] else "pending/failed"),
                             body, complete=status["complete"])
                store.put(row, f"release-status-{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}.json", canonical(status))
        except Pending as error:
            limit = int(os.environ.get("RELEASE_READY_MAX_AGE_MINUTES", "60"))
            overdue = age_minutes(row["created_at"]) > limit
            report_issue(client, row["tag_name"], f"Release {row['tag_name']}: readiness pending",
                         str(error) + (" (readiness overdue)" if overdue else "")
                         + "\n\nThe scheduled finalizer retries without rebuilding the candidate.\n\n" + run_link())
        except (Invalid, ValueError, KeyError, TypeError):
            failures.append(row["tag_name"])
            report_issue(client, row["tag_name"], f"Release {row['tag_name']}: readiness failed",
                         "Readiness verification failed. No new aliases or consumer delivery authorized.\n\n" + run_link())
    Path(output).write_bytes(canonical(deliveries))
    facts_freshness(client, store, receipt_roles())
    require(not failures, "release finalization failed; inspect release incidents")


def run_link():
    return f"https://github.com/{HUB}/actions/runs/{os.environ.get('GITHUB_RUN_ID', '0')}"


def reconcile(client, store):
    """Replay stable producer events; report stalled tagged publication, never dispatch publish.

    Lightweight hub tags raise: only an annotated tagger date can start the
    publication grace clock. Store, registry and tag metadata errors propagate;
    they never count as absence. Producer version-bump logic is never executed.
    """
    floor = version(Path("VERSION").read_text().strip())
    failures, candidates = [], []
    for component, repo in PRODUCERS.items():
        for row in client.pages(f"repos/{repo}/releases"):
            if row["draft"] or row["prerelease"]:
                continue
            try:
                v = pair.parse(pair.hpo_version(row["tag_name"], to_semver=True) if component == "hpo" else row["tag_name"])
            except ValueError:
                continue  # source bundles and other non-product releases
            if v.prerelease or v.line != "pair" or v < floor or (component == "hpo" and not pair.hpo_pairing(v)):
                continue
            candidates.append((v, component))
    # Reconcile the desired stable version once per source. Replaying older
    # releases after a newer dispatch would manufacture downgrade incidents;
    # the handler still owns lockstep, mismatch and duplicate decisions.
    desired = max((v for v, _ in candidates), default=None)
    if desired is None:
        return
    try:
        client.tag_commit(HUB, "v" + str(desired))
    except Pending:
        pass
    else:
        tag = "v" + str(desired)
        rows = [row for row in store.releases() if row["tag_name"] == tag]
        require(len(rows) <= 1, "ambiguous hub release tag")
        # Do not use candidate_exists here: it treats Pending as missing,
        # whereas even an asset read 404 during reconciliation must fail closed.
        if rows and store.read(rows[0], CANDIDATE) is not None:
            return
        if Registry().digest(str(desired)) is not None:
            return
        # Only a tag with neither candidate nor image needs its tagger clock, so a
        # published release whose hub tag is lightweight is never touched here.
        obj = client.api(f"repos/{HUB}/git/ref/tags/{tag}")["object"]
        require(obj["type"] == "tag", "publication grace requires an annotated hub tag")
        match(COMMIT, obj["sha"])
        annotated = client.api(f"repos/{HUB}/git/tags/{obj['sha']}")
        timestamp = annotated["tagger"]["date"]
        tagged_at = dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        require(tagged_at.tzinfo is not None, "hub tagger date needs a timezone")
        if age_minutes(timestamp) > PUBLISH_START_GRACE_MINUTES:
            report_issue(client, f"publish-start-{tag}", f"Release {tag}: no candidate image yet",
                         f"Hub tag {tag} has no candidate draft and no image after the publication start grace period. "
                         "Its publish.yml run did not start, failed, or is still building.\n\n"
                         f"Manual recovery when no run is active: gh workflow run publish.yml --repo {HUB} --ref main -f tag={tag}\n\n"
                         + run_link())
        # Responsibility stays with publish/finalize. No producer downloads or
        # dispatches for an existing hub tag, including drafts awaiting facts.
        return
    selected = {(v, component) for v, component in candidates if v == desired}
    checks = set(selected)
    if desired >= version(PARITY_CAPABILITY_FROM):
        # A codegen/HPO listing cannot authorize replay around an absent engine
        # listing: the desired capable engine's published prerequisites are a
        # barrier even when only its partners' notifications were discovered.
        # An hpo that goes further alone names the released engine it needs.
        barrier = desired
        if (desired, "hpo") in selected and (desired, "engine") not in selected:
            try:
                barrier = artifacts.hpo_pair(client, desired)
            except (Pending, Invalid, ValueError, KeyError, TypeError):
                report_issue(client, f"producer-hpo-{desired}", f"Producer hpo {desired}: verification failed", run_link())
                raise Invalid("producer reconciliation failed") from None
        checks.add((barrier, "engine"))
    verified = []
    for v, component in sorted(checks, key=lambda item: (item[0], item[1])):
        try:
            producer_preflight(client, component, str(v))
            if (v, component) in selected:
                verified.append((v, component))
        except Pending:
            report_issue(client, f"producer-{component}-{v}", f"Producer {component} {v}: artifacts pending", run_link())
        except (Invalid, ValueError, KeyError, TypeError):
            failures.append(component)
            report_issue(client, f"producer-{component}-{v}", f"Producer {component} {v}: verification failed", run_link())
    # Finish every source/archive refusal before the first replay side effect.
    require(not failures, "producer reconciliation failed")
    for v, component in verified:
        try:
            client.api(f"repos/{HUB}/dispatches", method="POST", data={"event_type": component + "-release",
                "client_payload": {"version": v.pep440 if component == "hpo" else str(v), "prerelease": False,
                                   "run_id": int(os.environ["GITHUB_RUN_ID"])}})
        except Pending:
            report_issue(client, f"producer-{component}-{v}", f"Producer {component} {v}: artifacts pending", run_link())
        except (Invalid, ValueError, KeyError, TypeError):
            failures.append(component)
            report_issue(client, f"producer-{component}-{v}", f"Producer {component} {v}: verification failed", run_link())
    require(not failures, "producer reconciliation failed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("producer")
    p.add_argument("component", choices=PRODUCERS)
    p.add_argument("version")
    p = sub.add_parser("bindings")
    for field in ("release-version", "engine", "codegen", "hub-commit", "output"):
        p.add_argument("--" + field, required=True)
    p.add_argument("--hpo", default="")
    p = sub.add_parser("hpo-pair")
    p.add_argument("version")
    p = sub.add_parser("candidate-exists")
    p.add_argument("tag")
    p = sub.add_parser("publish-policy")
    p.add_argument("--tag", required=True)
    p.add_argument("--recovery", choices=("true", "false"), required=True)
    p = sub.add_parser("candidate")
    for field in ("file", "tag", "notes-file", "source-tag", "source-list", "amd64", "arm64"):
        p.add_argument("--" + field, required=True)
    p = sub.add_parser("finalize")
    p.add_argument("--tag", default="")
    p.add_argument("--output", required=True)
    p = sub.add_parser("release-attempts")
    p.add_argument("--tag", default="")
    sub.add_parser("reconcile")
    p = sub.add_parser("dispatch")
    p.add_argument("--tag", required=True)
    p.add_argument("--consumer", choices=ROLES, required=True)
    p.add_argument("--output", required=True)
    p.add_argument("--attempt", type=int, default=1)
    p = sub.add_parser("redeliver-check")
    p.add_argument("--tag", required=True)
    p.add_argument("--consumer", choices=ROLES, required=True)
    p = sub.add_parser("redeliver")
    p.add_argument("--tag", required=True)
    p.add_argument("--consumer", choices=ROLES, required=True)
    p.add_argument("--output", required=True)
    p = sub.add_parser("alert")
    p.add_argument("--stage", required=True, choices=("publish", "producer", "finalize", "dispatch", "receipt"))
    args = parser.parse_args()
    try:
        if args.cmd == "redeliver-check":
            redelivery_source(args.tag, args.consumer)
            return 0
        client = Client()
        store = Store(client)
        if args.cmd == "producer":
            producer_preflight(client, args.component, args.version)
        elif args.cmd == "bindings":
            Path(args.output).write_bytes(canonical(bindings(client, args.release_version, args.engine,
                                                          args.codegen, args.hpo, args.hub_commit)))
        elif args.cmd == "hpo-pair":
            print("hpo_pair=" + str(artifacts.hpo_pair(client, args.version)))
        elif args.cmd == "candidate-exists":
            print("exists=" + ("true" if candidate_exists(store, args.tag) else "false"))
        elif args.cmd == "publish-policy":
            allowed, newest = publish_policy(store, args.tag, args.recovery == "true")
            print("allowed=" + str(allowed).lower())
            print("latest_ready=" + (str(newest) if newest is not None else ""))
        elif args.cmd == "candidate":
            obj = decode(Path(args.file).read_bytes())
            obj.update(sources={"release_tag": args.source_tag, "list_asset": Path(args.source_list).name,
                                "list_sha256": sha256(Path(args.source_list).read_bytes()),
                                "amd64_sha256": sha256(Path(args.amd64).read_bytes()),
                                "arm64_sha256": sha256(Path(args.arm64).read_bytes())}, run_id=int(os.environ["GITHUB_RUN_ID"]))
            validate_candidate(obj)
            require(args.tag == "v" + obj["release_version"], "candidate tag differs")
            row = store.ensure_candidate_release(args.tag, Path(args.notes_file).read_text())
            store.put(row, CANDIDATE, canonical(obj))
        elif args.cmd == "finalize":
            if args.tag:
                version(args.tag.removeprefix("v"))
            finalize_all(client, store, Registry(), args.tag, args.output)
        elif args.cmd == "release-attempts":
            release_delivery_attempts(client, store, args.tag)
        elif args.cmd == "reconcile":
            reconcile(client, store)
        elif args.cmd == "redeliver":
            # App token: dispatch to one consumer. Hub token: append audit only.
            redeliver(client, Store(Client(token=os.environ["HUB_TOKEN"])),
                      args.tag, args.consumer, args.output)
        elif args.cmd == "dispatch":
            require(1 <= args.attempt <= len(DELIVERY_BACKOFF_MINUTES), "invalid delivery attempt")
            # The App token here is scoped ONLY to the target. Read the public
            # immutable hub via an uncredentialed client/gh environment.
            public = Client(token="")
            row = public.api(f"repos/{HUB}/releases/tags/{args.tag}")
            require(not row["draft"], "cannot dispatch a draft candidate")
            public_store = Store(public)
            require(REJECTED not in public_store.broken(row)
                    and not any(a["name"] == REJECTED for a in row["assets"]), "release rejected")
            half = half_note(public_store, row, args.consumer)
            if half:
                raise refusal(f"{args.tag}: nothing is sent to {args.consumer} again: {half}")
            accepted = public_store.read(row, f"delivery-{args.consumer}.json")
            if accepted is not None:
                Path(args.output).write_bytes(accepted)
                return 0
            exhausted = public_store.read(row, f"delivery-failed-{args.consumer}.json")
            if exhausted is not None:
                # A previously queued job can start after the planner exhausted
                # the bound. Preserve an audit outcome without sending again.
                Path(args.output).write_bytes(canonical({**decode(exhausted), "state": "dispatch_stopped"}))
                return 0
            raw = public.download(f"https://github.com/{HUB}/releases/download/{args.tag}/{ASSET}", {"github.com"})
            event = payload(raw)
            require(args.tag == "v" + event["release_version"], "dispatch release differs")
            # Delivery-only compute records each pair; a newer pair cannot cancel it.
            if args.consumer not in DELIVERY_ONLY:
                require(not release_superseded(event, public.pages(f"repos/{HUB}/releases")),
                        "release superseded before dispatch")
            event_type = EVENT_TYPES[args.consumer]
            client_payload = event
            if event_type == "release-pair":
                candidate_raw = public.download(f"https://github.com/{HUB}/releases/download/{args.tag}/{CANDIDATE}", {"github.com"})
                client_payload = pair_payload(raw, candidate_raw)
            target = os.environ.get("TARGET_REPOSITORY", "")
            match(r"[A-Za-z0-9][A-Za-z0-9_.-]*", target)
            dispatch_time = now()
            client.api(f"repos/pineforge-4pass/{target}/dispatches", method="POST",
                       data={"event_type": event_type, "client_payload": client_payload})
            Path(args.output).write_bytes(canonical({"schema": "pineforge/release-delivery/v1", "event_id": event["event_id"],
                "consumer": args.consumer, "state": "dispatch_accepted", "attempt": args.attempt,
                "run_id": int(os.environ["GITHUB_RUN_ID"]), "timestamp": dispatch_time}))
        else:
            report_issue(client, args.stage + "-failure", "Release chain: " + args.stage + " failed", run_link())
    except Pending as error:
        print("::notice::" + str(error), file=sys.stderr)
        return 3
    except (ConfigurationError, artifacts.PairRefused) as error:
        print("::error::" + str(error), file=sys.stderr)
        return 1
    except (Invalid, ValueError, OSError, KeyError, TypeError, pair.RuleError):
        # No untrusted API bodies, private target names, paths or credentials.
        print("::error::release chain operation failed; inspect the neutral incident and workflow run", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
