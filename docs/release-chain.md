# Automatic release hub

This implements briefs 1 (hub reconciliation) and 2 of the 2026-10-16 release
chain design. Engine/codegen/HPO remain the producers. `release_pair.py` remains
the authority for semver order, lockstep, HPO's later patches on a released pair
and the HPO `1.6.0-rc.1` cutoff. The
hub does not create producer versions or consumer commits, merge consumer PRs,
or deploy consumers.

## Release runner isolation

These release and facts-automation
jobs use the literal `runs-on: ubuntu-latest`, a standing exception
for pineforge-release:

| Workflow | Jobs |
|---|---|
| `facts-descriptions.yml` | `descriptions` |
| `facts-fanout.yml` | `web`, `license` |
| `handle-upstream.yml` | `bump` |
| `publish.yml` | `tag-guard`, `prepare`, `publish`, `failure-report` |
| `release-finalize.yml` | `finalize`, `notify-consumers` |
| `release-receipts.yml` | `plan`, `verify` |
| `release-reconcile.yml` | `producers` |
| `release-rollback.yml` | `restore` |

The former release class has its own runner group restricted to selected workflows at protected
refs, its own no-role service account, and one job per runner, with nothing shared
with PR classes. Secret-bearing jobs and jobs that build artifacts later published
by a release job formerly belonged in this class. `prepare`, receipt `plan`, and
`failure-report` also hold the automatic `GITHUB_TOKEN` through `github.token`,
with Contents or Issues write access. The `publish.yml` reusable
`notify-consumers` caller obtains its runners from `release-finalize.yml`.

`pull_request` and `pull_request_target` workflows must never use this class.
The PR jobs in `python-test.yml` and `facts-validate.yml` also use GitHub-hosted runners.
Their `authz` jobs use `runs-on: ubuntu-24.04`; the other PR jobs use
`runs-on: ubuntu-latest` by the same standing exception, with these CI runner assignments:
`python-test.yml` jobs `changes`, `fingerprint-canonical`, `description-renderer`,
`release-ready-replay` and `release-ready` use `runs-on: ubuntu-24.04` for every
configured event, including pushes to `main` and `master`.
`facts-validate.yml` job `validate` uses `runs-on: ubuntu-24.04` for pull requests
and pushes to `main`.
The hub runs these jobs on GitHub-hosted runners without waiting for
the release pool. These hosted jobs do not require a release runner group allowlist.

Publication admits runs at `refs/heads/main` only. Publication
uses `workflow_dispatch` on `main` with an explicit existing tag input;
`tag-guard` fails any other workflow ref and is a required dependency of every
later job. With Contents read access and no secrets, it checks out main with
full history and no persisted credentials. It validates the complete
`vX.Y.Z` / `vX.Y.Z-rc.N` pattern before using the input in git, fetches tags and
main, verifies that the tag exists and peels to a commit, and requires that
commit to be an ancestor of `refs/remotes/origin/main` (named in full: a tag
called `origin/main` cannot stand in for it). Both tagged checkouts use the guard's
verified commit SHA, with no persisted credentials, so moving a tag between
jobs cannot change the tree built. A failed or skipped guard prevents
finalization; failure reporting first refuses to check out or run repository
code unless the guard succeeded.
The publication job also requires the tag to equal `v` plus the checked-out
`VERSION`, reads component pins from the annotated tag message (with the existing
pair-version or legacy fallback), and applies the pairing rule before building.
The reusable `release-finalize.yml` call inherits the caller's main ref.
Tag pushes, release events and `workflow_run` do not start publication.

## Receive, verify and replay

`handle-upstream.yml` still accepts `engine-release`, `codegen-release` and
`hpo-release` with `{version, prerelease?, run_id?}`. Version is a string,
prerelease is a JSON boolean, and a supplied run ID is a positive JSON integer.
HPO accepts semver or PEP 440; HPO release tags/assets use PEP 440. Each event's
own published artifacts are verified before the existing partner/pair decision.
Incomplete lockstep waits. An HPO event also reads the two gitlinks in HPO's
tagged source, which name the engine and codegen commits it was built with. When
these are the tags of an earlier patch of the same X.Y, HPO and the image go
further alone on that pair. Invalid flags, source mismatches, authentication,
rate limits and transport failures fail visibly.

`release-reconcile.yml` wakes hourly or manually. It paginates the
three fixed producer repositories, excludes drafts/prereleases/non-product tags
and versions older than hub VERSION. It checks whether the desired stable
version already has a hub Git tag before downloading any artifacts. Only a
version without that tag has its artifacts verified and the **same producer
events** sent back to the existing handler. The handler proves and pushes the
tag, then dispatches `publish.yml` on main itself, in bump (including retag) and
republish modes, when policy allows; noop and wait never dispatch. The input tag
comes only from the same job's successful tag step, never from the event payload.
Republish first idempotently pushes its assumed existing tag; a missing tag fails
the job and triggers the producer incident.
Finalization then continues even while the release is a draft awaiting prerequisites.
Older missed versions are superseded by the newest desired stable version;
they are never replayed as downgrades after it. Duplicate notifications reuse
the handler's existing decision. A stored candidate makes an unchanged-version
decision a no-op even while the fixed image tag is absent. Nothing calls a
producer's version-bump job.

The handler's `publish-policy` check reuses the finalizer's newest ready release
and semver order. A normal bump is always allowed. A retag or republish of a
version older than the newest ready release succeeds with a notice and a step
summary, and neither mints the dispatch token nor starts publication. An equal
version is allowed, because recovery restores the image of the newest ready
version itself; newer versions are allowed too. An unreadable release store
fails the check.

The existing App token keeps Contents write only. A second mint, right before the
dispatch, asks for Actions write only, limited to `pineforge-release`. That token
could dispatch, cancel or re-run any workflow of this hub; the control is the
pinned step list, which `tests/test_release_workflows.py` freezes: the dispatch
follows the mint at once, and only the failure reporter comes after it. The job
keeps the `release-automation` environment, so required reviewers there can still
pause the chain.

A failed dispatch fails the job and fires the existing producer incident; the
pushed tag stays and a rerun is safe. The notices of an older-version recovery
and of a failed dispatch keep the manual command for a user with write access:
`gh workflow run publish.yml --repo pineforge-4pass/pineforge-release --ref main -f tag=<vX.Y.Z or vX.Y.Z-rc.N>`.
Use the actual existing tag as `tag`. Pushing a tag alone publishes nothing.
Recovery never force-pushes or rewrites the tag; an unchanged version with an
image or verified candidate keeps its existing no-op.
Tags predating this workflow need a reviewed migration; the hub does not invent
new manifests for historical images without candidate verification.

For an existing hub tag, `release-reconcile.yml` reports one incident when
neither a candidate draft nor the fixed version image exists more than
`PUBLISH_START_GRACE_MINUTES` after the tag's own tagger date. It can also open
while a slow image job is still building; close it by hand once a candidate
exists. Lightweight tags, unreadable tag metadata, and store or registry errors
fail closed. This check never dispatches publication.

