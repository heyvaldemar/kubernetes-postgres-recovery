# Changelog

All notable changes to this project are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- A measurement of what moving the CloudNativePG operator from 1.30.2 to 1.31.0 does to clusters that already exist (`tests/upgrade/`, `.github/workflows/upgrade.yml`): clusters made before the upgrade and one made after, with the operator's defaults, with in-place instance manager updates, with two ways of not waiting for a held session, and a control that only restarts the operator, three runs each, and three runs sabotaged on purpose. What it found is in `docs/operator-upgrade-1.31.md`. `scripts/install.sh` takes `SKIP_CNPG=1` to leave the operator and the plugin to it.
- The drill checks that the database's S3 key works only in its bucket: it lists, writes and deletes in `backups` and is refused a new bucket. It also prints what a restored cluster, and one created again over a used path, say about their own archiving.
- `AGENTS.md` (and a `CLAUDE.md` that imports it): the rules an AI agent working on this repository is held to: claims only as checks in the drill or the static checks, a check trusted only after it has failed, risky changes proved on a branch, where each pin lives, measured numbers only from named runs, how a release is cut and verified, and no backup called good until a restore from it has been read back.
- A weekly check of every pin against upstream: `scripts/check-freshness.py`, run by the verify workflow on its schedule and by hand. It compares the charts the scripts install with their repository's index, every image pinned by digest with what its tag resolves to now, the tools in `tools.lock` with their newest releases, and the CI images. Dependabot here watched the workflows' actions and nothing else, so a chart, an image or a tool could fall behind without a sound. Its first run found helm one patch behind.
- Live status: every e2e run uploads its checks and measurements (`E2E_RESULTS`), and `.github/workflows/status.yml` rewrites the `status` branch after each run with the last 30 days on main: green days, the streak, the latest checks (`scripts/status.py`). The README's second row of badges reads it.

### Changed

- CloudNativePG 1.31.0 (chart 0.30.0), the Barman Cloud plugin 0.16.0 (chart 0.9.0), cert-manager 1.22.0, the rebuilt `postgresql:18.6-minimal-trixie` image, kubectl 1.37.4 and helm 4.3.3, each digest and hash taken from its publisher. Operator 1.31 changes what new clusters get (no `CONNECT` for `PUBLIC` on the databases it creates, `smartShutdownTimeout` 0) and, by its release notes, recreates every instance Pod of a cluster it upgrades; the drill creates its clusters on 1.31, so it exercises none of the upgrade.
- `scripts/check-freshness.py` is the fleet's one copy of the freshness check, fleet-ops `templates/check-freshness.py`, and what this repository pins is listed in `freshness.json`. A release younger than three days is now a warning that names the moment it becomes a failure: the release-age rule keeps such a version off main anyway, and every upstream release used to turn the check red for three days nobody was allowed to act on. A release whose date cannot be read still fails, and so does a tag that moved to a new digest.
- The status workflow hands its push credential to git through git's environment, not its command line, which any process on the runner can read.
- helm v4.3.1 in `tools.lock`, its hashes checked against helm's own checksum files.

### Security

- **The store's master, filer and volume server are closed to the cluster.** They ask for no key, and a Pod in the database's namespace or any other could list, read, write and delete the backups through them. `manifests/object-store/networkpolicy.yaml` leaves the S3 port to the database's namespace and the plugin, and the master and filer to the job that creates the bucket. The drill asks every port from inside and outside the namespace, and two planted openings fail the static check. A cluster installed earlier gets the policy from `scripts/install.sh`, run again.
- **The database's S3 key is limited to the `backups` bucket and is no longer an administrator of the store.** `scripts/install.sh` gave it `Admin`, so a leaked key could have created or removed buckets. A cluster installed earlier keeps its old key: delete the secrets `object-store/object-store-s3` and `database/backup-s3`, run `scripts/install.sh` again and restart SeaweedFS.
- **A run by hand never replaces a signature a release already carries.** `.github/workflows/release-assets.yml`, started by hand, now refuses a release that already has its signature, or one it cannot read. Replacing the files would have made the signature name `main` instead of the tag, and a check pinned to the tag's identity would then refuse the release. To replace them on purpose, delete the three files first.
- **A release is verified for its exact signer** (69cbbd8). `.github/workflows/release-assets.yml` checks the signature against this repository's `release-assets.yml` on the ref the run ran on; before, any workflow of the repository on any branch passed. A changed archive must now be refused in the tool's own words, so Sigstore out of reach or a missing tool fails the job instead of passing it. A run started by hand runs only from `main`.

### Fixed

- **A True `ContinuousArchiving` is not proof of archiving.** A restored cluster, which has no archiver, reports it. The disaster recovery runbook now checks that the new cluster's WAL reaches the bucket, and ADR 4 and `AGENTS.md` say so.
- The documents promised the last write's WAL in the bucket within a minute, while the drill allows 90 seconds. Both now say 90 seconds, and "a bucket outside the cluster" now says which cluster: outside the PostgreSQL cluster, still inside the same kind cluster.
- **The freshness check judges a Terraform provider against its newest stable release.** `scripts/check-freshness.py`, the fleet's one copy, took the registry's last published version, pre-releases included, so coder/coder 2.20.1-pre0 read as newer than a pin on 2.20.0. It now takes the newest stable version the registry lists.

## [1.0.0] - 2026-10-14

### Added

- PostgreSQL 18.6 on CloudNativePG 1.30.1, three instances with a synchronous standby required, WAL and daily base backups through the Barman Cloud plugin 0.15.1 to an S3 bucket (SeaweedFS on kind), a one-minute archive ceiling and a 7-day recovery window. Every image by digest; Pod Security restricted.
- The recovery drill (`tests/e2e/run.sh`), daily on a fresh kind cluster: a restore to a second before a `DROP TABLE`, a failover under writes with every acknowledged write checked on the new primary, a restore from the bucket alone after the cluster and its volumes are deleted, and a cluster that is Ready while it refuses to archive over a used path.
- Five planted restore manifests the drill dry-runs against the operator first: a target that is not a time, two targets and an undeclared source are refused at apply; a well-formed restore is admitted, and so is a target time with no zone, which the operator reads as UTC.
- A recording of the drill (`docs/demo/drill.cast`, rendered to `docs/demo/drill.gif`).
- Static checks with 11 planted violations, each caught: images by digest in the manifests and the rendered charts, every manifest against the CRDs the pinned charts install, and the properties recovery depends on.
- Runbooks for point-in-time recovery and disaster recovery, four decision records, a threat model.

[Unreleased]: https://github.com/heyvaldemar/kubernetes-postgres-recovery/compare/v1.0.0...HEAD
[1.0.0]: https://github.com/heyvaldemar/kubernetes-postgres-recovery/releases/tag/v1.0.0
