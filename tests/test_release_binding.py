#!/usr/bin/env python3
"""Release state-machine and byte-identity regressions, run in CI/cloud only.

The fakes model external storage and registry effects, not readiness decisions.
The actual producer/package validators, finalizer, payload and receipt verifier
run against nonempty fixtures. A missing gate must make a negative control fail.
"""
from __future__ import annotations

import base64
import copy
import datetime as dt
import hashlib
import http.client
import io
import json
import os
import re
import sys
import tarfile
import tempfile
import unittest
import urllib.error
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from itertools import permutations
from pathlib import Path
from unittest.mock import call, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
# These imports use the repository scripts path established above.
import release_artifacts as artifacts  # noqa: E402
import release_contract as contract  # noqa: E402
import release_pair as pair  # noqa: E402
import release_pipeline as pipeline  # noqa: E402
import release_receipts as receipts  # noqa: E402
import release_rollback as rollback  # noqa: E402
import release_sources as sources  # noqa: E402
import consumer_receipt_example as receipt_example  # noqa: E402
from facts_validate import InputError  # noqa: E402
from facts_other_markets import aggregate_facts, legacy_facts  # noqa: E402


def fixture_manifest(v="1.6.0", hpo=None):
    """The manifest of pair v; with hpo, of the later release that hpo and the image make on that pair."""
    obj = contract.decode((ROOT / "tests/fixtures/release-manifest.json").read_bytes())
    release = hpo or v
    obj["release_version"] = release
    if release != "1.6.0":
        obj["hub_commit"] = hashlib.sha1(release.encode()).hexdigest()
    obj["prerelease"] = pair.parse(release).prerelease
    for role, pin in obj["versions"].items():
        own = release if role == "hpo" else v
        pin["version"] = own
        if "tag" in pin:
            pin["tag"] = "v" + (pair.parse(own).pep440 if role == "hpo" else own)
        for key in ("pypi_version", "package_version"):
            if key in pin:
                pin[key] = pair.parse(own).pep440
        if "npm_version" in pin:
            pin["npm_version"] = own
    if not pair.hpo_pairing(pair.parse(release)):
        obj["versions"]["hpo"] = None
    obj["facts"]["release_key"] = v
    return obj


def facts_for(manifest):
    facts = contract.decode((ROOT / "tests/fixtures/repo-descriptions-facts.json").read_bytes())
    entry = copy.deepcopy(facts["releases"][next(iter(facts["releases"]))])
    key = manifest["versions"]["engine"]["version"]
    entry["source"] = f"https://github.com/pineforge-4pass/pineforge-engine/blob/v{key}/README.md#validation-scoreboard"
    for role in ("engine", "codegen"):
        entry["scoreboard"][role + "Commit"] = manifest["versions"][role]["commit"]
        entry["scoreboard"]["provenance"][role + "Commit"] = manifest["versions"][role]["commit"]
    facts["releases"][key] = entry
    return facts


def bootstrap_previous():
    """Independent literal transcription of the reviewed pre-manifest form."""
    return {
        "provenance": "pre-manifest-bootstrap",
        "package": "pineforge-data",
        "version": "0.3.0",
        "source": "fb5cec39b6c6d70af103df0df182d47bb5812191",
        "image_digest": "sha256:b271873d0e91a9eeeb4595daaded9bdfbdbcd3925d3ec1300a833395e2004c86",
        "deployment_id_sha256": "12ffb9b3d3cd270604b06f558ae73a9eb0ca1e2f82a84d45728232091d3e3307",
        "distributions": {
            "pineforge_data-0.3.0-py3-none-any.whl": "609b3e9976ae55fc290c725731cf1dd0266c9b3eb6f3353122c8bcdc05e497bc",
            "pineforge_data-0.3.0.tar.gz": "f29a2bd50f70ff46ebdf31f987260dec3123600ab5bf493741bbbd4e21aaacdc",
        },
    }


def candidate(manifest):
    pins = copy.deepcopy(manifest["versions"])
    for name in ("npm_version", "npm_integrity"):
        pins["codegen"].pop(name)
    return {"schema": "pineforge/release-candidate/v1", "release_version": manifest["release_version"],
            "hub_commit": manifest["hub_commit"], "versions": pins,
            "inventories": {"codegen": {"pineforge_codegen/__init__.py": "0" * 64}},
            "image": manifest["image"], "run_id": manifest["run_id"],
            "verification": {arch: {"backtest_sha256": "8" * 64, "trades": 3,
                                   **({"hpo_trials": 9, "hpo_sha256": "9" * 64} if pins["hpo"] else {})}
                             for arch in ("amd64", "arm64")},
            "sources": {"release_tag": "v1.4.0", "list_asset": "set-02.SOURCES.list",
                        "list_sha256": "a" * 64, "amd64_sha256": "b" * 64, "arm64_sha256": "c" * 64}}


def expected_pair_payload(manifest_raw, candidate_raw):
    """Independent P04/P05 mapping; no production payload/hash helpers."""
    manifest, built = json.loads(manifest_raw), json.loads(candidate_raw)
    base = ("https://github.com/pineforge-4pass/pineforge-release/releases/download/v"
            + manifest["release_version"] + "/")
    return {
        "pair_id": manifest["release_version"],
        "engine_tag": manifest["versions"]["engine"]["tag"],
        "codegen_tag": "v" + manifest["versions"]["codegen"]["version"],
        "hpo_tag": manifest["versions"]["hpo"]["tag"] if manifest["versions"]["hpo"] else None,
        "receipt_url": base + "release-manifest.json",
        "receipt_sha256": hashlib.sha256(manifest_raw).hexdigest(),
        "source_sets": [built["sources"]],
        "build": {
            "prerelease": manifest["prerelease"], "hub_commit": manifest["hub_commit"],
            "run_id": manifest["run_id"],
            "image": {key: manifest["image"][key]
                      for key in ("repository", "digest", "amd64_digest", "arm64_digest")},
            "candidate_url": base + "release-candidate.json",
            "candidate_sha256": hashlib.sha256(candidate_raw).hexdigest(),
        },
    }


class MemoryStore:
    def __init__(self, *manifests):
        self.rows, self.assets, self.operations = {}, {}, []
        # Model the hub API independently of the production acceptance checker.
        self.client = self
        self.workflow_runs, self.run_reads = {}, []
        for obj in manifests:
            tag = "v" + obj["release_version"]
            self.rows[tag] = {"id": len(self.rows) + 1, "tag_name": tag, "draft": True,
                              "created_at": "2026-10-16T00:00:00Z", "assets": []}
            self.put(self.rows[tag], pipeline.CANDIDATE, contract.canonical(candidate(obj)))
        self.operations.clear()

    def get(self, tag):
        return pipeline.Store(self).get(tag)

    def broken(self, row):
        return {}  # no upload breaks off here; tests/test_release_half_upload.py has them

    def pages(self, route):
        for row in self.rows.values():
            if route == f"repos/{contract.HUB}/releases/{row['id']}/assets":
                return copy.deepcopy(row["assets"])
        if route != f"repos/{contract.HUB}/releases":
            raise AssertionError("unmodeled paginated hub route " + route)
        return self.releases()

    def api(self, route, *, method="GET", data=None):
        run_prefix = f"repos/{contract.HUB}/actions/runs/"
        if route.startswith(run_prefix):
            if method != "GET" or data is not None:
                raise AssertionError("workflow confirmation must be read-only")
            self.run_reads.append(route)
            run = self.workflow_runs.get(int(route.removeprefix(run_prefix)))
            if run is None:
                # Client.request maps GitHub's HTTP 404 to Pending.
                raise contract.Pending("published artifact unavailable")
            if isinstance(run, Exception):
                raise run
            return copy.deepcopy(run)
        prefix = f"repos/{contract.HUB}/releases"
        if route == prefix and method == "POST":
            row = {**data, "id": len(self.rows) + 1, "assets": [], "created_at": "2026-10-16T00:00:00Z"}
            self.rows[row["tag_name"]] = row
            self.operations.append(("create", row["tag_name"]))
            return row
        if route.startswith(prefix + "/tags/"):
            row = self.rows.get(route.removeprefix(prefix + "/tags/"))
            # Match GitHub: a draft exists in releases(), but not releases/tags.
            if row is None or row["draft"]:
                raise contract.Pending("published release unavailable")
            return row
        if route.startswith(prefix + "/"):
            return next(row for row in self.rows.values() if str(row["id"]) == route.removeprefix(prefix + "/"))
        raise AssertionError("unmodeled hub route " + route)

    def request(self, url, **kwargs):
        prefix = f"https://api.github.com/repos/{contract.HUB}/releases/assets/"
        if url.startswith(prefix):
            asset_id = int(url.removeprefix(prefix))
            for row in self.rows.values():
                for asset in row["assets"]:
                    if asset["id"] == asset_id:
                        return self.read(row, asset["name"])
        raise AssertionError("unmodeled hub asset request " + url)

    def facts(self):
        return pipeline.Store(self).facts()

    def releases(self):
        return list(self.rows.values())

    def read(self, row, name):
        return self.assets.get((row["tag_name"], name))

    def put(self, row, name, raw):
        key = row["tag_name"], name
        if key in self.assets:
            contract.require(self.assets[key] == raw, "immutable asset changed")
        else:
            self.assets[key] = raw
            row["assets"].append({"name": name, "id": len(self.assets), "state": "uploaded",
                                  "digest": "sha256:" + contract.sha256(raw)})
            self.operations.append(("asset", name))

    def publish(self, row, latest):
        row["draft"] = False
        self.operations.append(("publish", row["tag_name"], latest))


class MemoryRegistry:
    def __init__(self):
        self.tags = {"latest": "sha256:" + "0" * 64, "1.6": "sha256:" + "0" * 64}
        self.operations = []

    def digest(self, tag):
        return self.tags.get(tag)

    def point(self, tag, digest, fixed=False):
        if fixed:
            contract.require(self.tags.get(tag, digest) == digest, "fixed image changed")
        self.tags[tag] = digest
        self.operations.append((tag, digest, fixed))


class FinalizeClient:
    def __init__(self, *manifests):
        self.manifests = {"v" + m["release_version"]: m for m in manifests}
        self.facts = facts_for(manifests[0])
        for m in manifests[1:]:
            self.facts["releases"].update(facts_for(m)["releases"])

    def tag_commit(self, repo, tag):
        contract.require(repo == contract.HUB, "unexpected repository")
        return self.manifests[tag]["hub_commit"]

    def api(self, route, **kwargs):
        if route == f"repos/{contract.HUB}/git/ref/heads/main":
            return {"object": {"sha": "e" * 40}}
        if route == f"repos/{contract.HUB}/commits?path=facts/facts.json&sha=main&per_page=1":
            return [{"sha": "e" * 40, "commit": {"committer": {"date": "2026-10-16T00:00:00Z"}}}]
        raise AssertionError("unmodeled API request " + route)

    def file(self, repo, commit, path):
        if (repo, commit, path) == (contract.HUB, "e" * 40, "facts/facts.json"):
            return contract.canonical(self.facts)
        raise AssertionError("unmodeled immutable source request")


class ManifestTests(unittest.TestCase):
    def test_section_32_exact_fields_types_and_non_circular_identity(self):
        raw = (ROOT / "tests/fixtures/release-manifest.json").read_bytes()
        event = contract.payload(raw)
        self.assertEqual(len(event), 10)
        self.assertEqual(event["event_id"], "sha256:" + hashlib.sha256(raw).hexdigest())
        self.assertEqual(event["manifest"], {"asset": "release-manifest.json", "sha256": hashlib.sha256(raw).hexdigest()})
        self.assertNotIn("manifest", contract.decode(raw))
        self.assertNotIn("event_id", contract.decode(raw))
        self.assertIs(type(event["prerelease"]), bool)
        self.assertIs(type(event["run_id"]), int)
        contract.validate_payload(event, raw)

    def test_image_repository_accepts_exact_old_and_new_organization_paths(self):
        for organization, repository in (
                ("old", "ghcr.io/pineforge-4pass/pineforge-release"),
                ("new", "ghcr.io/tunaxis/pineforge-release")):
            with self.subTest(organization=organization):
                obj = fixture_manifest()
                obj["image"]["repository"] = repository
                raw = contract.canonical(obj)
                event = contract.payload(raw)
                self.assertEqual(event["image"]["repository"], repository)
                contract.validate_payload(event, raw)

    def test_image_repository_rejects_other_paths_and_wrong_types(self):
        for case, repository in (
                ("third_organization", "ghcr.io/other/pineforge-release"),
                ("old_organization_other_repository", "ghcr.io/pineforge-4pass/other"),
                ("new_organization_other_repository", "ghcr.io/tunaxis/other"),
                ("empty", ""),
                ("different_case", "GHCR.IO/tunaxis/pineforge-release"),
                ("trailing_slash", "ghcr.io/tunaxis/pineforge-release/"),
                ("null", None),
                ("list", ["ghcr.io/tunaxis/pineforge-release"]),
                ("object", {"repository": "ghcr.io/tunaxis/pineforge-release"}),
                ("integer", 1)):
            with self.subTest(case=case, repository=repository):
                obj = fixture_manifest()
                obj["image"]["repository"] = repository
                with self.assertRaisesRegex(contract.Invalid, "^unexpected image repository$"):
                    contract.payload(contract.canonical(obj))

    def test_producer_image_stays_on_old_organization_path(self):
        self.assertEqual(contract.IMAGE, "ghcr.io/pineforge-4pass/pineforge-release")

    def test_red_old_version_only_payload_cannot_authorize_a_consumer(self):
        raw = (ROOT / "tests/fixtures/release-manifest.json").read_bytes()
        with self.assertRaises(contract.Invalid):
            contract.validate_payload({"release_version": "1.6.0", "prerelease": False, "run_id": 123456}, raw)

    def test_reject_corrupt_identity_contradictory_channel_and_wrong_types(self):
        for path, value in ((["prerelease"], "false"), (["prerelease"], True), (["run_id"], True),
                            (["hub_commit"], "main"), (["image", "repository"], "ghcr.io/other/release"),
                            (["facts", "path"], "other.json"), (["versions", "hpo", "package_version"], "1.6.0rc1")):
            with self.subTest(path=path):
                obj = fixture_manifest()
                target = obj
                for name in path[:-1]:
                    target = target[name]
                target[path[-1]] = value
                with self.assertRaises((ValueError, contract.Invalid)):
                    contract.payload(contract.canonical(obj))

    def test_hpo_cutoff_and_pep440_are_shared_with_pairing(self):
        for v in ("1.5.9", "1.6.0-rc.0", "1.6.0-rc.1", "1.6.0"):
            event = contract.payload(contract.canonical(fixture_manifest(v)))
            if pair.hpo_pairing(pair.parse(v)):
                self.assertEqual(event["versions"]["hpo"]["package_version"], pair.parse(v).pep440)
            else:
                self.assertIsNone(event["versions"]["hpo"])

    def test_bytes_are_not_reserialized_on_replay(self):
        raw = (ROOT / "tests/fixtures/release-manifest.json").read_bytes()
        with self.assertRaises(contract.Invalid):
            contract.payload(json.dumps(contract.decode(raw), indent=2).encode())
        with self.assertRaises(contract.Invalid):
            contract.decode(b'{"run_id":1,"run_id":2}')


class PairPayloadTests(unittest.TestCase):
    def test_event_types_cover_all_roles_and_preserve_legacy_events(self):
        legacy = {"offline", "hosted", "application", "web", "data", "license"}
        self.assertEqual(set(contract.ROLES), legacy | {"compute"})
        self.assertEqual(set(contract.EVENT_TYPES), set(contract.ROLES))
        self.assertEqual(contract.EVENT_TYPES,
                         {**dict.fromkeys(legacy, "pineforge-release"),
                          "compute": "release-pair"})
        self.assertEqual(contract.DELIVERY_ONLY, ("compute",))
        self.assertEqual(set(contract.RECEIPT_ROLES), set(contract.ROLES) - {"compute"})

    def test_payload_matches_fixture_bytes_and_independent_p04_mapping(self):
        raw = (ROOT / "tests/fixtures/release-manifest.json").read_bytes()
        ready = json.loads((ROOT / "tests/fixtures/release-ready.json").read_bytes())
        candidate_raw = contract.canonical(candidate(json.loads(raw)))
        expected = expected_pair_payload(raw, candidate_raw)
        actual = contract.pair_payload(raw, candidate_raw)
        self.assertEqual(set(actual), {"pair_id", "engine_tag", "codegen_tag", "hpo_tag",
                                      "receipt_url", "receipt_sha256", "source_sets", "build"})
        self.assertEqual(actual, expected)
        self.assertEqual(actual["receipt_sha256"], ready["manifest"]["sha256"])
        self.assertEqual(actual["pair_id"], ready["release_version"])
        self.assertEqual(actual["build"]["image"], ready["image"])
        self.assertNotIn("npm_version", json.loads(candidate_raw)["versions"]["codegen"])
        self.assertEqual(set(actual["build"]), {"prerelease", "hub_commit", "run_id", "image",
                                              "candidate_url", "candidate_sha256"})

    def test_v1_6_3_pair_dispatch_body_matches_pinned_jq_bytes(self):
        """Mutation: drop pair_payload's codegen tag prefix or change canonical wire bytes."""
        fixture = ROOT / "tests/fixtures/release-pair-v1.6.3"
        manifest_raw = (fixture / "release-manifest.json").read_bytes()
        candidate_raw = (fixture / "release-candidate.json").read_bytes()
        body = contract.canonical({
            "event_type": "release-pair",
            "client_payload": contract.pair_payload(manifest_raw, candidate_raw),
        })
        self.assertEqual(body, (fixture / "dispatch-body-pair-v1.6.3.json").read_bytes())

    def test_noncanonical_npm_integrity_is_rejected_before_dispatch(self):
        manifest = fixture_manifest()
        manifest["versions"]["codegen"]["npm_integrity"] = (
            "sha512-o1hmSb6FwjkF8lIwLhENJV+YPbYqSwG1KPvHyViPj5Yan3aHoNRC"
            "pM5uINaYbjZKjGS95VDClmASOUSD6ZktVx==")
        raw = contract.canonical(manifest)
        candidate_raw = contract.canonical(candidate(manifest))
        for entry_point, args in ((contract.payload, (raw,)),
                                  (contract.pair_payload, (raw, candidate_raw))):
            with self.subTest(entry_point=entry_point.__name__):
                with self.assertRaisesRegex(contract.Invalid, "^invalid npm integrity$"):
                    entry_point(*args)

    def test_canonical_npm_integrity_is_preserved_by_dispatch_payloads(self):
        manifest = fixture_manifest()
        integrity = (
            "sha512-o1hmSb6FwjkF8lIwLhENJV+YPbYqSwG1KPvHyViPj5Yan3aHoNRC"
            "pM5uINaYbjZKjGS95VDClmASOUSD6ZktVw==")
        manifest["versions"]["codegen"]["npm_integrity"] = integrity
        raw = contract.canonical(manifest)
        candidate_raw = contract.canonical(candidate(manifest))
        event = contract.payload(raw)
        self.assertEqual(event["versions"]["codegen"]["npm_integrity"], integrity)
        self.assertEqual(event["event_id"], "sha256:" + hashlib.sha256(raw).hexdigest())
        contract.validate_payload(event, raw)
        self.assertEqual(contract.pair_payload(raw, candidate_raw),
                         expected_pair_payload(raw, candidate_raw))

    def test_pair_payload_preserves_cutoff_and_prerelease_tag_spellings(self):
        for release in ("1.5.9", "1.6.0-rc.0", "1.6.0-rc.1", "1.6.0"):
            with self.subTest(release=release):
                manifest = fixture_manifest(release)
                raw, candidate_raw = contract.canonical(manifest), contract.canonical(candidate(manifest))
                actual = contract.pair_payload(raw, candidate_raw)
                self.assertEqual(actual, expected_pair_payload(raw, candidate_raw))
                self.assertEqual(actual["build"]["prerelease"], manifest["prerelease"])
                self.assertEqual(actual["hpo_tag"],
                                 manifest["versions"]["hpo"]["tag"] if manifest["versions"]["hpo"] else None)

    def test_pair_payload_hashes_untouched_candidate_bytes(self):
        raw = (ROOT / "tests/fixtures/release-manifest.json").read_bytes()
        built = candidate(json.loads(raw))
        candidate_raw = (json.dumps(built, indent=2) + "\n").encode()
        actual = contract.pair_payload(raw, candidate_raw)
        self.assertEqual(actual, expected_pair_payload(raw, candidate_raw))
        self.assertNotEqual(actual["build"]["candidate_sha256"],
                            hashlib.sha256(contract.canonical(built)).hexdigest())
        self.assertEqual(actual["receipt_sha256"], hashlib.sha256(raw).hexdigest())

    def test_pair_payload_uses_the_producer_source_tag_rule(self):
        manifest = fixture_manifest()
        raw = contract.canonical(manifest)
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / "SOURCE-SETS.tsv"
            for tag in ("v1.4.0-preview.1", "v1.4.0-nightly-2026.10", "v01.04.00", "v1.4.0-preview/1"):
                built = candidate(manifest)
                built["sources"]["release_tag"] = tag
                registry.write_text(
                    sources.REGISTRY_HEADER + "\n"
                    + f"{'a' * 64}\t{tag}\t84\t{'b' * 64}\tset-02.SOURCES.list\n",
                    encoding="utf-8")
                with self.subTest(tag=tag):
                    if tag == "v1.4.0-preview/1":
                        with self.assertRaisesRegex(sources.SourcesError, "release tag must be a v-prefixed version"):
                            sources.registry_set(registry, "a" * 64)
                        with self.assertRaisesRegex(contract.Invalid, "^malformed identity$"):
                            contract.pair_payload(raw, contract.canonical(built))
                    else:
                        produced = sources.registry_set(registry, "a" * 64)
                        self.assertEqual(produced.release_tag, tag)
                        candidate_raw = contract.canonical(built)
                        actual = contract.pair_payload(raw, candidate_raw)
                        self.assertEqual(actual, expected_pair_payload(raw, candidate_raw))
                        self.assertEqual(actual["source_sets"][0]["release_tag"], produced.release_tag)

    def test_pair_payload_refuses_image_hub_commit_and_producer_mismatches(self):
        manifest = fixture_manifest()
        raw = contract.canonical(manifest)
        changes = (
            (("image", "digest"), "sha256:" + "f" * 64, "manifest does not bind this candidate"),
            (("hub_commit",), "f" * 40, "manifest does not bind this candidate"),
            *((("versions", role, "commit"), "f" * 40,
               "manifest producer identity differs from candidate") for role in ("engine", "codegen", "hpo")),
        )
        for path, value, message in changes:
            built = copy.deepcopy(candidate(manifest))
            target = built
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            with self.subTest(path=path), self.assertRaisesRegex(contract.Invalid, "^" + message + "$"):
                contract.pair_payload(raw, contract.canonical(built))

    def test_pair_payload_refuses_a_different_release_or_build_run(self):
        manifest = fixture_manifest()
        for built in (candidate(fixture_manifest("1.6.1")), {**candidate(manifest), "run_id": manifest["run_id"] + 1}):
            with self.subTest(release=built["release_version"], run=built["run_id"]), \
                    self.assertRaisesRegex(contract.Invalid, "^manifest does not bind this candidate$"):
                contract.pair_payload(contract.canonical(manifest), contract.canonical(built))

    def test_pair_payload_refuses_private_identifiers_and_extra_fields(self):
        changes = (
            ("manifest", ("image", "repository"), "ghcr.io/private-project/private-image", "unexpected image repository"),
            ("manifest", ("hub_commit",), "projects/private-project", "malformed identity"),
            ("candidate", ("sources", "release_tag"), "private-workload", "malformed identity"),
            ("candidate", ("sources", "list_asset"), "gs://private-project/SOURCES.list", "malformed identity"),
            ("candidate", ("sources", "project"), "private-project", "unexpected object fields"),
        )
        for source, path, value, message in changes:
            manifest = fixture_manifest()
            built = copy.deepcopy(candidate(manifest))
            target = manifest if source == "manifest" else built
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            with self.subTest(source=source, path=path), self.assertRaisesRegex(contract.Invalid, "^" + message + "$"):
                contract.pair_payload(contract.canonical(manifest), contract.canonical(built))

    def test_pair_payload_keeps_candidate_smoke_and_source_digest_gates(self):
        manifest = fixture_manifest()
        for path, value in ((("verification", "arm64", "trades"), 0),
                            (("verification", "amd64", "hpo_trials"), 8),
                            (("sources", "amd64_sha256"), "private-project")):
            built = copy.deepcopy(candidate(manifest))
            target = built
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            with self.subTest(path=path), self.assertRaises(contract.Invalid):
                contract.pair_payload(contract.canonical(manifest), contract.canonical(built))

    def test_pair_payload_refuses_noncanonical_manifest_bytes(self):
        manifest = fixture_manifest()
        raw = (json.dumps(manifest, indent=2) + "\n").encode()
        with self.assertRaisesRegex(contract.Invalid, "^noncanonical manifest bytes$"):
            contract.pair_payload(raw, contract.canonical(candidate(manifest)))