Exception on record: on 2026-10-25 the `v1.7.0` tag was re-pointed from `73d2a1eed8393d46cae0fa8d1d785ac2919d5a10` to `ab95811bc18dc7a593ce27f864e340bd270fef79` (the licence-sums fix, #121) by the maintainer's decision after a full pre-proof; the published image's revision label is `ab95811bc18dc7a593ce27f864e340bd270fef79`.

## Candidate and readiness

`publish.yml` validates the release tag before preparation can reuse
`release-candidate.json` if already stored. Otherwise
it preserves the existing harness, ABI, license and Debian source-mirror gates,
builds only a unique `candidate-<commit>-<run>-<attempt>` image tag, and verifies
the pushed child digests on amd64 and arm64. Each child must pass an actual
Pine transpile/compile/backtest with a nonempty trade result. HPO must also pass
a nine-trial grid study with full parameter coverage. Runtime execution has no
network. Installed codegen/HPO bytes and HPO catalogs must match checked package
bytes. HPO wheel and native sdist digests are supplied to the Docker builds.
The sdist's CMake/native and Python files must agree with the HPO source tag.

`publish.yml` makes both halves of the image on one x86-64 machine, where the arm64
half would compile under emulation, many times slower. So it first calls
`image-cache-arm64.yml` and waits for it: that job builds the same target of the
same tag with the same arguments on GitHub's arm64 machine, into the build cache
that `publish` reads. It logs in nowhere, pushes no image and writes no release. If
it fails or is stopped, nothing is built or finalized; re-run the failed jobs. The layers behind
the step that reads the whole build folder run again in every publication. Started
by hand on `main`, the same workflow fills the cache for an existing tag.

The checked candidate is attached to a draft GitHub release. Candidate lookup
uses the paginated releases list matched by `tag_name`, with a token that has
Contents write/push access to see drafts. GitHub's `releases/tags/{tag}` endpoint
exposes published releases only. Prepare, replay and finalization reuse the same
draft and never create a second candidate for its version. The finalizer runs
as a reusable job after publication, on facts-file changes, hourly,
and on manual replay. It never rebuilds a stored verified candidate. It requires:

- Engine's published Linux x86_64 and aarch64 archives and matching checksums
  from engine 1.8.0; earlier releases also carry a macOS archive.
- The matching codegen PyPI sdist and its tagged Python source.
- The matching npm Pyodide tarball, registry SHA-512 integrity, versioned browser
  archive digest, and source agreement across npm/PyPI/tagged source.
- When HPO is included: wheel, sdist and both failure catalogs, with matching
  versions, hashes, package/native sources and tagged commits.
- For stable releases, a schema/semantically valid `facts.releases[<engine version>]` with nonempty
  measured evidence and engine/codegen commits equal to the candidate's sources. The numbers
  belong to the engine and codegen: a release with a later HPO binds its pair's entry, and the
  manifest's `facts.release_key` names it.
  The active scoreboard is never substituted for the stable release mapping.

Active and released scoreboards may include optional `otherMarkets`, containing
only counts and tiers for markets absent from `pairs`, with no symbol, venue or
name. Totals include this aggregate. `hardLane` still names only the first pair
with hard probes and may be null while `otherMarkets` holds hard probes.

**Prerelease rule:** prereleases skip the per-release measured facts requirement.
They bind the SHA-256 and commit of schema/semantically validated `main` facts;
they do not wait for `facts.releases["X.Y.Z-rc.N"]`. The ready event still carries
`facts.release_key`, the engine's version; for a prerelease that key may be absent.
When absent, consumers must use the pinned snapshot's exact bytes; newer facts
retention is allowed only when a measured target entry exists and is identical.
All package, source, digest and architecture/runtime gates still apply. Stable
releases still require their measured, source-matching immutable release entry.

A real missing artifact (404), missing sdist/npm or absent release facts stays
pending and creates/updates a neutral incident. All other failures are errors.
`lab facts export` in the workflow repository must create the measured mapping
through its existing evidence/PR process; this hub never fabricates evidence or
receives private registry credentials.

Only then does finalization attach `release-manifest.json`, assign the fixed
version image tag, move eligible aliases, publish the GitHub release, and fan
out. Alias decisions and delivery reservations share job-level `release-finalize`
concurrency, including reusable calls. Delivery jobs serialize per role/tag. Each
decision re-reads ready releases by semver. Late completion/replay of an older
release cannot move aliases backward. Prereleases receive no stable aliases.
The previous alias digests are preserved before the first promotion.

## Exact ready event contract

The `offline`, `hosted`, `application`, `web`, `data` and `license` event type remains
**`pineforge-release`**, with unchanged payload bytes. Its ten payload fields are
exactly section 3.2 of the design: `schema`, `event_id`, `release_version`,
`prerelease`, `hub_commit`, `versions`, `image`, `facts`, `manifest`, `run_id`.
The `compute` role uses **`release-pair`**, described below.
`EVENT_TYPES` in `scripts/release_contract.py` is the single role-to-event table.

Fixtures for consumer implementations:

- [Manifest bytes](../tests/fixtures/release-manifest.json)
- [Ready client_payload](../tests/fixtures/release-ready.json)
- [Strict validator](../scripts/release_contract.py)

Fixture identities are synthetic, never live release evidence. The manifest is
UTF-8 JSON with sorted keys, compact separators and one final LF. It contains
the eight fields above other than `event_id` and `manifest`. Both omitted fields
contain its SHA-256; excluding them avoids a circular hash. `run_id` is the
original candidate build run, a JSON integer. Replays fetch the existing bytes;
attempt IDs occur only in receipts. HPO is explicitly null before the cutoff.

`image.repository` must equal EXACTLY one of two values, the image path before
and after the GitHub organization rename:
`ghcr.io/pineforge-4pass/pineforge-release` or `ghcr.io/tunaxis/pineforge-release`.
The validator in `scripts/release_contract.py` compares the whole string; any
other organization, repository name, case, trailing slash, prefix or empty value is
rejected. A consumer builds its pin from the validated payload value, never from a
constant of its own.

Consumers must fetch the asset from the fixed hub repository's matching GitHub
release, hash the original bytes, compare the complete payload, and verify the
referenced artifacts. No arbitrary repository/asset/path is accepted from the
sender. A newer verified canonical facts snapshot may be retained if its target
release entry agrees exactly. Record the actually consumed commit and digest.

### Pair event for compute

`pair_payload(manifest_raw, candidate_raw)` in `scripts/release_contract.py`
builds the `release-pair` payload for compute. It validates the
immutable manifest and the candidate's existing smoke/source gates, then
requires equal release version, image, hub commit, build run and producer pins.
The manifest's codegen npm fields are the finalizer's additions; all original
candidate codegen fields must still agree. Missing or mismatched input fails
before a dispatch. URLs come from the fixed hub repository and fixed asset
names, never from target configuration.

The payload has exactly these eight top-level keys:

| Key | Value / source |
|---|---|
| `pair_id` | Manifest `release_version`, bare canonical semver including any prerelease suffix. |
| `engine_tag` | Manifest `versions.engine.tag`. |
| `codegen_tag` | `v` plus manifest `versions.codegen.version`; the codegen binding has no tag field. |
| `hpo_tag` | Manifest `versions.hpo.tag`, using its PEP 440 spelling, or JSON null before the HPO cutoff. |
| `receipt_url` | Fixed hub's `releases/download/v<pair_id>/release-manifest.json` HTTPS URL. |
| `receipt_sha256` | Lowercase SHA-256 of the untouched published manifest bytes, equal to the ready contract's `manifest.sha256`. |
| `source_sets` | A one-element array containing the checked candidate's `sources`: exactly `release_tag`, `list_asset`, `list_sha256`, `amd64_sha256`, `arm64_sha256`. Source tags must match the producer's `release_sources.RELEASE_TAG` pattern `v[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9][A-Za-z0-9.-]*)?` against the whole string; list assets have the public `set-NN.SOURCES.list` form. |
| `build` | Exactly the six members in the following table. |

| `build` key | Value / source |
|---|---|
| `prerelease` | Manifest boolean `prerelease`. |
| `hub_commit` | Manifest `hub_commit`. |
| `run_id` | Manifest integer `run_id`, the original candidate build run. |
| `image` | Manifest image object: exactly `repository`, `digest`, `amd64_digest`, `arm64_digest`, with the fixed public hub image paths and bare OCI digests validated above. |
| `candidate_url` | Fixed hub's `releases/download/v<pair_id>/release-candidate.json` HTTPS URL. |
| `candidate_sha256` | Lowercase SHA-256 of the untouched published candidate bytes. |

The application remains a normal receipt role, using `pineforge-release` with
the exact ten-key `pineforge/release-ready/v1` payload above and its existing
CI/E2E/deploy receipt requirements. Its default-branch receiver accepts only
that contract. The agreed 1.7.0 application delivery was a manual stable
replay of release-ready/v1. Before the 2026-10-16 workflow change, publication
used a fixed offline/hosted/application notification matrix; the finalizer now
uses the configured role list. Application remains `skipped_by_policy` for
prereleases because its receiver refuses those dispatches.

Builders remain deployers: the application builds its Cloud Run image and
hosted builds its container. The compute receiver only validates each pair and
records evidence; it builds nothing and dispatches nothing onward. It reports
no consumer receipt to this hub. Private target repository names, deployment
registry paths, project/account identities and VM names stay in trusted deployer
configuration. Public deployment evidence carries bare OCI digests and hashes
of private evidence, never those private identifiers.

Both target repository names live in the hub's `release-automation` environment
secrets: `RELEASE_APPLICATION_REPOSITORY` and `RELEASE_COMPUTE_REPOSITORY`.
The sender reuses the existing App token mint, scoped to one target with
Contents write. The existing App must be installed on the private compute
repository with the App's full permission set, to be confirmed in the App's
settings before the owner decides **O-1**. App permissions apply to every
repository in the installation: the existing App already holds Actions write
for the hub, and installing it on compute grants that and every other App
permission there. The mint uses `owner: github.repository_owner`, so compute
joins the same owner's installation; each mint's requested permissions limit
that token rather than the App installation.
The supervisor supplies the secret values; source, matrices, public audit
assets and incidents contain only neutral roles.

For an agreed manual replay, select a non-rejected finalized pair and fetch its
original manifest and candidate. Reconstruct these eight inputs using the same
mapping and byte hashes, then run the configured compute receiver
`release-pair.yml` on its default branch. Supply `source_sets` and `build` as
JSON strings; blank `hpo_tag` decodes to null. Repeating the same
`(pair_id, receipt_sha256)` is idempotent. Failed sends retain the existing
bounded delivery history and report a neutral incident to
`RELEASE_REPORT_OWNER`. No older-pair backfill is needed for the initial rollout.

The hub's `release-redeliver.yml` uses the same role-to-event mapping as automatic
dispatch: application receives the ten-key release-ready/v1 payload from the
original manifest, and compute receives `release-pair` from the original
manifest and candidate bytes.
Compute repair also requires its role selection and a valid, nonempty
`RELEASE_COMPUTE_FIRST_PAIR` no greater than the pair's version. A newer release
does not supersede an eligible compute repair; application keeps its existing
prerelease skip and supersession rules.

`facts-update` remains exactly `{commit, sha256, dry_run}`. The existing guarded
web sender is retained and an independently gated license job uses the same
validator and transport. A facts-only change sends `facts-update` to enabled
facts consumers and wakes stored candidates awaiting release evidence; it does
not create a product release.

## Consumer completion adapter

Product dispatch is enabled only for roles in repository variable
`RELEASE_READY_CONSUMERS` (comma-separated, no spaces), preserving its explicit
selection meaning. The finalizer also parses `RELEASE_READY_EXCLUDE` with the
same rules. Before any delivery attempt is reserved, every role in `ROLES`
must occur in exactly one of those variables. A missing role or a role in both
variables fails the finalizer and names both variables. An unset or empty
exclusion variable means an empty exclusion list; for the initial rollout set
it to `web,license,compute` while `RELEASE_READY_CONSUMERS` is
`offline,hosted,application,data`.
Excluded roles are omitted from aggregate consumers, completion and staleness
calculations. Keep `license` out of product dispatch when its facts receiver is
selected by `FACTS_LICENSE_DISPATCH_ENABLED=true`; web facts polling is
similarly selected by `FACTS_WEB_DISPATCH_ENABLED=true`. Those flags retain
their existing receipt behavior and do not replace role accounting. Each
selected receipt role needs a receipt policy; `compute` is delivery-only and
needs none.
Example: keeping `web,license` in `RELEASE_READY_EXCLUDE` with `FACTS_WEB_DISPATCH_ENABLED=true` and `FACTS_LICENSE_DISPATCH_ENABLED=true` is the supported combination for facts-only receivers.
The notify matrix refuses an empty or malformed target before minting a token
and names the matrix role without exposing the target value.
After acceptance, notification requires a `repository_dispatch` run of the
receiver created at or after dispatch. Receipt roles use the
`pineforge-release` workflow marker; compute uses its `release-pair` marker.
The check uses `event_id` in the display title or artifact name where
available; otherwise it reports `event_id_match: unavailable` and uses that
receiver workflow's creation time. It makes eight polls with sleeps of up to
240 seconds, 650 seconds in total, and a fixed API-call budget; a found
run ends the wait at once.
A receiver that has not created its run within the ~650 s window fails the release run; a queued run counts as started.
Any completed receiver run that did not succeed (failure, cancelled, skipped, neutral, timed out) fails the release run.
Diagnostics identify the role, tag and event; repository names and run URLs
are shown only for the fixed public offline, data and license targets.
The notify step passes `--repo-display` with the role for secret targets.
No blind redispatch follows a receiver failure. A
queued or running receiver proves startup, while receipt checks remain
responsible for full completion. A receipt that remains `pending` does not
fail publication; the existing age alert continues to report it.

The finalizer writes a delivery attempt before the notification matrix starts.
If a later finalizer control fails, the matrix output is forced to `[]`, the
notify job is skipped, and cleanup appends a release marker for reservations
from that finalizer run. This keeps an unsent reservation from consuming the
bounded retry history. A `delivery-<role>.json` acceptance prevents cleanup.
Release markers are named
`delivery-attempt-released-<role>-<attempt>-<run_id>-<run_attempt>.json`;
the next plan reuses the released attempt number with a distinct append-only
reservation asset. A rerun has its own reservation and release marker.
Existing reservations and release markers without run-attempt metadata remain
readable.

`scripts/release_fanout_check.py check --tag vX.Y.Z` reads delivery assets and
receiver run evidence without writes and prints stable JSON followed by a
human table for every role. It returns nonzero for an enabled role with a
missing delivery, missing receiver run or failed run, and for an unaccounted
role; excluded roles are visible and do not require a delivery.
An unavailable receiver API (including a 404) produces a failing role row
while the check continues reporting the other roles.
Set `RELEASE_TARGET_<ROLE>_REPOSITORY` to the configured short repository names.
Run the CLI directly for manual inspection, using `GH_HUB_TOKEN` for public
release assets and `GH_RECEIVER_TOKEN` with Actions-read access to the receiver
repositories.

Prerelease application/web/data/license roles, if configured, are explicitly
`skipped_by_policy`; offline/hosted must enforce their dev/next policy.

| Role | Product event type | Completion | Prerelease policy |
|---|---|---|---|
| `offline` | `pineforge-release` | Verified consumer receipt | Consumer dev/next gates |
| `hosted` | `pineforge-release` | Verified consumer receipt | Consumer dev/next gates |
| `application` | `pineforge-release` | `delivered` after transport acceptance; a collected receipt counts instead | `skipped_by_policy` |
| `web` | `pineforge-release` | Verified consumer receipt | `skipped_by_policy` |
| `data` | `pineforge-release` | Verified consumer receipt | `skipped_by_policy` |
| `license` | `pineforge-release` if explicitly selected; normally facts-only | Verified consumer receipt | `skipped_by_policy` for product releases |
| `compute` | `release-pair` | `delivered` after transport acceptance | Receives every eligible pair, including rc |

Compute is planned only when **both** `compute` is in `RELEASE_READY_CONSUMERS`
and repository variable `RELEASE_COMPUTE_FIRST_PAIR` is nonempty and no greater
than the pair's version, using the hub's semver parser. Empty means off, even if
the role is listed. Below-floor pairs are omitted from compute's deliveries,
aggregate and staleness inventory. Leave the variable empty until the compute
receiver is merged, then the supervisor sets the agreed current application/
hosted pair. There is no automatic backfill below that floor.
An unreadable nonempty floor suppresses compute deliveries but retains compute
in the completion and staleness inventory for every processed release. Existing
validated acceptance remains `delivered`; an exhausted delivery remains
`failed`, and a missing acceptance remains `pending`. Failed or pending compute
cannot close a release incident or produce a status with `complete: true`.

`application` stays one of the receipt roles, but sends no `verified` receipt any
more: its receiver opens the update request in its own repository and calls back
with how far that got. While `RELEASE_RECEIPT_POLICY` has no `application` policy,
those callbacks are passed over with a notice, and the accepted delivery completes
the role. It is not in `DELIVERY_ONLY`: an older release stays `superseded` and a
prerelease `skipped_by_policy`, and neither is sent.

`DELIVERY_ONLY = ("compute",)` explicitly separates delivery roles from the six
`RECEIPT_ROLES`. Compute is `delivered` only after decoding acceptance evidence
from `delivery-compute.json` or the manual `delivery-redelivered-compute-N.json`
audit history and validating the matching `event_id`, compute consumer and
`dispatch_accepted` state. Malformed or mismatching evidence is refused.
Manual audits must also satisfy their schema, canonical bytes, actor, clock and
contiguous attempt numbering. Completion from a manual audit requires a
`pineforge/release-redelivery/v2` audit with integer `dispatch_status: 204` and
positive integer `run_id`. Using the hub client, the finalizer confirms that run
through `repos/pineforge-4pass/pineforge-release/actions/runs/<run_id>`: its id
must match, workflow path must be `.github/workflows/release-redeliver.yml`,
head branch must be `main`, status must be `completed`, and conclusion must be
`success`. Missing runs (404), API errors, and mismatching or unfinished runs
are refused and cannot complete compute or close its incident. Confirmed v1
audits remain readable for contiguous history only; without a recorded dispatch
response they cannot complete compute. A subsequent confirmed v2 audit can
complete that history. Audits without a run id are refused.
Valid acceptance counts as complete and can close
a release incident. It never becomes `superseded` or `skipped_by_policy`, and a
newer ready release does not refuse an eligible compute send or retry. `delivered` proves
transport acceptance; it makes no deployment or served-state claim.

Delivery acceptance is recorded once as `delivery-<consumer>.json`, independently
of consumer progress. Its presence stops further dispatch even if the consumer
has not yet reported completion. For receipt roles, a missing receipt becomes
pending/overdue; it never triggers another build or an endless product event
retry. Before each send the finalizer reserves an append-only
`delivery-attempt-<consumer>-N.json`.
It permits **three total attempts**: the first immediately, a second at least
15 minutes after the first, and a third at least 60 minutes after the second.
After a further 15-minute acknowledgement grace period without delivery
acceptance, it appends `delivery-failed-<consumer>.json`, changes that role to
failed, updates the release incident once, and stops. If a later finalizer
control fails before notification, the notify matrix is skipped and cleanup
appends a release marker for that run's unsent reservations. An actual delivery
job failure leaves its reservation in the retry history. Each delivery job
rechecks acceptance and retry exhaustion before sending, so a late queued job
also stops. Later valid consumer evidence can still advance progress; scheduled
runs do not clear the retry history. Investigate and use an explicit reviewed
recovery for an exhausted delivery.

Use `release-redeliver.yml` for an explicitly reviewed repair of one published
release to one consumer after the three automatic attempts are spent or the
consumer was not ready, including accepted delivery without verified completion.
It runs only from main.
Only operators permitted to dispatch the workflow may trigger it, and the job
uses the `release-automation` environment: today that environment permits main
and release tags and has no required reviewers, so the dispatch right is the
only approval unless the owner gives the repair a dedicated reviewed environment.
The consumer must be in `RELEASE_READY_CONSUMERS`; this membership and canonical
tag are checked before resolving target repository secrets or minting the
target App token. Compute also requires a nonempty canonical
`RELEASE_COMPUTE_FIRST_PAIR` no greater than the pair's version before minting.
After that authorization, `redeliver-check` validates the canonical tag,
configured consumer, public release eligibility and every hub receipt of that
consumer using unauthenticated reads, still before any target repository secret
is resolved or the target App token is minted. The repository guard runs only
after both checks and passes the validated repository through a step output.
The send repeats the authorization and eligibility checks against the immutable
manifest before sending. It refuses a consumer with
any `verified` receipt, not only its latest, even when `delivery-<consumer>.json`
is absent. It also refuses a malformed receipt of that consumer (a missing field,
an unknown state, another schema, event or release version, a non-positive attempt,
sequence or run, or a bad timestamp or evidence digest) and two receipts with the
same attempt and sequence, whatever their names and contents. Missing receipts,
exhausted automatic delivery, an accepted but unverified delivery and another role's
verified receipt do not block a repair. It reconstructs the identical pair payload
from the original manifest and candidate for compute, or the identical
release-ready/v1 payload from the original manifest for receipt roles, and
appends `delivery-redelivered-<consumer>-<n>.json` only after dispatch
acceptance, recording the event, independent contiguous redelivery number, run,
the actual dispatch response status, timestamp and `GITHUB_ACTOR` login.
The v2 audit takes its run id from `GITHUB_RUN_ID` and is written only for an
HTTP 204 dispatch response. Before another repair, the hub also confirms the
runs named by prior v1 or v2 audits. It never touches `delivery-<consumer>.json`,
`delivery-failed-<consumer>.json`, `delivery-attempt-*`, receipts or other release
assets. The finalizer validates accepted manual compute audits as delivery
completion even after automatic retries are exhausted; the original failure and
attempt assets remain unchanged. Receipt roles still require consumer evidence.
If dispatch succeeds but the audit write fails, the run fails; when no
audit asset was written, the next run sends again with the same number, so a
duplicate delivery is possible. The receipt contract is unchanged: redelivery
keeps the same `event_id` for receipt roles; compute keeps the same `pair_id`
and `receipt_sha256`. The receiver's idempotence rules decide how to handle it.

`release-receipts.yml` polls selected consumers every 30 minutes and accepts the
callback below to repair dropped notifications. It mints a target-only read
token, verifies the artifact and full GitHub CI/E2E/deploy evidence, then appends
a neutral receipt. Its planner excludes `DELIVERY_ONLY` roles, so compute has
no policy lookup, read token or workflow poll; compute callbacks and consumer
receipts are refused. Acceptance of a dispatch or callback never means verified.

The planner and collector both receive `RELEASE_READY_CONSUMERS`. A configured
product consumer requires an event-bound receipt even before delivery acceptance,
after automatic retries are exhausted, or after manual redelivery; a missing
`delivery-<consumer>.json` does not exempt it. A sweep reports skipped invalid
artifacts before failing for missing required receipts. Supersession follows
dispatch and redelivery: a stable release yields to a newer stable release,
while a prerelease yields to any newer published, non-rejected manifest-backed
release. Drafts and releases without a manifest cannot supersede a target.
Receipt ZIP entries are read with a bounded decompressed-byte limit of 2 MiB;
malformed entry streams are invalid evidence.

## Consumer receipt contract v1

This is the single consumer-to-hub contract for the six receipt roles;
delivery-only compute is excluded. Implement the artifact and callback in the
consumer's trusted default-branch coordinator.
No Python knowledge is required. The hub validates both complete examples below
and the [example builder](../scripts/consumer_receipt_example.py) in CI.

**Transport and policy.** The artifact naming convention is
`release-receipt-<consumer>`, for example `release-receipt-offline`,
`release-receipt-hosted`, `release-receipt-application`, `release-receipt-web`,
`release-receipt-data`, or `release-receipt-license`. The hub owner must set
`RELEASE_RECEIPT_POLICY[consumer].artifact` to that **exact literal name**; the
adapter matches the configured name exactly, with no glob, version or run-ID
suffix expansion. A legacy owner-selected name is also accepted if configured
exactly; its allowed characters are `[A-Za-z0-9_.-]+`. Use one non-expired,
immutable snapshot artifact with that name per reporting workflow run. Publish
subsequent snapshots from subsequent trusted reporting runs. Artifact names are
already scoped to their Actions run. An Actions rerun must not leave two live
artifacts with the configured name.

The ZIP must contain exactly one root file named **`release-receipt.json`**,
with no directories or other files. Its UTF-8 JSON object must be at most 2 MiB,
with no duplicate keys, extra fields or non-finite numbers. Keep the artifact
available until hub collection; send the callback only after upload succeeds.
The hub checks GitHub's archive SHA-256 when supplied. Use sorted keys, compact
separators and a final LF for reproducible canonical evidence hashes. The
examples are pretty-printed for reading; JSON whitespace is not identity.

The owner policy also names `workflow` (trusted reporting workflow filename),
`base` (`main` or `dev`), and `ci`, `e2e`, `deploy`. Each check policy without
`shards` has exactly `workflow` (a `.yml` filename), `expected` (the complete
nonempty, unique list of actual job names, including matrix expansions), and
`approved_skips` (a subset of `expected`, never the whole list). Only the `ci`
row may carry the optional `shards` field alongside these three fields.
Workflow filenames match
`[A-Za-z0-9_.-]+\.yml`; do not put paths or private repository identities in the
callback. Reporting runs must use that configured workflow and an event of
`push`, `workflow_dispatch`, `workflow_run`, or `repository_dispatch`.

For shard CI, `shards` is an object with required keys `format`, `file`, `path`,
and `max_minutes`, and only the optional key described in TRANSITIONAL below.
`format` is a string containing exactly one `{i}` and one `{n}` and no other
brace. That exact string appears exactly once in `expected` as a placeholder
and never in `approved_skips`. `file` is a repository-relative path using only
`[A-Za-z0-9_./-]`, with no leading slash and no empty, `.` or `..` component.
`path` is a nonempty list of nonempty string object keys. `max_minutes`, shard
counts, and manifest counts and timeouts are exact positive JSON integers,
never booleans, floats or strings, with no built-in upper bound; the evidence's
existing 2 MiB size bound limits the expanded list. These values are exempt
from the identifier range below. `max_minutes` sets the upper limit for each
shard's declared timeout in minutes.

One neutral `ci` policy row:

```json
{
  "workflow": "example-ci.yml",
  "expected": ["gate", "build", "suite ({i}/{n})", "merge"],
  "approved_skips": [],
  "shards": {
    "format": "suite ({i}/{n})",
    "file": "config/shards.json",
    "path": ["matrix", "count"],
    "max_minutes": 20
  }
}
```

Only the `application` policy may additionally contain `post_merge`. It has the
same exact `workflow`, `expected`, `approved_skips` fields and inventory rules,
with `approved_skips` required to be `[]`. Its workflow must be a `.yml`
filename. Policies for all other roles must omit it.

**Types and product receipt fields.** An integer below is a JSON integer from
1 through 9007199254740991, never a boolean or numeric string. A commit is
exactly 40 lowercase hexadecimal characters. A SHA-256 is exactly 64 lowercase
hexadecimal characters; a digest is `sha256:` followed by a SHA-256. Every field
in this table is required except the conditional `post_merge` field. Evidence
fields can be `null` until their stage requires them. Objects have exactly the
fields defined here.

| Field | Type and allowed value |
|---|---|
| `schema` | String, exactly `pineforge/consumer-receipt/v1`. |
| `event_id` | Digest string, exactly the verified hub manifest's event ID from the release-ready/v1 payload. |
| `consumer` | String: `offline`, `hosted`, `application`, `web`, `data`, or `license`; must match the hub's scoped target/policy. License implements the facts-only variant below. |
| `release_version` | Exact hub event version: `X.Y.Z` or `X.Y.Z-rc.N`, no `v` or leading zeros. |
| `attempt` | Integer identifying an automation attempt, increasing per consumer/target; use the coordinator's GitHub run ID, not `GITHUB_RUN_ATTEMPT` alone. |
| `sequence` | Integer, strictly increasing for new snapshots within that attempt. It may restart at 1 for a larger attempt. |
| `state` | One of the ten strings in the state table below. |
| `timestamp` | Real UTC timestamp string `YYYY-MM-DDTHH:MM:SSZ`, at most five minutes in the future; for verified, at/after the final deploy check completion and, when configured, the final post-merge check completion; for hosted post-merge E2E, at or after the last E2E job's completion. |
| `pr` | PR object below, or `null` before PR evidence exists. |
| `ci`, `e2e`, `deploy` | Each a check-evidence object below, or `null` before that evidence exists. |
| `post_merge` | Application only: required exactly when the policy contains `post_merge`, otherwise forbidden. Same check-evidence object below; may be `null` before `verified`. |
| `preview`, `deployed`, `previous` | Each a served-identity object below, or `null` before that evidence exists. `previous` records the rollback identity; only `data.previous` has the temporary pre-manifest bootstrap form below and only `offline.previous` may carry the legacy predecessor form. |

The PR object has exactly these fields:

| Field | Type and allowed value |
|---|---|
| `number` | Integer, a PR in the configured consumer repository; forks are refused. |
| `base` | String `main` or `dev`, equal to policy. |
| `base_sha` | Commit, the base tested with this PR head. |
| `head` | Commit, the actual PR head. |
| `merge` | `null` before merge, then the actual merge/squash commit. |

In `pr_open`, `testing`, and supported `ready` receipts, `merge` may stay `null`.
Any non-null value must be a valid commit SHA and equal GitHub's actual merge
commit for a merged PR; an unmerged PR cannot claim a merge.

A check-evidence object has exactly these fields, for each of `ci`, `e2e`,
`deploy`, and the conditional application `post_merge`, with the shard CI
extension below:

| Field | Type and allowed value |
|---|---|
| `run_id` | Integer, GitHub Actions run in the configured consumer repository. |
| `run_attempt` | Integer, the particular GitHub attempt whose jobs are checked. |
| `sha` | Commit; `pr.head` for CI/E2E, `pr.merge` for deploy and application post-merge. Hosted `release-postmerge.yml` E2E uses `pr.merge`; legacy hosted `release-coordinator.yml` E2E uses `pr.base_sha`, subject to the binding checks below. |
| `expected` | Array of unique job-name strings, exactly the corresponding policy list in the same order, after expanding the shard placeholder when configured. |
| `approved_skips` | Array of job-name strings, exactly the corresponding policy list, in the same order. |
| `results` | Object with exactly one key per expected job; values `success`, or `skipped` only for owner-approved skips. Must equal actual GitHub jobs. |

**Shard CI evidence.** With a shard policy, the `ci` object retains `run_id`,
`run_attempt`, `sha`, `expected`, `approved_skips`, and `results`. Except for
the TRANSITIONAL branch below, it adds exactly `manifest` and `n_change`;
neither may be omitted. `manifest` is an object with exactly these eight keys:

| Manifest key | Required value and hub check |
|---|---|
| `shard_count` | Exact positive integer equal to the selected count N. |
| `shards` | Object keyed by exactly the N expanded family names. Each entry has exactly `declared_count` and `timeout_minutes`, both exact positive integers. Each `timeout_minutes` is at most policy `max_minutes`. |
| `disjoint` | Exactly boolean `true`; the sum of the entries' `declared_count` values must equal `union_count`. |
| `union_count` | Exact positive integer equal to that sum and to `inventory_count`. |
| `inventory_count` | Exact positive integer equal to `union_count`. |
| `union_equals_inventory` | Exactly boolean `true`, with the count equality independently rechecked. |
| `inventory_sha256` | Exactly 64 lowercase hexadecimal characters. |
| `plan_sha256` | Exactly 64 lowercase hexadecimal characters. |

The hub requires both flags to be exactly `true` and rechecks both count
equalities; a true flag never overrides contradictory counts. It cannot
recompute the inventory or the plan: it checks the manifest for internal
consistency only.

When both files are present with unchanged counts, `n_change` must be present
and `null`. For a count change, it is an object with exactly `base_n`,
`candidate_n`, and `path`. Both counts are exact positive integers equal to
the old and head counts resolved by the hub, and `path` is a string equal to
policy `file`, rather than its list of JSON keys.

Each shard job must have valid, timezone-aware `started_at` and `completed_at`
timestamps with a nonnegative interval. The validator records the observed run
time, `completed_at - started_at` truncated to whole seconds, in the public
receipt's `ci.shards.seconds` and does not refuse on it: GitHub cancels a job
that runs past its `timeout-minutes`, and a cancelled job is already refused.
The refusal is on the declared `timeout_minutes` in the manifest, which must
not exceed the policy's `max_minutes`. This declared limit applies whenever a
manifest is required.

N comes from the JSON value at policy `path` in `file` at the PR's recorded
base commit, `pr.base_sha`, subject to the count-change rules below. The hub
also reads the copy at `pr.head`, before reading the CI run or jobs. A present
file must have inline base64 content containing strict JSON; each key-path
step must address an existing object key and the result must be an exact
positive integer. Invalid content or a missing key is refused, not treated as
an absent file.

| Base file | Head file | Decision |
|---|---|---|
| Absent | Absent | TRANSITIONAL: use the temporary count and legacy evidence form below. |
| Absent | Present | Count change: old count is `absent_count`, N is the head count, subject to TRANSITIONAL below. |
| Present | Absent | Refuse deletion. |
| Present | Present, same count | Unchanged: N is the base count. Other JSON content does not affect this decision. |
| Present | Present, different count | Count change: N is the head count. |

A count change is accepted only with the internally checked manifest, all
declared time limits satisfied, and a matching `n_change`.
Every other candidate must match the base count exactly.
The placeholder expands in its policy position to the names for i = 1..N,
in ascending order, with denominator N. Evidence `expected` must equal that
whole list in order, and `approved_skips` must equal the policy list in order.
The hub compares the evidence list length before building any expanded name
list, and refuses collisions with static names. Every shard job must exist
exactly once, be completed and succeed. A run job whose full name matches the
family format with decimal digits at both placeholders must be in the
effective expected list; other indices, denominators or numeric spellings
outside that list are refused. Unrelated jobs do not change the inventory.

**TRANSITIONAL.** The optional `shards.absent_count` policy field is an exact
positive integer allowing an absent base file. When the file is absent at both
commits, the legacy form passes: `ci` has exactly the original six members,
with no `manifest` or `n_change`, and its shard family is exactly the names for
i = 1..`absent_count`, with that denominator. Observed job timestamps are still
required. Without `absent_count`, any absent base file is refused. A head that
adds the file is a count change whose old count is `absent_count`, requiring
the manifest, time limits and matching change record even when the numeric
count is the same. A head that deletes the file is always refused. This
allowance exists for a transition and will be removed in a later change, when
an absent file will always be refused. The hub holds no built-in count.

One neutral `ci` evidence object for a change from 2 shards to 3, with invented
counts and placeholder hashes:

```json
{
  "run_id": 1,
  "run_attempt": 1,
  "sha": "0000000000000000000000000000000000000000",
  "expected": ["gate", "build", "suite (1/3)", "suite (2/3)", "suite (3/3)", "merge"],
  "approved_skips": [],
  "results": {
    "gate": "success",
    "build": "success",
    "suite (1/3)": "success",
    "suite (2/3)": "success",
    "suite (3/3)": "success",
    "merge": "success"
  },
  "manifest": {
    "shard_count": 3,
    "shards": {
      "suite (1/3)": {"declared_count": 10, "timeout_minutes": 20},
      "suite (2/3)": {"declared_count": 10, "timeout_minutes": 20},
      "suite (3/3)": {"declared_count": 10, "timeout_minutes": 20}
    },
    "disjoint": true,
    "union_count": 30,
    "inventory_count": 30,
    "union_equals_inventory": true,
    "inventory_sha256": "0000000000000000000000000000000000000000000000000000000000000000",
    "plan_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  },
  "n_change": {
    "base_n": 2,
    "candidate_n": 3,
    "path": "config/shards.json"
  }
}
```

The referenced run must have completed successfully. Every expected job must
exist exactly once and finish successfully or have its explicit approved skip;
at least one must succeed. CI/E2E must finish before the PR's actual merge time,
except hosted post-merge E2E as described below.
The merge commit's first parent must be `base_sha`, proving the tested base
landed. An unmerged PR must still have the tested base. Rebase/merge-queue source
graphs need an approved adapter before enablement.

For a configured application `post_merge` gate, only `verified` validates its
value. The hub checks the recorded run and attempt at exactly `pr.merge`, with
path `.github/workflows/<post_merge.workflow>`, completed status, successful run
conclusion, and every expected job completed successfully; no skips are allowed.
The run read from GitHub must have the receipt's run id and attempt.
GitHub results must equal the receipt. The run must have event `push` and
`head_branch == policy.base` (`dev` in the application example), and the receipt
timestamp must be at or after the last expected job completion. Earlier states
still require the member but do not validate its value, just as deployment
evidence is deferred. The neutral verified receipt adds `post_merge` containing
only `run_id`, `run_attempt`, and `inventory_sha256`, the SHA-256 of the canonical
results object, in the same form as `deploy`.

The neutral public `ci` and `e2e` entries carry `run_id`, `run_attempt`, and
`inventory_sha256`, the SHA-256 of canonical `results`. A shard CI entry also
carries exactly one `shards` member, an object with exactly `count`, `seconds`,
`inventory`, and `change`. The hub derives these values: `count` is N;
`seconds` lists observed durations truncated to whole seconds in shard order;
`inventory` is the manifest's integer `inventory_count`, or `null` for
TRANSITIONAL; `change` is `null` when no count change is recorded, otherwise an
object with exactly `from` (the old count) and `to` (N). This addition contains
only numbers, `null`, or containers of those values, with no job names, paths
or labels. The complete private evidence stays bound by `evidence_sha256`.

The owner policy and the consumer's evidence producer change together. Until
the owner switches the live policy, a static policy keeps working unchanged.
The repository maintainers apply the live policy; this change alters no GitHub setting.

**Hosted post-merge E2E.** Hosted now uses CI `release-pr.yml`, E2E
`release-postmerge.yml` and deploy `release.yml`. Hosted `verified` means
deployed AND the post-deploy smoke passed. This smoke is NOT a pre-deploy gate.
The consumer owns smoke-after-deploy sequencing; the hub checks successful
deploy and E2E evidence with the time bounds below, without comparing their
completion times. E2E requires exactly
`["authz", "build", "verified"]` with no approved skips. Its run and
`preview.source` bind to `pr.merge`; the run must use `workflow_dispatch` on
`main`, also the repository default branch and PR base. Its jobs must finish
at or after the PR's actual `merged_at` and at or before the receipt timestamp;
CI still finishes before merge.

The hub reads `.github/workflows/release-postmerge.yml` through GitHub's
contents API at both `pr.base_sha` and `pr.merge`. Both must identify files with
valid blob SHAs, and those blob SHAs must be equal. A changed gate is REFUSED
with "postmerge workflow differs from tested base", even if its jobs and evidence
artifact succeed. A PR that edits this gate must land first on its own; release
with a later PR whose tested base already contains the new gate.

The run must retain exactly one non-expired
`postmerge-evidence-<run_id>-<run_attempt>` artifact; the hub checks its name and
existence, while its contents remain the hosted repository's private contract.
Keep that evidence non-expired at least as long as every referencing
`release-receipt-hosted` artifact: its expiry must be no earlier than theirs,
including when the uploads occur at different times. Otherwise a later
validation refuses even an already-published verified receipt with
"missing/ambiguous postmerge evidence". The existing stored-receipt sweep skip
can avoid revalidation; callbacks still recheck the evidence.

A `ready` receipt is refused under this policy before E2E is read, with either
null or non-null `e2e`, even for an already merged PR. E2E must be non-null
exactly in `verified`. The verifier takes the old coordinator path below only
while the live `hosted` policy entry is the old coordinator policy.
There is one live policy per role and no per-event or per-date policy, so after
the `hosted` key is replaced by the post-merge policy:

- A coordinator-shape `verified` receipt is refused with
  "required check inventory differs from owner policy".
- Every non-verified coordinator-era snapshot with non-null `e2e` is refused
  with "postmerge E2E is required exactly in verified state". This includes
  `pending`, `pr_open`, `testing`, `ready`, `merged`, `deploying`, `failed`,
  `superseded`, and `skipped_by_policy`.
- New-policy `merged` and `deploying` receipts with `e2e: null` are accepted
  when their CI, actual merge, tested base and preview checks pass. Their public
  receipts contain no `e2e` key.

Retain the coordinator-era artifacts as release records; the hosted rollout
order below explains how the collector handles their refusals.

**Hosted coordinator binding.** Only consumer `hosted`, with CI workflow
`release-pr.yml` and E2E workflow `release-coordinator.yml`, can use the base-code
adapter in [`check_coordinator`](../scripts/release_receipts.py). Its E2E
inventory is exactly `["candidate", "release/ready"]` in that order, with no
approved skips. CI still runs at `pr.head`; deploy still runs at `pr.merge`.
Other E2E workflows, apart from hosted post-merge above, retain the exact
PR-head check in `check_run`.

The coordinator run must be completed successfully at the recorded E2E run ID
and attempt, with `head_sha == pr.base_sha`. Its event must be `workflow_run`;
both its repository and head repository must equal the scoped consumer
repository. The repository's configured default branch, PR base and run's
`head_branch` must all be `main`. This checks the recorded tested base rather
than requiring today's moving main SHA after the PR has merged. The existing
unmerged-base, merge-first-parent and CI/E2E-before-merge gates still apply.

From that coordinator run, the hub requires exactly one nonexpired artifact
named `coordinator-binding-<run_id>-<run_attempt>`. Its ZIP SHA-256 must be
present in GitHub metadata and match the downloaded bytes **before parsing**.
The ZIP and expanded JSON each have a 2 MiB limit; the ZIP contains only one
root `binding.json`. That JSON has exactly `schema`, `pr`, `head`, `base`,
`source`, `coordinator`, and `artifact`, with schema
`pineforge/mcp-coordinator-binding/v1` and these bindings:

- `pr`, `head`, `base` equal the receipt PR number, PR head and tested base.
- `source` equals `{"run_id": ci.run_id, "attempt": ci.run_attempt}`.
- `coordinator` equals the checked E2E run ID, attempt and tested-base `sha`.
- `artifact` has exactly `id`, `name`, `digest`, `manifest_sha256`,
  `worker_sha256`, and `container_sha256`. The ID is a positive integer, the
  name is `candidate-<ci.run_id>-<ci.run_attempt>`, the digest is a SHA-256
  digest, and the other hashes are SHA-256 strings. Exactly one nonexpired
  artifact of that name must remain in the source CI run, with the same ID
  and digest; missing, duplicate or replaced candidates fail closed.

Binding PR/run/artifact IDs and attempts must be positive JSON integers;
booleans, numeric strings and floats are refused.

For the legacy coordinator policy, only `candidate` and `release/ready` are
the required hosted E2E jobs.
`pending`, `policy` and `merge` are orchestration jobs, not additions to that
inventory. The legacy coordinator policy's hosted CI requires `validate`, `checks`,
`container`, `candidate`; its deploy requires `deploy`. Neither inventory permits
skips. The post-merge policy's inventories (CI `authz, validate, checks, container`;
E2E `authz, build, verified`; deploy `decide, deploy`) are in the policy example
below. The public
receipt and callback schemas remain v1; the binding stays consumer-side.

