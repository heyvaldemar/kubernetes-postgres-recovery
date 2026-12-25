# CloudNativePG 1.30 to 1.31: what upgrading the operator does to clusters that exist

Measured by [`tests/upgrade/`](../tests/upgrade/) on kind on GitHub-hosted runners: the operator goes from 1.30.2 to 1.31.0 (charts 0.29.2 and 0.30.0), with the Barman Cloud plugin 0.16.0 and PostgreSQL 18.6 on both sides. Commit [`1e4d229`](https://github.com/heyvaldemar/kubernetes-postgres-recovery/commit/1e4d229b06a03f99927fcc35d4fecdc078696c6f), [run 51705729406](https://github.com/heyvaldemar/kubernetes-postgres-recovery/actions/runs/51705729406), three runs of each variant; a figure is the range of the three, rounded to a second.

What was replaced, which side of a line a stop fell on, and who could connect are claims in [`tests/upgrade/judge.py`](../tests/upgrade/judge.py), which fails when one does not hold. The seconds are read from the run's table.

## The restart

Upgrading the operator replaced every instance of every cluster that had default settings, with nobody asking for it. The [1.31 upgrade notes](https://github.com/cloudnative-pg/cloudnative-pg/blob/v1.31.0/docs/src/installation_upgrade.md#upgrading-to-1310) say why: two changes to the Pod, the liveness probe's grace period and a ServiceAccount token that is no longer mounted automatically.

With [in-place instance manager updates](https://github.com/cloudnative-pg/cloudnative-pg/blob/v1.31.0/docs/src/installation_upgrade.md#in-place-updates-of-the-instance-manager) switched on, the same instances were replaced and writes stopped for as long. In-place updates avoid a restart when only the instance manager changes; here the Pod changes too.

The same operator restarted on 1.30.2, with no upgrade, replaced nothing and stopped no writes for longer than 1 s.

## How long writes stop

Two kinds of client: one opens a new connection for every write (five a second), one holds a single session open and writes over it.

| Cluster made on 1.30.2 | Instances replaced | New connection per write: longest stop | Session held open: longest stop |
|---|---|---|---|
| default settings | 3 of 3 | 16 s | no such client |
| default settings, a session held open | 3 of 3 | **196 to 197 s** | 13 to 17 s |
| the same session held, `primaryUpdateMethod: switchover` | 3 of 3, the primary moves | 7 to 14 s | 6 to 10 s |
| the same session held, patched to `smartShutdownTimeout: 0` before the upgrade | 3 of 3 | 16 to 17 s | 14 to 16 s |
| `primaryUpdateStrategy: supervised` | 2 of 3, the primary waits | 1 s | no such client |
| annotated `cnpg.io/reconcilePodSpec: disabled` | 0 of 3 | 1 s | no such client |

The last two are not finished upgrades: the supervised cluster sits in `Waiting for user action` until someone promotes a replica, and the annotated one keeps its old Pods and instance manager.

The long stop is the smart shutdown. Clusters made on 1.30 have `smartShutdownTimeout: 180` stored, and 1.31 [leaves it there](https://github.com/cloudnative-pg/cloudnative-pg/blob/v1.31.0/docs/src/installation_upgrade.md#upgrading-to-1310). During a smart shutdown PostgreSQL [refuses new connections](https://github.com/cloudnative-pg/cloudnative-pg/blob/v1.31.0/docs/src/instance_manager.md#shutdown-control) (`the database system is shutting down`) and waits for the open ones to close. A session that does not close holds it for the whole 180 seconds: the client with the held session kept writing, and everyone else was turned away. A connection pool holds such sessions.

## Smart shutdown, old clusters and new

| | Cluster made on 1.30.2 | Cluster made on 1.31.0 |
|---|---|---|
| `smartShutdownTimeout` | 180 | 0 |
| primary deleted with a session held: until the Pod is gone | 183 s | 3 to 4 s |
| the same: longest stop in new-connection writes | 190 s | 10 to 11 s |

`kubectl apply` of the cluster's manifest, which does not set the field, left the stored 180 in place. `kubectl replace` with the same manifest set it to 0.

## Who may connect

A role with no grant, after the upgrade:

| Database | Can it connect |
|---|---|
| `app`, `postgres`, `template1` of a cluster that existed | yes, as before |
| `app`, `postgres`, `template1` in a restore of that cluster's backup, made on 1.31.0 | yes |
| `app`, `postgres`, `template1` of a new cluster | no: `permission denied for database`, until `GRANT CONNECT` |
| a `Database` declared after the upgrade, on a cluster whose instances were replaced | no |
| the same on a held-back cluster, supervised or annotated | **yes**: its primary still runs the 1.30.2 instance manager, which is what creates the database |
| with in-place updates on, the same on the annotated cluster | no: its instance manager was updated without a restart |
| with in-place updates on, the same on the supervised cluster | **yes**: the waiting primary kept the old manager |

The [upgrade notes](https://github.com/cloudnative-pg/cloudnative-pg/blob/v1.31.0/docs/src/installation_upgrade.md#new-databases-no-longer-allow-public-to-connect) say existing databases are not affected, and they were not. A database that existed, or that was declared while its cluster was held back, stays open until `CONNECT` is revoked from `PUBLIC` by hand.

## Before upgrading

- Every cluster with default settings restarts its instances. Choose the hour, or hold clusters back with `supervised` or `cnpg.io/reconcilePodSpec: disabled` and release them one at a time.
- Look for clients that hold sessions open. With the stored 180 seconds, they decide how long everyone else waits.
- Two settings avoided that wait here: `primaryUpdateMethod: switchover`, which also moves the primary to another instance, and `smartShutdownTimeout: 0` patched in beforehand, which replaced no instance by itself. The price is the open sessions: the held one was first cut 35 to 45 seconds after the upgrade started instead of about 215 to 230, with a [fast shutdown](https://www.postgresql.org/docs/18/server-shutdown.html) that rolls back a transaction in flight.
- A held-back cluster is not on the new behaviour: until its instance manager is the new one, databases declared on it are open to `PUBLIC`.

## What this does not show

- One kind node, three instances, a few thousand rows, five writes a second per client. A shutdown's checkpoint and WAL replay grow with data and write rate: the seconds here are small-database figures, not a forecast.
- Only 1.30.2 to 1.31.0. Nothing older was tried.
- Not tried: a node drain, a cluster of one instance, a Pooler in front, `CLUSTERS_ROLLOUT_DELAY` and `INSTANCES_ROLLOUT_DELAY`, promoting the supervised cluster to finish its upgrade, synchronous replication off, a volume snapshot backup.
- A primary that dies, a restore, the ServiceAccount token, the Pooler and the monolith import are looked at apart from this, [with the two versions side by side](cloudnative-pg-1.30-beside-1.31.md).