class FinalizerTests(unittest.TestCase):
    def setUp(self):
        self.m = fixture_manifest()
        self.client = FinalizeClient(self.m)
        self.store = MemoryStore(self.m)
        self.registry = MemoryRegistry()
        self.row = self.store.get("v1.6.0")
        # Only npm transport is substituted; manifest/facts/candidate rules run.
        self.npm = patch.object(pipeline, "npm", side_effect=lambda c, pin, inventory: {
            **pin, "npm_version": pin["version"], "npm_integrity": self.m["versions"]["codegen"]["npm_integrity"]})
        self.npm.start()
        self.addCleanup(self.npm.stop)

    def finish(self):
        return pipeline.finalize(self.client, self.store, self.registry, self.row)

    def exclude(self, enabled):
        selected = set(enabled.split(",")) if enabled else set()
        return ",".join(role for role in contract.ROLES if role not in selected)

    def plan(self, release="1.6.0", *, enabled="compute", first="1.6.0"):
        from parity_bundle import PARITY_CAPABILITY_FROM

        manifest = fixture_manifest(release)
        capable = pair.parse(release) >= pair.parse(PARITY_CAPABILITY_FROM)
        if capable:
            # Use actual fixture byte hashes so parity validation does not mask
            # the independent compute first-pair comparison under test.
            from test_parity_source_proof import write_bundle
            from test_release_parity_wire import finalization_case, fixture_identity

            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary) / "parity"
                write_bundle(root, descriptor_commit=manifest["versions"]["engine"]["commit"])
                identity, inventory = fixture_identity(root)
            manifest["versions"]["engine"]["parity"] = copy.deepcopy(identity)
            built = candidate(manifest)
            built["inventories"]["parity"] = copy.deepcopy(inventory)
            for arch, record in built["verification"].items():
                record["parity"] = {
                    "image_digest": built["image"][arch + "_digest"],
                    "identity": copy.deepcopy(identity), "inventory": copy.deepcopy(inventory),
                }
            client, store, registry, row = finalization_case(manifest, built)
        else:
            client, store, registry = FinalizeClient(manifest), MemoryStore(manifest), MemoryRegistry()
            row = store.get("v" + release)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "RELEASE_READY_CONSUMERS": enabled, "RELEASE_READY_EXCLUDE": self.exclude(enabled),
                "RELEASE_COMPUTE_FIRST_PAIR": first,
                "GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1",
                "FACTS_WEB_DISPATCH_ENABLED": "false", "FACTS_LICENSE_DISPATCH_ENABLED": "false"}), \
                patch.object(pipeline, "age_minutes", return_value=0), patch.object(pipeline, "report_issue"):
            output = Path(tmp) / "deliveries.json"
            pipeline.finalize_all(client, store, registry, row["tag_name"], output)
            deliveries = json.loads(output.read_bytes())
        status = json.loads(store.read(row, "release-status-100-1.json"))
        if capable:
            self.assertEqual(json.loads(store.read(row, contract.ASSET))["versions"]["engine"]["parity"],
                             identity)
            self.assertEqual(json.loads(store.read(row, contract.CANDIDATE))["inventories"]["parity"],
                             inventory)
        return deliveries, status, store

    def test_draft_is_invisible_by_tag_but_found_by_real_store_and_candidate_probe(self):
        with self.assertRaises(contract.Pending):
            self.store.api(f"repos/{contract.HUB}/releases/tags/v1.6.0")
        store = pipeline.Store(self.store)
        self.assertTrue(store.get("v1.6.0")["draft"])
        self.assertTrue(pipeline.candidate_exists(store, "v1.6.0"))
        self.assertFalse(pipeline.candidate_exists(store, "v1.6.1"))
        event = pipeline.finalize(self.client, self.store, self.registry, store.get("v1.6.0"))
        self.assertEqual(event["release_version"], "1.6.0")

    def test_existing_draft_never_creates_a_second_candidate_or_requests_a_rebuild(self):
        store = pipeline.Store(self.store)
        for _ in range(2):
            row = store.ensure_candidate_release("v1.6.0", "replay")
            self.assertEqual(row["id"], self.row["id"])
            decision, _ = pair.decide("hpo", "1.6.0", "false", "1.6.0", "1.6.0", "1.6.0",
                                      True, False, False, prev_hpo="1.6.0", candidate_exists=pipeline.candidate_exists(store, "v1.6.0"))
            self.assertEqual(decision["mode"], "noop")
        self.assertEqual(len(store.releases()), 1)
        self.assertNotIn("create", [op[0] for op in self.store.operations])

    def test_missing_npm_and_missing_facts_leave_all_aliases_and_release_unpublished(self):
        for missing in ("npm", "facts"):
            with self.subTest(missing=missing):
                if missing == "npm":
                    context = patch.object(pipeline, "npm", side_effect=contract.Pending("npm missing"))
                else:
                    self.client.facts["releases"].pop("1.6.0")
                    context = patch.object(self.client, "file", return_value=contract.canonical(self.client.facts))
                with context, self.assertRaises(contract.Pending):
                    self.finish()
                self.assertEqual(self.registry.operations, [])
                self.assertIsNone(self.store.read(self.row, contract.ASSET))
                self.assertTrue(self.row["draft"])

    def test_facts_bind_release_evidence_not_active_scoreboard(self):
        event = self.finish()
        self.assertEqual(event["facts"]["sha256"], contract.sha256(contract.canonical(self.client.facts)))
        self.assertNotEqual(self.client.facts["scoreboard"]["engineCommit"], self.m["versions"]["engine"]["commit"])
        self.assertFalse(self.row["draft"])
        self.assertEqual(self.registry.tags["latest"], self.m["image"]["digest"])

    def test_wrong_facts_source_and_failed_architecture_verification_are_red(self):
        self.client.facts["releases"]["1.6.0"]["scoreboard"]["engineCommit"] = "f" * 40
        with self.assertRaises(ValueError):
            self.finish()
        self.assertEqual(self.registry.operations, [])
        self.client = FinalizeClient(self.m)
        obj = candidate(self.m)
        obj["verification"]["arm64"]["trades"] = 0
        self.store.assets[("v1.6.0", pipeline.CANDIDATE)] = contract.canonical(obj)
        with self.assertRaises(contract.Invalid):
            self.finish()
        self.assertEqual(self.registry.operations, [])

    def test_duplicate_replay_keeps_manifest_bytes_event_and_original_run_id(self):
        first = self.finish()
        original = self.store.read(self.row, contract.ASSET)
        with patch.object(pipeline, "npm", side_effect=AssertionError("must not re-resolve packages")), \
                patch.object(self.client, "file", side_effect=AssertionError("must not bind newer facts")):
            second = self.finish()
        self.assertEqual(original, self.store.read(self.row, contract.ASSET))
        self.assertEqual(first, second)

    def test_older_completion_and_its_receipt_cannot_move_newer_alias_or_consumer(self):
        newer = fixture_manifest("1.6.1")
        newer["image"]["digest"] = "sha256:" + "a" * 64
        self.client = FinalizeClient(self.m, newer)
        self.store = MemoryStore(self.m, newer)
        pipeline.finalize(self.client, self.store, self.registry, self.store.get("v1.6.1"))
        old = self.finish()
        self.assertEqual(self.registry.tags["latest"], newer["image"]["digest"])
        status = pipeline.aggregate(self.store, self.row, old, enabled=contract.ROLES, newest=pair.parse("1.6.1"))
        self.assertEqual(status["consumers"],
                         {**dict.fromkeys(contract.RECEIPT_ROLES, "superseded"), "compute": "pending"})
        self.assertFalse(status["complete"])

    def test_dispatch_and_missing_receipt_never_mean_verified(self):
        event = self.finish()
        self.store.put(self.row, "delivery-offline-42-1.json", contract.canonical({"state": "dispatch_accepted"}))
        status = pipeline.aggregate(self.store, self.row, event, enabled=contract.ROLES)
        self.assertEqual(set(status["consumers"].values()), {"pending"})
        self.assertEqual(set(status["consumers"]), set(contract.ROLES))
        self.assertEqual(status["consumers"]["compute"], "pending")
        self.assertFalse(status["complete"])

    def test_prerelease_never_moves_latest_and_has_explicit_policy_inventory(self):
        m = fixture_manifest("1.6.0-rc.1")
        self.client, self.store = FinalizeClient(m), MemoryStore(m)
        self.client.facts["releases"].pop("1.6.0-rc.1")
        event = pipeline.finalize(self.client, self.store, self.registry, self.store.get("v1.6.0-rc.1"))
        self.assertEqual(self.registry.tags["latest"], "sha256:" + "0" * 64)
        status = pipeline.aggregate(self.store, self.store.get("v1.6.0-rc.1"), event, enabled=contract.ROLES)
        self.assertEqual(status["consumers"]["application"], "skipped_by_policy")
        self.assertEqual(status["consumers"]["offline"], "pending")
        self.assertEqual(status["consumers"]["compute"], "pending")
        facts = contract.canonical(self.client.facts)
        self.assertEqual(contract.retain_facts(event, facts, facts), event["facts"]["sha256"])
        with self.assertRaises(contract.Invalid):
            contract.retain_facts(event, facts, facts + b"\n")

    def test_aggregate_ignores_disabled_roles_for_completion_and_overdue_inventory(self):
        event = self.finish()
        empty = pipeline.aggregate(self.store, self.row, event)
        self.assertEqual(empty["consumers"], {})
        self.assertTrue(empty["complete"])
        status = pipeline.aggregate(self.store, self.row, event, enabled=("offline",))
        self.assertEqual(status["consumers"], {"offline": "pending"})

    def test_compute_delivery_completes_a_release_with_only_compute_pending(self):
        event = self.finish()
        for role in contract.RECEIPT_ROLES:
            self.store.put(self.row, f"consumer-{role}-1-1.json", contract.canonical({
                "event_id": event["event_id"], "consumer": role, "attempt": 1, "sequence": 1, "state": "verified"}))
        pending = pipeline.aggregate(self.store, self.row, event, enabled=contract.ROLES)
        self.assertEqual(pending["consumers"],
                         {**dict.fromkeys(contract.RECEIPT_ROLES, "verified"), "compute": "pending"})
        self.assertFalse(pending["complete"])
        self.store.put(self.row, "delivery-compute.json", contract.canonical({
            "event_id": event["event_id"], "consumer": "compute", "state": "dispatch_accepted"}))
        delivered = pipeline.aggregate(self.store, self.row, event, enabled=contract.ROLES)
        self.assertEqual(delivered["consumers"],
                         {**dict.fromkeys(contract.RECEIPT_ROLES, "verified"), "compute": "delivered"})
        self.assertTrue(delivered["complete"])

    def test_compute_delivery_refuses_malformed_or_nonobject_acceptance(self):
        """Mutation: restore aggregate's asset-presence-only delivery check."""
        event = contract.payload(contract.canonical(self.m))
        for raw, message in (
                (b"", "invalid JSON"),
                (b"{", "invalid JSON"),
                (b"\xff", "invalid JSON"),
                (b"null", "accepted delivery identity differs"),
                (b"[]", "accepted delivery identity differs"),
                (b'"dispatch_accepted"', "accepted delivery identity differs"),
                (b"{}", "accepted delivery identity differs")):
            with self.subTest(raw=raw):
                store = MemoryStore(self.m)
                row = store.get("v1.6.0")
                store.put(row, "delivery-compute.json", raw)
                before = copy.deepcopy(store.assets)
                with self.assertRaisesRegex(contract.Invalid, "^" + message + "$"):
                    pipeline.aggregate(store, row, event, enabled=("compute",))
                self.assertEqual(store.assets, before)

    def test_compute_delivery_refuses_wrong_event_consumer_or_verdict(self):
        """Mutations: omit each of the three acceptance identity checks."""
        event = contract.payload(contract.canonical(self.m))
        accepted = {"event_id": event["event_id"], "consumer": "compute", "state": "dispatch_accepted"}
        cases = (
            # Exact reader input, followed by independent mutations of each field.
            {"consumer": "offline", "state": "failed", "event_id": "sha256:" + "0" * 64},
            {**accepted, "event_id": "sha256:" + "0" * 64},
            {**accepted, "consumer": "offline"},
            {**accepted, "state": "failed"},
        )
        for obj in cases:
            with self.subTest(evidence=obj):
                store = MemoryStore(self.m)
                row = store.get("v1.6.0")
                store.put(row, "delivery-compute.json", contract.canonical(obj))
                with self.assertRaisesRegex(contract.Invalid, "^accepted delivery identity differs$"):
                    pipeline.aggregate(store, row, event, enabled=("compute",))

    def test_compute_manual_acceptance_requires_valid_matching_audit_history(self):
        """Mutation: count redelivery asset names without validating their bytes."""
        event = contract.payload(contract.canonical(self.m))
        audit = {"schema": "pineforge/release-redelivery/v1", "event_id": event["event_id"],
                 "consumer": "compute", "attempt": 1, "state": "dispatch_accepted",
                 "run_id": 900, "timestamp": "2026-10-23T00:00:00Z", "actor": "release-operator"}
        name = "delivery-redelivered-compute-1.json"
        cases = (
            (name, b"", "invalid JSON"),
            (name, contract.canonical({**audit, "event_id": "sha256:" + "0" * 64}),
             "accepted delivery identity differs"),
            (name, contract.canonical({**audit, "consumer": "offline"}), "accepted delivery identity differs"),
            (name, contract.canonical({**audit, "state": "failed"}), "accepted delivery identity differs"),
            (name, contract.canonical({**audit, "schema": "pineforge/release-delivery/v1"}),
             "redelivery history identity differs"),
            (name, contract.canonical({**audit, "extra": "not-audit-evidence"}), "unexpected object fields"),
            (name, contract.canonical({**audit, "attempt": 0}), "expected positive integer"),
            (name, contract.canonical({**audit, "attempt": True}), "expected positive integer"),
            (name, contract.canonical({**audit, "run_id": 0}), "expected positive integer"),
            (name, contract.canonical({**audit, "actor": "not/a/login"}), "malformed identity"),
            (name, contract.canonical({**audit, "timestamp": "not-a-timestamp"}), "malformed identity"),
            (name, contract.canonical(audit) + b" ", "redelivery history asset differs"),
            ("delivery-redelivered-compute-2.json", contract.canonical(audit), "redelivery history asset differs"),
            ("delivery-redelivered-compute-2.json", contract.canonical({**audit, "attempt": 2}),
             "invalid redelivery attempt history"),
        )
        for asset, raw, message in cases:
            with self.subTest(asset=asset, raw=raw):
                store = MemoryStore(self.m)
                row = store.get("v1.6.0")
                store.put(row, asset, raw)
                with self.assertRaisesRegex(contract.Invalid, "^" + message + "$"):
                    pipeline.aggregate(store, row, event, enabled=("compute",))
        # Asset upload order does not change a valid, contiguous repair history.
        store = MemoryStore(self.m)
        row = store.get("v1.6.0")
        store.workflow_runs[900] = {
            "id": 900, "path": ".github/workflows/release-redeliver.yml",
            "head_branch": "main", "status": "completed", "conclusion": "success"}
        for attempt in (2, 1):
            store.put(row, f"delivery-redelivered-compute-{attempt}.json",
                      contract.canonical({**audit, "schema": "pineforge/release-redelivery/v2",
                                          "attempt": attempt, "dispatch_status": 204}))
        status = pipeline.aggregate(store, row, event, enabled=("compute",))
        self.assertEqual(status["consumers"], {"compute": "delivered"})
        self.assertTrue(status["complete"])
        self.assertEqual(store.run_reads, [f"repos/{contract.HUB}/actions/runs/900"] * 2)

    def test_reader_forged_v1_compute_audit_cannot_complete_exhausted_delivery(self):
        """Mutation: return bool(evidence) without confirming the audit's run."""
        self.store.put(self.row, contract.ASSET, contract.canonical(self.m))
        event = self.finish()
        self.assertEqual(event["event_id"],
                         "sha256:12a79d3776c447b1caf9513c96db3407b1d3cd2d71a510081e6763e994c2288e")
        # Exact reader input: canonical bytes followed by LF, not a derived v2 fixture.
        forged = (
            b'{"actor":"release-operator","attempt":1,"consumer":"compute",'
            b'"event_id":"sha256:12a79d3776c447b1caf9513c96db3407b1d3cd2d71a510081e6763e994c2288e",'
            b'"run_id":1,"schema":"pineforge/release-redelivery/v1","state":"dispatch_accepted",'
            b'"timestamp":"2026-10-23T00:00:00Z"}\n'
        )
        self.assertEqual(contract.canonical(contract.decode(forged)), forged)
        self.store.put(self.row, "delivery-redelivered-compute-1.json", forged)
        for attempt in (1, 2, 3):
            self.store.put(self.row, f"delivery-attempt-compute-{attempt}.json", contract.canonical({
                "event_id": event["event_id"], "consumer": "compute", "attempt": attempt,
                "run_id": 800 + attempt, "timestamp": "2026-10-23T00:00:00Z"}))
        self.store.put(self.row, "delivery-failed-compute.json", contract.canonical({
            "event_id": event["event_id"], "consumer": "compute", "state": "failed",
            "attempts": 3, "timestamp": "2026-10-23T00:00:00Z"}))
        before = copy.deepcopy(self.store.assets)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "RELEASE_READY_CONSUMERS": "compute", "RELEASE_READY_EXCLUDE": self.exclude("compute"),
                "RELEASE_COMPUTE_FIRST_PAIR": "1.6.0",
                "GITHUB_RUN_ID": "901", "GITHUB_RUN_ATTEMPT": "1",
                "FACTS_WEB_DISPATCH_ENABLED": "false", "FACTS_LICENSE_DISPATCH_ENABLED": "false"}), \
                patch.object(pipeline, "report_issue") as report:
            output = Path(tmp) / "deliveries.json"
            with self.assertRaisesRegex(contract.Invalid,
                                        "^release finalization failed; inspect release incidents$"):
                pipeline.finalize_all(self.client, self.store, self.registry, "v1.6.0", output)
            self.assertEqual(contract.decode(output.read_bytes()), [])
            self.assertEqual(self.store.run_reads, [f"repos/{contract.HUB}/actions/runs/1"])
            self.assertEqual(self.store.assets, before)
            self.assertEqual(report.call_args.args[2], "Release v1.6.0: readiness failed")
            self.assertFalse(report.call_args.kwargs.get("complete", False))

    def test_compute_manual_audits_require_each_workflow_run_binding(self):
        """Mutations: omit the API lookup or any individual run comparison."""
        event = contract.payload(contract.canonical(self.m))
        legacy = {"schema": "pineforge/release-redelivery/v1", "event_id": event["event_id"],
                  "consumer": "compute", "attempt": 1, "state": "dispatch_accepted",
                  "run_id": 900, "timestamp": "2026-10-23T00:00:00Z", "actor": "release-operator"}
        success = {"id": 900, "path": ".github/workflows/release-redeliver.yml",
                   "head_branch": "main", "status": "completed", "conclusion": "success"}
        cases = (
            ("other workflow", {**success, "path": ".github/workflows/release-finalize.yml"},
             "redelivery workflow run differs"),
            ("other branch", {**success, "head_branch": "repair"}, "redelivery workflow run differs"),
            ("failure", {**success, "conclusion": "failure"}, "redelivery workflow run differs"),
            ("in progress", {**success, "status": "in_progress", "conclusion": None},
             "redelivery workflow run differs"),
            ("unfinished success", {**success, "status": "in_progress"}, "redelivery workflow run differs"),
            ("other id", {**success, "id": 901}, "redelivery workflow run differs"),
            ("boolean id", {**success, "id": True}, "redelivery workflow run differs"),
            ("not an object", [], "redelivery workflow run differs"),
            ("404", None, "redelivery workflow run unavailable"),
            ("403", contract.Invalid("artifact request failed (HTTP 403)"),
             r"artifact request failed \(HTTP 403\)"),
            ("500", contract.Invalid("artifact request failed (HTTP 500)"),
             r"artifact request failed \(HTTP 500\)"),
            ("transport", contract.Invalid("artifact transport failed"), "artifact transport failed"),
        )
        # v1 gives each negative input a red-on-main case in the existing schema;
        # v2 independently proves the same binding applies to new audit evidence.
        for audit in (legacy, {**legacy, "schema": "pineforge/release-redelivery/v2", "dispatch_status": 204}):
            for label, run, message in cases:
                with self.subTest(schema=audit["schema"], case=label):
                    store = MemoryStore(self.m)
                    row = store.get("v1.6.0")
                    if run is not None:
                        store.workflow_runs[900] = run
                    store.put(row, "delivery-redelivered-compute-1.json", contract.canonical(audit))
                    before = copy.deepcopy(store.assets)
                    with self.assertRaisesRegex(contract.Invalid, "^" + message + "$"):
                        pipeline.aggregate(store, row, event, enabled=("compute",))
                    self.assertEqual(store.run_reads, [f"repos/{contract.HUB}/actions/runs/900"])
                    self.assertEqual(store.assets, before)

    def test_confirmed_legacy_audit_is_history_only_until_a_v2_dispatch(self):
        """Mutation: let a confirmed v1 audit without a dispatch status complete compute."""
        event = contract.payload(contract.canonical(self.m))
        audit = {"schema": "pineforge/release-redelivery/v1", "event_id": event["event_id"],
                 "consumer": "compute", "attempt": 1, "state": "dispatch_accepted",
                 "run_id": 900, "timestamp": "2026-10-23T00:00:00Z", "actor": "release-operator"}
        self.store.workflow_runs[900] = {
            "id": 900, "path": ".github/workflows/release-redeliver.yml",
            "head_branch": "main", "status": "completed", "conclusion": "success"}
        self.store.put(self.row, "delivery-redelivered-compute-1.json", contract.canonical(audit))
        status = pipeline.aggregate(self.store, self.row, event, enabled=("compute",))
        self.assertEqual(status["consumers"], {"compute": "pending"})
        self.assertFalse(status["complete"])
        self.assertEqual(self.store.run_reads, [f"repos/{contract.HUB}/actions/runs/900"])
        self.store.workflow_runs[901] = {**self.store.workflow_runs[900], "id": 901}
        self.store.put(self.row, "delivery-redelivered-compute-2.json", contract.canonical({
            **audit, "schema": "pineforge/release-redelivery/v2", "attempt": 2,
            "run_id": 901, "dispatch_status": 204}))
        before = copy.deepcopy(self.store.assets)
        self.store.run_reads.clear()
        status = pipeline.aggregate(self.store, self.row, event, enabled=("compute",))
        self.assertEqual(status["consumers"], {"compute": "delivered"})
        self.assertTrue(status["complete"])
        self.assertEqual(self.store.run_reads, [f"repos/{contract.HUB}/actions/runs/900",
                                              f"repos/{contract.HUB}/actions/runs/901"])
        self.assertEqual(self.store.assets, before)

    def test_v2_compute_audit_requires_recorded_204_and_a_positive_run_id(self):
        """Mutations: omit dispatch_status validation or accept an audit without run_id."""
        event = contract.payload(contract.canonical(self.m))
        audit = {"schema": "pineforge/release-redelivery/v2", "event_id": event["event_id"],
                 "consumer": "compute", "attempt": 1, "state": "dispatch_accepted", "dispatch_status": 204,
                 "run_id": 900, "timestamp": "2026-10-23T00:00:00Z", "actor": "release-operator"}
        cases = [
            ({key: value for key, value in audit.items() if key != "run_id"}, "unexpected object fields"),
            ({key: value for key, value in audit.items() if key != "dispatch_status"}, "unexpected object fields"),
            ({**audit, "run_id": True}, "expected positive integer"),
            *[({**audit, "dispatch_status": status}, "redelivery dispatch status differs")
              for status in (200, 201, 202, 400, True, "204", None)],
        ]
        for obj, message in cases:
            with self.subTest(audit=obj):
                store = MemoryStore(self.m)
                row = store.get("v1.6.0")
                store.put(row, "delivery-redelivered-compute-1.json", contract.canonical(obj))
                with self.assertRaisesRegex(contract.Invalid, "^" + message + "$"):
                    pipeline.aggregate(store, row, event, enabled=("compute",))
                self.assertEqual(store.run_reads, [])

    def test_compute_is_never_superseded_before_or_after_delivery(self):
        event = self.finish()
        for accepted in (False, True):
            if accepted:
                self.store.put(self.row, "delivery-compute.json", contract.canonical({
                    "event_id": event["event_id"], "consumer": "compute", "state": "dispatch_accepted"}))
            with self.subTest(accepted=accepted):
                status = pipeline.aggregate(self.store, self.row, event, enabled=contract.ROLES,
                                            newest=pair.parse("1.6.1"))
                self.assertEqual(status["consumers"],
                                 {**dict.fromkeys(contract.RECEIPT_ROLES, "superseded"),
                                  "compute": "delivered" if accepted else "pending"})
                self.assertEqual(status["complete"], accepted)

    def test_compute_prerelease_delivery_completes_while_application_keeps_policy_skip(self):
        manifest = fixture_manifest("1.6.0-rc.1")
        store = MemoryStore(manifest)
        row = store.get("v1.6.0-rc.1")
        event = contract.payload(contract.canonical(manifest))
        pending = pipeline.aggregate(store, row, event, enabled=("compute", "application"))
        self.assertEqual(pending["consumers"], {"compute": "pending", "application": "skipped_by_policy"})
        self.assertFalse(pending["complete"])
        store.put(row, "delivery-compute.json", contract.canonical({
            "event_id": event["event_id"], "consumer": "compute", "state": "dispatch_accepted"}))
        delivered = pipeline.aggregate(store, row, event, enabled=("compute", "application"))
        self.assertEqual(delivered["consumers"], {"compute": "delivered", "application": "skipped_by_policy"})
        self.assertTrue(delivered["complete"])

    @staticmethod
    def accept_application(store, row, event):
        store.put(row, "delivery-application.json", contract.canonical({
            "event_id": event["event_id"], "consumer": "application", "state": "dispatch_accepted"}))

    def test_application_completes_at_its_accepted_delivery(self):
        """Mutation: drop aggregate's application branch; nothing sends a verified receipt for it any more."""
        event = self.finish()
        pending = pipeline.aggregate(self.store, self.row, event, enabled=("application",))
        self.assertEqual(pending["consumers"], {"application": "pending"})
        self.assertFalse(pending["complete"])
        self.accept_application(self.store, self.row, event)
        delivered = pipeline.aggregate(self.store, self.row, event, enabled=("application",))
        self.assertEqual(delivered["consumers"], {"application": "delivered"})
        self.assertTrue(delivered["complete"])

    def test_application_delivery_leaves_older_releases_and_candidates_as_they_were(self):
        """Mutation: add application to DELIVERY_ONLY; every older release and every candidate would be sent as well."""
        event = self.finish()
        manifest = fixture_manifest("1.6.0-rc.1")
        rc_store = MemoryStore(manifest)
        rc_row, rc_event = rc_store.get("v1.6.0-rc.1"), contract.payload(contract.canonical(manifest))
        for accepted in (False, True):
            if accepted:
                self.accept_application(self.store, self.row, event)
                self.accept_application(rc_store, rc_row, rc_event)
            with self.subTest(accepted=accepted):
                older = pipeline.aggregate(self.store, self.row, event, enabled=("application",),
                                           newest=pair.parse("1.6.1"))
                self.assertEqual(older["consumers"], {"application": "superseded"})
                self.assertTrue(older["complete"])
                rc = pipeline.aggregate(rc_store, rc_row, rc_event, enabled=("application",))
                self.assertEqual(rc["consumers"], {"application": "skipped_by_policy"})
                self.assertTrue(rc["complete"])

    def test_application_receipt_says_more_than_its_delivery(self):
        """Mutation: ask for the delivery before the receipt; a failed update would count as complete."""
        event = self.finish()
        self.accept_application(self.store, self.row, event)
        for sequence, state in enumerate(("pr_open", "failed", "verified"), 1):
            self.store.put(self.row, f"consumer-application-1-{sequence}.json", contract.canonical({
                "event_id": event["event_id"], "consumer": "application", "attempt": 1, "sequence": sequence,
                "state": state}))
            with self.subTest(state=state):
                status = pipeline.aggregate(self.store, self.row, event, enabled=("application",))
                self.assertEqual(status["consumers"], {"application": state})
                self.assertEqual(status["complete"], state == "verified")

    def test_application_delivery_changes_no_byte_while_only_offline_is_enabled(self):
        event = self.finish()
        expected = contract.canonical({
            "schema": "pineforge/release-status/v1", "event_id": event["event_id"], "release_version": "1.6.0",
            "consumers": {"offline": "pending"}, "complete": False})
        for accepted in (False, True):
            if accepted:
                self.accept_application(self.store, self.row, event)
            with self.subTest(accepted=accepted):
                status = pipeline.aggregate(self.store, self.row, event, enabled=("offline",))
                self.assertEqual(contract.canonical(status), expected)

    def test_application_is_sent_once_and_its_acceptance_closes_the_incident(self):
        event = self.finish()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "RELEASE_READY_CONSUMERS": "application", "RELEASE_READY_EXCLUDE": self.exclude("application"),
                "RELEASE_COMPUTE_FIRST_PAIR": "", "GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1",
                "FACTS_WEB_DISPATCH_ENABLED": "false", "FACTS_LICENSE_DISPATCH_ENABLED": "false"}), \
                patch.object(pipeline, "age_minutes", return_value=0), patch.object(pipeline, "report_issue") as report:
            output = Path(tmp) / "deliveries.json"
            pipeline.finalize_all(self.client, self.store, self.registry, "v1.6.0", output)
            self.assertEqual(json.loads(output.read_bytes()),
                             [{"consumer": "application", "tag": "v1.6.0", "attempt": 1}])
            self.assertFalse(report.call_args.kwargs["complete"])
            self.accept_application(self.store, self.row, event)
            with patch.dict(os.environ, {"GITHUB_RUN_ID": "101"}):
                pipeline.finalize_all(self.client, self.store, self.registry, "v1.6.0", output)
            self.assertEqual(json.loads(output.read_bytes()), [])
            status = json.loads(self.store.read(self.row, "release-status-101-1.json"))
            self.assertEqual(status["consumers"], {"application": "delivered"})
            self.assertTrue(status["complete"])
            self.assertEqual(status["stale"], [])
            self.assertTrue(report.call_args.kwargs["complete"])

    def test_compute_delivery_closes_finalizer_incident_without_a_consumer_receipt(self):
        event = self.finish()
        self.store.put(self.row, "delivery-compute.json", contract.canonical({
            "event_id": event["event_id"], "consumer": "compute", "state": "dispatch_accepted"}))
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "RELEASE_READY_CONSUMERS": "compute", "RELEASE_READY_EXCLUDE": self.exclude("compute"),
                "RELEASE_COMPUTE_FIRST_PAIR": "1.6.0",
                "GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1",
                "FACTS_WEB_DISPATCH_ENABLED": "false", "FACTS_LICENSE_DISPATCH_ENABLED": "false"}), \
                patch.object(pipeline, "age_minutes", return_value=0), patch.object(pipeline, "report_issue") as report:
            output = Path(tmp) / "deliveries.json"
            pipeline.finalize_all(self.client, self.store, self.registry, "v1.6.0", output)
            self.assertEqual(json.loads(output.read_bytes()), [])
            status = json.loads(self.store.read(self.row, "release-status-100-1.json"))
            self.assertEqual(status["consumers"], {"compute": "delivered"})
            self.assertTrue(status["complete"])
            self.assertEqual(status["stale"], [])
            self.assertTrue(report.call_args.kwargs["complete"])
            self.assertIn("Delivery-only roles complete at delivered (transport acceptance).",
                          report.call_args.args[3])
        self.assertFalse(any(a["name"].startswith("delivery-attempt-") for a in self.row["assets"]))

    def test_compute_off_incident_body_is_byte_identical_to_base_literal(self):
        legacy = "offline,hosted,application,web,data,license"
        for enabled, first in ((legacy, "1.6.0"), (legacy + ",compute", ""),
                               (legacy + ",compute", "1.6.1")):
            store = MemoryStore(self.m)
            row = store.get("v1.6.0")
            store.put(row, contract.ASSET, (ROOT / "tests/fixtures/release-manifest.json").read_bytes())
            with self.subTest(enabled=enabled, first=first), tempfile.TemporaryDirectory() as tmp, \
                    patch.dict(os.environ, {
                        "RELEASE_READY_CONSUMERS": enabled, "RELEASE_READY_EXCLUDE": self.exclude(enabled),
                        "RELEASE_COMPUTE_FIRST_PAIR": first,
                        "GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1",
                        "FACTS_WEB_DISPATCH_ENABLED": "false", "FACTS_LICENSE_DISPATCH_ENABLED": "false"}), \
                    patch.object(pipeline, "age_minutes", return_value=0), \
                    patch.object(pipeline, "report_issue") as report:
                pipeline.finalize_all(self.client, store, MemoryRegistry(), "v1.6.0",
                                      Path(tmp) / "deliveries.json")
                incidents = [call for call in report.call_args_list if call.args[1] == "v1.6.0"]
                self.assertEqual(len(incidents), 1)
                self.assertEqual(incidents[0].args[3].encode("utf-8"), (
                    b"Event: `sha256:12a79d3776c447b1caf9513c96db3407b1d3cd2d71a510081e6763e994c2288e`\n\n"
                    b"- offline: pending\n- hosted: pending\n- application: pending\n"
                    b"- web: pending\n- data: pending\n- license: pending\n\n"
                    b"Dispatch acceptance is transport only. "
                    b"Verified means checked consumer receipt and served-state evidence."))

    def test_compute_plan_is_off_when_first_pair_is_empty(self):
        deliveries, status, store = self.plan(first="")
        self.assertEqual(deliveries, [])
        self.assertEqual(status["consumers"], {})
        self.assertTrue(status["complete"])
        self.assertFalse(any(name.startswith("delivery-attempt-") for _, name in store.assets))

    def test_compute_plan_requires_ready_consumer_membership(self):
        deliveries, status, store = self.plan(enabled="")
        self.assertEqual(deliveries, [])
        self.assertEqual(status["consumers"], {})
        self.assertTrue(status["complete"])
        self.assertFalse(any(name.startswith("delivery-attempt-") for _, name in store.assets))

    def test_finalize_requires_every_role_to_be_accounted_for_before_reserving(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "RELEASE_READY_CONSUMERS": "offline,hosted,application,data",
                "RELEASE_READY_EXCLUDE": "",
                "GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1",
                "FACTS_WEB_DISPATCH_ENABLED": "false", "FACTS_LICENSE_DISPATCH_ENABLED": "false"}, clear=True), \
                patch.object(pipeline, "report_issue"):
            with self.assertRaisesRegex(
                    pipeline.ConfigurationError,
                    r"missing role\(s\): web,license,compute; account for every role in "
                    r"RELEASE_READY_CONSUMERS or RELEASE_READY_EXCLUDE"):
                pipeline.finalize_all(self.client, self.store, self.registry, "v1.6.0",
                                      Path(tmp) / "deliveries.json")
        self.assertFalse(any(asset["name"].startswith("delivery-attempt-")
                             for asset in self.row["assets"]))

    def test_finalize_refuses_a_role_listed_in_both_configuration_variables(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "RELEASE_READY_CONSUMERS": "offline,hosted,application,data",
                "RELEASE_READY_EXCLUDE": "data,web,license,compute",
                "GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1",
                "FACTS_WEB_DISPATCH_ENABLED": "false", "FACTS_LICENSE_DISPATCH_ENABLED": "false"}, clear=True), \
                patch.object(pipeline, "report_issue"):
            with self.assertRaisesRegex(
                    pipeline.ConfigurationError,
                    r"listed in both RELEASE_READY_CONSUMERS and RELEASE_READY_EXCLUDE: data"):
                pipeline.finalize_all(self.client, self.store, self.registry, "v1.6.0",
                                      Path(tmp) / "deliveries.json")
        self.assertFalse(any(asset["name"].startswith("delivery-attempt-")
                             for asset in self.row["assets"]))

    def test_all_accounted_roles_keep_the_explicit_dispatch_set(self):
        enabled = "offline,hosted,application,data"
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "RELEASE_READY_CONSUMERS": enabled,
                "RELEASE_READY_EXCLUDE": self.exclude(enabled),
                "GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1",
                "FACTS_WEB_DISPATCH_ENABLED": "false", "FACTS_LICENSE_DISPATCH_ENABLED": "false"}, clear=True), \
                patch.object(pipeline, "age_minutes", return_value=0), \
                patch.object(pipeline, "report_issue"):
            output = Path(tmp) / "deliveries.json"
            pipeline.finalize_all(self.client, self.store, self.registry, "v1.6.0", output)
            self.assertEqual(contract.decode(output.read_bytes()), [
                {"consumer": role, "tag": "v1.6.0", "attempt": 1}
                for role in ("offline", "hosted", "application", "data")])

    def test_compute_plan_excludes_pairs_below_the_semver_floor(self):
        for release, first in (("1.6.0-rc.2", "1.6.0-rc.10"),
                               ("1.6.0-rc.10", "1.6.0"), ("1.9.9", "1.10.0")):
            with self.subTest(release=release, first=first):
                deliveries, status, store = self.plan(release, first=first)
                self.assertEqual(deliveries, [])
                self.assertEqual(status["consumers"], {})
                self.assertTrue(status["complete"])
                self.assertFalse(any(name.startswith("delivery-attempt-compute-") for _, name in store.assets))

    def test_compute_plan_reserves_one_delivery_at_or_above_the_semver_floor(self):
        for release, first in (("1.6.0", "1.6.0"), ("1.6.0-rc.10", "1.6.0-rc.2"),
                               ("1.6.0", "1.6.0-rc.10"), ("1.10.0", "1.9.9"),
                               ("2.0.0", "1.16.0")):
            with self.subTest(release=release, first=first):
                deliveries, status, store = self.plan(release, first=first)
                self.assertEqual(deliveries, [{"consumer": "compute", "tag": "v" + release, "attempt": 1}])
                self.assertEqual(status["consumers"], {"compute": "pending"})
                self.assertFalse(status["complete"])
                attempts = [name for _, name in store.assets if name.startswith("delivery-attempt-compute-")]
                self.assertEqual(attempts, ["delivery-attempt-compute-1.json"])

    def test_application_plan_keeps_its_stable_and_prerelease_policy_with_compute_off(self):
        for release, expected in (("1.6.0", "pending"), ("1.6.0-rc.1", "skipped_by_policy")):
            with self.subTest(release=release):
                deliveries, status, store = self.plan(release, enabled="application,compute", first="")
                self.assertEqual(deliveries, [{"consumer": "application", "tag": "v" + release, "attempt": 1}]
                                 if expected == "pending" else [])
                self.assertEqual(status["consumers"], {"application": expected})
                self.assertFalse(any("compute" in name for _, name in store.assets))

    def test_compute_plan_includes_an_older_pair_despite_a_newer_ready_release(self):
        manifests = [fixture_manifest(v) for v in ("1.6.0", "1.6.1")]
        client, store, registry = FinalizeClient(*manifests), MemoryStore(*manifests), MemoryRegistry()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "RELEASE_READY_CONSUMERS": "compute", "RELEASE_READY_EXCLUDE": self.exclude("compute"),
                "RELEASE_COMPUTE_FIRST_PAIR": "1.6.0",
                "GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1",
                "FACTS_WEB_DISPATCH_ENABLED": "false", "FACTS_LICENSE_DISPATCH_ENABLED": "false"}), \
                patch.object(pipeline, "age_minutes", return_value=0), patch.object(pipeline, "report_issue"):
            output = Path(tmp) / "deliveries.json"
            pipeline.finalize_all(client, store, registry, "", output)
            self.assertEqual(json.loads(output.read_bytes()),
                             [{"consumer": "compute", "tag": "v1.6.1", "attempt": 1},
                              {"consumer": "compute", "tag": "v1.6.0", "attempt": 1}])

    def test_malformed_compute_floor_preserves_failed_and_pending_incidents(self):
        """Mutation: use the disabled delivery inventory for completion after a typo."""
        for state in ("failed", "pending"):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as tmp, \
                    patch.dict(os.environ, {
                        "RELEASE_READY_CONSUMERS": "offline,compute",
                        "RELEASE_READY_EXCLUDE": self.exclude("offline,compute"),
                        "RELEASE_COMPUTE_FIRST_PAIR": "1.6.0",
                        "GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1",
                        "GITHUB_OUTPUT": str(Path(tmp) / "github-output"),
                        "FACTS_WEB_DISPATCH_ENABLED": "false", "FACTS_LICENSE_DISPATCH_ENABLED": "false",
                    }, clear=True), patch.object(pipeline, "age_minutes", return_value=1000), \
                    patch.object(pipeline, "now", return_value="2026-10-16T00:00:00Z"), \
                    patch.object(pipeline, "report_issue") as report:
                client, store, registry = FinalizeClient(self.m), MemoryStore(self.m), MemoryRegistry()
                row = store.get("v1.6.0")
                event = pipeline.finalize(client, store, registry, row)
                store.put(row, "consumer-offline-1-1.json", contract.canonical({
                    "event_id": event["event_id"], "consumer": "offline", "state": "verified",
                    "attempt": 1, "sequence": 1, "timestamp": "2026-10-16T00:00:00Z"}))
                if state == "failed":
                    for attempt in (1, 2, 3):
                        store.put(row, f"delivery-attempt-compute-{attempt}.json", contract.canonical({
                            "event_id": event["event_id"], "consumer": "compute", "attempt": attempt,
                            "run_id": 90, "timestamp": "2026-10-16T00:00:00Z"}))
                    store.put(row, "delivery-failed-compute.json", contract.canonical({
                        "event_id": event["event_id"], "consumer": "compute", "state": "failed",
                        "attempts": 3, "timestamp": "2026-10-16T00:00:00Z"}))
                output = Path(tmp) / "deliveries.json"
                pipeline.finalize_all(client, store, registry, "v1.6.0", output)
                first = json.loads(store.read(row, "release-status-100-1.json"))
                self.assertEqual(first["consumers"], {"offline": "verified", "compute": state})
                self.assertFalse(first["complete"])
                self.assertEqual(json.loads(output.read_bytes()), [] if state == "failed" else [
                    {"consumer": "compute", "tag": "v1.6.0", "attempt": 1}])
                self.assertFalse(report.call_args.kwargs["complete"])
                before = copy.deepcopy(store.assets)

                os.environ["RELEASE_COMPUTE_FIRST_PAIR"] = "v1.6.0"
                os.environ["GITHUB_RUN_ID"] = "101"
                report.reset_mock()
                pipeline.finalize_all(client, store, registry, "v1.6.0", output)
                self.assertEqual(json.loads(output.read_bytes()), [])
                latest = max((asset for asset in row["assets"] if asset["name"].startswith("release-status-")),
                             key=lambda asset: asset["id"])
                status = json.loads(store.read(row, latest["name"]))
                self.assertEqual(status["consumers"], {"offline": "verified", "compute": state})
                self.assertFalse(status["complete"])
                self.assertEqual(status, first)
                self.assertEqual(latest["name"], "release-status-100-1.json")
                self.assertEqual(store.assets, before)
                report.assert_not_called()
                self.assertEqual((Path(tmp) / "github-output").read_text(encoding="utf-8"), (
                    "compute_configuration_error=RELEASE_COMPUTE_FIRST_PAIR value was not accepted; "
                    "compute is off for this run\n"))

    def test_compute_plan_refuses_a_noncanonical_first_pair(self):
        legacy = "offline,hosted,application,web,data,license"
        manifests = [fixture_manifest(v) for v in ("1.6.0", "1.6.1", "1.6.2-rc.1")]

        def run(first, enabled, *, github_output_enabled=True):
            client, store, registry = FinalizeClient(*manifests), MemoryStore(*manifests), MemoryRegistry()
            store_type = pipeline.Store
            stderr, stdout = io.StringIO(), io.StringIO()
            with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                    "RELEASE_READY_CONSUMERS": enabled, "RELEASE_READY_EXCLUDE": self.exclude(enabled),
                    "RELEASE_COMPUTE_FIRST_PAIR": first,
                    "GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1",
                    "GITHUB_OUTPUT": str(Path(tmp) / "github-output") if github_output_enabled else "",
                    "FACTS_WEB_DISPATCH_ENABLED": "false", "FACTS_LICENSE_DISPATCH_ENABLED": "false"}), \
                    patch.object(pipeline, "Client", return_value=client), \
                    patch.object(pipeline, "Store", side_effect=lambda bound_client:
                                 store if bound_client is client else store_type(bound_client)), \
                    patch.object(pipeline, "Registry", return_value=registry), \
                    patch.object(pipeline, "age_minutes", return_value=0), \
                    patch.object(pipeline, "now", return_value="2026-10-16T00:00:00Z"), \
                    patch.object(pipeline, "version", wraps=pipeline.version) as parse_version, \
                    patch.object(pipeline, "report_issue") as report, \
                    patch.object(sys, "stderr", stderr), patch.object(sys, "stdout", stdout):
                output = Path(tmp) / "deliveries.json"
                github_output = Path(tmp) / "github-output"
                github_output.write_text("existing_output=kept\n", encoding="utf-8")
                with patch.object(sys, "argv", ["release_pipeline.py", "finalize", "--output", str(output)]):
                    result = pipeline.main()
                deliveries = output.read_bytes()
                configuration_output = github_output.read_text(encoding="utf-8")
                reports = [(call.args[1:], call.kwargs) for call in report.call_args_list]
                validations = sum(call.args == (first,) for call in parse_version.call_args_list)
            return (result, stderr.getvalue(), deliveries, store.assets, reports, registry.operations,
                    validations, configuration_output, stdout.getvalue())

        baseline = run("", legacy)
        self.assertEqual(baseline[:2], (0, ""))
        self.assertEqual(baseline[7:], ("existing_output=kept\n", ""))
        self.assertEqual(json.loads(baseline[2]), [
            {"consumer": "offline", "tag": "v1.6.2-rc.1", "attempt": 1},
            {"consumer": "hosted", "tag": "v1.6.2-rc.1", "attempt": 1},
            *({"consumer": role, "tag": "v1.6.1", "attempt": 1} for role in legacy.split(",")),
        ])
        expected_assets = dict(baseline[3])
        for key, raw in baseline[3].items():
            if key[1].startswith("release-status-"):
                status = json.loads(raw)
                status["consumers"]["compute"] = "pending"
                status["complete"] = False
                expected_assets[key] = contract.canonical(status)
        expected_reports = []
        for args, kwargs in baseline[4]:
            if args[0].startswith("v"):
                tag, _, body = args
                body = body.replace("\n\nDispatch acceptance", "\n- compute: pending\n\nDispatch acceptance")
                body += "\n\nDelivery-only roles complete at delivered (transport acceptance)."
                expected_reports.append(((tag, f"Release {tag[1:]}: pending/failed", body),
                                         {**kwargs, "complete": False}))
            else:
                expected_reports.append((args, kwargs))
        expected = (baseline[2], expected_assets, expected_reports, baseline[5])
        configuration_line = ("compute_configuration_error=RELEASE_COMPUTE_FIRST_PAIR value was not accepted; "
                              "compute is off for this run\n")
        for first in ("v1.6.0", "1.6", "v1.7.0"):
            with self.subTest(first=first):
                actual = run(first, legacy + ",compute")
                self.assertEqual(actual[2:6], expected)
                self.assertEqual(actual[:2], (0, ""))
                self.assertEqual(actual[6], 1)
                self.assertEqual(actual[7:], ("existing_output=kept\n" + configuration_line, ""))
                unselected = run(first, legacy)
                self.assertEqual(unselected[:6], baseline[:6])
                self.assertEqual(unselected[6], 0)
                self.assertEqual(unselected[7:], baseline[7:])

        standalone = run("v1.7.0", legacy + ",compute", github_output_enabled=False)
        self.assertEqual(standalone[:6], (0, "", *expected))
        self.assertEqual(standalone[6:], (1, "existing_output=kept\n", configuration_line))

    def test_compute_configuration_output_precedes_row_and_facts_failures(self):
        configuration_line = ("compute_configuration_error=RELEASE_COMPUTE_FIRST_PAIR value was not accepted; "
                              "compute is off for this run\n")

        def check_configuration_output(*args, **kwargs):
            self.assertEqual(github_output.read_text(encoding="utf-8"), configuration_line)

        class MissingFactsClockClient(FinalizeClient):
            def api(self, route, **kwargs):
                if route == f"repos/{contract.HUB}/commits?path=facts/facts.json&sha=main&per_page=1":
                    check_configuration_output()
                    return []
                return super().api(route, **kwargs)

        for failure in ("row", "facts"):
            with self.subTest(failure=failure):
                manifest = fixture_manifest()
                if failure == "row":
                    manifest["image"]["digest"] = "malformed"
                client = MissingFactsClockClient(manifest) if failure == "facts" else FinalizeClient(manifest)
                store, registry = MemoryStore(manifest), MemoryRegistry()
                store_type = pipeline.Store
                stderr, stdout = io.StringIO(), io.StringIO()
                with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                        "RELEASE_READY_CONSUMERS": "offline,web,compute",
                        "RELEASE_READY_EXCLUDE": self.exclude("offline,web,compute"),
                        "RELEASE_COMPUTE_FIRST_PAIR": "v1.7.0",
                        "GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1",
                        "GITHUB_OUTPUT": str(Path(tmp) / "github-output"),
                        "FACTS_WEB_DISPATCH_ENABLED": "false", "FACTS_LICENSE_DISPATCH_ENABLED": "false"}), \
                        patch.object(pipeline, "Client", return_value=client), \
                        patch.object(pipeline, "Store", side_effect=lambda bound_client:
                                     store if bound_client is client else store_type(bound_client)), \
                        patch.object(pipeline, "Registry", return_value=registry), \
                        patch.object(pipeline, "age_minutes", return_value=0), \
                        patch.object(pipeline, "report_issue", side_effect=check_configuration_output) as report, \
                        patch.object(sys, "stderr", stderr), patch.object(sys, "stdout", stdout):
                    output = Path(tmp) / "deliveries.json"
                    github_output = Path(tmp) / "github-output"
                    github_output.write_text("", encoding="utf-8")
                    with patch.object(sys, "argv", ["release_pipeline.py", "finalize", "--output", str(output)]):
                        self.assertEqual(pipeline.main(), 1)
                    check_configuration_output()
                    self.assertEqual(stderr.getvalue().splitlines(), [
                        "::error::release chain operation failed; inspect the neutral incident and workflow run"])
                    self.assertEqual(stdout.getvalue(), "")
                    self.assertEqual(json.loads(output.read_bytes()), [] if failure == "row" else [
                        {"consumer": "offline", "tag": "v1.6.0", "attempt": 1},
                        {"consumer": "web", "tag": "v1.6.0", "attempt": 1},
                    ])
                    if failure == "row":
                        self.assertTrue(any(call.args[2] == "Release v1.6.0: readiness failed"
                                            for call in report.call_args_list))
                    self.assertFalse(any("compute" in name for _, name in store.assets))

    def test_finalize_all_never_redispatches_after_delivery_acceptance(self):
        event = self.finish()
        self.store.put(self.row, "delivery-offline.json", contract.canonical({"event_id": event["event_id"], "state": "dispatch_accepted"}))
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "RELEASE_READY_CONSUMERS": "offline", "RELEASE_READY_EXCLUDE": self.exclude("offline"),
                "GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1",
                "FACTS_WEB_DISPATCH_ENABLED": "false", "FACTS_LICENSE_DISPATCH_ENABLED": "false"}), \
                patch.object(pipeline, "report_issue"):
            output = Path(tmp) / "deliveries.json"
            for _ in range(3):
                pipeline.finalize_all(self.client, self.store, self.registry, "v1.6.0", output)
                self.assertEqual(contract.decode(output.read_bytes()), [])
        self.assertFalse(any(a["name"].startswith("delivery-attempt-") for a in self.row["assets"]))

    def test_finalize_all_delivery_retries_back_off_then_fail_once_and_stop(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "RELEASE_READY_CONSUMERS": "offline", "RELEASE_READY_EXCLUDE": self.exclude("offline"),
                "GITHUB_RUN_ATTEMPT": "1",
                "FACTS_WEB_DISPATCH_ENABLED": "false", "FACTS_LICENSE_DISPATCH_ENABLED": "false"}), \
                patch.object(pipeline, "report_issue") as report:
            output = Path(tmp) / "deliveries.json"

            def tick(run_id, elapsed):
                os.environ["GITHUB_RUN_ID"] = str(run_id)
                with patch.object(pipeline, "age_minutes", return_value=elapsed):
                    pipeline.finalize_all(self.client, self.store, self.registry, "v1.6.0", output)
                return contract.decode(output.read_bytes())

            self.assertEqual(tick(100, 0), [{"consumer": "offline", "tag": "v1.6.0", "attempt": 1}])
            self.assertEqual(tick(101, 14), [])
            self.assertEqual(tick(102, 15)[0]["attempt"], 2)
            self.assertEqual(tick(103, 59), [])
            self.assertEqual(tick(104, 60)[0]["attempt"], 3)
            self.assertEqual(tick(105, 14), [])
            self.assertEqual(tick(106, 15), [])
            failed = self.store.read(self.row, "delivery-failed-offline.json")
            self.assertEqual(contract.decode(failed)["attempts"], 3)
            report.reset_mock()
            before = len(self.store.assets)
            self.assertEqual(tick(107, 1000), [])
            self.assertEqual(len(self.store.assets), before)
            self.assertEqual(self.store.read(self.row, "delivery-failed-offline.json"), failed)
            report.assert_not_called()

    def test_release_delivery_attempts_marks_this_runs_unsent_reservation(self):
        event = self.finish()
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1"}), \
                patch.object(pipeline, "now", return_value="2026-10-27T00:00:00Z"):
            self.assertEqual(pipeline.plan_delivery(self.store, self.row, event, "offline"),
                             ({"consumer": "offline", "tag": "v1.6.0", "attempt": 1}, False))
            reservation = self.store.read(self.row, "delivery-attempt-offline-1.json")
            pipeline.release_delivery_attempts(self.client, self.store, self.row["tag_name"])
        released = self.store.read(self.row, "delivery-attempt-released-offline-1-100-1.json")
        self.assertIsNotNone(released)
        self.assertEqual(contract.decode(released), {
            "event_id": event["event_id"], "consumer": "offline", "attempt": 1,
            "state": "released", "run_id": 100, "run_attempt": 1,
            "timestamp": "2026-10-27T00:00:00Z",
        })
        self.assertEqual(self.store.read(self.row, "delivery-attempt-offline-1.json"), reservation)

    def test_release_delivery_attempts_preserves_another_runs_reservation(self):
        event = self.finish()
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "99", "GITHUB_RUN_ATTEMPT": "1"}):
            pipeline.plan_delivery(self.store, self.row, event, "offline")
        before = dict(self.store.assets)
        operations = list(self.store.operations)
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1"}):
            pipeline.release_delivery_attempts(self.client, self.store)
        self.assertEqual(self.store.assets, before)
        self.assertEqual(self.store.operations, operations)

    def test_release_delivery_attempts_preserves_accepted_delivery(self):
        event = self.finish()
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1"}):
            pipeline.plan_delivery(self.store, self.row, event, "offline")
            self.store.put(self.row, "delivery-offline.json", contract.canonical({
                "schema": "pineforge/release-delivery/v1", "event_id": event["event_id"],
                "consumer": "offline", "state": "dispatch_accepted", "attempt": 1,
                "run_id": 100, "timestamp": pipeline.now(),
            }))
            before = dict(self.store.assets)
            operations = list(self.store.operations)
            pipeline.release_delivery_attempts(self.client, self.store, self.row["tag_name"])
        self.assertEqual(self.store.assets, before)
        self.assertEqual(self.store.operations, operations)
        self.assertEqual(pipeline.plan_delivery(self.store, self.row, event, "offline"), (None, False))

    def test_release_delivery_attempts_frees_the_same_attempt_for_the_next_plan(self):
        event = self.finish()
        # Model an existing reservation written before run-attempt metadata.
        reservation = contract.canonical({
            "event_id": event["event_id"], "consumer": "offline", "attempt": 1,
            "run_id": 100, "timestamp": "2026-10-27T00:00:00Z",
        })
        self.store.put(self.row, "delivery-attempt-offline-1.json", reservation)
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1"}):
            pipeline.release_delivery_attempts(self.client, self.store, self.row["tag_name"])
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "101", "GITHUB_RUN_ATTEMPT": "1"}), \
                patch.object(pipeline, "age_minutes", return_value=0):
            planned = pipeline.plan_delivery(self.store, self.row, event, "offline")
        self.assertEqual(planned, ({"consumer": "offline", "tag": "v1.6.0", "attempt": 1}, False))
        self.assertEqual(self.store.read(self.row, "delivery-attempt-offline-1.json"), reservation)

    def test_release_delivery_attempts_is_idempotent(self):
        event = self.finish()
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1"}):
            pipeline.plan_delivery(self.store, self.row, event, "offline")
            with patch.object(pipeline, "now", return_value="2026-10-27T00:00:01Z"):
                pipeline.release_delivery_attempts(self.client, self.store, self.row["tag_name"])
            before = dict(self.store.assets)
            operations = list(self.store.operations)
            with patch.object(pipeline, "now", return_value="2026-10-27T00:01:01Z"):
                pipeline.release_delivery_attempts(self.client, self.store, self.row["tag_name"])
        self.assertEqual(self.store.assets, before)
        self.assertEqual(self.store.operations, operations)
        self.assertEqual(len([name for _, name in self.store.assets
                              if name.startswith("delivery-attempt-released-offline-")]), 1)

    def test_release_delivery_attempts_rerun_has_its_own_marker_and_reservation(self):
        event = self.finish()
        expected = ({"consumer": "offline", "tag": "v1.6.0", "attempt": 1}, False)
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1"}), \
                patch.object(pipeline, "now", return_value="2026-10-27T00:00:00Z"), \
                patch.object(pipeline, "age_minutes", return_value=0):
            self.assertEqual(pipeline.plan_delivery(self.store, self.row, event, "offline"), expected)
            pipeline.release_delivery_attempts(self.client, self.store, self.row["tag_name"])
            first_marker = self.store.read(self.row, "delivery-attempt-released-offline-1-100-1.json")
            os.environ["GITHUB_RUN_ATTEMPT"] = "2"
            self.assertEqual(pipeline.plan_delivery(self.store, self.row, event, "offline"), expected)
            # Attempt 1's release must not free the fresh reservation from attempt 2.
            self.assertEqual(pipeline.plan_delivery(self.store, self.row, event, "offline"), (None, False))
            before = len(self.store.assets)
            pipeline.release_delivery_attempts(self.client, self.store, self.row["tag_name"])
            self.assertEqual(len(self.store.assets), before + 1)
            second_marker = self.store.read(self.row, "delivery-attempt-released-offline-1-100-2.json")
            self.assertIsNotNone(first_marker)
            self.assertIsNotNone(second_marker)
            self.assertEqual(contract.decode(second_marker)["run_attempt"], 2)
            self.assertEqual(self.store.read(self.row, "delivery-attempt-released-offline-1-100-1.json"),
                             first_marker)
            os.environ["GITHUB_RUN_ID"] = "101"
            os.environ["GITHUB_RUN_ATTEMPT"] = "1"
            self.assertEqual(pipeline.plan_delivery(self.store, self.row, event, "offline"), expected)

    def test_release_delivery_attempts_rerun_preserves_unreleased_first_run_reservation(self):
        event = self.finish()
        expected = ({"consumer": "offline", "tag": "v1.6.0", "attempt": 1}, False)
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1"}), \
                patch.object(pipeline, "now", return_value="2026-10-27T00:00:00Z"):
            self.assertEqual(pipeline.plan_delivery(self.store, self.row, event, "offline"), expected)
        self.assertIsNotNone(self.store.read(self.row, "delivery-attempt-offline-1.json"))
        self.assertIsNone(self.store.read(self.row, "delivery-attempt-released-offline-1-100-1.json"))
        self.assertIsNone(self.store.read(self.row, "delivery-offline.json"))
        before = dict(self.store.assets)
        operations = list(self.store.operations)
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "2"}):
            pipeline.release_delivery_attempts(self.client, self.store, self.row["tag_name"])
            self.assertEqual(self.store.assets, before)
            self.assertEqual(self.store.operations, operations)
            with patch.object(pipeline, "age_minutes", return_value=0):
                self.assertEqual(pipeline.plan_delivery(self.store, self.row, event, "offline"),
                                 (None, False))

    def test_plan_delivery_reads_legacy_reservation_release_markers(self):
        event = self.finish()
        self.store.put(self.row, "delivery-attempt-offline-1.json", contract.canonical({
            "event_id": event["event_id"], "consumer": "offline", "attempt": 1,
            "run_id": 100, "timestamp": "2026-10-27T00:00:00Z",
        }))
        self.store.put(self.row, "delivery-attempt-released-offline-1-100.json", contract.canonical({
            "event_id": event["event_id"], "consumer": "offline", "attempt": 1,
            "state": "released", "run_id": 100, "timestamp": "2026-10-27T00:00:01Z",
        }))
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "101", "GITHUB_RUN_ATTEMPT": "1"}), \
                patch.object(pipeline, "age_minutes", return_value=0):
            self.assertEqual(pipeline.plan_delivery(self.store, self.row, event, "offline"),
                             ({"consumer": "offline", "tag": "v1.6.0", "attempt": 1}, False))

    def test_queued_delivery_rechecks_acceptance_and_exhaustion_before_sending(self):
        self.finish()
        for asset, state in (("delivery-offline.json", "dispatch_accepted"), ("delivery-failed-hosted.json", "failed")):
            role = "offline" if state == "dispatch_accepted" else "hosted"
            self.store.put(self.row, asset, contract.canonical({"consumer": role, "state": state}))
            with tempfile.TemporaryDirectory() as tmp, patch.object(pipeline, "Client", return_value=self.store):
                output = Path(tmp) / "delivery.json"
                with patch.object(sys, "argv", ["release_pipeline.py", "dispatch", "--tag", "v1.6.0", "--consumer", role,
                                               "--attempt", "3", "--output", str(output)]):
                    self.assertEqual(pipeline.main(), 0)
                self.assertEqual(contract.decode(output.read_bytes())["state"],
                                 "dispatch_accepted" if state == "dispatch_accepted" else "dispatch_stopped")
        # The fake has no consumer dispatch endpoint; any send would fail above.

    def test_rollback_preserves_fixed_identity_and_stops_finalizer(self):
        event = self.finish()
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "99"}), patch.object(rollback, "report_issue"):
            rollback.rollback(self.client, self.store, self.registry, "v1.6.0")
        self.assertEqual(self.registry.tags["latest"], "sha256:" + "0" * 64)
        self.assertEqual(self.registry.tags["1.6.0"], event["image"]["digest"])
        self.assertEqual(contract.payload(self.store.read(self.row, contract.ASSET)), event)
        self.assertIsNone(self.finish())

    def run_rollback(self, store, registry, tag, incident_error=None):
        """The program as its job starts it: the exit code, what it prints, and the incident's text."""
        out = io.StringIO()
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "99"}), patch.object(rollback, "Client"), \
                patch.object(rollback, "Store", return_value=store), \
                patch.object(rollback, "Registry", return_value=registry), \
                patch.object(rollback, "report_issue", side_effect=incident_error) as incident, \
                patch.object(sys, "argv", ["release_rollback.py", "--tag", tag]), \
                redirect_stdout(out), redirect_stderr(out):
            code = rollback.main()
        return code, out.getvalue().splitlines(), incident.call_args.args[3] if incident.call_args else None

    def two_releases(self, second):
        """1.6.0 and a second release behind it, both finished, each with an image of its own."""
        newer = fixture_manifest(second)
        newer["image"]["digest"] = "sha256:" + "a" * 64
        client, store, registry = FinalizeClient(self.m, newer), MemoryStore(self.m, newer), MemoryRegistry()
        for tag in ("v1.6.0", "v" + second):
            pipeline.finalize(client, store, registry, store.get(tag))
        good, rejected = self.m["image"]["digest"], newer["image"]["digest"]
        self.assertEqual(registry.tags["latest"], rejected)
        return client, store, registry, good, rejected

    def test_rollback_of_first_minor_alias_is_green_and_names_what_stays(self):
        from test_release_parity_wire import finalization_case, release_case

        manifest, built = release_case("2.0.0")
        client, store, registry, row = finalization_case(manifest, built)
        previous = registry.tags["latest"]
        event = pipeline.finalize(client, store, registry, row)
        code, lines, incident = self.run_rollback(store, registry, "v2.0.0")
        self.assertEqual(lines, [
            f"::notice::taken back: `latest` stands on the image before ({previous[:19]}) again; "
            "`2.0` had no image before it and still points to the rejected one"])
        self.assertEqual(code, 0)
        self.assertIn("Whoever pulls `2.0` gets the rejected image", incident)
        self.assertEqual(registry.tags["latest"], previous)
        self.assertEqual(registry.tags["2.0"], event["image"]["digest"])
        self.assertEqual(registry.tags["2.0.0"], event["image"]["digest"])

    def test_rollback_says_which_release_latest_stands_on_and_can_be_started_again(self):
        client, store, registry, good, rejected = self.two_releases("1.7.0")
        code, lines, _ = self.run_rollback(store, registry, "v1.7.0")
        self.assertEqual(lines, ["::notice::taken back: `latest` stands on 1.6.0 again; "
                                 "`1.7` had no image before it and still points to the rejected one"])
        self.assertEqual(code, 0)
        self.assertEqual({tag: registry.tags[tag] for tag in ("latest", "1.6", "1.7", "1.7.0")},
                         {"latest": good, "1.6": good, "1.7": rejected, "1.7.0": rejected})
        moved = list(registry.operations)
        self.assertEqual(self.run_rollback(store, registry, "v1.7.0")[:2], (code, lines))
        self.assertEqual(registry.operations, moved)

    def test_rollback_says_only_what_it_has_seen_of_a_name_without_an_image_before(self):
        for gone, end in ((True, " and doesn't exist"), (False, "; where it stands now couldn't be read")):
            with self.subTest(gone=gone):
                client, store, registry, good, rejected = self.two_releases("1.7.0")
                digest = registry.digest

                def answer(tag):
                    contract.require(tag != "1.7" or gone, "registry authentication unavailable")
                    return None if tag == "1.7" else digest(tag)

                with patch.object(registry, "digest", side_effect=answer):
                    code, lines, incident = self.run_rollback(store, registry, "v1.7.0")
                self.assertEqual(lines, [
                    f"::notice::taken back: `latest` stands on 1.6.0 again; `1.7` had no image before it{end}"])
                self.assertEqual(code, 0)
                self.assertNotIn("Whoever pulls", incident)

    def test_rollback_is_red_when_a_name_that_had_an_image_is_not_back(self):
        for stuck, free in (("1.6", "latest"), ("latest", "1.6")):
            with self.subTest(stuck=stuck):
                client, store, registry, good, rejected = self.two_releases("1.6.1")
                point = registry.point

                def refuse(tag, digest, fixed=False):
                    contract.require(tag != stuck, "release command failed: docker")
                    point(tag, digest, fixed)

                with patch.object(registry, "point", side_effect=refuse):
                    code, lines, incident = self.run_rollback(store, registry, "v1.6.1")
                self.assertEqual(lines, [
                    f"::error::NOT taken back: `{stuck}` is NOT back and may still point to the rejected image; "
                    f"`{free}` stands on 1.6.0 again. Start it again: a name that is back is left alone"])
                self.assertEqual(code, 1)
                self.assertIn(f"`{stuck}` is NOT back", incident)
                self.assertEqual((registry.tags[stuck], registry.tags[free]), (rejected, good))

    def test_rollback_says_whether_anything_was_changed_when_it_breaks_off(self):
        client, store, registry, good, rejected = self.two_releases("1.7.0")
        store.operations.clear()
        registry.operations.clear()
        self.assertEqual(self.run_rollback(store, registry, "v1.8.0"),
                         (1, ["::error::rollback broke off before its first step: nothing was changed"], None))
        with patch.object(store, "put", side_effect=contract.Invalid("artifact transport failed")):
            self.assertEqual(self.run_rollback(store, registry, "v1.7.0"), (1, [
                "::error::rollback broke off at its mark, release-rejected.json: no name was moved; start it again"], None))
        self.assertEqual((store.operations, registry.operations), ([], []))

    def test_rollback_leaves_a_newer_alias_alone_and_stays_green_without_its_incident(self):
        client, store, registry, good, rejected = self.two_releases("1.7.0")
        registry.tags["latest"] = newest = "sha256:" + "b" * 64
        code, lines, _ = self.run_rollback(store, registry, "v1.7.0", contract.Invalid("GitHub is away"))
        self.assertEqual(lines, [
            "::warning::the incident could not be written; the names stand as the last line says",
            "::notice::taken back: `latest` already points to another image and was left alone; "
            "`1.7` had no image before it and still points to the rejected one"])
        self.assertEqual((code, registry.tags["latest"]), (0, newest))

    def test_the_finalizer_puts_latest_back_once_the_mark_is_there(self):
        """The way by hand when the job itself cannot run: the mark, then the finishing job."""
        client, store, registry, good, rejected = self.two_releases("1.7.0")
        store.put(store.get("v1.7.0"), "release-rejected.json", contract.canonical({"reason": "rollback"}))
        store.operations.clear()
        self.assertIsNone(pipeline.finalize(client, store, registry, store.get("v1.7.0")))
        pipeline.finalize(client, store, registry, store.get("v1.6.0"))
        self.assertEqual((registry.tags["latest"], registry.tags["1.7"]), (good, rejected))
        self.assertEqual(store.operations, [("publish", "v1.6.0", True)])