An ordinary served-identity object has exactly these five fields:

| Field | Type and allowed value |
|---|---|
| `source` | Commit; `pr.head` for preview (hosted post-merge uses `pr.merge`), `pr.merge` for deployed, previous deployed source for previous. |
| `image_digest` | Digest string; preview and deployed equal the product manifest's index digest. Facts-only may use `null` when no product image is consumed. |
| `facts_commit` | Commit, actually consumed canonical hub facts source. |
| `facts_sha256` | SHA-256 of the exact facts bytes consumed. |
| `deployment_id_sha256` | SHA-256 of the consumer's raw deployment/distribution identity; no raw private deployment ID or URL. |

The ordinary form never has a `provenance` key, including for a real previous
release. The only alternatives are the temporary data `previous` form and the offline legacy `previous` form below.

For product receipts, the hub fetches facts from its fixed repository, verifies
bytes and schema, checks equal/newer Git ancestry, and requires an unchanged
immutable release entry. The prerelease pinned-snapshot rule above applies when
that release entry is absent. The consumer's deploy inventory must include real
served/distribution identity verification and previous/rollback identity
recording. A successful deploy command alone is insufficient. For npm/PyPI,
served state means verified distribution/channel identity. The verified
reporting run itself must be at `pr.merge`.

**Pre-manifest data `previous` (temporary).** Pineforge-data 0.3.1 is the first
data release under this chain. Its previous release, 0.3.0, has neither a
`release_lock.json` nor a `release_manifest.json`. It used the pinned hub 1.0.0
image, while hub facts start at 1.0.1. No true `facts_commit` or `facts_sha256`
ever existed for that previous release. Those keys are **ABSENT**: absence is
chosen over a null or a made-up sentinel value. Either key present with a value,
including `null`, is refused.

