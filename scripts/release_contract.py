#!/usr/bin/env python3
"""Immutable release-ready/v1 bytes and the section 3.2 dispatch contract.

The manifest is canonical UTF-8 JSON plus LF, with neither event_id nor manifest
(both contain its hash). Delivery attempts never change these bytes or run_id.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re

import release_pair as pair
from release_sources import RELEASE_TAG

HUB = "pineforge-4pass/pineforge-release"
IMAGE_OLD = "ghcr.io/pineforge-4pass/pineforge-release"
IMAGE_NEW = "ghcr.io/tunaxis/pineforge-release"
IMAGES = (IMAGE_OLD, IMAGE_NEW)
# Producers and pullers stay on the old path until rename day.
IMAGE = IMAGE_OLD
SCHEMA = "pineforge/release-ready/v1"
ASSET = "release-manifest.json"
CANDIDATE = "release-candidate.json"
ROLES = ("offline", "hosted", "application", "web", "data", "license", "compute")
DELIVERY_ONLY = ("compute",)
RECEIPT_ROLES = tuple(role for role in ROLES if role not in DELIVERY_ONLY)
EVENT_TYPES = {
    "offline": "pineforge-release",
    "hosted": "pineforge-release",
    "application": "pineforge-release",
    "web": "pineforge-release",
    "data": "pineforge-release",
    "license": "pineforge-release",
    "compute": "release-pair",
}
SHA = r"[0-9a-f]{64}"
COMMIT = r"[0-9a-f]{40}"
MANIFEST_KEYS = {"schema", "release_version", "prerelease", "hub_commit", "versions", "image", "facts", "run_id"}
_INVENTORIES_UNSET = object()


class Invalid(ValueError):
    pass


class Pending(Exception):
    """A real 404 or a legitimately unfinished prerequisite, never an API error."""


def require(condition, message):
    if not condition:
        raise Invalid(message)


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                       allow_nan=False) + "\n").encode("utf-8")


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def decode(raw):
    def unique(pairs):
        out = {}
        for key, value in pairs:
            require(key not in out, "duplicate JSON key")
            out[key] = value
        return out
    try:
        return json.loads(raw, object_pairs_hook=unique,
                          parse_constant=lambda _: require(False, "nonfinite JSON number"))
    except (ValueError, UnicodeError, RecursionError) as error:
        raise Invalid("invalid JSON") from error


def keys(obj, names):
    require(type(obj) is dict and set(obj) == set(names), "unexpected object fields")


def match(pattern, value):
    require(isinstance(value, str) and re.fullmatch(pattern, value) is not None, "malformed identity")
    return value


def positive(value):
    require(type(value) is int and 0 < value <= 2**53 - 1, "expected positive integer")


def version(value):
    v = pair.parse(value)
    require(str(v) == value, "version must be bare canonical semver")
    return v


def parity_capable(release):
    # parity_bundle uses the byte primitives above; import the cutoff lazily
    # so the shared byte contract does not introduce an import cycle.
    from parity_bundle import PARITY_CAPABILITY_FROM
    return version(release) >= version(PARITY_CAPABILITY_FROM)


def validate_parity(engine, inventories=_INVENTORIES_UNSET):
    """Bind the exact wire identity to its source commit and canonical bytes."""
    from parity_bundle import (DESCRIPTOR_NAME, DESCRIPTOR_SCHEMA, SUMS_NAME,
                               payload_name, sums_bytes)
    identity = engine.get("parity") if type(engine) is dict else None
    require(type(identity) is dict, "parity capability missing for release")
    keys(engine, ("version", "tag", "commit", "parity"))
    keys(identity, ("schema", "source_manifest_sha256", "engine_commit", "payload_sha256",
                    "descriptor_sha256", "sums_sha256"))
    require(identity["schema"] == DESCRIPTOR_SCHEMA, "parity identity differs from manifest")
    match(COMMIT, engine["commit"])
    match(COMMIT, identity["engine_commit"])
    require(identity["engine_commit"] == engine["commit"], "parity identity differs from engine commit")
    for field in ("source_manifest_sha256", "descriptor_sha256", "sums_sha256"):
        match(SHA, identity[field])
    payload_hashes = identity["payload_sha256"]
    # Which names these are is the engine's own list; the build compares them with the tagged source.
    require(type(payload_hashes) is dict and bool(payload_hashes)
            and all(payload_name(name) for name in payload_hashes),
            "parity inventory differs from candidate")
    for value in payload_hashes.values():
        match(SHA, value)
    descriptor = {key: identity[key] for key in
                  ("schema", "source_manifest_sha256", "engine_commit", "payload_sha256")}
    descriptor_raw = canonical(descriptor)
    require(sha256(descriptor_raw) == identity["descriptor_sha256"], "parity descriptor hash differs")
    require(sha256(sums_bytes(descriptor_raw, payload_hashes)) == identity["sums_sha256"],
            "parity SUMS hash differs")
    if inventories is not _INVENTORIES_UNSET:
        inventory = inventories.get("parity") if type(inventories) is dict else None
        require(type(inventory) is dict
                and set(inventory) == {DESCRIPTOR_NAME, SUMS_NAME, *payload_hashes},
                "parity inventory differs from candidate")
        require({name: inventory[name] for name in payload_hashes} == payload_hashes,
                "parity inventory differs from candidate")
        require(inventory[DESCRIPTOR_NAME] == identity["descriptor_sha256"],
                "parity descriptor hash differs")
        require(inventory[SUMS_NAME] == identity["sums_sha256"], "parity SUMS hash differs")
    return identity


def parity_child_digests(image):
    require(type(image) is dict, "parity child proof missing")
    children = {arch: image.get(arch + "_digest") for arch in ("amd64", "arm64")}
    require(all(value is not None for value in children.values()), "parity child proof missing")
    digests = [image.get("digest"), *children.values()]
    require(all(isinstance(value, str) and re.fullmatch("sha256:" + SHA, value) is not None
                for value in digests) and len(set(digests)) == 3,
            "parity child digest not verified")
    return children


def validate(manifest):
    keys(manifest, MANIFEST_KEYS)
    require(manifest["schema"] == SCHEMA, "unsupported release schema")
    v = version(manifest["release_version"])
    require(type(manifest["prerelease"]) is bool and manifest["prerelease"] == v.prerelease,
            "contradictory prerelease flag")
    match(COMMIT, manifest["hub_commit"])
    positive(manifest["run_id"])
    versions = manifest["versions"]
    keys(versions, ("engine", "codegen", "hpo"))
    e, c, h = (versions[name] for name in ("engine", "codegen", "hpo"))
    if parity_capable(str(v)):
        require(not (type(e) is dict and set(e) == {"version", "tag", "commit"}),
                "legacy manifest predates parity capability")
        validate_parity(e)
    else:
        keys(e, ("version", "tag", "commit"))
    keys(c, ("version", "pypi_version", "commit", "sdist_sha256", "npm_version", "npm_integrity"))
    version(e["version"])
    cv = version(c["version"])
    require(e["tag"] == "v" + e["version"], "unexpected engine tag")
    require(c["pypi_version"] == cv.pep440 and c["npm_version"] == str(cv), "codegen delivery versions differ")
    match(SHA, c["sdist_sha256"])
    match(r"sha512-[A-Za-z0-9+/]{86}==", c["npm_integrity"])
    integrity = base64.b64decode(c["npm_integrity"][7:], validate=True)
    require(base64.b64encode(integrity).decode("ascii") == c["npm_integrity"][7:],
            "invalid npm integrity")
    for item in (e, c):
        match(COMMIT, item["commit"])
    if pair.hpo_pairing(v):
        keys(h, ("version", "package_version", "tag", "commit", "wheel_sha256", "sdist_sha256"))
        hv = version(h["version"])
        require(h["package_version"] == hv.pep440 and h["tag"] == "v" + hv.pep440, "unexpected HPO package spelling")
        match(COMMIT, h["commit"])
        for name in ("wheel_sha256", "sdist_sha256"):
            match(SHA, h[name])
    else:
        require(h is None, "HPO must be explicitly null before cutoff")
    pair.check(str(v), e["version"], c["version"], hpo=h["version"] if h else "")
    image = manifest["image"]
    keys(image, ("repository", "digest", "amd64_digest", "arm64_digest"))
    require(isinstance(image["repository"], str) and image["repository"] in IMAGES,
            "unexpected image repository")
    for name in ("digest", "amd64_digest", "arm64_digest"):
        match("sha256:" + SHA, image[name])
    require(len({image[name] for name in ("digest", "amd64_digest", "arm64_digest")}) == 3,
            "image index and architecture identities must be distinct")
    facts = manifest["facts"]
    keys(facts, ("commit", "path", "sha256", "release_key"))
    match(COMMIT, facts["commit"])
    match(SHA, facts["sha256"])
    # The measured numbers belong to the pair, whichever hpo the image carries.
    require(facts["path"] == "facts/facts.json" and facts["release_key"] == e["version"], "unexpected facts identity")
    return manifest


def payload(raw):
    manifest = validate(decode(raw))
    require(canonical(manifest) == raw, "noncanonical manifest bytes")
    digest = sha256(raw)
    return {**manifest, "event_id": "sha256:" + digest, "manifest": {"asset": ASSET, "sha256": digest}}


def validate_candidate(obj):
    keys(obj, ("schema", "release_version", "hub_commit", "versions", "inventories", "image", "verification", "sources", "run_id"))
    require(obj["schema"] == "pineforge/release-candidate/v1", "invalid candidate schema")
    v = version(obj["release_version"])
    match(COMMIT, obj["hub_commit"])
    positive(obj["run_id"])
    pins = obj["versions"]
    pair.check(str(v), pins["engine"]["version"], pins["codegen"]["version"], hpo=pins["hpo"]["version"] if pins["hpo"] else "")
    capable = parity_capable(str(v))
    if capable:
        validate_parity(pins["engine"], obj["inventories"])
        children = parity_child_digests(obj["image"])
        require(type(obj["verification"]) is dict and set(obj["verification"]) == {"amd64", "arm64"},
                "parity child proof missing")
    keys(obj["verification"], ("amd64", "arm64"))
    for arch, result in obj["verification"].items():
        if capable:
            require(type(result) is dict, "parity child proof missing")
        match(SHA, result["backtest_sha256"])
        positive(result["trades"])
        if pins["hpo"]:
            require(type(result["hpo_trials"]) is int and result["hpo_trials"] == 9, "HPO smoke incomplete")
            match(SHA, result["hpo_sha256"])
        if capable:
            child = result.get("parity")
            require(type(child) is dict and set(child) == {"image_digest", "identity", "inventory"},
                    "parity child proof missing")
            require(child["image_digest"] == children[arch], "parity child digest not verified")
            require(child["identity"] == pins["engine"]["parity"], "parity descriptor identity differs")
            require(child["inventory"] == obj["inventories"]["parity"], "parity installed file inventory differs")
    keys(obj["sources"], ("release_tag", "list_asset", "list_sha256", "amd64_sha256", "arm64_sha256"))
    for name in ("list_sha256", "amd64_sha256", "arm64_sha256"):
        match(SHA, obj["sources"][name])
    return obj


def pair_payload(manifest_raw, candidate_raw):
    """P04/P05: validate the published pair and hash its untouched asset bytes."""
    manifest = payload(manifest_raw)
    candidate = validate_candidate(decode(candidate_raw))
    require(all(manifest[name] == candidate[name]
                for name in ("release_version", "image", "hub_commit", "run_id")),
            "manifest does not bind this candidate")
    capable = parity_capable(manifest["release_version"])
    if capable:
        require(manifest["versions"]["engine"]["parity"] == candidate["versions"]["engine"]["parity"],
                "parity identity differs from manifest")
    for role in ("engine", "codegen", "hpo"):
        actual = manifest["versions"][role]
        expected = candidate["versions"][role]
        if role == "engine" and capable:
            # The explicit equality above owns parity; compare the remaining
            # producer fields without a second, generic parity refusal.
            actual = {key: value for key, value in actual.items() if key != "parity"}
            expected = {key: value for key, value in expected.items() if key != "parity"}
        if role == "codegen":
            # npm is resolved during finalization, after the candidate is built.
            actual = {key: value for key, value in actual.items() if key not in ("npm_version", "npm_integrity")}
        require(actual == expected, "manifest producer identity differs from candidate")
    sources = candidate["sources"]
    # Only public source-bundle identities can enter the event. No arbitrary
    # repository, URL, deployment name or private path is copied from a candidate.
    match(RELEASE_TAG, sources["release_tag"])
    match(r"set-[0-9]{2,}\.SOURCES\.list", sources["list_asset"])
    base = f"https://github.com/{HUB}/releases/download/v{manifest['release_version']}/"
    return {
        "pair_id": manifest["release_version"],
        "engine_tag": manifest["versions"]["engine"]["tag"],
        "codegen_tag": "v" + manifest["versions"]["codegen"]["version"],
        "hpo_tag": manifest["versions"]["hpo"]["tag"] if manifest["versions"]["hpo"] else None,
        "receipt_url": base + ASSET,
        "receipt_sha256": sha256(manifest_raw),
        "source_sets": [sources],
        "build": {
            "prerelease": manifest["prerelease"], "hub_commit": manifest["hub_commit"],
            "run_id": manifest["run_id"], "image": manifest["image"],
            "candidate_url": base + CANDIDATE, "candidate_sha256": sha256(candidate_raw),
        },
    }


def validate_payload(event, raw):
    keys(event, MANIFEST_KEYS | {"event_id", "manifest"})
    require(event == payload(raw), "payload differs from immutable manifest")
    # Python treats true == 1, so validate the original fields as well.
    validate({key: event[key] for key in MANIFEST_KEYS})
    return event


def bind_facts(raw, commit, release, versions):
    # Import lazily so the byte contract is usable by consumers without jsonschema.
    from facts_validate import validate_facts
    facts = decode(raw)
    validate_facts(facts)
    match(COMMIT, commit)
    # Prerelease measurements are not exported under releases[rc]. Bind the
    # validated main snapshot bytes, without substituting them for stable proof.
    if version(release).prerelease:
        return {"commit": commit, "path": "facts/facts.json", "sha256": sha256(raw), "release_key": release}
    # Engine and codegen are what is measured: an image with a later hpo binds its pair's entry.
    release = versions["engine"]["version"]
    entry = facts["releases"].get(release)
    if entry is None:
        raise Pending("measured immutable release facts unavailable")
    scoreboard = entry["scoreboard"]
    for role in ("engine", "codegen"):
        require(scoreboard[role + "Commit"] == versions[role]["commit"], "release facts source commit differs")
    require(scoreboard["graded"] > 0, "release facts have no graded evidence")
    return {"commit": commit, "path": "facts/facts.json", "sha256": sha256(raw), "release_key": release}


def retain_facts(manifest, manifest_raw, installed_raw):
    """Consumers may keep newer verified canonical facts only with the same release entry."""
    a, b = decode(manifest_raw), decode(installed_raw)
    key = manifest["facts"]["release_key"]
    require(sha256(manifest_raw) == manifest["facts"]["sha256"], "release facts digest differs")
    if manifest["prerelease"] and key not in a["releases"]:
        require(installed_raw == manifest_raw, "prerelease without measured entry requires pinned facts bytes")
    else:
        require(key in a["releases"] and a["releases"][key] == b["releases"].get(key), "release facts entry changed")
    from facts_validate import validate_facts
    validate_facts(b)
    return sha256(installed_raw)