class DispatchTests(unittest.TestCase):
    """Use the existing MemoryStore/CLI harness with separate target/public clients."""
    def ready_store(self, *manifests):
        store = MemoryStore(*manifests)
        for manifest in manifests:
            row = store.get("v" + manifest["release_version"])
            row.update(draft=False, prerelease=manifest["prerelease"])
            store.put(row, contract.ASSET, contract.canonical(manifest))
        return store

    def send(self, store, consumer, tag="v1.6.0"):
        sender = unittest.mock.Mock(spec=["api"])

        def download(url, origins):
            prefix = "https://github.com/pineforge-4pass/pineforge-release/releases/download/"
            self.assertEqual(origins, {"github.com"})
            self.assertTrue(url.startswith(prefix))
            release_tag, asset = url.removeprefix(prefix).split("/")
            self.assertIn(asset, ("release-manifest.json", "release-candidate.json"))
            raw = store.assets.get((release_tag, asset))
            if raw is None:
                raise contract.Pending("published asset unavailable")
            return raw

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "TARGET_REPOSITORY": "fixture", "GITHUB_RUN_ID": "100"}), \
                patch.object(pipeline, "Client", side_effect=[sender, store]) as clients, \
                patch.object(store, "download", side_effect=download, create=True) as fetch, \
                patch.object(store, "pages", wraps=store.pages) as scan:
            output = Path(tmp) / "delivery.json"
            with patch.object(sys, "argv", ["release_pipeline.py", "dispatch", "--tag", tag,
                                           "--consumer", consumer, "--output", str(output)]):
                result = pipeline.main()
            written = output.read_bytes() if output.exists() else None
            self.assertEqual(clients.call_args_list, [unittest.mock.call(), unittest.mock.call(token="")])
        scans = [call for call in scan.call_args_list if call.args == (f"repos/{contract.HUB}/releases",)]
        return result, sender, written, fetch.call_args_list, scans

    def test_application_dispatch_preserves_release_ready_v1_without_an_opt_in(self):
        """Mutation: map application to release-pair before its receiver is ready."""
        ready_raw = (ROOT / "tests/fixtures/release-ready.json").read_bytes()
        store = self.ready_store(fixture_manifest())
        del store.assets[("v1.6.0", contract.CANDIDATE)]
        row = store.rows["v1.6.0"]
        row["assets"] = [asset for asset in row["assets"] if asset["name"] != contract.CANDIDATE]
        with patch.dict(os.environ, {"RELEASE_READY_CONSUMERS": "application"}, clear=True):
            result, sender, written, fetches, _ = self.send(store, "application")
        self.assertEqual(result, 0)
        sender.api.assert_called_once_with("repos/pineforge-4pass/fixture/dispatches", method="POST",
            data={"event_type": "pineforge-release", "client_payload": json.loads(ready_raw)})
        sent = sender.api.call_args.kwargs["data"]["client_payload"]
        self.assertEqual(contract.canonical(sent), ready_raw)
        self.assertEqual(sent["schema"], "pineforge/release-ready/v1")
        self.assertEqual(set(sent), {"schema", "event_id", "release_version", "prerelease", "hub_commit",
                                    "versions", "image", "facts", "manifest", "run_id"})
        self.assertEqual(len(fetches), 1)
        self.assertTrue(fetches[0].args[0].endswith("/release-manifest.json"))
        self.assertEqual(json.loads(written)["consumer"], "application")
        self.assertEqual(json.loads(written)["event_id"], json.loads(ready_raw)["event_id"])

    def test_pair_dispatch_posts_release_pair_with_exact_eight_key_payload(self):
        for consumer, release in (("compute", "1.6.0"), ("compute", "1.6.0-rc.1")):
            with self.subTest(consumer=consumer, release=release):
                manifest = fixture_manifest(release)
                store = self.ready_store(manifest)
                tag = "v" + release
                raw, candidate_raw = store.assets[(tag, contract.ASSET)], store.assets[(tag, pipeline.CANDIDATE)]
                result, sender, written, fetches, _ = self.send(store, consumer, tag)
                self.assertEqual(result, 0)
                sender.api.assert_called_once_with("repos/pineforge-4pass/fixture/dispatches", method="POST",
                    data={"event_type": "release-pair", "client_payload": expected_pair_payload(raw, candidate_raw)})
                self.assertEqual(len(sender.api.call_args.kwargs["data"]["client_payload"]), 8)
                self.assertEqual({call.args[0].rsplit("/", 1)[-1] for call in fetches},
                                 {"release-manifest.json", "release-candidate.json"})
                self.assertEqual(json.loads(written)["consumer"], consumer)
                self.assertNotIn(b"fixture", written)

    def test_legacy_dispatch_keeps_full_manifest_payload_bytes_for_every_other_role(self):
        ready_raw = (ROOT / "tests/fixtures/release-ready.json").read_bytes()
        for consumer in ("hosted", "offline", "application", "web", "data", "license"):
            with self.subTest(consumer=consumer):
                store = self.ready_store(fixture_manifest())
                result, sender, written, fetches, _ = self.send(store, consumer)
                self.assertEqual(result, 0)
                sent = sender.api.call_args.kwargs["data"]
                sender.api.assert_called_once_with("repos/pineforge-4pass/fixture/dispatches", method="POST",
                    data={"event_type": "pineforge-release", "client_payload": json.loads(ready_raw)})
                self.assertEqual(contract.canonical(sent["client_payload"]), ready_raw)
                self.assertEqual(len(fetches), 1)
                self.assertTrue(fetches[0].args[0].endswith("/release-manifest.json"))
                self.assertEqual(json.loads(written)["state"], "dispatch_accepted")

    def test_compute_dispatch_accepts_older_pairs_while_receipt_roles_refuse(self):
        for consumer in ("compute", *contract.RECEIPT_ROLES):
            with self.subTest(consumer=consumer):
                store = self.ready_store(fixture_manifest(), fixture_manifest("1.6.1"))
                result, sender, written, _, scans = self.send(store, consumer)
                if consumer == "compute":
                    self.assertEqual(result, 0)
                    sender.api.assert_called_once()
                    self.assertEqual(json.loads(written)["consumer"], "compute")
                    self.assertEqual(scans, [])
                else:
                    self.assertEqual(result, 1)
                    sender.api.assert_not_called()
                    self.assertIsNone(written)
                    self.assertTrue(scans)

    def test_compute_dispatch_without_a_candidate_stays_pending(self):
        """Mutation: bypass the release-pair branch and post the manifest event."""
        store = self.ready_store(fixture_manifest())
        row = store.rows["v1.6.0"]
        del store.assets[("v1.6.0", contract.CANDIDATE)]
        row["assets"] = [asset for asset in row["assets"] if asset["name"] != contract.CANDIDATE]
        before = copy.deepcopy(store.assets)
        store.operations.clear()
        result, sender, written, fetches, _ = self.send(store, "compute")
        self.assertEqual(result, 3)
        sender.api.assert_not_called()
        self.assertIsNone(written)
        self.assertEqual(store.assets, before)
        self.assertEqual(store.operations, [])
        self.assertEqual([call.args[0].rsplit("/", 1)[-1] for call in fetches],
                         [contract.ASSET, contract.CANDIDATE])

    def test_pair_dispatch_refuses_candidate_mismatch_before_posting(self):
        store = self.ready_store(fixture_manifest())
        built = json.loads(store.assets[("v1.6.0", pipeline.CANDIDATE)])
        built["hub_commit"] = "f" * 40
        store.assets[("v1.6.0", pipeline.CANDIDATE)] = contract.canonical(built)
        result, sender, written, _, _ = self.send(store, "compute")
        self.assertEqual(result, 1)
        sender.api.assert_not_called()
        self.assertIsNone(written)
        result, sender, written, fetches, _ = self.send(store, "application")
        self.assertEqual(result, 0)
        sender.api.assert_called_once_with("repos/pineforge-4pass/fixture/dispatches", method="POST",
            data={"event_type": "pineforge-release",
                  "client_payload": json.loads((ROOT / "tests/fixtures/release-ready.json").read_bytes())})
        self.assertEqual(len(fetches), 1)
        self.assertTrue(fetches[0].args[0].endswith("/release-manifest.json"))
        self.assertEqual(json.loads(written)["consumer"], "application")

    def test_compute_dispatch_still_refuses_rejected_pairs(self):
        store = self.ready_store(fixture_manifest())
        store.put(store.get("v1.6.0"), "release-rejected.json", contract.canonical({"state": "rejected"}))
        result, sender, written, fetches, _ = self.send(store, "compute")
        self.assertEqual(result, 1)
        sender.api.assert_not_called()
        self.assertIsNone(written)
        self.assertEqual(fetches, [])