Only a product receipt (`schema: pineforge/consumer-receipt/v1`) with
`consumer: data` may use this object, and only in `previous`. It is refused in
`preview`, `deployed`, every other consumer, and every facts-only receipt. The
object has exactly the seven keys shown here; extra or missing keys are refused:

```json
{
  "provenance": "pre-manifest-bootstrap",
  "package": "pineforge-data",
  "version": "0.3.0",
  "source": "fb5cec39b6c6d70af103df0df182d47bb5812191",
  "image_digest": "sha256:b271873d0e91a9eeeb4595daaded9bdfbdbcd3925d3ec1300a833395e2004c86",
  "deployment_id_sha256": "12ffb9b3d3cd270604b06f558ae73a9eb0ca1e2f82a84d45728232091d3e3307",
  "distributions": {
    "pineforge_data-0.3.0-py3-none-any.whl": "609b3e9976ae55fc290c725731cf1dd0266c9b3eb6f3353122c8bcdc05e497bc",
    "pineforge_data-0.3.0.tar.gz": "f29a2bd50f70ff46ebdf31f987260dec3123600ab5bf493741bbbd4e21aaacdc"
  }
}
```

Every value is pinned: `source` is the v0.3.0 tag commit, `image_digest` is the
hub 1.0.0 default, and `distributions` contains exactly those public wheel/sdist
names and their recorded PyPI/GitHub-release SHA-256 values. Swapped names or
hashes fail. `deployment_id_sha256` is recomputed as SHA-256 of canonical JSON
over exactly `{package, version, distributions}`, matching the data adapter's
`served()` identity: sorted keys, compact separators, UTF-8, and a final LF.

