# Threat model

What can lose or corrupt the data, what stands against each, and the check that shows it holds. A threat with no check is listed under residual risks rather than claimed.

## What is protected

The rows in the database, and the ability to get them back: to a moment before a mistake, after the loss of the primary, after the loss of the cluster.

## Threats, controls and evidence

| Threat | Control | Check |
|---|---|---|
| The primary dies with commits only it has | a synchronous standby (`ANY 1`) confirms every commit; `dataDurability: required` holds writes rather than acknowledge them alone | e2e 4: primary force-deleted under writes; every acknowledged write on the new primary. Static: `number >= 1`, `required` |
| A mistake in the data (DROP, DELETE without WHERE) | base backups and WAL in the bucket, 7-day recovery window | e2e 3: a restore to a second before a DROP has every row before it and none after |
| The cluster and its volumes are lost | the bucket outside the PostgreSQL cluster (in this repository still in the same kind cluster); `archive_timeout: 60s` | e2e 5: cluster and volumes deleted, restore from the bucket alone; the last write's WAL archived within 90 seconds with no forced switch |
| Backups stop and nobody notices | `ContinuousArchiving` condition; the daily drill | e2e 2 and 6: archiving reported working; a cluster that is Ready and does not archive is detected |
| A restore writes over the backups it reads | restore templates have no archiver; the plugin refuses a used path | static: a restore template with `plugins` fails; e2e 6: the refusal is observed |
| A malformed restore starts and runs to the wrong point | the operator's admission webhook | e2e 0: four malformed restore manifests refused or admitted as expected, one well-formed control admitted |
| An image changes under its tag | every image by digest, in manifests and in the rendered charts | static `images`, with planted tags |
| A pod gets more than it needs | Pod Security `restricted` on the database and the bucket | static: both namespaces enforce it; the cluster runs under it in every e2e run |
| Backup credentials in Git | generated at install, kept only in the cluster | `scripts/install.sh`; nothing in the repository |
| The database's key used for more than its backups | the S3 identity has rights on the `backups` bucket only, and no `Admin` | e2e 2: the key lists, writes and deletes in its bucket and is refused a new one |
| Anything in the cluster reads or removes the backups through a port that asks for no key | a NetworkPolicy on the store: the S3 port from the database's namespace and the plugin, the master and the filer from the bucket job alone, the volume server from no one | e2e 2: with no key, a Pod in the database's namespace reaches the S3 port and no other, and a Pod elsewhere none. Static: two planted openings |

## Findings from the build

**Ready is not backed up.** A cluster created under the name of one whose archive is still in the bucket serves every query and reports Ready, while the plugin refuses to archive over the old path (`Expected empty archive`). Only the `ContinuousArchiving` condition says so. Monitoring that watches Ready would show green over a database with no backups. The drill's step 6 builds that cluster and requires all three: Ready, not archiving, the refusal in the log.

**A failover is only as short as the client's timeout.** The first measurement of the failover was 136 seconds without an acknowledged write. The database had moved on long before: the client had no connect timeout, and its connection to the killed primary's address waited out TCP's SYN retries. With `PGCONNECT_TIMEOUT=3` the measurement is the database's. An application without a connect timeout, or a pool without a health check, turns a seconds-long failover into minutes.

**A target time without a zone is read as UTC.** The operator refuses a target that is not a time, two targets at once, and a source that is not declared, all at apply, before any restore runs. It admits `2026-10-14 16:50:01` and reads it as UTC (`ParseTargetTime` in CloudNativePG's machinery). Typed from a wall clock outside UTC, that is a restore to the wrong hour, and every check after it passes against the wrong data. The runbook says to write the zone; the drill's step 0 keeps a plant that fails if the operator's behaviour changes.

## Residual risks

- **One node.** The three instances share one kind node, so there is no zone to lose and the synchronous standby costs no network latency. On a real cluster: spread the instances across zones (CloudNativePG's affinity settings), and expect each commit to pay the round trip to the nearest standby.
- **The bucket is in the same cluster, and its keys can delete.** Retention needs delete rights, and anyone with the keys can remove every backup. A real setup puts the bucket in another account with object lock (S3 Object Lock, or the provider's equivalent) for at least the recovery window, and gives the database write access without delete where the provider allows a separate lifecycle rule to prune.
- **The store's other ports are shut by the network, not by the store.** SeaweedFS's master, filer and volume server still ask for nothing. The policy holds where the cluster's network plugin enforces NetworkPolicy, as kind's does, and it does not stand against the store's own node ([a node always reaches its Pods](https://kubernetes.io/docs/concepts/services-networking/network-policies/)), or against whoever may `exec` into the store or create Pods in `object-store`. A provider's object storage has no such side door; on a cluster that runs its own store, put the store's own authentication behind the policy.
- **No alert.** A failed archive is visible in the cluster's status and found by the next daily drill, up to a day later. CloudNativePG exports metrics for a Prometheus alert on archive failures and on time since the last successful archive; this repository does not deploy one yet.
- **Backups are as private as the store.** WAL and base backups are compressed and not encrypted here. On a cloud bucket, set the `ObjectStore`'s `encryption` (`AES256` or `aws:kms`, for data and for WAL) so the store encrypts every file, with a KMS key the database's role cannot schedule for deletion.
- **Major versions.** Upgrades from one PostgreSQL major version to the next are not exercised.

## How to explain this to a customer

We do not trust a backup we have not restored, so we restore three ways every day: to a second before a mistake, onto a standby when the main server dies mid-write, and from cloud storage alone when everything else is gone. Each one is checked by reading the data back. The open items are the ones that need a real cloud account: storage that even an administrator cannot delete during the retention window, and servers in different zones.