def archive(files):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, raw in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(raw)
            tar.addfile(entry, io.BytesIO(raw))
    return out.getvalue()


class ProducerFixture:
    """Exact endpoint fixtures; an unknown call is an error, never a synthetic 404.

    The engine and codegen carry v. Hpo carries it, too, or its own later version;
    its gitlinks name the engine and codegen commits either way.
    """
    file = artifacts.Client.file  # the real reader, on this fixture's api()

    def __init__(self, v="1.6.0", hpo=None):
        self.api_data, self.downloads = {}, {}
        self.v = pair.parse(v)
        self.hpo_v = pair.parse(hpo or v)
        self.commits = {role: char * 40 for role, char in (("engine", "a"), ("codegen", "b"), ("hpo", "c"))}
        self.releases = {}
        for role, repo in artifacts.PRODUCERS.items():
            own = self.hpo_v if role == "hpo" else self.v
            tag = "v" + (own.pep440 if role == "hpo" else str(own))
            obj = {"tag_name": tag, "draft": False, "prerelease": own.prerelease, "assets": []}
            self.api_data[f"repos/{repo}/releases/tags/{tag}"] = obj
            self.releases[role] = obj
            if role != "hpo":
                self.name_version(role, str(own))
        triples = ("linux-x86_64", "linux-aarch64")
        if pair.Version(self.v.major, self.v.minor, self.v.patch) < pair.parse("1.8.0"):
            triples += ("macos-universal",)
        for triple in triples:
            name = f"pineforge-v{self.v}-{triple}.tar.gz"
            data = b"engine-" + triple.encode()
            self.add_asset("engine", name, data)
            self.add_asset("engine", name + ".sha256", (contract.sha256(data) + "  " + name + "\n").encode())
        code = {"pineforge_codegen/__init__.py": b"VERSION='fixture'\n"}
        code_sdist = {"pineforge_codegen-fixture/" + name: data for name, data in code.items()}
        code_sdist["pineforge_codegen-fixture/PKG-INFO"] = f"Name: pineforge-codegen\nVersion: {self.v.pep440}\n\n".encode()
        sdist = archive(code_sdist)
        url = "https://files.pythonhosted.org/fixture.tar.gz"
        self.downloads[url] = sdist
        self.downloads[f"https://pypi.org/pypi/pineforge-codegen/{self.v.pep440}/json"] = contract.canonical({
            "info": {"name": "pineforge-codegen", "version": self.v.pep440}, "urls": [{
                "packagetype": "sdist", "yanked": False, "url": url, "digests": {"sha256": contract.sha256(sdist)}}]})
        self.tree("codegen", code)
        files = {"package/" + name: data for name, data in code.items()}
        files["package/package.json"] = contract.canonical({"name": "@pineforge/codegen-pyodide", "version": str(self.v)})
        browser_archive = archive(code)
        files[f"package/pineforge_codegen-{self.v}.tar.gz"] = browser_archive
        files["package/release.json"] = contract.canonical({"codegen": str(self.v), "sha256": contract.sha256(browser_archive)})
        self.npm_url = "https://registry.npmjs.org/@pineforge/codegen-pyodide/-/fixture.tgz"
        packed = archive(files)
        self.downloads[self.npm_url] = packed
        self.downloads["https://registry.npmjs.org/@pineforge%2fcodegen-pyodide/" + str(self.v)] = contract.canonical({
            "name": "@pineforge/codegen-pyodide", "version": str(self.v), "gitHead": self.commits["codegen"],
            "dist": {"tarball": self.npm_url, "integrity": "sha512-" + base64.b64encode(hashlib.sha512(packed).digest()).decode()}})
        hpo_sources = {"pineforge_hpo/__init__.py": b"VERSION='fixture'\n"}
        self.tree("hpo", hpo_sources)
        native = {"CMakeLists.txt": b"project(fixture)\n", "src/main.cpp": b"int main() {return 0;}\n"}
        tree_key = f"repos/{artifacts.PRODUCERS['hpo']}/git/trees/{self.commits['hpo']}?recursive=1"
        self.api_data[tree_key]["tree"].extend(
            {"type": "commit", "mode": "160000", "path": path, "sha": self.commits[role]}
            for role, path in (("engine", "external/pineforge-engine"), ("codegen", "external/pineforge-codegen-oss")))
        self.api_data[tree_key]["tree"].extend({"type": "blob", "path": name, "sha": artifacts.git_blob(raw)} for name, raw in native.items())
        wheel = io.BytesIO()
        with zipfile.ZipFile(wheel, "w") as zipf:
            zipf.writestr(f"pineforge_hpo-{self.hpo_v.pep440}.dist-info/METADATA",
                          f"Name: pineforge-hpo\nVersion: {self.hpo_v.pep440}\n\n")
            for name, raw in hpo_sources.items():
                zipf.writestr(name, raw)
            for name in ("hpo_failure_codes.json", "hpo_failure_codes_diff.json"):
                zipf.writestr("pineforge_hpo/" + name, b'{"fixture":true}\n')
                self.add_asset("hpo", name, b'{"fixture":true}\n')
        self.add_asset("hpo", f"pineforge_hpo-{self.hpo_v.pep440}-py3-none-any.whl", wheel.getvalue())
        hpo_sdist = {"fixture/" + name: raw for name, raw in hpo_sources.items()}
        hpo_sdist.update({"fixture/" + name: raw for name, raw in native.items()})
        hpo_sdist["fixture/PKG-INFO"] = f"Name: pineforge-hpo\nVersion: {self.hpo_v.pep440}\n\n".encode()
        self.add_asset("hpo", f"pineforge_hpo-{self.hpo_v.pep440}.tar.gz", archive(hpo_sdist))

    def name_version(self, role, text, commit=None):
        """The VERSION file of an engine or codegen commit, as the contents API gives it."""
        raw = (text + "\n").encode()
        self.api_data[f"repos/{artifacts.PRODUCERS[role]}/contents/VERSION?ref={commit or self.commits[role]}"] = {
            "type": "file", "path": "VERSION", "encoding": "base64",
            "content": base64.b64encode(raw).decode(), "sha": artifacts.git_blob(raw)}

    def link(self, role, commit):
        """Point one of hpo's gitlinks at another commit."""
        path = artifacts.HPO_LINKS[role]
        tree = self.api_data[f"repos/{artifacts.PRODUCERS['hpo']}/git/trees/{self.commits['hpo']}?recursive=1"]["tree"]
        next(row for row in tree if row["path"] == path)["sha"] = commit

    def tree(self, role, sources):
        prefix = "python/" if role == "hpo" else ""
        self.api_data[f"repos/{artifacts.PRODUCERS[role]}/git/trees/{self.commits[role]}?recursive=1"] = {
            "truncated": False, "tree": [{"type": "blob", "path": prefix + name, "sha": artifacts.git_blob(raw)} for name, raw in sources.items()]}

    def add_asset(self, role, name, raw):
        obj, repo = self.releases[role], artifacts.PRODUCERS[role]
        url = f"https://github.com/{repo}/releases/download/{obj['tag_name']}/{name}"
        obj["assets"].append({"name": name, "state": "uploaded", "browser_download_url": url, "digest": "sha256:" + contract.sha256(raw)})
        self.downloads[url] = raw

    def api(self, route, **kwargs):
        return copy.deepcopy(self.api_data[route])

    def tag_commit(self, repo, tag):
        return self.commits[next(role for role, name in artifacts.PRODUCERS.items() if name == repo)]

    def download(self, url, origins):
        if url not in self.downloads:
            raise AssertionError("unmodeled download " + url)
        data = self.downloads[url]
        if isinstance(data, Exception):
            raise data
        return data