This form is meant for one use, only for pineforge-data 0.3.0 as the previous
release when publishing 0.3.1. The hub validates the form and its scope (data
consumer, `previous` slot, exact values); a receipt carries no data package
version, so the hub does NOT itself refuse the form in a later data receipt.
The one-time limit is enforced by the data producer (the exemption in
pineforge-data `scripts/release_chain/publishing.py`, constant block
`BOOTSTRAP_PACKAGE`, only for the 0.3.1 first-adopter lock) and by removal.
Any other package/version and every real previous must use the ordinary
five-key form; a real previous with any `provenance` key is refused. Data 0.3.1
as a later release's previous is a real identity.
**Removal (both repos, in step):** delete this temporary form from the contract
and the data exemption only after (1) data 0.3.1 is verified AND (2) every
stored `release-receipt-data` artifact whose receipt carries the bootstrap
`previous` has expired (data uploads it with 90-day retention): the scheduled
collector re-validates every retained receipt artifact that the hub has not
already stored, so dropping the form earlier makes each such artifact fail
validation; a sweep reports this refusal and continues (see the collector skip rules
below), and a callback naming that run still fails closed.

**Legacy offline `previous` (temporary).** Only a product receipt with
`consumer: offline` may record the real `@pineforge/backtest-mcp` 0.9.40
predecessor in this form, and only in `previous`; it is refused in `preview`,
`deployed`, every other consumer and every facts-only receipt. That predecessor
has no `release-lock.json`. The object has exactly five keys, and every value
must equal this pin:

```json
{
  "legacy": true,
  "npm_version": "0.9.40",
  "npm_integrity": "sha512-o1hmSb6FwjkF8lIwLhENJV+YPbYqSwG1KPvHyViPj5Yan3aHoNRCpM5uINaYbjZKjGS95VDClmASOUSD6ZktVw==",
  "git_head": "b988217f2aa21b6b772fb723adbc89bd4130c3f5",
  "image_digest": "sha256:129aa9cb5db4400523d1fc12a11671cfb820f934d893e4ee8945cd25c5bc202d"
}
```

`legacy` must be the boolean `true`; `npm_version` is bare canonical semver;
`npm_integrity` is `sha512-` plus the canonical base64 encoding of 64 bytes
(86 base64 characters and `==`); `git_head` is a commit and `image_digest` is a
digest, never `null`. The image digest is the multi-architecture OCI index of
`ghcr.io/pineforge-4pass/pineforge-backtest-mcp:v0.9.40`. The hub enforces the
exact identity and scope. The receipt's `release_version` identifies the hub
release, so it does not establish the current offline package version.

**Removal:** remove this legacy exception in the first hub release after offline
MCP ships its first non-legacy release through the new chain (0.9.43 or later).

**State machine.** Ordered progress is
`pending → pr_open → testing → ready → merged → deploying → verified`.
Intermediate snapshots may be omitted: the hub checks all prerequisites of the
reported state even if earlier snapshots were never collected.

| State | Required evidence and meaning |
|---|---|
| `pending` | Target accepted by coordinator; evidence fields may all be null. |
| `pr_open` | Current same-repository PR with tested base/head recorded. |
| `testing` | Same PR evidence; tests are in progress, not yet sufficient for ready. |
| `ready` | PR + successful complete CI/E2E inventories + preview source/image/facts identity. Under the hosted post-merge policy, the hub refuses every `ready` receipt before reading E2E, even for an already merged PR; `e2e` is non-null exactly in `verified`. |
| `merged` | Ready evidence plus actual merge commit, tested first parent and CI/E2E completion before merge (CI only for hosted post-merge). |
| `deploying` | Same evidence as merged; serving has not yet been verified. |
| `verified` | All prior gates + successful complete deploy inventory + deployed and previous identities; report source is the merge commit. Hosted post-merge requires its E2E here. Application also requires its post-merge gate when configured. |
| `failed` | Terminal failure in this attempt; evidence may be null, details stay in the consumer report. |
| `superseded` | Terminal obsolete target in this attempt; evidence may be null. |
| `skipped_by_policy` | Terminal policy skip, accepted only for product prereleases, never stable or facts-only. |

