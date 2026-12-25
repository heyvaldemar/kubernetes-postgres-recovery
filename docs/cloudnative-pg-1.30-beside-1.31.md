# CloudNativePG 1.30 beside 1.31: a dead primary, a restore, the token, the Pooler, a monolith import

Measured by [`tests/upgrade/beside.py`](../tests/upgrade/beside.py) on kind on GitHub-hosted runners, with the Barman Cloud plugin 0.16.0 and PostgreSQL 18.6. The 1.30 side is 1.30.2 (chart 0.29.2), the 1.31 side 1.31.0 (chart 0.30.0). Commit [`2e48207`](https://github.com/heyvaldemar/kubernetes-postgres-recovery/commit/2e482078aa9e3c2a216c9f65d85cf0e3ba262e20), [run 51839927028](https://github.com/heyvaldemar/kubernetes-postgres-recovery/actions/runs/51839927028), three runs of each; a figure is the range of the three, rounded to a second.

What happened is claimed in [`tests/upgrade/beside_judge.py`](../tests/upgrade/beside_judge.py), which fails when a claim does not hold, and four planted errors each have to fail theirs. The seconds are read from the run's table.

## A primary that dies

Three instances, one synchronous standby required, default failover settings. One client opens a new connection for every write, another holds a single session open. A fourth cluster is left alone beside them.

| What happens to the primary | What is measured | 1.30.2 | 1.31.0 |
|---|---|---|---|
| force deleted | new primary after | 21 to 22 s | 20 to 22 s |
| | longest stop, new connection per write | 23 to 25 s | 24 to 28 s |
| | longest stop, session held open | 20 to 21 s | 20 to 22 s |
| instance manager killed (`SIGKILL`) | new primary | none, restarted in place | none, restarted in place |
| | longest stop, new connection per write | 5 to 11 s | 5 to 11 s |
| | longest stop, session held open | 3 to 8 s | 3 to 8 s |
| instance manager stopped (`SIGSTOP`) | new primary after | **none in 180 s** | 50 to 55 s |
| | longest stop, new connection per write | **146 to 148 s** | 26 to 27 s |
| | longest stop, session held open | under 1 s | 18 to 22 s |

No acknowledged write was lost in any of them. The cluster left alone never stopped for longer than 1 s.

A killed process is not a failover on either version: the kubelet restarts the container and the same instance stays primary.

The hung one is where they differ. Stopping the instance manager leaves PostgreSQL running under it. On 1.30.2 new connections through the read-write Service stopped getting in about half a minute after the signal, the session already open went on writing, and in 180 seconds nobody else was promoted, though the operator had marked a failover pending at about the same point as on 1.31. That stop was still going when the test gave up and killed the process itself. The grace period the kubelet gives that container is the Pod's, 1800 seconds; the test did not wait for it. On 1.31.0 the liveness probe has [a grace period of its own](https://github.com/cloudnative-pg/cloudnative-pg/blob/v1.31.0/docs/src/installation_upgrade.md#upgrading-to-1310), 5 seconds with the default lease: the container was restarted and a replica was promoted. The held session is the price, cut where 1.30.2 let it run. Setting that grace back to 1800 seconds on a 1.31.0 cluster is one of the planted errors.

## A restore from the bucket

A source cluster gets 100 rows, a base backup, a point in time, one row more, and then loses the table. It is restored to the end of the WAL, to the point in time, and to a time before the first backup, which cannot succeed.

| | 1.30.2 | 1.31.0 |
|---|---|---|
| what does the restore | a Job, `<cluster>-1-full-recovery`, then the instance Pod | an init container, `bootstrap-instance`, in the instance Pod |
| to the end of the WAL, ready after | 48 to 51 s | 39 to 40 s |
| to a point in time, ready after | 50 to 51 s | 39 to 40 s |
| `kubectl wait` for the Job | sees it created, then complete | never sees one, and runs out on a restore that succeeded |
| a restore that cannot succeed | the Job's Pods fail one after another, five of them in 240 s; the Cluster's phase stays `Setting up primary` | the phase becomes `Cluster is unrecoverable and needs manual intervention` |

Both versions restored the right data: the point in time holds the 100 rows and not the 101st.

Both make the instance Pod a second time before the restored cluster is ready, without the plugin's sidecar, since these restores do not archive. On 1.31 the second Pod has no `bootstrap-instance` either: the Pod you are left with does not have the restore's log.

A script, a pipeline or a runbook that waits for that Job by name waits until its own timeout on 1.31. The Cluster's `Ready` condition is set by both.

## The ServiceAccount token and the backups, across the upgrade

The operator goes from 1.30.2 to 1.31.0 under a three instance cluster, a one instance cluster held back with `cnpg.io/reconcilePodSpec: disabled`, two Poolers, and a Pod of its own that runs under the cluster's ServiceAccount.

| Mounting a ServiceAccount token | Before | After |
|---|---|---|
| instance Pods | 4 of 4 | 4 of 4 |
| containers in them | 12 of 12 | 9 of 12 |
| Pooler Pods | 2 of 2 | 2 of 2 |
| your Pod under the cluster's ServiceAccount | 1 of 1 | 0 of 1 |

The replaced instance Pods have `automountServiceAccountToken: false`; the operator adds the token as a volume of its own, into `postgres` and the plugin's sidecar, no longer into `bootstrap-controller`. The held back Pod is as it was. So as many database Pods carry a token as before; what goes away is the token that anything else under that ServiceAccount got without asking.

Base backups completed and WAL was archived before and after, on the replaced cluster and on the held back one: the Barman Cloud plugin kept working.

## Through a Pooler

On the cluster that existed, both Poolers, the built-in one and one with its own `auth_query`, let the application through before and after the upgrade, and the built-in one a role with no grant as well: existing databases [stay open to `PUBLIC`](operator-upgrade-1.31.md#who-may-connect).

On a cluster made on 1.31.0:

| Pooler | Role | What happens |
|---|---|---|
| built-in | the application's | connects |
| built-in | one without `CONNECT` on the database | is not let in: a client that waits is told `permission denied for database` after about 15 seconds, one with `connect_timeout=10` saw only `timeout expired` |
| own `auth_query` | the application's | refused until `GRANT CONNECT ON DATABASE postgres TO` the Pooler's authentication role, then connects |

The 10 second client is from [run 51836336300](https://github.com/heyvaldemar/kubernetes-postgres-recovery/actions/runs/51836336300), an earlier revision of the script.

The operator grants `CONNECT` on `postgres` to the built-in Pooler's role, not to yours. With your own, the error names the database `postgres`, not the one the application asked for.

## A monolith import: GHSA-725c-v6f3-3fwv

The project [disclosed it](https://github.com/cloudnative-pg/cloudnative-pg/security/advisories/GHSA-725c-v6f3-3fwv) and fixed it in 1.30.3 and 1.31.0: `bootstrap.initdb.import` of type `monolith` with a non-empty `roles` list wrote password verifiers of the source cluster to the log of the import.

Measured with a source made for it and thrown away: four roles with random passwords, one of them named in `roles`. The logs are read and compared in memory, and only counts leave the job.

| Source roles whose verifier is in the log | 1.30.2 | 1.30.3 | 1.31.0 |
|---|---|---|---|
| the import's | **all 4** | none | none |
| the new instance's, the operator's, the source's | none | none | none |

The import itself brought over the named role only, on all three. Naming one role did not narrow what was written. If such an import ran on an affected version and its logs were kept or shipped somewhere, the advisory asks to change the password of every source role that has one, and of the imported roles on the destination, and to purge those logs.

No chart ships 1.30.3, so it is chart 0.29.2 with the 1.30.3 image.

## What this does not show

- One kind node: no node failure, no network partition, no hung kubelet or disk. A stopped process stands in for a hung instance manager; a hung PostgreSQL under a live instance manager was not tried.
- Default `failoverDelay` and `primaryLease`, synchronous replication `ANY 1` required. Nothing else.
- A database of a few rows. The restore seconds are the fixed cost, not a forecast.
- Restores from the object store through the plugin only: no volume snapshot, no `pg_basebackup`.
- Where the token is mounted, not what it may do.
- SCRAM passwords only, no md5. PostgreSQL's statement logging stayed at its defaults, so what it records under other settings was not looked at. Log collectors were not modelled.
- 1.30.3 was used for the import only.