def damage_engine_prerequisite(client, problem):
    """Change published endpoint fixtures, never a verifier's return value."""
    name = f"pineforge-v{client.v}-linux-aarch64.tar.gz"
    if problem in ("missing_archive", "missing_checksum"):
        missing = name + (".sha256" if problem == "missing_checksum" else "")
        client.releases["engine"]["assets"][:] = [
            row for row in client.releases["engine"]["assets"] if row["name"] != missing]
    elif problem == "checksum_mismatch":
        item = next(row for row in client.releases["engine"]["assets"]
                    if row["name"] == name + ".sha256")
        raw = ("0" * 64 + "  " + name + "\n").encode("ascii")
        item["digest"] = "sha256:" + contract.sha256(raw)
        client.downloads[item["browser_download_url"]] = raw
    elif problem == "missing_source":
        client.install_source("scripts/run_strategy.py", kind="missing")
    elif problem == "unapproved_source":
        from test_parity_bundle import MANIFEST, canonical

        manifest = copy.deepcopy(MANIFEST)
        manifest["files"].append({"source": "scripts/unapproved.py", "destination": "unapproved.py"})
        client.install_manifest(canonical(manifest))
    else:
        raise AssertionError("unknown engine prerequisite fixture fault")


class ArtifactRequestTests(unittest.TestCase):
    url = "https://api.github.com/repos/example/repo/actions/artifacts/7/zip?signature=private-query"

    def setUp(self):
        self.client = artifacts.Client(token="private-header")
        self.open = self.enterContext(patch("urllib.request.build_opener")).return_value.open
        self.sleep = self.enterContext(patch("time.sleep"))
        self.stderr = io.StringIO()
        self.enterContext(redirect_stderr(self.stderr))

    def http_error(self, status):
        return urllib.error.HTTPError(self.url, status, "private-query", {"X-Test": "private-header"}, None)

    def test_server_error_then_success_returns_artifact_and_logs_only_retry_details(self):
        self.open.side_effect = [self.http_error(500), io.BytesIO(b"artifact")]
        self.assertEqual(self.client.request(self.url, github=True), b"artifact")
        self.assertEqual([c.args[0].full_url for c in self.open.call_args_list], [self.url] * 2)
        self.sleep.assert_called_once_with(1)
        self.assertEqual(self.stderr.getvalue(), "artifact request: HTTP 500; retry 2/3 in 1s\n")

    def test_reset_during_read_reopens_the_artifact(self):
        response = unittest.mock.MagicMock()
        response.__enter__.return_value.read.side_effect = ConnectionResetError(self.url)
        self.open.side_effect = [response, io.BytesIO(b"complete")]
        self.assertEqual(self.client.request(self.url, github=True), b"complete")
        self.assertEqual(self.open.call_count, 2)
        self.assertEqual(self.stderr.getvalue(), "artifact request: ConnectionResetError; retry 2/3 in 1s\n")

    def test_dropped_connections_then_success(self):
        for error in (http.client.RemoteDisconnected(), urllib.error.URLError(ConnectionResetError()),
                      urllib.error.URLError(TimeoutError())):
            with self.subTest(error=repr(error)):
                self.open.reset_mock()
                self.open.side_effect = [error, io.BytesIO(b"artifact")]
                self.assertEqual(self.client.request(self.url, github=True), b"artifact")
                self.assertEqual(self.open.call_count, 2)

    def test_missing_artifact_is_pending_after_one_request(self):
        self.open.side_effect = self.http_error(404)
        with self.assertRaisesRegex(contract.Pending, r"^artifact request failed \(HTTP 404\)$"):
            self.client.request(self.url, github=True)
        self.open.assert_called_once()
        self.sleep.assert_not_called()
        self.assertEqual(self.stderr.getvalue(), "")

    def test_persistent_server_error_stops_after_three_requests(self):
        self.open.side_effect = self.http_error(500)
        with self.assertRaisesRegex(artifacts.RequestError, r"^artifact request failed \(HTTP 500\)$"):
            self.client.request(self.url, github=True)
        self.assertEqual(self.open.call_count, 3)
        self.assertEqual(self.sleep.call_args_list, [call(1), call(2)])
        self.assertEqual(self.stderr.getvalue(), "artifact request: HTTP 500; retry 2/3 in 1s\n"
                                                "artifact request: HTTP 500; retry 3/3 in 2s\n")

    def test_server_error_does_not_replay_a_write(self):
        self.open.side_effect = self.http_error(503)
        with self.assertRaises(artifacts.RequestError):
            self.client.request("https://uploads.github.com/repos/example/repo/releases/1/assets",
                                method="POST", data=b"artifact", github=True, binary=True)
        self.open.assert_called_once()
        self.sleep.assert_not_called()