For one consumer/target, compare `(attempt, sequence)` lexicographically. Older
snapshots are ignored. Equal identities are no-ops only for the same entire
canonical receipt and reporting run; reusing them for different evidence is an
error. Within one attempt ordered progress cannot go backward. Failed,
superseded and policy-skipped states require a **larger attempt** to restart;
verified can only remain verified, even across attempts. A later target has its
own state machine. A product target is its event ID; a facts target is the pair
`(facts.commit, facts.sha256)`. Neither delivery attempts nor callback run IDs
advance consumer progress on their own.

**Facts-only variant.** Web and license use exactly the common product fields
above with these changes: set `schema` to
`pineforge/facts-consumer-receipt/v1`; **omit `event_id` and `release_version`
entirely**; add the required `facts` object with exactly `commit` (commit string)
and `sha256` (SHA-256 string) from the validated `facts-update` request. No
product event, manifest, version, image or ready release is needed. Keep the
`image_digest` key in identities, using `null` if irrelevant, or an observed
installed image digest if available. Preview/deployed facts commit and hash must
both equal the target. Previous records the prior served identity using the
ordinary five-key form; the data bootstrap never applies to facts-only receipts.
The same PR, full CI/E2E-before-merge, deploy and reporting-source gates apply.
Facts-only receipts and policies never contain `post_merge`.

The hub fetches `facts/facts.json` at that exact commit, checks its SHA-256 and
schema/semantics, and requires the commit to be on canonical main history.
Facts receipts are appended separately under the hub's never-published draft
`facts-receipts`, keyed by role + facts commit + hash + attempt + sequence. The
serialized receipt planner creates this audit bucket before parallel collectors;
it is not a product candidate and creates no product signal. Facts flags select
receipt polling independently of `RELEASE_READY_CONSUMERS`, so license need not
receive `pineforge-release`. Audit readers need authenticated draft access.

**Complete product receipt example.** All identities and job names here are
synthetic. The matching example policy uses reporting `release.yml`, base
`main`, and `ci.yml` / `e2e.yml` / `deploy.yml`, each with its two listed jobs and
no approved skips. The PR merges at `2020-01-01T00:05:00Z`; checks finish at
`2020-01-01T00:04:00Z`; reporting run 90 is a push at the merge commit.

```json
{
  "schema": "pineforge/consumer-receipt/v1",
  "consumer": "offline",
  "attempt": 90,
  "sequence": 7,
  "state": "verified",
  "timestamp": "2020-01-01T00:07:00Z",
  "pr": {
    "number": 9,
    "base": "main",
    "base_sha": "3333333333333333333333333333333333333333",
    "head": "1111111111111111111111111111111111111111",
    "merge": "2222222222222222222222222222222222222222"
  },
  "event_id": "sha256:12a79d3776c447b1caf9513c96db3407b1d3cd2d71a510081e6763e994c2288e",
  "release_version": "1.6.0",
  "ci": {
    "run_id": 1,
    "run_attempt": 1,
    "sha": "1111111111111111111111111111111111111111",
    "expected": [
      "ci/one",
      "ci/two"
    ],
    "approved_skips": [],
    "results": {
      "ci/one": "success",
      "ci/two": "success"
    }
  },
  "e2e": {
    "run_id": 2,
    "run_attempt": 1,
    "sha": "1111111111111111111111111111111111111111",
    "expected": [
      "e2e/one",
      "e2e/two"
    ],
    "approved_skips": [],
    "results": {
      "e2e/one": "success",
      "e2e/two": "success"
    }
  },
  "deploy": {
    "run_id": 3,
    "run_attempt": 1,
    "sha": "2222222222222222222222222222222222222222",
    "expected": [
      "deploy/one",
      "deploy/two"
    ],
    "approved_skips": [],
    "results": {
      "deploy/one": "success",
      "deploy/two": "success"
    }
  },
  "preview": {
    "source": "1111111111111111111111111111111111111111",
    "image_digest": "sha256:4444444444444444444444444444444444444444444444444444444444444444",
    "facts_commit": "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
    "facts_sha256": "7777777777777777777777777777777777777777777777777777777777777777",
    "deployment_id_sha256": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
  },
  "deployed": {
    "source": "2222222222222222222222222222222222222222",
    "image_digest": "sha256:4444444444444444444444444444444444444444444444444444444444444444",
    "facts_commit": "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
    "facts_sha256": "7777777777777777777777777777777777777777777777777777777777777777",
    "deployment_id_sha256": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
  },
  "previous": {
    "source": "4444444444444444444444444444444444444444",
    "image_digest": "sha256:4444444444444444444444444444444444444444444444444444444444444444",
    "facts_commit": "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
    "facts_sha256": "7777777777777777777777777777777777777777777777777777777777777777",
    "deployment_id_sha256": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
  }
}
```

**Complete facts-only receipt example.** The policy is the same structure with
artifact `release-receipt-license`. The facts target below is synthetic; a real
consumer must copy and verify the requested canonical commit/hash.

```json
{
  "schema": "pineforge/facts-consumer-receipt/v1",
  "consumer": "license",
  "attempt": 90,
  "sequence": 7,
  "state": "verified",
  "timestamp": "2020-01-01T00:07:00Z",
  "pr": {
    "number": 9,
    "base": "main",
    "base_sha": "3333333333333333333333333333333333333333",
    "head": "1111111111111111111111111111111111111111",
    "merge": "2222222222222222222222222222222222222222"
  },
  "ci": {
    "run_id": 1,
    "run_attempt": 1,
    "sha": "1111111111111111111111111111111111111111",
    "expected": [
      "ci/one",
      "ci/two"
    ],
    "approved_skips": [],
    "results": {
      "ci/one": "success",
      "ci/two": "success"
    }
  },
  "e2e": {
    "run_id": 2,
    "run_attempt": 1,
    "sha": "1111111111111111111111111111111111111111",
    "expected": [
      "e2e/one",
      "e2e/two"
    ],
    "approved_skips": [],
    "results": {
      "e2e/one": "success",
      "e2e/two": "success"
    }
  },
  "deploy": {
    "run_id": 3,
    "run_attempt": 1,
    "sha": "2222222222222222222222222222222222222222",
    "expected": [
      "deploy/one",
      "deploy/two"
    ],
    "approved_skips": [],
    "results": {
      "deploy/one": "success",
      "deploy/two": "success"
    }
  },
  "preview": {
    "source": "1111111111111111111111111111111111111111",
    "image_digest": null,
    "facts_commit": "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
    "facts_sha256": "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff",
    "deployment_id_sha256": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
  },
  "deployed": {
    "source": "2222222222222222222222222222222222222222",
    "image_digest": null,
    "facts_commit": "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
    "facts_sha256": "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff",
    "deployment_id_sha256": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
  },
  "previous": {
    "source": "4444444444444444444444444444444444444444",
    "image_digest": null,
    "facts_commit": "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
    "facts_sha256": "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff",
    "deployment_id_sha256": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
  },
  "facts": {
    "commit": "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
    "sha256": "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
  }
}
```

**Callback.** After artifact upload, use a hub-only App installation token with
Contents write to POST `repos/pineforge-4pass/pineforge-release/dispatches`.
The repository_dispatch event type is exactly **`pineforge-release-status`**.
`client_payload` has exactly four keys, with no receipt, state, facts, repository
name, URL or extra identity fields:

| Key | Type and allowed value |
|---|---|
| `schema` | String, exactly `pineforge/consumer-signal/v1`. |
| `consumer` | One of the six role strings; must be selected by the product or facts flags. |
| `release_version` | Product version string as above; JSON `null` for a facts-only callback. The key is always present. |
| `run_id` | Integer, the trusted **reporting workflow run containing the uploaded receipt artifact**, not the CI/E2E/deploy run or a hub run. |

Complete product callback request:

```json
{
  "event_type": "pineforge-release-status",
  "client_payload": {
    "schema": "pineforge/consumer-signal/v1",
    "consumer": "offline",
    "release_version": "1.6.0",
    "run_id": 90
  }
}
```

Complete facts-only callback request (the facts commit/hash live in the artifact):

```json
{
  "event_type": "pineforge-release-status",
  "client_payload": {
    "schema": "pineforge/consumer-signal/v1",
    "consumer": "license",
    "release_version": null,
    "run_id": 90
  }
}
```

The callback is only a wakeup. Its version is a routing hint, never evidence;
the validated artifact/manifest or facts target is authoritative. Polling can
collect the same artifact after a lost callback. Never dispatch the full
receipt as `client_payload` or use issue comments/issues as receipt transport.

Run `python3 scripts/consumer_receipt_example.py` to print the synthetic product
example, or `python3 scripts/consumer_receipt_example.py --facts-only` for the
license example. Real consumer builders must supply actual evidence, target
identities and their owner-approved inventories. The hub test validates these
examples against its own validator, including the documented JSON.
Both complete examples and the synthetic builder use the ordinary five-key
form; the data bootstrap above is a separate, literal documented example.
Use `--consumer hosted` for a synthetic hosted receipt with CI at the PR head
and post-merge E2E and preview at the merge commit. Its example policy is the
exact hosted entry below; the E2E run must retain its post-merge evidence artifact.
Use `--consumer application` for a synthetic application receipt with base `dev`
and `post_merge` evidence at the merge commit. Its policy matches the application
example below; replace all `example-*` values with APP's real workflows and
inventories before use. Other consumer examples omit `post_merge`.

Neutral hub assets retain numeric IDs, commit/image/facts identities and hashes
of private evidence/inventories. Private repository names, job labels, deployment
URLs and raw deployment IDs stay in the consumer artifact. Aggregate assets are
appended only when state changes; one release incident tracks progress and is
assigned/mentioned to the configured owner. Only verified served-state evidence
produces receipt-role success; compute completes at delivery acceptance as
described above. Facts freshness uses the latest facts-file change,
not unrelated main commits; current served facts evidence becomes overdue after
30 minutes. Product readiness and consumer-stage ages have separate thresholds,
with a longer app default. Monitor these assets/issues, not green dispatch runs.

## Supervisor configuration

Do not enable a receipt role until its consumer has removed moving runtime
defaults and installed PR/CI/E2E/deploy gates; the same holds for every role.
Compute instead waits for its merged pair-validation receiver and explicit
first-pair gate. Consumer App identities must not bypass
their required branch checks, and no consumer may use an admin merge. Configure
`authz` and `release/ready` as REQUIRED hub branch/ruleset status checks.
`release/ready` requires successful authz and change detection, then the complete
suite inventory; only a verified documentation-only PR may skip suites.

The hub's `python-test.yml` and `facts-validate.yml` PR checks use GitHub-hosted
runners: `authz` uses `runs-on: ubuntu-24.04`; the other PR jobs use
`runs-on: ubuntu-latest`,
a standing exception for pineforge-release, without a `PF_CI_LABELS`
environment variable, with these CI runner assignments:
`python-test.yml` jobs `changes`, `fingerprint-canonical`, `description-renderer`,
`release-ready-replay` and `release-ready` use `runs-on: ubuntu-24.04` for every
configured event, including pushes to `main` and `master`.
`facts-validate.yml` job `validate` uses `runs-on: ubuntu-24.04` for pull requests
and pushes to `main`.
Both workflows run on every pull request without path or
branch filters. Their first job is the canonical `authz` from
`ci-labels.md`, `name: authz`,
`runs-on: ubuntu-24.04`, `permissions: {}`, no
condition, checkout or secrets, and the canonical no-timeout comment.
Its eight payload fields are `EVENT`, `REPO`, `HEAD_REPO`, `HEAD_IS_FORK`,
`ASSOCIATION`, `PR_AUTHOR`, `WR_HEAD_REPO` and `WR_ACTOR`; the other two
environment values are `GH_TOKEN` and
`ALLOWED_BOTS: "dependabot[bot] pineforge-app[bot]"`.
The job grants no token scopes and uses `${{ github.token }}` only for the
`pull_request` and `workflow_run` metadata permission lookups.
For `pull_request`, authz requires this repository's non-fork head and accepts
an `OWNER`, `MEMBER` or `COLLABORATOR` author association, the exact author login
`dependabot[bot]` or `pineforge-app[bot]`, or author permission `admin`, `maintain`
or `write` read from GitHub.
An author outside the bot allowlist reported as `CONTRIBUTOR`, including a
member with private organization membership, passes only with `admin`,
`maintain` or `write` permission read from GitHub; a failed lookup refuses the run.
For `workflow_run`, authz requires non-empty `WR_HEAD_REPO` and `WR_ACTOR`;
`WR_HEAD_REPO` must equal `REPO`. The only bots accepted are
`pineforge-app[bot]` or `pineforge-ci-dispatcher[bot]`.
`ALLOWED_BOTS` applies only to `pull_request`; `dependabot[bot]` and every other
`*"[bot]"` login are refused without a permission lookup. Other, non-bot actors
require `admin`, `maintain` or `write` permission read from GitHub; a failed
permission lookup refuses the run.
The allowed ordinary events are `push`, `workflow_dispatch`, `schedule`,
`merge_group`, `release`, `workflow_call` and `repository_dispatch`;
`pull_request_target` and unknown events fail red.
Allowed runs are recorded in the job summary; refusals emit a GitHub error
annotation, record the reason in the summary and exit with status 1.