class ProducerTests(unittest.TestCase):
    def test_engine_from_1_8_0_requires_only_linux_archives(self):
        from parity_bundle import PARITY_CAPABILITY_FROM

        for v in ("1.8.0", "1.8.0-rc.1", "1.8.1", PARITY_CAPABILITY_FROM, "2.0.0"):
            with self.subTest(version=v), tempfile.TemporaryDirectory() as temporary:
                client = ProducerFixture(v)
                names = {f"pineforge-v{v}-{triple}.tar.gz"
                         for triple in ("linux-x86_64", "linux-aarch64")}
                self.assertEqual({a["name"] for a in client.releases["engine"]["assets"]},
                                 names | {name + ".sha256" for name in names})
                self.assertFalse(any("macos" in url for url in client.downloads))
                root = Path(temporary) / "absent-publish-bundle"
                with patch.object(artifacts, "PARITY_BUNDLE_ROOT", root), \
                        patch.object(artifacts, "parity_source_proof",
                                     side_effect=AssertionError("producer fetched publish-time proof")) as proof, \
                        patch.object(client, "download", wraps=client.download) as downloads:
                    pin, inventory = artifacts.producer(client, "engine", v)
                proof.assert_not_called()
                self.assertFalse(root.exists())
                self.assertEqual(len(downloads.call_args_list), 4)
                self.assertEqual(inventory, {})
                self.assertEqual(pin, {"version": v, "commit": "a" * 40, "tag": "v" + v})

    def test_engine_from_1_8_0_refuses_missing_or_corrupt_linux_assets(self):
        from parity_bundle import PARITY_CAPABILITY_FROM

        for v in ("1.8.0", PARITY_CAPABILITY_FROM, "2.0.0"):
            for triple in ("linux-x86_64", "linux-aarch64"):
                for problem, kind, message in (
                        ("archive", contract.Pending, "^required producer asset unavailable$"),
                        ("checksum", contract.Pending, "^required producer asset unavailable$"),
                        ("corrupt-archive", contract.Invalid, "^release asset digest differs$"),
                        ("wrong-checksum", contract.Invalid, "^engine tarball checksum differs$")):
                    with self.subTest(version=v, triple=triple, problem=problem), \
                            tempfile.TemporaryDirectory() as temporary:
                        client = ProducerFixture(v)
                        name = f"pineforge-v{client.v}-{triple}.tar.gz"
                        if problem == "wrong-checksum":
                            checksum = next(a for a in client.releases["engine"]["assets"]
                                            if a["name"] == name + ".sha256")
                            raw = ("0" * 64 + "  " + name + "\n").encode()
                            client.downloads[checksum["browser_download_url"]] = raw
                            checksum["digest"] = "sha256:" + contract.sha256(raw)
                        elif problem == "corrupt-archive":
                            item = next(a for a in client.releases["engine"]["assets"] if a["name"] == name)
                            client.downloads[item["browser_download_url"]] += b"changed archive bytes"
                        else:
                            missing = name + (".sha256" if problem == "checksum" else "")
                            item = next(a for a in client.releases["engine"]["assets"] if a["name"] == missing)
                            client.releases["engine"]["assets"].remove(item)
                            del client.downloads[item["browser_download_url"]]
                        root = Path(temporary) / "absent-publish-bundle"
                        with patch.object(artifacts, "PARITY_BUNDLE_ROOT", root), \
                                self.assertRaisesRegex(kind, message):
                            artifacts.producer(client, "engine", v)
                        self.assertFalse(root.exists())

    def test_engine_before_1_8_0_still_requires_macos_archive(self):
        for v in ("1.6.0", "1.7.0", "1.7.0-rc.1"):
            with self.subTest(version=v):
                client = ProducerFixture(v)
                pin, inventory = artifacts.producer(client, "engine", v)
                self.assertEqual(pin, {"version": v, "commit": "a" * 40, "tag": "v" + v})
                self.assertEqual(inventory, {})
                name = f"pineforge-v{v}-macos-universal.tar.gz"
                item = next(a for a in client.releases["engine"]["assets"] if a["name"] == name)
                client.releases["engine"]["assets"].remove(item)
                del client.downloads[item["browser_download_url"]]
                with self.assertRaisesRegex(contract.Pending, "^required producer asset unavailable$"):
                    artifacts.producer(client, "engine", v)

    def test_engine_from_1_8_0_ignores_extra_macos_asset(self):
        client = ProducerFixture("1.8.0")
        name = "pineforge-v1.8.0-macos-universal.tar.gz"
        # Extra assets are ignored and their bytes stay out of the inventory.
        client.add_asset("engine", name, b"unused macOS archive")
        url = client.releases["engine"]["assets"][-1]["browser_download_url"]
        with patch.object(client, "download", wraps=client.download) as downloads:
            pin, inventory = artifacts.producer(client, "engine", "1.8.0")
        self.assertEqual(pin, {"version": "1.8.0", "commit": "a" * 40, "tag": "v1.8.0"})
        self.assertEqual(inventory, {})
        self.assertNotIn(url, [call.args[0] for call in downloads.call_args_list])
        self.assertEqual(len(downloads.call_args_list), 4)

    def test_three_producers_and_both_codegen_delivery_paths_are_bound(self):
        client = ProducerFixture()
        bound = pipeline.bindings(client, "1.6.0", "1.6.0", "1.6.0", "1.6.0", "d" * 40)
        codegen = artifacts.npm(client, bound["versions"]["codegen"], bound["inventories"]["codegen"])
        self.assertEqual(codegen["commit"], "b" * 40)
        self.assertEqual(bound["versions"]["hpo"]["commit"], "c" * 40)
        self.assertTrue(bound["inventories"]["hpo"])

    def test_missing_sdist_hpo_upload_and_bad_auth_cannot_form_ready_bindings(self):
        for problem in ("sdist", "hpo", "auth"):
            client = ProducerFixture()
            if problem == "sdist":
                url = f"https://pypi.org/pypi/pineforge-codegen/{client.v.pep440}/json"
                obj = contract.decode(client.downloads[url])
                obj["urls"] = []
                client.downloads[url] = contract.canonical(obj)
            elif problem == "hpo":
                client.releases["hpo"]["assets"] = [a for a in client.releases["hpo"]["assets"] if not a["name"].endswith(".tar.gz")]
            else:
                client.downloads["https://files.pythonhosted.org/fixture.tar.gz"] = contract.Invalid("HTTP 403")
            with self.subTest(problem=problem), self.assertRaises((contract.Pending, contract.Invalid)):
                pipeline.bindings(client, "1.6.0", "1.6.0", "1.6.0", "1.6.0", "d" * 40)

    def test_corrupt_npm_integrity_and_source_mismatch_are_red(self):
        client = ProducerFixture()
        pin, inventory = artifacts.producer(client, "codegen", "1.6.0")
        client.downloads[client.npm_url] += b"corruption"
        with self.assertRaises(contract.Invalid):
            artifacts.npm(client, pin, inventory)
        client = ProducerFixture()
        route = f"repos/{artifacts.PRODUCERS['codegen']}/git/trees/{client.commits['codegen']}?recursive=1"
        client.api_data[route]["tree"][0]["sha"] = "f" * 40
        with self.assertRaises(contract.Invalid):
            artifacts.producer(client, "codegen", "1.6.0")

    def test_hpo_pep440_requests_and_all_six_arrival_orders(self):
        for spelling in ("1.6.0rc1", "1.6.0-rc.1"):
            pin, files = artifacts.producer(ProducerFixture("1.6.0-rc.1"), "hpo", spelling)
            self.assertEqual(pin["tag"], "v1.6.0rc1")
            self.assertEqual(pin["version"], "1.6.0-rc.1")
        for v in ("1.6.0", "1.6.0-rc.1"):
            for order in permutations(("engine", "codegen", "hpo")):
                published = set()
                for index, role in enumerate(order):
                    published.add(role)
                    out, note = pair.decide(role, v, str(pair.parse(v).prerelease).lower(), "1.5.9", "1.5.9", "1.5.9",
                        False, False, False, partners_published={kind: kind in published for kind in order})
                    self.assertEqual(out["mode"], "bump" if index == 2 else "wait", (v, order, note))

    def test_404_is_pending_but_auth_rate_limit_and_transport_are_errors(self):
        self.enterContext(patch("time.sleep"))
        for status, kind in ((404, contract.Pending), (401, contract.Invalid), (403, contract.Invalid), (429, contract.Invalid), (503, contract.Invalid)):
            opener = unittest.mock.Mock()
            opener.open.side_effect = urllib.error.HTTPError("https://api.github.com/example", status, "fixture", {}, None)
            with self.subTest(status=status), patch("urllib.request.build_opener", return_value=opener), self.assertRaises(kind):
                artifacts.Client(token="dummy").api("repos/fixture/releases")

    def test_corrupt_hpo_native_sources_and_pyodide_archive_are_red(self):
        client = ProducerFixture()
        route = f"repos/{artifacts.PRODUCERS['hpo']}/git/trees/{client.commits['hpo']}?recursive=1"
        client.api_data[route]["tree"][-1]["sha"] = "f" * 40
        with self.assertRaises(contract.Invalid):
            artifacts.producer(client, "hpo", "1.6.0")
        client = ProducerFixture()
        pin, inventory = artifacts.producer(client, "codegen", "1.6.0")
        obj = contract.decode(client.downloads["https://registry.npmjs.org/@pineforge%2fcodegen-pyodide/1.6.0"])
        files = artifacts.tar_files(client.downloads[client.npm_url])
        files["package/pineforge_codegen-1.6.0.tar.gz"] += b"corruption"
        packed = archive(files)
        obj["dist"]["integrity"] = "sha512-" + base64.b64encode(hashlib.sha512(packed).digest()).decode()
        client.downloads[client.npm_url] = packed
        client.downloads["https://registry.npmjs.org/@pineforge%2fcodegen-pyodide/1.6.0"] = contract.canonical(obj)
        with self.assertRaises(contract.Invalid):
            artifacts.npm(client, pin, inventory)

    def test_package_metadata_normalizes_pep440_prerelease_spellings_and_rejects_mismatches(self):
        for ver, accepted in (("1.6.1-rc.1", True), ("1.6.1rc1", True), ("1.6.1.rc1", True),
                              ("1.6.1rc2", False), ("1.6.1-rc.2", False),
                              ("1.6.2rc1", False), ("1.6.1", False)):
            with self.subTest(kind="codegen-sdist", version=ver):
                client = ProducerFixture("1.6.1-rc.1")
                sdist_url = "https://files.pythonhosted.org/fixture.tar.gz"
                pypi_url = "https://pypi.org/pypi/pineforge-codegen/1.6.1rc1/json"
                sdist_files = artifacts.tar_files(client.downloads[sdist_url])
                sdist_files["pineforge_codegen-fixture/PKG-INFO"] = (
                    f"Name: pineforge-codegen\nVersion: {ver}\n\n".encode()
                )
                sdist = archive(sdist_files)
                client.downloads[sdist_url] = sdist
                meta = contract.decode(client.downloads[pypi_url])
                meta["urls"][0]["digests"]["sha256"] = contract.sha256(sdist)
                client.downloads[pypi_url] = contract.canonical(meta)
                if accepted:
                    artifacts.package_metadata(sdist_files, "pineforge-codegen", "1.6.1rc1")
                    pin, _ = artifacts.producer(client, "codegen", "1.6.1-rc.1")
                    self.assertEqual(pin["pypi_version"], "1.6.1rc1")
                else:
                    with self.assertRaisesRegex(contract.Invalid, "^package metadata identity differs$"):
                        artifacts.package_metadata(sdist_files, "pineforge-codegen", "1.6.1rc1")
                    with self.assertRaisesRegex(contract.Invalid, "^package metadata identity differs$"):
                        artifacts.producer(client, "codegen", "1.6.1-rc.1")
            with self.subTest(kind="hpo-wheel", version=ver):
                client = ProducerFixture("1.6.1-rc.1")
                wheel_name = "pineforge_hpo-1.6.1rc1-py3-none-any.whl"
                wheel_url = f"https://github.com/{artifacts.PRODUCERS['hpo']}/releases/download/v1.6.1rc1/{wheel_name}"
                with zipfile.ZipFile(io.BytesIO(client.downloads[wheel_url])) as zf:
                    wheel_files = {name: zf.read(name) for name in zf.namelist()}
                wheel_files["pineforge_hpo-1.6.1rc1.dist-info/METADATA"] = (
                    f"Name: pineforge-hpo\nVersion: {ver}\n\n".encode()
                )
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w") as zf:
                    for name, raw in wheel_files.items():
                        zf.writestr(name, raw)
                wheel_raw = buf.getvalue()
                client.downloads[wheel_url] = wheel_raw
                wheel_asset = next(a for a in client.releases["hpo"]["assets"] if a["name"] == wheel_name)
                wheel_asset["digest"] = "sha256:" + contract.sha256(wheel_raw)
                if accepted:
                    artifacts.package_metadata(wheel_files, "pineforge-hpo", "1.6.1rc1", wheel=True)
                    pin, _ = artifacts.producer(client, "hpo", "1.6.1-rc.1")
                    self.assertEqual(pin["package_version"], "1.6.1rc1")
                else:
                    with self.assertRaisesRegex(contract.Invalid, "^package metadata identity differs$"):
                        artifacts.package_metadata(wheel_files, "pineforge-hpo", "1.6.1rc1", wheel=True)
                    with self.assertRaisesRegex(contract.Invalid, "^package metadata identity differs$"):
                        artifacts.producer(client, "hpo", "1.6.1-rc.1")


class HpoPairSourceTests(unittest.TestCase):
    """Which pair an hpo release goes with: the two gitlinks of its own tagged source."""

    def refused(self, client, *parts):
        with self.assertRaises(artifacts.PairRefused) as caught:
            artifacts.hpo_pair(client, str(client.hpo_v))
        for part in parts:
            self.assertIn(part, str(caught.exception))

    def test_a_full_release_names_its_own_version_before_and_after_its_partners_are_out(self):
        for version in ("1.6.0-rc.1", "2.0.0"):
            for released in (True, False):
                with self.subTest(version=version, released=released):
                    client = ProducerFixture(version)
                    if not released:
                        for role in ("engine", "codegen"):
                            client.api_data.pop(f"repos/{artifacts.PRODUCERS[role]}/releases/tags/v{version}")
                    self.assertEqual(str(artifacts.hpo_pair(client, version)), version)

    def test_a_later_patch_names_the_released_pair_it_was_built_with(self):
        for spelling in ("2.0.1", "v2.0.1"):
            self.assertEqual(str(artifacts.hpo_pair(ProducerFixture("2.0.0", hpo="2.0.1"), spelling)), "2.0.0")

    def test_a_commit_that_is_no_tag_of_that_pair_is_refused_naming_both(self):
        for role in ("engine", "codegen"):
            with self.subTest(role=role):
                client = ProducerFixture("2.0.0", hpo="2.0.1")
                client.link(role, "d" * 40)  # for example its main, one commit behind the tag
                client.name_version(role, "2.0.0", "d" * 40)
                self.refused(client, "hpo 2.0.1", f"{role} 2.0.0", "d" * 40, client.commits[role])

    def test_a_pair_that_is_not_released_or_not_one_pair_is_refused(self):
        client = ProducerFixture("2.0.0", hpo="2.0.1")
        with patch.object(client, "tag_commit", side_effect=[client.commits["hpo"], contract.Pending("no tag")]):
            self.refused(client, "engine 2.0.0", "not released")
        client = ProducerFixture("2.0.0", hpo="2.0.1")
        client.name_version("codegen", "1.16.0")
        self.refused(client, "engine 2.0.0", "codegen 1.16.0", *(client.commits[role] for role in ("engine", "codegen")))

    def test_a_version_that_the_rule_does_not_allow_on_that_pair_is_refused(self):
        for hpo in ("2.1.0", "3.0.0", "1.16.1", "2.0.1-rc.1"):
            with self.subTest(hpo=hpo):
                self.refused(ProducerFixture("2.0.0", hpo=hpo), "engine 2.0.0", f"hpo {hpo}", "break the pairing rule")

    def test_a_source_without_the_two_links_is_refused(self):
        for path in artifacts.HPO_LINKS.values():
            with self.subTest(path=path):
                client = ProducerFixture("2.0.0", hpo="2.0.1")
                tree = client.api_data[f"repos/{artifacts.PRODUCERS['hpo']}/git/trees/{client.commits['hpo']}?recursive=1"]
                tree["tree"] = [row for row in tree["tree"] if row["path"] != path]
                with self.assertRaises(contract.Invalid):
                    artifacts.hpo_pair(client, "2.0.1")

    def test_the_command_prints_the_pair_or_the_whole_refusal(self):
        def run(client):
            out, err = io.StringIO(), io.StringIO()
            with patch.object(sys, "argv", ["release_pipeline.py", "hpo-pair", str(client.hpo_v)]), \
                    patch.object(pipeline, "Client", return_value=client), redirect_stdout(out), redirect_stderr(err):
                return pipeline.main(), out.getvalue(), err.getvalue()

        self.assertEqual(run(ProducerFixture("2.0.0", hpo="2.0.1")), (0, "hpo_pair=2.0.0\n", ""))
        client = ProducerFixture("2.0.0", hpo="2.0.1")
        client.link("engine", "d" * 40)
        client.name_version("engine", "2.0.0", "d" * 40)
        self.assertEqual(run(client), (1, "", f"::error::hpo 2.0.1 names engine 2.0.0 at {'d' * 40}, "
                                              f"but its tag v2.0.0 is {client.commits['engine']}\n"))

    def test_the_build_binds_an_hpo_release_only_to_the_pair_its_source_names(self):
        from test_parity_source_proof import TaggedEngineFixture, write_bundle

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "parity"
            client = TaggedEngineFixture("2.0.0", hpo="2.0.1")
            write_bundle(root, descriptor_commit=client.source_commit)
            with patch.object(artifacts, "PARITY_BUNDLE_ROOT", root):
                bound = pipeline.bindings(client, "2.0.1", "2.0.0", "2.0.0", "2.0.1", "d" * 40)
                self.assertEqual(bound["release_version"], "2.0.1")
                self.assertEqual({role: pin["version"] for role, pin in bound["versions"].items()},
                                 {"engine": "2.0.0", "codegen": "2.0.0", "hpo": "2.0.1"})
                self.assertEqual(bound["versions"]["engine"]["commit"], client.commits["engine"])
                with patch.object(artifacts, "hpo_pair", return_value=pair.parse("2.0.1")), \
                        self.assertRaisesRegex(contract.Invalid, "^hpo release names another pair$"):
                    pipeline.bindings(client, "2.0.1", "2.0.0", "2.0.0", "2.0.1", "d" * 40)


class LaterHpoFinalizerTests(unittest.TestCase):
    """Release 2.0.1 = engine 2.0.0 + codegen 2.0.0 + hpo 2.0.1, beside the image of 2.0.0."""

    def case(self):
        from test_release_parity_wire import finalization_case, release_case

        manifest, built = release_case("2.0.0", "2.0.1")
        client, store, registry, row = finalization_case(manifest, built)
        # The names of the release before, all on its image.
        before = "sha256:" + "1" * 64
        registry.tags = {name: before for name in ("2.0.0", "engine2.0.0-codegen2.0.0", "sha-0123456", "latest", "2.0")}
        return manifest, client, store, registry, row, before

    def test_the_new_image_gets_its_own_fixed_names_and_only_the_two_moving_ones_go_on(self):
        from test_release_parity_wire import finish

        manifest, client, store, registry, row, before = self.case()
        event = finish(client, store, registry, row, manifest)
        new = manifest["image"]["digest"]
        self.assertEqual(event["release_version"], "2.0.1")
        self.assertEqual(registry.tags, {
            "2.0.0": before, "engine2.0.0-codegen2.0.0": before, "sha-0123456": before,
            "2.0.1": new, "engine2.0.0-codegen2.0.0-hpo2.0.1": new, "sha-" + manifest["hub_commit"][:7]: new,
            "latest": new, "2.0": new})
        self.assertFalse(row["draft"])
        # A replay moves nothing.
        operations = list(registry.tags.items())
        self.assertEqual(finish(client, store, registry, row, manifest), event)
        self.assertEqual(list(registry.tags.items()), operations)

    def test_the_facts_are_the_pairs_and_nothing_else_will_do(self):
        manifest, client, *_ = self.case()
        self.assertEqual(set(facts_for(manifest)["releases"]) - set(facts_for(fixture_manifest("1.6.0"))["releases"]), {"2.0.0"})
        raw = contract.canonical(client.facts)
        self.assertEqual(contract.bind_facts(raw, "e" * 40, "2.0.1", manifest["versions"])["release_key"], "2.0.0")
        self.assertEqual(contract.validate(manifest)["facts"]["release_key"], "2.0.0")
        manifest["facts"]["release_key"] = "2.0.1"
        with self.assertRaisesRegex(contract.Invalid, "^unexpected facts identity$"):
            contract.validate(manifest)
        missing = copy.deepcopy(client.facts)
        missing["releases"]["2.0.1"] = missing["releases"].pop("2.0.0")
        missing["releases"]["2.0.1"]["source"] = missing["releases"]["2.0.1"]["source"].replace("v2.0.0", "v2.0.1")
        with self.assertRaisesRegex(contract.Pending, "^measured immutable release facts unavailable$"):
            contract.bind_facts(contract.canonical(missing), "e" * 40, "2.0.1", manifest["versions"])