Every other job needs `authz`, retaining the existing documentation-only
conditions. `release/ready` uses `if: ${{ always() }}` and starts with
`Refuse an unauthorised run before anything else` before evaluating the job inventory.
That first step has `if: ${{ needs.authz.result != 'success' }}` and a two-line
`run: |` block, exactly as in the canonical aggregate: an `echo` of
`::error::authz did not pass; nothing of this run's code is checked out or run`,
then `exit 1` on the next line.
An unsuccessful authz result fails the job before any other step; successful
authz skips that refusal. The existing inline
inventory script then requires successful change detection and the expected
result for every suite. The inventory step also has
`if: needs.authz.result == 'success'`.
Only the existing documentation-only PR rule accepts skipped suites; authz
must always succeed. Ordinary jobs with a status override such as `!cancelled()`
must also require `needs.authz.result == 'success'` in their condition; this
enforces dependency success rather than testing a PR's repository.
The workflow pins require the same first refusal step for every job with a
direct authz dependency whose condition uses `always()`, `!cancelled()`,
`failure()` or `success() || failure()`, before any checkout, action or
repository code (SECURITY #819).
Every subsequent step in these jobs, including third-party actions, requires
`if: needs.authz.result == 'success'`; an existing condition follows `&&`
inside parentheses so every branch remains guarded (#836/#837).
The required aggregate uses `always()` so cancellation cannot skip the check:
GitHub counts a skipped required check as success, allowing a cancelled run
to appear green without running its tests (#838/#839).

The repository setting is required because a fork can edit or delete
`authz` in its proposed workflow.
For private repositories, Settings > Actions > General > "Fork pull request
workflows" must have "Run workflows from fork pull requests" OFF, and the
setting must be read back.
For public repositories, require approval for all external contributors
(`all_external_contributors`); the self-hosted runner group must restrict
access to the org's private repositories with "Allow public repositories" OFF.
The dispatcher's identity gate decides who gets a runner; authz supplies
the second lock and the readable red verdict.
An outside contributor's run held for approval leaves required authz
pending and blocks merging.
If approved, the dispatcher refuses the runner and cancels the run;
cancelled or failed authz blocks merging.
A member's own fork fails the canonical authz check.
The existing `merge_group` trigger remains
configured and passes the canonical authz script. macOS stays hosted
(no hardware); this repository has no macOS jobs. Credential/release jobs
use `ubuntu-latest` by the same standing exception, including publication workflows.

| Name / setting | Scope | Purpose |
|---|---|---|
| `PINEFORGE_APP_ID`, `PINEFORGE_APP_PRIVATE_KEY` (existing) | Hub `release-automation` environment | Short-lived, one-target installation tokens; no PAT fallback. |
| App installation permissions | The App's full permission set on every installed repository, including the private compute repository | Confirm the full set in the App's settings before the owner decides O-1. The App already holds Actions write for the hub; installing it on compute grants that and every other App permission there. The mint uses `owner: github.repository_owner` and joins the same owner's installation. Hub tag pushes and producer-event reconciliation; consumer dispatch and completion evidence reads. Automatic publication uses a separate hub mint with Actions write only; manual recovery uses a write-access operator's login. Each mint asks only for the permissions needed by that job: hub Contents write, or the separate hub Actions write; receipt consumers Contents read/write, Actions read and Pull requests read; delivery-only compute uses only the existing Contents-write dispatch mint. Consumer PR writers in other repos separately need Pull requests write without branch bypass. |
| `RELEASE_HOSTED_MCP_REPOSITORY`, `RELEASE_APPLICATION_REPOSITORY`, `FACTS_WEB_REPOSITORY` (existing) | Hub `release-automation` environment secrets | Private short repository names for neutral hosted/application/web targets. Public offline/data/license names are fixed in workflows. |
| `RELEASE_COMPUTE_REPOSITORY` (new secret) | Hub `release-automation` environment secrets | Private short name of the compute target repository; the application target likewise lives in `RELEASE_APPLICATION_REPOSITORY`. Both reuse the existing one-target App mint. No values belong in source or public audit assets. |
| `RELEASE_RECEIPT_POLICY` (new secret) | Hub repository Actions secret (read by the receipt verify job, which runs in the `release-automation` environment; do not also create it in the environment, it would shadow this one) | JSON map of each enabled receipt role to its trusted receipt workflow/artifact/base and full CI/E2E/deploy job inventories, plus optional application-only `post_merge`. Compute needs no entry. Keep private workflow/job details out of public source. |
| `RELEASE_READY_CONSUMERS` | Hub repository | Explicit comma-separated dispatch roles. Empty keeps product delivery off. Every role must also be accounted for in `RELEASE_READY_EXCLUDE`; this variable's selection meaning is unchanged. |
| `RELEASE_READY_EXCLUDE` (optional variable; empty) | Hub repository | Explicit comma-separated exclusions using the same duplicate and unknown-role checks. Every role must be in exactly one list; unset means empty. Set `web,license,compute` for the initial stable configuration. Exclusions appear in the fanout check's JSON and human output. |
| `RELEASE_COMPUTE_FIRST_PAIR` (new variable; empty/off) | Hub repository | Bare canonical semver lower bound for compute, including prereleases. Compute must also be in `RELEASE_READY_CONSUMERS`. When selected, validate the value once before processing releases. A malformed nonempty value suppresses compute deliveries and sets the fixed `compute_configuration_error` output before any release work, while retaining compute in each release's completion inventory with its existing delivered, failed or pending state. Failed or pending compute keeps the incident incomplete; the typo cannot authorize a complete status or incident closure. Other roles' delivery planning continues; the configuration error alone leaves the script's exit status at 0. The workflow reports it after consumer notification as described below. Diagnostics name the variable and say its value was not accepted, without exposing the value. An unselected compute role ignores the value. Keep empty until the receiver merges; no older-pair backfill for the initial rollout. |
| `RELEASE_REPORT_OWNER` (new variable) | Hub repository | GitHub login to assign/mention on release and failure issues. |
| `RELEASE_READY_MAX_AGE_MINUTES` (optional variable; 60) | Hub repository | Missing readiness prerequisite alert threshold. |
| `RELEASE_CONSUMER_MAX_AGE_MINUTES` (optional variable; 180) | Hub repository | Non-app missing/stalled completion threshold. |
| `RELEASE_APPLICATION_MAX_AGE_MINUTES` (optional variable; 1440) | Hub repository | App stage freshness, separate from per-test time limits. |
| `FACTS_LICENSE_DISPATCH_ENABLED` | Hub repository | Set true after the license facts receiver and receipt policy are ready; selects license facts dispatch and receipt polling without changing product role selection. `FACTS_WEB_DISPATCH_ENABLED` similarly gates web facts delivery and polling. |
| Actions permissions, Issues, GHCR visibility | Hub repository | Permit workflow contents/packages/issues writes; enable Issues and public pulls of the existing GHCR package. |
| `release-automation` environment (existing) | Hub repository | Permit protected main and release `v*` tags and the intended automatic jobs. Required human reviewers would pause full automation. |
| Release asset setting | Hub repository | These releases keep append-only audit/receipt assets after publication; GitHub's repository-wide immutable-release setting must permit these appends. The scripts enforce manifest/fixed-tag byte immutability and never overwrite/delete them; the one thing that two jobs delete is the empty name of an upload that broke off (see Rollback and validation). |
| Receivers and callback credentials | Each enabled receipt consumer | Receiver on default branch; own CI + E2E aggregate required; scoped hub Contents-write callback token; artifact upload/read access. Delivery-only compute instead requires its pair-validation receiver, with no consumer callback or receipt artifact polling. |

The `finalize` job exports `compute_configuration_error` from the `ready` step
alongside its existing `deliveries` output. For a malformed compute floor alone,
the script exits 0, so `set -euo pipefail` reaches the delivery-output step and
`notify-consumers` sends the other roles' planned deliveries. If any finalizer
control fails, delivery-output emits `[]`, the notify condition also requires a
successful finalizer result, and the reservation cleanup job releases unsent
attempts.
The final `report-compute-configuration-error` job has
`needs: [finalize, notify-consumers]` and
`if: ${{ always() && needs.finalize.outputs.compute_configuration_error != '' }}`.
After those jobs finish or skip, it prints exactly one fixed
`::error::RELEASE_COMPUTE_FIRST_PAIR value was not accepted; compute is off for this run`
line and exits 1, making the run fail visibly. It uses `permissions: {}` and a
single shell step, with no checkout, environment secrets or token. An empty
configuration output skips this job. A separate row or facts failure retains
its existing failure path; the configuration output is already written before
either can raise, so the final job still reports the configuration problem.
Outside Actions, the same `compute_configuration_error` key and fixed text are
printed as a `key=value` line on stdout when `GITHUB_OUTPUT` is unavailable.

Policy example: the `offline` entry remains a synthetic structure, not a
production inventory. The `hosted` entry is the exact policy from hosted
`receipt.mjs` at `0a1c82c8`, following the 2026-10-21 post-merge change.
Merge that hosted entry into the existing
`RELEASE_RECEIPT_POLICY` only after installing this hub adapter, preserving every
other consumer entry. The release operator applies the live policy; this change does
not alter GitHub settings.

The `application` entry uses the supplied base `dev`, literal artifact name,
eight CI job names (including exact matrix expansions), and post-merge gate.
Its reporting `workflow`, CI workflow filename, and entire `e2e` and `deploy`
sections below are **example values**, marked `example-*`; APP must provide
their real values. When CI expands to 13 jobs, APP must supply all 13 exact job
names. Do not use the example E2E/deploy inventories as production gates.

```json
{
  "offline": {
    "workflow": "release.yml", "artifact": "release-receipt-offline", "base": "main",
    "ci": {"workflow": "ci.yml", "expected": ["check", "unit"], "approved_skips": []},
    "e2e": {"workflow": "e2e.yml", "expected": ["stdio-parity", "syminfo", "negative"], "approved_skips": []},
    "deploy": {"workflow": "publish.yml", "expected": ["publish", "served-identity"], "approved_skips": []}
  },
  "hosted": {
    "workflow": "release-report.yml",
    "artifact": "release-receipt-hosted",
    "base": "main",
    "ci": {
      "workflow": "release-pr.yml",
      "expected": ["authz", "validate", "checks", "container"],
      "approved_skips": []
    },
    "e2e": {
      "workflow": "release-postmerge.yml",
      "expected": ["authz", "build", "verified"],
      "approved_skips": []
    },
    "deploy": {
      "workflow": "release.yml",
      "expected": ["decide", "deploy"],
      "approved_skips": []
    }
  },
  "application": {
    "workflow": "example-application-report.yml",
    "artifact": "release-receipt-application",
    "base": "dev",
    "ci": {
      "workflow": "example-application-ci.yml",
      "expected": [
        "check",
        "image-build-contexts",
        "studio-responsive (1)",
        "studio-responsive (2)",
        "studio-responsive (3)",
        "studio-paths",
        "studio-perf-build",
        "studio-perf"
      ],
      "approved_skips": []
    },
    "e2e": {
      "workflow": "example-application-e2e.yml",
      "expected": ["example-candidate-e2e"],
      "approved_skips": []
    },
    "deploy": {
      "workflow": "example-application-deploy.yml",
      "expected": ["example-served-identity", "example-rollback-identity"],
      "approved_skips": []
    },
    "post_merge": {
      "workflow": "ci-post-merge.yml",
      "expected": ["test", "int"],
      "approved_skips": []
    }
  }
}
```

Supervisor must populate the **actual complete expected job names**, including
matrix expansions, from each reviewed consumer. A tiny example inventory
must never be used to omit existing required checks.

Rollout order for the application `post_merge` section: a receipt must carry
`post_merge` exactly when the policy has it, and `collect` re-checks every
retained application reporting artifact that the hub has not already stored.
Put the policy with `post_merge` in place together with the application
emitter change. While an artifact of the old shape is retained and not yet
stored, each sweep reports and skips it (collector skip rules below) until it
expires. Changing any inventory has the same effect.

**Hosted rollout order.**
`collect` re-validates every retained `release-receipt-hosted` artifact in ascending
run-id order, except an artifact the hub already stored (collector skip rules below).
After the `hosted` policy swap, retained coordinator-shape `verified` artifacts
and every non-verified snapshot with non-null `e2e` are refused as listed above
when they reach validation. This covers `pending`, `pr_open`, `testing`, `ready`,
`merged`, `deploying`, `failed`, `superseded`, and `skipped_by_policy`, rather
than only `verified`. In a sweep (the scheduled sweep and a manual `--run-id 0`
sweep), each refusal gets a `::warning::` line in the job log and opens no issue.
The sweep skips the refused artifact and
continues with the remaining artifacts. One that the hub already stored with the
same `(attempt, sequence)`, canonical-evidence digest and reporting run ID is
not validated again, including when a newer receipt is also stored. A collection
triggered by a callback names one run id, checks only that run and still fails
closed, so a new post-merge receipt verifies through its callback either way.
Keep the coordinator-era artifacts and their public receipts as release records.
The stored public form is recorded on the hub release as
`consumer-hosted-<attempt>-<sequence>.json`, where `attempt` is the receipt's
automation attempt and `sequence` its snapshot sequence.

**Retained artifacts until follow-up B.** The collector has no explicit
policy-version marker yet, so each 30-minute sweep can encounter the same
old-policy artifacts. Each refusal produces a `::warning::` line in the job
log without opening or reopening an issue. Preserve the old artifacts.

In a sweep, a transport failure while collecting a run gets three tries with
waits of 5 and 15 seconds. If all fail, `collect` fails and names the run.
Other request errors and `Pending` still abort the sweep. A callback fails
closed without a retry; the next sweep collects the run.

**Collector skip rules.** The sweep skips a bad or old-shape artifact and logs
a `::warning::` line in the job log without opening or reopening an issue.
This includes encrypted ZIP entries, unsupported compression and corrupt
compressed data, JSON `null` and other non-object receipt documents. The sweep
omits validation of a product artifact only when the hub retains its own
`(attempt, sequence)`, canonical-evidence digest **and reporting run ID** for
the same role and release. A greater stored key alone does not establish that
an earlier artifact was validated. An unmatched older artifact is validated
and reported; even otherwise-valid older evidence is reported as having no
matching retained evidence, without rewriting the newer receipt. Equal evidence
from a different reporting run is validated and refused as receipt identity
reuse, including when a newer receipt is also stored. Facts-only artifacts are
still validated. A callback names one run and still fails closed. Non-404 HTTP
errors (including authentication, rate limits and server failures) and
unhandled `OSError` exceptions stay fatal on the first attempt. A transport
failure is fatal at once in a callback, and in a sweep after the three tries
above. `Pending` (including a 404, an unknown
release or an unavailable artifact) aborts the sweep before any later receipt
can advance against the missing earlier state. The next sweep processes the
earlier receipt first, so terminal-state and state-regression checks still
apply to the later receipt. Each skipped run gets its own `::warning::` line
in the job log. The reason uses a fixed safe character set. Skips no longer
reopen an issue.

After processing all candidates and reporting skips, the sweep checks the
required product targets for its role. A published, manifest-backed release
requires a stored receipt when the role is in `RELEASE_READY_CONSUMERS` or the
release has an accepted `delivery-<role>.json` audit. The audit preserves this
requirement when only the workflow planner received the product configuration.
Draft and rejected releases, releases superseded by a newer stable release,
and the aggregate's prerelease policy skips are exempt. A missing required
receipt fails the collector, including when no artifact was discovered or
every candidate was skipped. A valid receipt of an intermediate state
satisfies collection; aggregate completion still requires its terminal
completion states. Facts-only polling creates no product delivery requirement
and retains its separate canonical-history and freshness checks.

Per-release receipt exclusions are recorded in [`facts/receipt-exclusions.json`](../facts/receipt-exclusions.json).
The versioned data file names a canonical release tag, a sorted nonempty list of
roles, and a plain sentence explaining each exclusion. The sweep and aggregate
omit a role only for the named release/role pair; later releases are checked in
full, and compute plus every other unlisted role stays checked. Add an entry
with its release, sorted roles and reason when a reviewed exemption is needed,
and remove that entry when the exemption no longer applies. A missing or
malformed file aborts the check; `RELEASE_READY_CONSUMERS` remains unchanged.

## Rollback and validation

`release-rollback.yml` is an explicit protected-environment entry point. It adds
a rejection marker, stops future fan-out, restores only aliases still pointing
to that rejected image from the previously recorded good digests, and verifies
readback. Newer aliases are left alone. Fixed tags, images, source assets and
manifests are preserved.

An alias without a previous image, such as `X.Y` at the first release of its
series, is neither deleted nor given an invented target: it stays on the
rejected image, and the run and its incident name it. The run is green when every
alias that had an image before is off the rejected one again. It is red when one
of them is not, or when it broke off before; its last line says which, and
starting it again is harmless.

The marker cannot be taken back: the next release needs a higher version. The
finalizer counts a rejected release as absent, so its next run, by schedule or by
hand without a tag, puts `latest` on the last good release and makes that one
GitHub's latest.

An upload to a release page can break off. GitHub then keeps the file's name with
nothing in it, in the state `starter`; an upload that still runs looks the same.
Neither the release nor the list of releases names such a file, so it looks as if it
had never been there. Only the list of that release's own files has it:

```bash
gh api --paginate repos/pineforge-4pass/pineforge-release/releases/<number>/assets \
  --jq '.[] | select(.state != "uploaded") | [.id, .name, .state]'
```

`release-finalize.yml`, `release-rollback.yml` and `release-redeliver.yml` ask for
that list before they decide anything about a release. If GitHub doesn't give it
whole, they do nothing with that release and are red. What they do depends on the
file that broke off:

| File | What happens |
|---|---|
| The rejection marker | It counts by its name: nothing is sent, and no alias is moved to that release. Start the rollback again at once, it lays a whole one; until then a consumer that downloads the marker finds none. |
| `delivery-<consumer>.json`, `delivery-redelivered-<consumer>-<n>.json` | The consumer has been sent to, and only it can say whether the release has arrived. It isn't sent to again, the others are, and the incident calls it `failed` and gives the file's number. Look there; if the release hasn't arrived, start `release-redeliver.yml`. |
| The finalizer's own files | The next run lays them anew. |
| `consumer-*` | The next receipts run lays it anew. A redelivery to that consumer is refused until then. |
| Any other name, such as a source archive | The finalizer does nothing with that release until the file is whole or deleted. A rollback goes on. |

A release whose manifest or recorded aliases broke off had moved no alias yet, so a
rollback has none to restore. It still lays the marker; without it the finalizer
would finish that release at its next run.

GitHub mostly lets a whole file take a broken one's place. Sometimes it refuses
(HTTP 422) until the broken one is deleted, so the finalizer and the rollback
delete it first, and their log gives its name and number. They never delete a file
that is whole, or one of another release. Publishing, the receipts run and the
sending job delete nothing: where GitHub refuses, they are red. Delete that one
file by its number then, and start the job again.

**A hub rollback sends no consumer signal.** Consumers may keep the rejected
release while hub aliases revert, so mixed versions are possible. Each consumer
owns its explicit rollback and served-state verification; coordinate those
rollbacks separately.

CI runs the existing release/source/harness tests plus the ready replay and
negative controls. See [the current replay entry point](../tools/release-dry-run/README.md).
`tests/test_release_coordinator_receipts.py` adds local API/ZIP fixtures for
truthful hosted receipts and red cases for source trust, binding and candidate
replacement, archive digests, PR/head/base/attempt mismatches and inventory
changes, plus regressions for the original exact-SHA path. The existing
`test_release_*.py` discovery includes it in CI. These tests are written for
CI/cloud execution and are not run on a laptop; local validation is limited to
Python compilation and `git diff --check` (plus YAML parsing if a workflow
changes).
No test suite, Docker runtime/build, live dispatch, publication, token mint,
credential read or deployment is needed on a laptop to implement this change.

## Running the image: scratch space (engine 1.7.0)

For engine 1.7.0 runs, the image writes scratch files when a run closes a trade.
Scratch is under `TMPDIR`, which defaults to `/tmp`;
`docker/entrypoint.sh` creates `$TMPDIR/pf-work.*`.

Memory-backed scratch is refused with the run failure codes
`report_sink_failed` / `scratch_io`. This includes Docker
`--read-only --tmpfs /tmp`, Kubernetes `emptyDir: {medium: Memory}`, and any
ramfs/tmpfs mount.

Mount a disk-backed volume at `/tmp`, or set `TMPDIR` to a directory on a
disk-backed volume, for example `-e TMPDIR=/scratch -v <host-dir>:/scratch`.
The root filesystem can stay read-only while the scratch volume is writable.

With a read-only root filesystem, HPO subcommands also need a writable,
disk-backed artifact cache: mount a volume at
`/home/pineforge/.cache/pineforge/hpo`, or pass `--cache-dir` pointing into
writable disk-backed storage.

Docker examples (replace `<host-dir>` and `<cache-dir>` with disk directories
writable by UID 10001 and `<image>` with your image reference; use an HPO image
for the second command and add your usual input mounts and arguments):

```sh
docker run --read-only -v <host-dir>:/tmp <image> ...
docker run --read-only -v <host-dir>:/tmp \
  -v <cache-dir>:/home/pineforge/.cache/pineforge/hpo \
  -v "$PWD/tests/fixtures/release-smoke:/in:ro" \
  <image> hpo run /in/study.json --engine-root /opt/pineforge
```

For Kubernetes, use a disk-backed `emptyDir` without `medium: Memory`, or a
PersistentVolume:

```yaml
spec:
  containers:
    - name: runner
      image: <image>
      securityContext:
        readOnlyRootFilesystem: true
      volumeMounts:
        - name: scratch
          mountPath: /tmp
        - name: hpo-cache
          mountPath: /home/pineforge/.cache/pineforge/hpo
  volumes:
    - name: scratch
      emptyDir: {}
    - name: hpo-cache
      emptyDir: {}
```