class ReconciliationTests(unittest.TestCase):
    def client(self, v="1.6.0", hpo=None):
        from parity_bundle import PARITY_CAPABILITY_FROM
        from test_parity_source_proof import TaggedEngineFixture

        fixture = TaggedEngineFixture if pair.parse(v) >= pair.parse(PARITY_CAPABILITY_FROM) else ProducerFixture

        class Client(fixture):
            def __init__(self):
                super().__init__(v, hpo)
                self.dispatched = []
                self.hub_tag = False
                self.hub_ref = {"type": "tag", "sha": "a" * 40}
                self.hub_annotation = {"tagger": {"date": "2026-10-16T00:00:00Z"},
                                       "object": {"type": "commit", "sha": "d" * 40}}
                self.issues, self.issue_writes = [], []

            def tag_commit(self, repo, tag):
                if repo == contract.HUB:
                    if not self.hub_tag:
                        raise contract.Pending("hub tag unavailable")
                    return "d" * 40
                return super().tag_commit(repo, tag)

            def pages(self, route):
                if route == f"repos/{contract.HUB}/issues?state=all":
                    return copy.deepcopy(self.issues)
                role = next(role for role, repo in artifacts.PRODUCERS.items() if route == f"repos/{repo}/releases")
                return [self.releases[role], {"tag_name": "v1.5.9", "draft": False, "prerelease": False},
                        {"tag_name": "v9.9.9", "draft": True, "prerelease": False},
                        {"tag_name": "v9.9.9rc1" if role == "hpo" else "v9.9.9-rc.1", "draft": False, "prerelease": True}]

            def api(self, route, **kwargs):
                if route == f"repos/{contract.HUB}/git/ref/tags/v1.6.0":
                    return {"object": self.hub_ref}
                if route == f"repos/{contract.HUB}/git/tags/{'a' * 40}":
                    return self.hub_annotation
                if route == f"repos/{contract.HUB}/issues" and kwargs.get("method") == "POST":
                    self.issue_writes.append(copy.deepcopy(kwargs["data"]))
                    self.issues.append({"number": len(self.issues) + 1, "state": "open", **kwargs["data"]})
                    return self.issues[-1]
                if route == f"repos/{contract.HUB}/dispatches":
                    assert kwargs["method"] == "POST"
                    self.dispatched.append(kwargs["data"])
                    return None
                return super().api(route, **kwargs)
        return Client()

    def test_dropped_notifications_are_replayed_through_the_original_three_events(self):
        from parity_bundle import PARITY_CAPABILITY_FROM

        for v in ("1.6.0", PARITY_CAPABILITY_FROM, "2.0.0"):
            with self.subTest(version=v), tempfile.TemporaryDirectory() as temporary:
                client = self.client(v)
                root = Path(temporary) / "absent-publish-bundle"
                checked = []
                real_producer = pipeline.producer

                def record_producer(c, component, pin):
                    checked.append((component, getattr(c, "content_calls", 0)))
                    return real_producer(c, component, pin)

                with patch.object(pipeline.Path, "read_text", return_value="1.5.9\n"), \
                        patch.dict(os.environ, {"GITHUB_RUN_ID": "42"}), \
                        patch.object(artifacts, "PARITY_BUNDLE_ROOT", root), \
                        patch.object(artifacts, "parity_source_proof",
                                     side_effect=AssertionError("reconcile relied on publish workspace")) as proof, \
                        patch.object(pipeline, "producer", side_effect=record_producer):
                    pipeline.reconcile(client, None)
                proof.assert_not_called()
                self.assertFalse(root.exists())
                self.assertEqual(len(client.dispatched), 3)
                self.assertEqual({row["event_type"] for row in client.dispatched},
                                 {"engine-release", "codegen-release", "hpo-release"})
                for row in client.dispatched:
                    self.assertEqual(row["client_payload"], {"version": v, "prerelease": False, "run_id": 42})
                if pair.parse(v) >= pair.parse(PARITY_CAPABILITY_FROM):
                    from test_parity_bundle import ROWS

                    self.assertEqual(next(reads for role, reads in checked if role == "engine"), len(ROWS) + 1)

    def test_bad_engine_prerequisites_refuse_before_any_replay_dispatch(self):
        from parity_bundle import PARITY_CAPABILITY_FROM

        rows = [(problem, True) for problem in (
            "missing_archive", "missing_checksum", "checksum_mismatch", "missing_source", "unapproved_source")]
        rows.append(("missing_archive", False))
        for problem, engine_listed in rows:
            with self.subTest(problem=problem, engine_listed=engine_listed), \
                    tempfile.TemporaryDirectory() as temporary:
                client = self.client(PARITY_CAPABILITY_FROM)
                damage_engine_prerequisite(client, problem)
                root = Path(temporary) / "absent-publish-bundle"
                pages = client.pages

                def listed_releases(route):
                    if not engine_listed and route == f"repos/{artifacts.PRODUCERS['engine']}/releases":
                        return []
                    return pages(route)

                with patch.object(pipeline.Path, "read_text", return_value="1.5.9\n"), \
                        patch.dict(os.environ, {"GITHUB_RUN_ID": "42"}), \
                        patch.object(artifacts, "PARITY_BUNDLE_ROOT", root), \
                        patch.object(client, "pages", side_effect=listed_releases), \
                        patch.object(pipeline, "report_issue") as alert, \
                        self.assertRaisesRegex(contract.Invalid, "^producer reconciliation failed$"):
                    pipeline.reconcile(client, None)
                self.assertEqual(client.dispatched, [])
                self.assertFalse(root.exists())
                self.assertTrue(any(call.args[1] == f"producer-engine-{PARITY_CAPABILITY_FROM}"
                                    and call.args[2].endswith(": verification failed")
                                    for call in alert.call_args_list))

    def test_missing_upload_does_not_replay_that_producer_and_auth_errors_are_not_pending(self):
        for failure in ("upload", "auth"):
            client = self.client()
            if failure == "upload":
                client.releases["hpo"]["assets"] = []
            else:
                client.downloads["https://files.pythonhosted.org/fixture.tar.gz"] = contract.Invalid("HTTP 403")
            with patch.object(pipeline.Path, "read_text", return_value="1.5.9\n"), \
                    patch.dict(os.environ, {"GITHUB_RUN_ID": "42"}), patch.object(pipeline, "report_issue") as alert:
                if failure == "auth":
                    with self.assertRaises(contract.Invalid):
                        pipeline.reconcile(client, None)
                else:
                    pipeline.reconcile(client, None)
                self.assertTrue(alert.called)
            blocked = "hpo-release" if failure == "upload" else "codegen-release"
            self.assertNotIn(blocked, {row["event_type"] for row in client.dispatched})

    def test_existing_hub_tag_skips_all_producer_downloads_and_redispatches(self):
        client = self.client()
        client.hub_tag = True
        store = MemoryStore(fixture_manifest())
        with patch.object(pipeline.Path, "read_text", return_value="1.5.9\n"), \
                patch.object(client, "download", side_effect=AssertionError("handled version must not download artifacts")):
            for _ in range(3):
                pipeline.reconcile(client, store)
        self.assertEqual(client.dispatched, [])
        self.assertEqual(client.issue_writes, [])

    def test_a_later_hpo_is_replayed_alone_and_asks_only_for_the_engine_it_names(self):
        def look(client, store):
            with patch.object(pipeline.Path, "read_text", return_value="2.0.0\n"), \
                    patch.dict(os.environ, {"GITHUB_RUN_ID": "42"}), \
                    patch.object(pipeline, "report_issue") as alert:
                pipeline.reconcile(client, store)
            return alert

        # Hpo 2.0.1 is out, the hub has not tagged it yet: there is no engine 2.0.1 to miss.
        client = self.client("2.0.0", hpo="2.0.1")
        look(client, None).assert_not_called()
        self.assertEqual(client.dispatched, [{"event_type": "hpo-release", "client_payload": {
            "version": "2.0.1", "prerelease": False, "run_id": 42}}])
        # Once the hub has its candidate, nothing is sent any more.
        client = self.client("2.0.0", hpo="2.0.1")
        client.hub_tag = True
        look(client, MemoryStore(fixture_manifest("2.0.0", "2.0.1"))).assert_not_called()
        self.assertEqual(client.dispatched, [])

    def test_a_later_hpo_with_a_bad_pair_or_a_bad_engine_is_not_replayed(self):
        for problem, key in (("link", "producer-hpo-2.0.1"), ("engine", "producer-engine-2.0.0")):
            client = self.client("2.0.0", hpo="2.0.1")
            if problem == "link":
                client.link("engine", "d" * 40)
                client.name_version("engine", "2.0.0", "d" * 40)
            else:
                damage_engine_prerequisite(client, "missing_archive")
            with self.subTest(problem=problem), patch.object(pipeline.Path, "read_text", return_value="2.0.0\n"), \
                    patch.dict(os.environ, {"GITHUB_RUN_ID": "42"}), \
                    patch.object(pipeline, "report_issue") as alert:
                with self.assertRaisesRegex(contract.Invalid, "^producer reconciliation failed$"):
                    pipeline.reconcile(client, None)
                self.assertEqual([call.args[1] for call in alert.call_args_list], [key])
            self.assertEqual(client.dispatched, [])

    def tagged_reconcile(self, client, store, registry):
        with patch.object(pipeline.Path, "read_text", return_value="1.5.9\n"), \
                patch.object(pipeline, "Registry", return_value=registry):
            pipeline.reconcile(client, store)

    def test_tag_without_candidate_or_image_reports_only_after_grace_and_deduplicates(self):
        class Clock(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 11, 2, 12, tzinfo=dt.timezone.utc)
        for offset, expected in ((-1, 0), (0, 0), (1, 1)):
            client = self.client()
            client.hub_tag = True
            stamp = Clock.now() - dt.timedelta(minutes=pipeline.PUBLISH_START_GRACE_MINUTES + offset)
            client.hub_annotation["tagger"]["date"] = stamp.isoformat()
            with self.subTest(offset=offset), patch.object(pipeline.dt, "datetime", Clock), \
                    patch.object(pipeline, "producer", side_effect=AssertionError("tagged release must not verify producers")), \
                    patch.dict(os.environ, {"RELEASE_REPORT_OWNER": "", "RELEASE_REPORT_TOKEN": "", "GITHUB_RUN_ID": "42"}):
                for _ in range(2):
                    self.tagged_reconcile(client, MemoryStore(), MemoryRegistry())
            self.assertEqual(len(client.issue_writes), expected)
            self.assertEqual(client.dispatched, [])
            if expected:
                issue = client.issue_writes[0]
                self.assertIn("<!-- pineforge-release-chain:publish-start-v1.6.0 -->", issue["body"])
                self.assertIn("no candidate draft and no image", issue["body"])
                self.assertIn("gh workflow run publish.yml --repo pineforge-4pass/pineforge-release --ref main -f tag=v1.6.0",
                              issue["body"])

    def test_tag_with_candidate_or_image_never_reports_missing_publication(self):
        for present in ("candidate", "image"):
            client = self.client()
            client.hub_tag = True
            store = MemoryStore(fixture_manifest()) if present == "candidate" else MemoryStore()
            registry = MemoryRegistry()
            if present == "image":
                registry.tags["1.6.0"] = "sha256:" + "b" * 64
            with self.subTest(present=present), patch.object(pipeline, "report_issue") as alert:
                self.tagged_reconcile(client, store, registry)
                alert.assert_not_called()
            self.assertEqual(client.dispatched, [])

    def test_published_release_with_a_lightweight_hub_tag_is_left_alone(self):
        for present in ("candidate", "image"):
            client = self.client()
            client.hub_tag = True
            client.hub_ref["type"] = "commit"  # a lightweight tag: no tagger clock exists
            store = MemoryStore(fixture_manifest()) if present == "candidate" else MemoryStore()
            registry = MemoryRegistry()
            if present == "image":
                registry.tags["1.6.0"] = "sha256:" + "b" * 64
            with self.subTest(present=present), patch.object(pipeline, "report_issue") as alert:
                self.tagged_reconcile(client, store, registry)
                alert.assert_not_called()
            self.assertEqual(client.dispatched, [])

    def test_tagged_publication_probe_errors_are_never_absence(self):
        for boundary in ("releases", "read", "registry", "tag"):
            for error in (contract.Invalid("HTTP 503"), contract.Pending("unreadable store")):
                client = self.client()
                client.hub_tag = True
                store, registry = MemoryStore(fixture_manifest()), MemoryRegistry()
                if boundary in ("registry", "tag"):
                    store = MemoryStore()  # the tag is read only when neither candidate nor image exists
                target, method = {"releases": (store, "releases"), "read": (store, "read"),
                                  "registry": (registry, "digest"), "tag": (client, "api")}[boundary]
                with self.subTest(boundary=boundary, error=type(error).__name__), \
                        patch.object(target, method, side_effect=error), patch.object(pipeline, "report_issue") as alert:
                    with self.assertRaises((contract.Invalid, contract.Pending)):
                        self.tagged_reconcile(client, store, registry)
                    alert.assert_not_called()
                self.assertEqual(client.dispatched, [])

    def test_lightweight_tag_and_unusable_tagger_date_fail_closed(self):
        for mutation in ("lightweight", "missing", "malformed", "timezone"):
            client = self.client()
            client.hub_tag = True
            if mutation == "lightweight":
                client.hub_ref["type"] = "commit"
            else:
                client.hub_annotation["tagger"] = {
                    "missing": {}, "malformed": {"date": "yesterday"},
                    "timezone": {"date": "2026-10-16T00:00:00"}}[mutation]
            with self.subTest(mutation=mutation), patch.object(pipeline, "report_issue") as alert:
                with self.assertRaises((contract.Invalid, ValueError, KeyError, TypeError)):
                    self.tagged_reconcile(client, MemoryStore(), MemoryRegistry())
                alert.assert_not_called()
            self.assertEqual(client.dispatched, [])

    def test_registry_token_error_is_not_an_absent_manifest(self):
        with patch.object(pipeline.Client, "request", side_effect=contract.Pending("token endpoint unavailable")), \
                self.assertRaises(contract.Invalid):
            pipeline.Registry().digest("1.6.0")

    def test_unknown_hub_tag_probe_errors_do_not_authorize_replay(self):
        client = self.client()
        with patch.object(pipeline.Path, "read_text", return_value="1.5.9\n"), \
                patch.object(client, "tag_commit", side_effect=contract.Invalid("HTTP 403")), self.assertRaises(contract.Invalid):
            pipeline.reconcile(client, None)
        self.assertEqual(client.dispatched, [])


class FactsFreshnessTests(unittest.TestCase):
    def test_clock_comes_from_the_facts_path_and_missing_served_receipt_is_overdue(self):
        obj = fixture_manifest()
        store = MemoryStore(obj)
        facts = contract.canonical(facts_for(obj))
        class Client:
            def api(self, route):
                if route != f"repos/{contract.HUB}/commits?path=facts/facts.json&sha=main&per_page=1":
                    raise AssertionError("freshness must not use main's unrelated commit date")
                return [{"sha": "e" * 40, "commit": {"committer": {"date": "2026-10-16T00:00:00Z"}}}]

            def file(self, repo, commit, path):
                return facts
        with patch.object(pipeline, "age_minutes", return_value=31), patch.object(pipeline, "report_issue"):
            report = pipeline.facts_freshness(Client(), store, ["web", "license"])
        self.assertEqual(report["consumers"], {"web": "overdue", "license": "overdue"})
        row = store.get("v1.6.0")
        store.put(row, "facts-consumer-web-fixture.json", contract.canonical({"consumer": "web", "state": "verified",
            "timestamp": "2026-10-16T00:01:00Z", "deployed": {"facts_sha256": contract.sha256(facts)}}))
        with patch.object(pipeline, "age_minutes", return_value=31), patch.object(pipeline, "report_issue"):
            report = pipeline.facts_freshness(Client(), store, ["web", "license"])
        self.assertEqual(report["consumers"], {"web": "verified", "license": "overdue"})


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.manifest = fixture_manifest()
        self.event = contract.payload(contract.canonical(self.manifest))
        self.head, self.merge = "1" * 40, "2" * 40
        self.policy = {"workflow": "release.yml", "artifact": "release-receipt", "base": "main"}
        self.api_data = {}
        self.repo = "pineforge-4pass/fixture"
        self.receipt = {"schema": "pineforge/consumer-receipt/v1", "event_id": self.event["event_id"],
            "consumer": "offline", "release_version": "1.6.0", "attempt": 1, "sequence": 7, "state": "verified",
            "timestamp": "2020-01-01T00:07:00Z", "pr": {"number": 9, "base": "main", "base_sha": "3" * 40,
                "head": self.head, "merge": self.merge}}
        self.api_data[f"repos/{self.repo}/pulls/9"] = {"base": {"ref": "main", "sha": "3" * 40}, "head": {"sha": self.head, "repo": {"full_name": self.repo}},
            "merged": True, "merge_commit_sha": self.merge, "merged_at": "2020-01-01T00:05:00Z"}
        self.api_data[f"repos/{self.repo}/commits/{self.merge}"] = {"parents": [{"sha": "3" * 40}, {"sha": self.head}]}
        for index, name in enumerate(("ci", "e2e", "deploy"), 1):
            expected = [name + "/one", name + "/two"]
            self.policy[name] = {"workflow": name + ".yml", "expected": expected, "approved_skips": []}
            sha = self.merge if name == "deploy" else self.head
            self.receipt[name] = {"run_id": index, "run_attempt": 1, "sha": sha,
                "expected": expected, "approved_skips": [], "results": {item: "success" for item in expected}}
            self.api_data[f"repos/{self.repo}/actions/runs/{index}/attempts/1"] = {
                "path": ".github/workflows/" + name + ".yml", "head_sha": sha, "status": "completed", "conclusion": "success",
                "updated_at": "2020-01-01T00:04:00Z"}
            self.api_data[f"repos/{self.repo}/actions/runs/{index}/attempts/1/jobs?per_page=100&page=1"] = {
                "jobs": [{"name": item, "status": "completed", "conclusion": "success", "completed_at": "2020-01-01T00:04:00Z"} for item in expected]}
        # Ordinary five-key identities stay applicable to every consumer.
        # The data bootstrap is a separate literal fixture, never synthesized.
        identity = {"source": self.head, "image_digest": self.event["image"]["digest"],
                    "facts_commit": self.event["facts"]["commit"], "facts_sha256": self.event["facts"]["sha256"],
                    "deployment_id_sha256": "d" * 64}
        self.receipt.update(preview=identity, deployed={**identity, "source": self.merge}, previous={**identity, "source": "4" * 40})
        self.run = {"id": 90, "path": ".github/workflows/release.yml", "head_sha": self.merge, "event": "push"}

    def api(self, route, **kwargs):
        return copy.deepcopy(self.api_data[route])

    def verify(self):
        return receipts.validate_receipt(self, self.repo, self.receipt, self.event, self.policy, self.run)

    def data_bootstrap_previous(self):
        self.receipt.update(consumer="data", previous=bootstrap_previous())
        return self.receipt["previous"]

    def test_complete_evidence_is_verified_and_public_receipt_is_neutral(self):
        public = self.verify()
        self.assertEqual(public["state"], "verified")
        raw = contract.canonical(public)
        self.assertNotIn(b"fixture", raw)
        self.assertNotIn(b"e2e/one", raw)
        self.assertEqual(public["deployed"]["image_digest"], self.event["image"]["digest"])

    def test_compute_consumer_receipts_are_refused_before_evidence_checks(self):
        self.receipt["consumer"] = "compute"
        for state in receipts.STATES:
            self.receipt["state"] = state
            with self.subTest(state=state), patch.object(receipts, "check_run") as check:
                with self.assertRaisesRegex(contract.Invalid, "^invalid consumer receipt schema$"):
                    self.verify()
                check.assert_not_called()

    def test_receipt_selection_keeps_all_six_policies_without_a_compute_policy(self):
        expected = ("offline", "hosted", "application", "web", "data", "license")
        policies = {role: self.policy for role in expected}
        with patch.dict(os.environ, {
                "RELEASE_READY_CONSUMERS": ",".join(contract.ROLES),
                "RELEASE_RECEIPT_POLICY": json.dumps(policies),
                "FACTS_WEB_DISPATCH_ENABLED": "false", "FACTS_LICENSE_DISPATCH_ENABLED": "false"}):
            self.assertEqual(pipeline.receipt_roles(), list(expected))
            for role in expected:
                with self.subTest(role=role):
                    self.assertEqual(receipts.profile(role), self.policy)
            with self.assertRaisesRegex(contract.Invalid, "^unexpected receipt role$"):
                receipts.profile("compute")

    def test_compute_collection_refuses_before_configuration_policy_or_network(self):
        client = unittest.mock.Mock(spec=["api", "request"])
        with patch.dict(os.environ, {"TARGET_REPOSITORY": "", "RELEASE_RECEIPT_POLICY": "{}"}), \
                patch.object(receipts, "profile") as profile:
            with self.assertRaisesRegex(contract.Invalid, "^unexpected receipt role$"):
                receipts.collect(client, client, MemoryStore(), "compute")
            profile.assert_not_called()
        client.api.assert_not_called()
        client.request.assert_not_called()

    def test_compute_signal_is_refused_even_if_the_caller_enables_all_roles(self):
        signal = {"schema": "pineforge/consumer-signal/v1", "consumer": "compute",
                  "release_version": "1.6.0", "run_id": 90}
        with self.assertRaisesRegex(contract.Invalid, "^invalid consumer signal$"):
            receipts.signal_targets(signal, contract.ROLES)

    def test_scheduled_receipt_plan_omits_compute_without_loading_any_policy(self):
        store = MemoryStore()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "RELEASE_READY_CONSUMERS": ",".join(contract.ROLES), "RELEASE_RECEIPT_POLICY": "{}",
                "FACTS_WEB_DISPATCH_ENABLED": "false", "FACTS_LICENSE_DISPATCH_ENABLED": "false",
                "GITHUB_EVENT_NAME": "schedule", "GITHUB_EVENT_PATH": str(Path(tmp) / "event.json")}), \
                patch.object(receipts, "Store", return_value=store), patch.object(receipts, "Client"), \
                patch.object(receipts, "profile") as profile:
            Path(os.environ["GITHUB_EVENT_PATH"]).write_bytes(b"{}")
            output = Path(tmp) / "consumers.json"
            with patch.object(sys, "argv", ["release_receipts.py", "signal", "--output", str(output)]):
                self.assertEqual(receipts.main(), 0)
            self.assertEqual(json.loads(output.read_bytes()),
                             [{"consumer": role, "run_id": "0"} for role in contract.RECEIPT_ROLES])
            self.assertNotIn(b"compute", output.read_bytes())
            profile.assert_not_called()

    def test_example_builder_refuses_the_delivery_only_role(self):
        with self.assertRaisesRegex(contract.Invalid, "^unexpected consumer$"):
            receipt_example.build_receipt(self.event, consumer="compute")
        with self.assertRaisesRegex(contract.Invalid, "^unexpected consumer$"):
            receipt_example.example_policy("compute")

    def test_stored_compute_consumer_receipt_cannot_claim_verified(self):
        store = MemoryStore(self.manifest)
        row = store.get("v1.6.0")
        store.put(row, "consumer-compute-1-1.json", contract.canonical({
            "event_id": self.event["event_id"], "consumer": "compute",
            "attempt": 1, "sequence": 1, "state": "verified"}))
        with self.assertRaisesRegex(contract.Invalid, "^consumer receipt identity differs$"):
            pipeline.aggregate(store, row, self.event, enabled=("compute",))

    def test_exact_data_bootstrap_previous_is_verified(self):
        previous = self.data_bootstrap_previous()
        public = self.verify()
        self.assertEqual(public["state"], "verified")
        self.assertEqual(public["previous"], previous)
        self.assertNotIn("facts_commit", public["previous"])
        self.assertNotIn("facts_sha256", public["previous"])

    def test_documented_data_bootstrap_previous_uses_the_hub_validator(self):
        doc = (ROOT / "docs/release-chain.md").read_text().split("## Consumer receipt contract v1\n", 1)[1].split("## Supervisor configuration", 1)[0]
        examples = [json.loads(raw) for raw in re.findall(r"```json\n(.*?)\n```", doc, re.S)]
        previous = [obj for obj in examples if obj.get("provenance") == "pre-manifest-bootstrap"]
        self.assertEqual(previous, [bootstrap_previous()])
        self.receipt.update(consumer="data", previous=previous[0])
        self.assertEqual(self.verify()["previous"], previous[0])

    def test_data_bootstrap_previous_refuses_web(self):
        self.data_bootstrap_previous()
        self.receipt["consumer"] = "web"
        with self.assertRaisesRegex(contract.Invalid, "only valid for product data.previous"):
            self.verify()

    def test_data_bootstrap_previous_refuses_license(self):
        self.data_bootstrap_previous()
        self.receipt["consumer"] = "license"
        with self.assertRaisesRegex(contract.Invalid, "only valid for product data.previous"):
            self.verify()

    def test_data_bootstrap_previous_refuses_offline(self):
        self.data_bootstrap_previous()
        self.receipt["consumer"] = "offline"
        with self.assertRaisesRegex(contract.Invalid, "only valid for product data.previous"):
            self.verify()

    def test_data_bootstrap_previous_refuses_hosted(self):
        self.data_bootstrap_previous()
        self.receipt["consumer"] = "hosted"
        with self.assertRaisesRegex(contract.Invalid, "only valid for product data.previous"):
            self.verify()

    def test_data_bootstrap_previous_refuses_application(self):
        self.data_bootstrap_previous()
        self.receipt["consumer"] = "application"
        with self.assertRaisesRegex(contract.Invalid, "only valid for product data.previous"):
            self.verify()

    def test_data_bootstrap_previous_refuses_hub_subject(self):
        with self.assertRaisesRegex(contract.Invalid, "only valid for product data.previous"):
            receipts.identity(bootstrap_previous(), consumer="hub", slot="previous")

    def test_data_bootstrap_previous_refuses_another_package(self):
        previous = self.data_bootstrap_previous()
        # Alternate hashes are literals for the changed deployment identity:
        # a self-consistent hash cannot excuse an unpinned package/version/map.
        previous.update(package="pineforge-other",
                        deployment_id_sha256="8f2f306592fa9fef24528932c434169ef65749ceb08a6808cadd588c16d16779")
        with self.assertRaisesRegex(contract.Invalid, "bootstrap previous identity differs"):
            self.verify()

    def test_data_bootstrap_previous_refuses_version_0_3_1(self):
        previous = self.data_bootstrap_previous()
        previous.update(version="0.3.1",
                        deployment_id_sha256="08023494e81a761dd2973d3a876f82fe6830ebdc3c6d8a2cfa3d24a7796c5325")
        with self.assertRaisesRegex(contract.Invalid, "bootstrap previous identity differs"):
            self.verify()

    def test_data_bootstrap_previous_refuses_version_0_2_0(self):
        previous = self.data_bootstrap_previous()
        previous.update(version="0.2.0",
                        deployment_id_sha256="b3dea0a3aa8b32a16fc483c279e1c832d8159b7b407f42a131460f411e9736b4")
        with self.assertRaisesRegex(contract.Invalid, "bootstrap previous identity differs"):
            self.verify()

    def test_data_bootstrap_previous_refuses_missing_distributions(self):
        self.data_bootstrap_previous().pop("distributions")
        with self.assertRaisesRegex(contract.Invalid, "unexpected object fields"):
            self.verify()

    def test_data_bootstrap_previous_refuses_incomplete_distribution_inventory(self):
        original = self.data_bootstrap_previous()
        for missing in ("pineforge_data-0.3.0-py3-none-any.whl", "pineforge_data-0.3.0.tar.gz"):
            self.receipt["previous"] = copy.deepcopy(original)
            self.receipt["previous"]["distributions"].pop(missing)
            with self.subTest(missing=missing), self.assertRaisesRegex(contract.Invalid, "unexpected object fields"):
                self.verify()

    def test_data_bootstrap_previous_refuses_empty_or_null_distributions(self):
        previous = self.data_bootstrap_previous()
        for distributions in ({}, None, []):
            previous["distributions"] = distributions
            with self.subTest(distributions=distributions), self.assertRaisesRegex(contract.Invalid, "unexpected object fields"):
                self.verify()

    def test_data_bootstrap_previous_refuses_extra_distribution(self):
        previous = self.data_bootstrap_previous()
        previous["distributions"]["extra.whl"] = "0000000000000000000000000000000000000000000000000000000000000000"
        with self.assertRaisesRegex(contract.Invalid, "unexpected object fields"):
            self.verify()

    def test_data_bootstrap_previous_refuses_wrong_wheel_hash(self):
        previous = self.data_bootstrap_previous()
        previous["distributions"]["pineforge_data-0.3.0-py3-none-any.whl"] = "009b3e9976ae55fc290c725731cf1dd0266c9b3eb6f3353122c8bcdc05e497bc"
        previous["deployment_id_sha256"] = "83e8a707daccc5c75526e1419bd2b0f44e5477036b395d3500156bf0f4d2eeb5"
        with self.assertRaisesRegex(contract.Invalid, "bootstrap previous identity differs"):
            self.verify()

    def test_data_bootstrap_previous_refuses_wrong_sdist_hash(self):
        previous = self.data_bootstrap_previous()
        previous["distributions"]["pineforge_data-0.3.0.tar.gz"] = "029a2bd50f70ff46ebdf31f987260dec3123600ab5bf493741bbbd4e21aaacdc"
        previous["deployment_id_sha256"] = "cee2a7fef1cd296b6de3473b531938d7653d2efa511ab5d188f8a53072994a01"
        with self.assertRaisesRegex(contract.Invalid, "bootstrap previous identity differs"):
            self.verify()

    def test_data_bootstrap_previous_refuses_swapped_distribution_names(self):
        previous = self.data_bootstrap_previous()
        previous["distributions"] = {
            "pineforge_data-0.3.0-py3-none-any.whl": "f29a2bd50f70ff46ebdf31f987260dec3123600ab5bf493741bbbd4e21aaacdc",
            "pineforge_data-0.3.0.tar.gz": "609b3e9976ae55fc290c725731cf1dd0266c9b3eb6f3353122c8bcdc05e497bc",
        }
        previous["deployment_id_sha256"] = "7c24d8060b89adf87c9885ea2e8541aefff834dd252aaefd67890b6882278e21"
        with self.assertRaisesRegex(contract.Invalid, "bootstrap previous identity differs"):
            self.verify()

    def test_data_bootstrap_previous_refuses_wrong_source(self):
        self.data_bootstrap_previous()["source"] = "0000000000000000000000000000000000000000"
        with self.assertRaisesRegex(contract.Invalid, "bootstrap previous identity differs"):
            self.verify()

    def test_data_bootstrap_previous_refuses_wrong_image_digest(self):
        self.data_bootstrap_previous()["image_digest"] = "sha256:0000000000000000000000000000000000000000000000000000000000000000"
        with self.assertRaisesRegex(contract.Invalid, "bootstrap previous identity differs"):
            self.verify()

    def test_data_bootstrap_previous_refuses_wrong_deployment_hash(self):
        self.data_bootstrap_previous()["deployment_id_sha256"] = "0000000000000000000000000000000000000000000000000000000000000000"
        with self.assertRaisesRegex(contract.Invalid, "bootstrap deployment identity differs"):
            self.verify()

    def test_data_bootstrap_previous_refuses_hash_without_canonical_final_lf(self):
        self.data_bootstrap_previous()["deployment_id_sha256"] = "5b92247b57110c8942f0883ca2a0f401dedc80a381a03b4dcb62170c37779eeb"
        with self.assertRaisesRegex(contract.Invalid, "bootstrap deployment identity differs"):
            self.verify()

    def test_data_bootstrap_previous_refuses_other_provenance(self):
        previous = self.data_bootstrap_previous()
        for provenance in ("release-manifest", "", None, True):
            previous["provenance"] = provenance
            with self.subTest(provenance=provenance), self.assertRaisesRegex(contract.Invalid, "bootstrap previous identity differs"):
                self.verify()

    def test_data_bootstrap_previous_refuses_extra_key(self):
        self.data_bootstrap_previous()["extra"] = True
        with self.assertRaisesRegex(contract.Invalid, "unexpected object fields"):
            self.verify()

    def test_data_bootstrap_previous_refuses_each_missing_key(self):
        original = self.data_bootstrap_previous()
        for missing in ("provenance", "package", "version", "source", "image_digest", "deployment_id_sha256", "distributions"):
            self.receipt["previous"] = copy.deepcopy(original)
            self.receipt["previous"].pop(missing)
            with self.subTest(missing=missing), self.assertRaisesRegex(contract.Invalid, "unexpected object fields"):
                self.verify()

    def test_data_bootstrap_previous_refuses_facts_commit_value(self):
        self.data_bootstrap_previous()["facts_commit"] = "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
        with self.assertRaisesRegex(contract.Invalid, "unexpected object fields"):
            self.verify()

    def test_data_bootstrap_previous_refuses_facts_sha256_value(self):
        self.data_bootstrap_previous()["facts_sha256"] = "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
        with self.assertRaisesRegex(contract.Invalid, "unexpected object fields"):
            self.verify()

    def test_data_bootstrap_previous_refuses_null_facts_commit(self):
        self.data_bootstrap_previous()["facts_commit"] = None
        with self.assertRaisesRegex(contract.Invalid, "unexpected object fields"):
            self.verify()

    def test_data_bootstrap_previous_refuses_null_facts_sha256(self):
        self.data_bootstrap_previous()["facts_sha256"] = None
        with self.assertRaisesRegex(contract.Invalid, "unexpected object fields"):
            self.verify()

    def test_data_bootstrap_previous_refuses_preview_slot(self):
        previous = self.data_bootstrap_previous()
        # Exercise identity() directly too, so a later source/image check
        # cannot mask removal of the slot restriction.
        with self.assertRaisesRegex(contract.Invalid, "only valid for product data.previous"):
            receipts.identity(previous, consumer="data", slot="preview")
        self.receipt["preview"] = previous
        with self.assertRaisesRegex(contract.Invalid, "only valid for product data.previous"):
            self.verify()

    def test_data_bootstrap_previous_refuses_deployed_slot(self):
        previous = self.data_bootstrap_previous()
        with self.assertRaisesRegex(contract.Invalid, "only valid for product data.previous"):
            receipts.identity(previous, consumer="data", slot="deployed")
        self.receipt["deployed"] = previous
        with self.assertRaisesRegex(contract.Invalid, "only valid for product data.previous"):
            self.verify()

    def test_data_bootstrap_previous_needs_explicit_consumer_and_slot(self):
        for context in ({}, {"consumer": "data"}, {"slot": "previous"}):
            with self.subTest(context=context), self.assertRaisesRegex(contract.Invalid, "only valid for product data.previous"):
                receipts.identity(bootstrap_previous(), **context)

    def test_data_bootstrap_previous_refuses_facts_only_receipts(self):
        previous = self.data_bootstrap_previous()
        self.receipt.update(schema="pineforge/facts-consumer-receipt/v1",
                            facts={"commit": self.event["facts"]["commit"], "sha256": self.event["facts"]["sha256"]})
        self.receipt.pop("event_id")
        self.receipt.pop("release_version")
        self.event = None
        for consumer in ("web", "license"):
            self.receipt["consumer"] = consumer
            with self.subTest(consumer=consumer), self.assertRaisesRegex(contract.Invalid, "only valid for product data.previous"):
                self.verify()
        # Isolate facts_only from the independent consumer-role restriction.
        with self.assertRaisesRegex(contract.Invalid, "only valid for product data.previous"):
            receipts.identity(previous, consumer="data", slot="previous", facts_only=True)

    def test_bootstrap_scope_is_checked_before_identity_stage(self):
        original = copy.deepcopy(self.receipt)
        for state in ("pending", "pr_open", "testing", "ready", "merged", "deploying", "failed", "superseded", "skipped_by_policy"):
            for slot in ("preview", "deployed", "previous"):
                self.receipt = copy.deepcopy(original)
                self.receipt.update(state=state, consumer="web" if slot == "previous" else "data")
                self.receipt[slot] = bootstrap_previous()
                with self.subTest(state=state, slot=slot), self.assertRaisesRegex(contract.Invalid, "only valid for product data.previous"):
                    self.verify()

    def test_real_five_key_previous_still_passes_for_every_consumer(self):
        for consumer in ("offline", "hosted", "application", "web", "data", "license"):
            self.receipt["consumer"] = consumer
            with self.subTest(consumer=consumer):
                public = self.verify()
                self.assertEqual(public["state"], "verified")
                self.assertEqual(set(public["previous"]),
                                 {"source", "image_digest", "facts_commit", "facts_sha256", "deployment_id_sha256"})

    def test_real_previous_with_provenance_is_refused(self):
        self.receipt["consumer"] = "data"
        for provenance in ("pre-manifest-bootstrap", "release-manifest", None):
            self.receipt["previous"]["provenance"] = provenance
            with self.subTest(provenance=provenance), self.assertRaisesRegex(contract.Invalid, "unexpected object fields"):
                self.verify()

    def test_example_builder_and_documented_examples_use_the_hub_validator(self):
        self.receipt = receipt_example.build_receipt(self.event)
        self.assertEqual(self.verify()["state"], "verified")
        facts = {"commit": "e" * 40, "sha256": "f" * 64}
        for role in ("web", "license"):
            obj = receipt_example.build_receipt(consumer=role, facts=facts)
            public = receipts.validate_receipt(self, self.repo, obj, None, receipt_example.example_policy(role), self.run)
            self.assertEqual(public["facts"], facts)
            self.assertNotIn("event_id", obj)
            self.assertNotIn("release_version", obj)
            self.assertIsNone(public["deployed"]["image_digest"])
        doc = (ROOT / "docs/release-chain.md").read_text().split("## Consumer receipt contract v1\n", 1)[1].split("## Supervisor configuration", 1)[0]
        examples = [json.loads(raw) for raw in re.findall(r"```json\n(.*?)\n```", doc, re.S)]
        reports = [obj for obj in examples if obj.get("schema") in (receipts.PRODUCT_SCHEMA, receipts.FACTS_SCHEMA)]
        self.assertEqual(len(reports), 2)
        self.assertEqual(reports[0], receipt_example.build_receipt(self.event))
        self.assertEqual(reports[1], receipt_example.build_receipt(consumer="license", facts=facts))
        for obj in reports:
            event = self.event if obj["schema"] == receipts.PRODUCT_SCHEMA else None
            self.assertEqual(receipts.validate_receipt(self, self.repo, obj, event, self.policy, self.run)["state"], "verified")

    def test_facts_only_signal_has_exact_four_keys_and_needs_no_product_role(self):
        with patch.dict(os.environ, {"RELEASE_READY_CONSUMERS": "", "FACTS_LICENSE_DISPATCH_ENABLED": "true",
                                    "FACTS_WEB_DISPATCH_ENABLED": "false"}):
            enabled = pipeline.receipt_roles()
        self.assertEqual(enabled, ["license"])
        signal = {"schema": "pineforge/consumer-signal/v1", "consumer": "license", "release_version": None, "run_id": 90}
        self.assertEqual(receipts.signal_targets(signal, enabled), [{"consumer": "license", "run_id": "90"}])
        for bad in ({**signal, "state": "verified"}, {**signal, "consumer": "offline"}, {**signal, "run_id": True}):
            with self.assertRaises(contract.Invalid):
                receipts.signal_targets(bad, enabled)

    def test_policy_named_artifact_requires_the_single_contract_file_and_matching_digest(self):
        route = f"repos/{self.repo}/actions/runs/90/artifacts?per_page=100&page=1"
        policy = receipt_example.example_policy()
        for names in (("release-receipt.json",), ("receipt.json",), ("release-receipt.json", "extra.json")):
            packed = io.BytesIO()
            with zipfile.ZipFile(packed, "w") as zipped:
                for name in names:
                    zipped.writestr(name, contract.canonical(self.receipt))
            raw = packed.getvalue()
            metadata = {"id": 9, "name": policy["artifact"], "expired": False, "digest": "sha256:" + contract.sha256(raw)}
            self.api_data[route] = {"artifacts": [metadata]}
            with patch.object(self, "request", return_value=raw, create=True):
                if names == ("release-receipt.json",):
                    self.assertEqual(receipts.fetch_artifact(self, self.repo, self.run, policy), self.receipt)
                else:
                    with self.assertRaises(contract.Invalid):
                        receipts.fetch_artifact(self, self.repo, self.run, policy)
                metadata["digest"] = "sha256:" + "0" * 64
                with self.assertRaises(contract.Invalid):
                    receipts.fetch_artifact(self, self.repo, self.run, policy)
            metadata["name"] += "-90"
            self.assertIsNone(receipts.fetch_artifact(self, self.repo, self.run, policy))

    def test_facts_only_collector_needs_no_product_release_and_keeps_full_evidence_gates(self):
        facts_raw = contract.canonical(facts_for(self.manifest))
        facts = {"commit": "e" * 40, "sha256": contract.sha256(facts_raw)}
        store = MemoryStore()
        self.api_data[f"repos/{self.repo}"] = {"full_name": self.repo}
        self.api_data[f"repos/{self.repo}/actions/runs/90"] = self.run
        self.api_data[f"repos/{contract.HUB}/git/ref/heads/main"] = {"object": {"sha": "f" * 40}}
        self.api_data[f"repos/{contract.HUB}/compare/{facts['commit']}...{'f' * 40}"] = {"status": "ahead"}
        with patch.dict(os.environ, {"TARGET_REPOSITORY": "fixture"}), \
                patch.object(receipts, "profile", return_value=self.policy), \
                patch.object(self, "file", return_value=facts_raw, create=True), \
                patch.object(receipts, "fetch_artifact") as fetch:
            for role in ("license", "web"):
                obj = receipt_example.build_receipt(consumer=role, facts=facts)
                fetch.return_value = obj
                receipts.collect(self, self, store, role, 90)
                receipts.collect(self, self, store, role, 90)
            self.assertEqual(set(store.rows), {pipeline.FACTS_RECEIPTS_TAG})
            self.assertEqual(len(store.assets), 2)
            self.assertTrue(store.rows[pipeline.FACTS_RECEIPTS_TAG]["draft"])
            for raw in store.assets.values():
                self.assertNotIn("event_id", contract.decode(raw))
            obj = receipt_example.build_receipt(consumer="license", facts=facts)
            obj["deployed"]["facts_sha256"] = "0" * 64
            fetch.return_value = obj
            with self.assertRaises(contract.Invalid):
                receipts.collect(self, self, store, "license", 90)
            obj = receipt_example.build_receipt(consumer="license", facts={**facts, "sha256": "0" * 64})
            fetch.return_value = obj
            with self.assertRaises(contract.Invalid):
                receipts.collect(self, self, store, "license", 90)
            fetch.return_value = receipt_example.build_receipt(consumer="license", facts=facts)
            comparison = f"repos/{contract.HUB}/compare/{facts['commit']}...{'f' * 40}"
            self.api_data[comparison] = {"status": "diverged"}
            with self.assertRaises(contract.Invalid):
                receipts.collect(self, self, store, "license", 90)
            self.api_data[comparison] = {"status": "ahead"}
            self.api_data[f"repos/{self.repo}/actions/runs/2/attempts/1/jobs?per_page=100&page=1"]["jobs"].pop()
            with self.assertRaises(contract.Invalid):
                receipts.collect(self, self, store, "license", 90)

    def test_red_missing_failed_cancelled_and_skipped_e2e_job_cannot_report_verified(self):
        route = f"repos/{self.repo}/actions/runs/2/attempts/1/jobs?per_page=100&page=1"
        original = copy.deepcopy(self.api_data[route])
        for result in ("missing", "failure", "cancelled", "skipped"):
            self.api_data[route] = copy.deepcopy(original)
            if result == "missing":
                self.api_data[route]["jobs"].pop()
            else:
                self.api_data[route]["jobs"][1]["conclusion"] = result
            with self.subTest(result=result), self.assertRaises(contract.Invalid):
                self.verify()

    def test_green_after_merge_stale_source_wrong_digest_and_invented_inventory_are_red(self):
        original = copy.deepcopy(self.receipt)
        mutations = (
            lambda: self.receipt["deployed"].update(image_digest="sha256:" + "f" * 64),
            lambda: self.receipt["preview"].update(source="f" * 40),
            lambda: self.receipt["e2e"].update(expected=["e2e/one"]),
            lambda: self.api_data[f"repos/{self.repo}/actions/runs/2/attempts/1/jobs?per_page=100&page=1"]["jobs"][-1].update(completed_at="2020-01-01T00:06:00Z"))
        for mutation in mutations:
            self.receipt = copy.deepcopy(original)
            mutation()
            with self.assertRaises(contract.Invalid):
                self.verify()

    def test_duplicate_old_receipt_is_idempotent_and_cannot_regress_verified(self):
        verified = self.verify()
        self.assertFalse(receipts.transition(verified, copy.deepcopy(verified)))
        self.assertFalse(receipts.transition(verified, {**verified, "sequence": 6, "state": "pending"}))
        with self.assertRaises(contract.Invalid):
            receipts.transition(verified, {**verified, "attempt": 2, "sequence": 1, "state": "pending"})

    def test_collector_repairs_dropped_callback_and_separates_facts_only_completion(self):
        facts = facts_for(self.manifest)
        original = contract.canonical(facts)
        self.manifest["facts"]["sha256"] = contract.sha256(original)
        self.event = contract.payload(contract.canonical(self.manifest))
        self.receipt["event_id"] = self.event["event_id"]
        for name in ("preview", "deployed"):
            self.receipt[name]["facts_sha256"] = contract.sha256(original)
        store = MemoryStore(self.manifest)
        row = store.get("v1.6.0")
        row["draft"] = False
        store.put(row, contract.ASSET, contract.canonical(self.manifest))
        self.api_data[f"repos/{self.repo}"] = {"full_name": self.repo}
        self.run["status"] = "completed"
        self.api_data[f"repos/{self.repo}/actions/runs/{self.run['id']}"] = self.run
        self.api_data[f"repos/{self.repo}/actions/artifacts?name={self.policy['artifact']}&per_page=100&page=1"] = {
            "artifacts": [{"id": 1, "name": self.policy["artifact"], "expired": False,
                           "workflow_run": {"id": self.run["id"]}}]}
        owner = self
        newer = (json.dumps(facts, indent=2) + "\n").encode()
        class Hub:
            def api(self, route, **kwargs):
                if route == f"repos/{contract.HUB}/git/ref/heads/main":
                    return {"object": {"sha": "f" * 40}}
                prefix = f"repos/{contract.HUB}/compare/"
                if not route.startswith(prefix):
                    raise AssertionError("unexpected hub request")
                return {"status": "ahead" if route.endswith("f" * 40) else "identical"}

            def file(self, repo, commit, path):
                return newer if commit == "f" * 40 else original
        with patch.dict(os.environ, {"TARGET_REPOSITORY": "fixture"}), patch.object(receipts, "profile", return_value=self.policy), \
                patch.object(receipts, "fetch_artifact", side_effect=lambda *args: copy.deepcopy(owner.receipt)):
            receipts.collect(self, Hub(), store, "offline")
            first = pipeline.receipts(store, row, self.event["event_id"])["offline"]
            receipts.collect(self, Hub(), store, "offline")
            self.assertEqual(pipeline.receipts(store, row, self.event["event_id"])["offline"], first)
            self.receipt.update(schema="pineforge/facts-consumer-receipt/v1", consumer="web",
                                facts={"commit": "f" * 40, "sha256": contract.sha256(newer)})
            self.receipt.pop("event_id")
            self.receipt.pop("release_version")
            for name in ("preview", "deployed"):
                self.receipt[name].update(facts_commit="f" * 40, facts_sha256=contract.sha256(newer))
            receipts.collect(self, Hub(), store, "web")
        self.assertTrue(any(asset["name"].startswith("facts-consumer-web-") for asset in store.facts()["assets"]))
        self.assertNotIn("web", pipeline.receipts(store, row, self.event["event_id"]))


class OtherMarketsBindingTests(unittest.TestCase):
    def test_facts_receipt_validation_accepts_both_shapes_and_rejects_bad_aggregate(self):
        class Hub:
            def file(self, repo, commit, path):
                if (repo, commit, path) != (contract.HUB, "e" * 40, "facts/facts.json"):
                    raise AssertionError("unexpected facts source")
                return self.raw

            def api(self, route):
                if route == f"repos/{contract.HUB}/git/ref/heads/main":
                    return {"object": {"sha": "e" * 40}}
                if route == f"repos/{contract.HUB}/compare/{'e' * 40}...{'e' * 40}":
                    return {"status": "identical"}
                raise AssertionError("unexpected canonical history request")

        hub = Hub()
        for factory in (aggregate_facts, legacy_facts):
            hub.raw = contract.canonical(factory())
            target = {"commit": "e" * 40, "sha256": hashlib.sha256(hub.raw).hexdigest()}
            with self.subTest(shape=factory.__name__):
                self.assertIsNone(receipts.validate_facts_target(hub, target))
        bad = aggregate_facts()
        bad["scoreboard"]["otherMarkets"]["symbol"] = "PRIVATE:INDEX"
        hub.raw = contract.canonical(bad)
        target["sha256"] = hashlib.sha256(hub.raw).hexdigest()
        with self.assertRaisesRegex(InputError, r"^facts schema validation failed \(additionalProperties\)$"):
            receipts.validate_facts_target(hub, target)

    def test_bind_and_retain_accept_both_shapes_and_bind_exact_bytes(self):
        for factory in (aggregate_facts, legacy_facts):
            with self.subTest(shape=factory.__name__):
                facts = factory()
                score = facts["releases"]["1.0.1"]["scoreboard"]
                versions = {role: {"version": "1.0.1", "commit":score[role + "Commit"]} for role in ("engine", "codegen")}
                raw = contract.canonical(facts)
                expected = {"commit": "e" * 40, "path": "facts/facts.json",
                            "sha256": hashlib.sha256(raw).hexdigest(), "release_key": "1.0.1"}
                self.assertEqual(contract.bind_facts(raw, "e" * 40, "1.0.1", versions), expected)
                manifest = {"facts": expected, "prerelease": False}
                self.assertEqual(contract.retain_facts(manifest, raw, raw), expected["sha256"])
                newer = copy.deepcopy(facts)
                newer["scoreboard"]["pairs"][0]["hardProbes"] = 0
                newer["scoreboard"]["hardLane"] = next(
                    (copy.deepcopy(p) for p in newer["scoreboard"]["pairs"] if p["hardProbes"]), None)
                installed = contract.canonical(newer)
                self.assertEqual(contract.retain_facts(manifest, raw, installed),
                                 hashlib.sha256(installed).hexdigest())

    def test_binding_refuses_identity_payload_and_inconsistent_aggregate_before_binding(self):
        facts = aggregate_facts()
        release = facts["releases"]["1.0.1"]["scoreboard"]
        versions = {role: {"version": "1.0.1", "commit":release[role + "Commit"]} for role in ("engine", "codegen")}
        original = contract.canonical(facts)
        manifest = {"prerelease": False, "facts": {
            "release_key": "1.0.1", "sha256": hashlib.sha256(original).hexdigest()}}
        for location in ("active", "release"):
            for identity in (True, False):
                with self.subTest(location=location, identity=identity):
                    bad = copy.deepcopy(facts)
                    score = bad["scoreboard"] if location == "active" else bad["releases"]["1.0.1"]["scoreboard"]
                    score["otherMarkets"].update({"symbol": "PRIVATE:INDEX"} if identity else {"hardProbes": 6})
                    raw = contract.canonical(bad)
                    message = ("facts schema validation failed (additionalProperties)" if identity
                               else "hard probes exceed other markets")
                    with self.assertRaisesRegex(InputError, "^" + re.escape(message) + "$"):
                        contract.bind_facts(raw, "e" * 40, "1.0.1", versions)
                    # Retention validates the installed document; release-entry
                    # immutability is a separate earlier contract guard.
                    pinned = dict(manifest, facts=dict(manifest["facts"], sha256=hashlib.sha256(raw).hexdigest()))
                    with self.assertRaisesRegex(InputError, "^" + re.escape(message) + "$"):
                        contract.retain_facts(pinned, raw, raw)

    def test_binding_keeps_source_commit_and_release_entry_guards(self):
        facts = aggregate_facts()
        raw = contract.canonical(facts)
        versions = {role: {"version": "1.0.1", "commit":"f" * 40} for role in ("engine", "codegen")}
        with self.assertRaisesRegex(contract.Invalid, "^release facts source commit differs$"):
            contract.bind_facts(raw, "e" * 40, "1.0.1", versions)
        manifest = {"prerelease": False, "facts": {
            "release_key": "1.0.1", "sha256": hashlib.sha256(raw).hexdigest()}}
        changed = copy.deepcopy(facts)
        changed["releases"]["1.0.1"]["scoreboard"]["otherMarkets"]["hardProbes"] = 1
        with self.assertRaisesRegex(contract.Invalid, "^release facts entry changed$"):
            contract.retain_facts(manifest, raw, contract.canonical(changed))


class ImmutableAssetTests(unittest.TestCase):
    def test_real_store_put_refuses_replacement_and_verifies_upload_readback(self):
        class Store(pipeline.Store):
            def __init__(self):
                self.raw = None
                self.client, self.seen = self, {}

            def read(self, row, name):
                return self.raw

            def request(self, url, **kwargs):
                self.raw = kwargs["data"]
        store = Store()
        store.put({"id": 1}, "release-manifest.json", b"original\n")
        store.put({"id": 1}, "release-manifest.json", b"original\n")
        with self.assertRaises(contract.Invalid):
            store.put({"id": 1}, "release-manifest.json", b"changed\n")
        self.assertEqual(store.raw, b"original\n")
        store.raw = None
        with patch.object(store, "request", side_effect=lambda *args, **kwargs: None), self.assertRaises(contract.Invalid):
            store.put({"id": 1}, "release-manifest.json", b"original\n")


class BindingVersionTests(unittest.TestCase):
    def test_binding_refuses_beta_release_version(self):
        with self.assertRaisesRegex(
                ValueError,
                r"rejected version '1\.6\.0-beta\.1': expected X\.Y\.Z or X\.Y\.Z-rc\.N"):
            fixture_manifest("1.6.0-beta.1")


if __name__ == "__main__":
    unittest.main()
