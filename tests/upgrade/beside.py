#!/usr/bin/env python3
"""beside.py --scenario failover|restore|access|import --version X [--plant NAME] --out FILE

CloudNativePG 1.30 and 1.31 side by side, on the things the upgrade measurement
(measure.py) does not reach. Records; tests/upgrade/beside_judge.py judges.

  failover  the primary of one cluster is killed, of another its Pod is force
            deleted, of a third its instance manager is stopped (SIGSTOP); a
            fourth is left alone
  restore   a restore from the bucket, one to a point in time and one that
            cannot succeed, and what a script waiting for the restore's Job sees
  access    on an upgrade from FROM to TO (--version TO): where the
            ServiceAccount token is mounted, whether backups still work, who
            gets through a Pooler
  import    a monolith import that moves one role: whether password verifiers
            reach a log. Verifiers are only counted and compared in memory, and
            no line of any log is printed or written anywhere

Needs what measure.py needs; failover also needs docker, to reach the kind
node. Every password is made here, travels on stdin and is never written down.
Destructive to the database namespace.
"""
import argparse
import base64
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time

import yaml

import measure as M

NS = M.NS
NODE = "postgres-recovery-control-plane"
TOKEN_PATH = "/var/run/secrets/kubernetes.io/serviceaccount"
VERIFIER = re.compile(r"SCRAM-SHA-256\$\d+:|\bmd5[0-9a-f]{32}\b")
FAILURES = ("killed", "deleted", "hung")
# How long a stopped instance manager is watched for a new primary.
HUNG_WINDOW = 180


def release(version):
    """(chart, image) of an operator version. FIX has no chart of its own."""
    v = M.V
    return {v["FROM_VERSION"]: (v["FROM_CHART"], v["FROM_IMAGE"]),
            v["TO_VERSION"]: (v["TO_CHART"], v["TO_IMAGE"]),
            v["FIX_VERSION"]: (v["FROM_CHART"], v["FIX_IMAGE"])}[version]


def install(version, plugin=True):
    chart, image = release(version)
    M.log("operator %s" % version)
    M.operator(chart, image, False)
    if plugin:
        M.plugin()
        with open(os.path.join(M.ROOT, "manifests/database/objectstore.yaml")) as f:
            M.apply(next(d for d in yaml.safe_load_all(f) if d))


def cluster_doc(name, instances=3):
    """The repository's database under another name; one instance drops the
    synchronous standby it could not have."""
    doc = M.declared_cluster()
    doc["metadata"]["name"] = name
    doc["spec"]["instances"] = instances
    if instances == 1:
        doc["spec"]["postgresql"].pop("synchronous", None)
    return doc


def bare_cluster(name, spec):
    """A cluster without the backup plugin: one instance, nothing archived."""
    base = M.declared_cluster()["spec"]
    return {"apiVersion": "postgresql.cnpg.io/v1", "kind": "Cluster",
            "metadata": {"name": name, "namespace": NS},
            "spec": dict({"instances": 1, "imageName": base["imageName"], "storage": {"size": "1Gi"},
                          "resources": base["resources"]}, **spec)}


def pod_obj(name):
    return M.kjson("-n", NS, "get", "pod", name)


def restart_count(pod):
    st = pod.get("status", {})
    return sum(s.get("restartCount", 0) for s in st.get("containerStatuses", []) + st.get("initContainerStatuses", []))


def is_ready(name, instances):
    try:
        st = M.cluster_obj(name).get("status", {})
    except RuntimeError:
        return False
    ready = {c["type"]: c["status"] for c in st.get("conditions", [])}.get("Ready")
    return st.get("readyInstances") == instances and ready == "True"


def secret_value(name, key):
    out = M.run(["kubectl", "-n", NS, "get", "secret", name, "-o", "json"], quiet=True).stdout
    return base64.b64decode(json.loads(out)["data"][key]).decode()


def login(cluster, host, user, db, password, tries=1, patience=10):
    """A real connection made from the cluster's primary Pod, password on stdin."""
    script = ('IFS= read -r PGPASSWORD; export PGPASSWORD; '
              'psql "host=$1 user=$2 dbname=$3 connect_timeout=$4" -qtAc "select 1" 2>&1')
    message = ""
    for n in range(tries):
        if n:
            time.sleep(5)
        r = M.run(["kubectl", "-n", NS, "exec", "-i", M.primary(cluster), "-c", "postgres", "--",
                   "bash", "-c", script, "bash", host, user, db, str(patience)],
                  stdin=password + "\n", check=False, quiet=True)
        text = r.stdout.strip()
        if r.returncode == 0 and text == "1":
            return {"ok": True, "message": ""}
        message = " ".join(ln.strip() for ln in text.splitlines() if ln.strip())[:240]
    return {"ok": False, "message": message}


# --- failover --------------------------------------------------------------------

def node(*args):
    return M.run(["docker", "exec", NODE, *args], quiet=True).stdout


def container_pid(pod):
    """The pid, on the kind node, of the postgres container's first process:
    the instance manager."""
    cid = next(c["containerID"] for c in pod_obj(pod)["status"]["containerStatuses"] if c["name"] == "postgres")
    return int(json.loads(node("crictl", "inspect", cid.split("//", 1)[1]))["info"]["pid"])


def acked_ids(cluster):
    return [int(ln.split()[1]) for ln in M.client_log("writer", cluster).splitlines() if ln.startswith("ok ")]


def wait_whole(cluster, gone_uid=None, timeout=900):
    """Three instances ready again. After a delete the status still says three
    for a moment, so the Pods are asked first."""
    end = time.time() + timeout
    while time.time() < end:
        try:
            mine = [p for p in M.pods().values() if p["cluster"] == cluster]
        except RuntimeError:
            mine = []
        if len(mine) == 3 and all(p["ready"] and not p["deleting"] and p["uid"] != gone_uid for p in mine):
            break
        time.sleep(2)
    M.wait_ready(cluster, timeout=max(int(end - time.time()), 60))


def fail_primary(kind, cluster):
    pod = M.primary(cluster)
    before = pod_obj(pod)
    grace = next(c for c in before["spec"]["containers"] if c["name"] == "postgres")
    out = {"primary_before": pod,
           "liveness_grace": grace.get("livenessProbe", {}).get("terminationGracePeriodSeconds"),
           "pod_grace": before["spec"].get("terminationGracePeriodSeconds")}
    pid = None if kind == "deleted" else container_pid(pod)
    t0 = time.time()
    M.log("%s: %s its primary %s" % (cluster, {"killed": "SIGKILL to", "deleted": "force deleting",
                                               "hung": "SIGSTOP to"}[kind], pod))
    if kind == "deleted":
        M.kubectl("-n", NS, "delete", "pod", pod, "--grace-period=0", "--force", "--wait=false")
    else:
        node("kill", "-9" if kind == "killed" else "-STOP", str(pid))

    pending = new = None
    primary = pod
    window = HUNG_WINDOW if kind == "hung" else 300
    while time.time() - t0 < window:
        try:
            st = M.cluster_obj(cluster).get("status", {})
        except RuntimeError:
            time.sleep(1)
            continue
        now = time.time() - t0
        if pending is None and st.get("targetPrimary") != pod:
            pending = round(now, 1)
        if st.get("currentPrimary") != pod:
            new, primary = round(now, 1), st.get("currentPrimary")
            break
        # A killed container may come back before anyone is promoted.
        if kind == "killed" and now > 90 and pending is None and is_ready(cluster, 3):
            break
        time.sleep(0.5)
    st = M.cluster_obj(cluster).get("status", {})
    out.update(pending_s=pending, new_primary_s=new, primary_after=primary,
               phase_at_end_of_watch=st.get("phase"), watched_s=round(time.time() - t0, 1))

    if kind == "hung" and new is None:
        # Record the window as it was, then free the cluster: kill what is stopped.
        t1 = time.time()
        out["writer"] = M.writer_stats(cluster, t0 - 5, t1)
        out["holder"] = M.holder_stats(cluster, t0 - 5, t1)
        out["restarts_in_window"] = restart_count(pod_obj(pod)) - restart_count(before)
        M.log("%s: no new primary after %ds, killing the stopped process" % (cluster, HUNG_WINDOW))
        node("kill", "-9", str(pid))
        wait_whole(cluster)
        out["primary_after_kill"] = M.primary(cluster)
    else:
        if kind == "hung":
            # A promotion does not stop the old primary's process by itself.
            time.sleep(30)
            out["stopped_process_outlived_the_promotion"] = restart_count(pod_obj(pod)) == restart_count(before)
            if out["stopped_process_outlived_the_promotion"]:
                node("kill", "-9", str(pid))
        wait_whole(cluster, gone_uid=before["metadata"]["uid"] if kind == "deleted" else None)
        ready = time.time()
        time.sleep(15)
        t1 = time.time()
        out["ready_again_s"] = round(ready - t0, 1)
        out["writer"] = M.writer_stats(cluster, t0 - 5, t1)
        out["holder"] = M.holder_stats(cluster, t0 - 5, t1)
        after = pod_obj(pod)
        out["same_pod"] = after["metadata"]["uid"] == before["metadata"]["uid"]
        out["restarts_in_window"] = restart_count(after) - (restart_count(before) if out["same_pod"] else 0)
    out["t0"] = t0
    M.log("%s: new primary after %s s, longest stop in new-connection writes %s s" % (
        cluster, out["new_primary_s"], out["writer"]["longest_gap_s"]))
    return out


def failover(res, plant, save):
    install(res["version"])
    image = M.declared_cluster()["spec"]["imageName"]
    names = ["c-" + k for k in FAILURES] + ["c-control"]
    for name in names:
        doc = cluster_doc(name)
        if plant == "long-grace" and name == "c-hung":
            M.log("PLANT: the pod's grace period for the liveness probe on c-hung")
            doc["spec"]["probes"] = {"liveness": {"terminationGracePeriodSeconds": 1800}}
        M.apply(doc)
    res["operator_image"] = M.operator_image()
    for name in names:
        M.wait_ready(name)
        M.start_clients(("writer", "holder"), name, image)
    time.sleep(45)

    started = time.time()
    control_primary = M.primary("c-control")
    res["clusters"] = {}
    for kind in FAILURES:
        res["clusters"][kind] = fail_primary(kind, "c-" + kind)
        save()
        time.sleep(30)
    ended = time.time()
    res["control"] = {"primary_before": control_primary, "primary_after": M.primary("c-control"),
                      "writer": M.writer_stats("c-control", started, ended), "watched_s": round(ended - started, 1)}
    for kind in FAILURES:
        name = "c-" + kind
        acked = acked_ids(name)
        present = {int(x) for x in M.psql(name, "select id from heartbeat;\n", db="app").split()}
        res["clusters"][kind]["acknowledged"] = len(acked)
        res["clusters"][kind]["acknowledged_and_lost"] = sum(1 for i in acked if i not in present)


# --- restore ---------------------------------------------------------------------

class JobWaiter(threading.Thread):
    """A script that knows the Job's name: waits for it to exist, then for it to
    complete."""

    def __init__(self, job, timeout):
        super().__init__(daemon=True)
        self.job, self.timeout = job, timeout
        self.seen = {"job": job, "created": False, "completed": False, "message": ""}

    def wait(self, what):
        r = M.run(["kubectl", "-n", NS, "wait", "--for=" + what, "job/" + self.job, "--timeout=%ds" % self.timeout],
                  check=False, timeout=self.timeout + 60)
        self.seen["message"] = r.stderr.strip()[-200:]
        return r.returncode == 0

    def run(self):
        self.seen["created"] = self.wait("create")
        if self.seen["created"]:
            self.seen["completed"] = self.wait("condition=complete")


def note_pod(pods, p):
    """Adds one sighting of a Pod. A Pod made again under the same name is
    another Pod with another list of init containers, so each is kept."""
    seen = pods.setdefault(p["metadata"]["name"], {"uids": [], "init_by_pod": [], "init_containers": [],
                                                   "containers": [], "restarts": 0})
    inits = [c["name"] for c in p["spec"].get("initContainers", [])]
    if p["metadata"]["uid"] not in seen["uids"]:
        seen["uids"].append(p["metadata"]["uid"])
        seen["init_by_pod"].append(inits)
    seen["init_containers"] += [c for c in inits if c not in seen["init_containers"]]
    seen["containers"] = [c["name"] for c in p["spec"]["containers"]]
    seen["restarts"] = max(restart_count(p), seen["restarts"])


def watch_restore(name, doc, window):
    """Applies a cluster that restores, and keeps every Job, Pod and phase it
    shows until it is Ready or the window ends."""
    waiter = JobWaiter(name + "-1-full-recovery", window)
    waiter.start()
    t0 = time.time()
    M.apply(doc)
    jobs, pods, phases, ready = {}, {}, [], None
    selector = "cnpg.io/cluster=" + name
    while time.time() - t0 < window:
        for j in M.kjson("-n", NS, "get", "jobs", "-l", selector)["items"]:
            st = j.get("status", {})
            jobs[j["metadata"]["name"]] = {"succeeded": st.get("succeeded", 0), "failed": st.get("failed", 0)}
        for p in M.kjson("-n", NS, "get", "pods", "-l", selector)["items"]:
            note_pod(pods, p)
        phase = M.cluster_obj(name).get("status", {}).get("phase")
        if phase and (not phases or phases[-1][1] != phase):
            phases.append([round(time.time() - t0, 1), phase])
        if is_ready(name, 1):
            ready = round(time.time() - t0, 1)
            break
        time.sleep(1)
    waiter.join(window + 180)
    return {"ready_s": ready, "jobs": jobs, "pods": pods, "phases": phases, "waiter": dict(waiter.seen)}


def recovery_doc(path, name, target=None):
    with open(os.path.join(M.ROOT, "manifests/recovery", path)) as f:
        doc = next(d for d in yaml.safe_load_all(f) if d)
    doc["metadata"]["name"] = name
    if target:
        doc["spec"]["bootstrap"]["recovery"]["recoveryTarget"]["targetTime"] = target
    return doc


def now_in_database(cluster):
    return M.psql(cluster, "select to_char(clock_timestamp() at time zone 'UTC', 'YYYY-MM-DD HH24:MI:SS.US') || '+00';\n")


def archived_now(cluster, timeout=180):
    """Writes, closes the WAL segment and waits until it is in the bucket."""
    M.psql(cluster, "create table if not exists archived_marker (at timestamptz default now());\n"
                    "insert into archived_marker default values;\n", db="app")
    segment = M.psql(cluster, "select pg_walfile_name(pg_switch_wal());\n")
    end = time.time() + timeout
    while time.time() < end:
        if M.psql(cluster, "select coalesce(last_archived_wal, '') >= '%s' from pg_stat_archiver;\n" % segment) == "t":
            return True
        time.sleep(3)
    return False


def restore(res, plant, save):
    install(res["version"])
    M.apply(cluster_doc("pg"))
    res["operator_image"] = M.operator_image()
    M.wait_ready("pg")
    M.psql("pg", "create table ledger (id int primary key, note text not null);\n"
                 "insert into ledger select g, 'before the target' from generate_series(1, 100) g;\n", db="app")
    M.backup("base", "pg")
    time.sleep(2)
    target = now_in_database("pg")
    time.sleep(2)
    M.psql("pg", "insert into ledger values (101, 'after the target');\n", db="app")
    if plant == "late-target":
        M.log("PLANT: the target taken after row 101")
        time.sleep(2)
        target = now_in_database("pg")
    time.sleep(2)
    M.psql("pg", "drop table ledger;\n", db="app")
    res["archived_after_drop"] = archived_now("pg")

    res["restores"] = {}
    legs = (("latest", recovery_doc("latest.yaml", "r-latest"), 300),
            ("pitr", recovery_doc("point-in-time.yaml", "r-pitr", target), 300),
            # Before the first backup: there is nothing to restore from.
            ("broken", recovery_doc("point-in-time.yaml", "r-broken", "2020-01-01 00:00:00+00"), 240))
    for leg, doc, window in legs:
        name = doc["metadata"]["name"]
        M.log("restore %s" % name)
        got = watch_restore(name, doc, window)
        if got["ready_s"] is not None and leg != "broken":
            got["table_gone"] = M.psql(name, "select to_regclass('public.ledger') is null;\n", db="app") == "t"
            if not got["table_gone"]:
                got["rows"] = M.psql(name, "select count(*) filter (where id <= 100), count(*) filter (where id = 101) "
                                           "from ledger;\n", db="app")
        res["restores"][leg] = got
        M.log("restore %s: ready after %s s, Jobs %s" % (name, got["ready_s"], sorted(got["jobs"])))
        save()
        M.kubectl("-n", NS, "delete", "cluster", name, "--wait=true", timeout=600)


# --- access ----------------------------------------------------------------------

def pod_kind(pod):
    labels = pod["metadata"].get("labels", {})
    if labels.get("cnpg.io/poolerName"):
        return "pooler"
    if labels.get("cnpg.io/jobRole"):
        return "job"
    if labels.get("cnpg.io/instanceRole") or labels.get("cnpg.io/instanceName"):
        return "instance"
    return pod["metadata"]["name"].rsplit("-", 1)[0]


def token_map():
    """Every Pod of the namespace: which of its containers mount a
    ServiceAccount token."""
    out = {}
    for p in M.kjson("-n", NS, "get", "pods")["items"]:
        spec = p["spec"]
        if p.get("status", {}).get("phase") != "Running":
            continue
        out[p["metadata"]["name"]] = {
            "kind": pod_kind(p),
            "cluster": p["metadata"].get("labels", {}).get("cnpg.io/cluster", ""),
            "uid": p["metadata"]["uid"],
            "automount": spec.get("automountServiceAccountToken"),
            "containers": {c["name"]: any(m.get("mountPath") == TOKEN_PATH for m in c.get("volumeMounts", []))
                           for c in spec.get("initContainers", []) + spec["containers"]},
        }
    return out


def borrower(name, service_account, image):
    """A Pod of the user's own that runs under the cluster's ServiceAccount."""
    M.apply({"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": NS},
             "spec": {"serviceAccountName": service_account,
                      "securityContext": {"runAsNonRoot": True, "runAsUser": 26,
                                          "seccompProfile": {"type": "RuntimeDefault"}},
                      "containers": [{"name": "shell", "image": image, "command": ["sleep", "3600"],
                                      "resources": {"requests": {"cpu": "10m", "memory": "16Mi"},
                                                    "limits": {"memory": "64Mi"}},
                                      "securityContext": {"allowPrivilegeEscalation": False,
                                                          "capabilities": {"drop": ["ALL"]}}}]}})
    M.kubectl("-n", NS, "wait", "--for=condition=Ready", "pod/" + name, "--timeout=180s")


def pooler(name, cluster, **pgbouncer):
    M.apply({"apiVersion": "postgresql.cnpg.io/v1", "kind": "Pooler",
             "metadata": {"name": name, "namespace": NS},
             "spec": {"cluster": {"name": cluster}, "instances": 1, "type": "rw",
                      "pgbouncer": dict({"poolMode": "session"}, **pgbouncer)}})
    M.kubectl("-n", NS, "wait", "--for=create", "deployment/" + name, "--timeout=300s")
    M.kubectl("-n", NS, "rollout", "status", "deployment/" + name, "--timeout=300s")


def own_auth_pooler(name, cluster, password, grant=False):
    """A Pooler with the user's own authentication, set up as the documentation
    described it before 1.31: a role, a lookup function it may run, a Secret."""
    M.psql(cluster, "create role pooler_auth login password '%s';\n"
                    "create function public.own_user_search(uname text) returns table (usename name, passwd text)\n"
                    "  language sql security definer set search_path = pg_catalog, pg_temp\n"
                    "  as 'select usename, passwd from pg_catalog.pg_shadow where usename = $1';\n"
                    "revoke all on function public.own_user_search(text) from public;\n"
                    "grant execute on function public.own_user_search(text) to pooler_auth;\n" % password, quiet=True)
    if grant:
        M.log("PLANT: CONNECT on postgres granted before the first attempt")
        M.psql(cluster, "grant connect on database postgres to pooler_auth;\n")
    M.run(["kubectl", "-n", NS, "create", "-f", "-"], quiet=True, stdin=yaml.safe_dump(
        {"apiVersion": "v1", "kind": "Secret", "type": "kubernetes.io/basic-auth",
         "metadata": {"name": name + "-auth", "namespace": NS},
         "stringData": {"username": "pooler_auth", "password": password}}))
    pooler(name, cluster, authQuerySecret={"name": name + "-auth"},
           authQuery="SELECT usename, passwd FROM public.own_user_search($1)")


def pooler_refusals(name, db):
    """Lines of the Pooler's log saying a role may not connect to the database.
    Counted, not shown."""
    out = M.run(["kubectl", "-n", NS, "logs", "deployment/" + name], quiet=True, check=False).stdout
    wanted = re.compile(r"permission denied for database \W*%s\b" % db)
    return sum(1 for ln in out.splitlines() if wanted.search(ln))


def backup_and_archive(res_key, clusters, suffix):
    out = {}
    for name in clusters:
        try:
            M.backup("%s-%s" % (name, suffix), name)
            done = True
        except RuntimeError as e:
            M.log(str(e))
            done = False
        out[name] = {"backup_completed": done, "wal_archived": archived_now(name)}
        M.log("%s %s: %s" % (res_key, name, out[name]))
    return out


def settle(watcher, sizes, t0, minimum=180, quiet=90, timeout=900):
    while True:
        now = time.time()
        if now - t0 >= minimum and now - watcher.last_change(list(sizes)) >= quiet:
            if all(is_ready(n, k) for n, k in sizes.items()):
                return True
        if now - t0 >= timeout:
            return False
        time.sleep(5)


def access(res, plant, save):
    v = M.V
    install(v["FROM_VERSION"])
    image = M.declared_cluster()["spec"]["imageName"]
    sizes = {"pg": 3, "held": 1}
    M.apply(cluster_doc("pg"))
    held = cluster_doc("held", instances=1)
    held["metadata"].setdefault("annotations", {})["cnpg.io/reconcilePodSpec"] = "disabled"
    M.apply(held)
    for name, n in sizes.items():
        M.wait_ready(name, instances=n)
    res["operator_image_before"] = M.operator_image()

    auth, outsider = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    app = secret_value("pg-app", "password")
    M.make_outsider("pg", outsider)
    pooler("pg-pooler", "pg")
    own_auth_pooler("pg-own", "pg", auth)
    borrower("borrower-before", "pg", image)

    def through(cluster, builtin, own, app_password, tries=12):
        return {"app_builtin": login(cluster, builtin, "app", "app", app_password, tries),
                "app_own_auth": login(cluster, own, "app", "app", app_password, tries),
                "outsider_builtin": login(cluster, builtin, "outsider", "app", outsider, 3)}

    res["before"] = {"tokens": token_map(), "poolers": through("pg", "pg-pooler", "pg-own", app),
                     "backups": backup_and_archive("before", sizes, "before")}
    save()

    M.log("upgrading the operator %s -> %s" % (v["FROM_VERSION"], v["TO_VERSION"]))
    watcher = M.Watcher()
    watcher.start()
    t0 = time.time()
    M.operator(v["TO_CHART"], v["TO_IMAGE"], False)
    res["operator_image"] = M.operator_image()
    res["settled"] = settle(watcher, sizes, t0)
    watcher.done.set()
    borrower("borrower-after", "pg", image)
    res["after"] = {"tokens": token_map(), "poolers": through("pg", "pg-pooler", "pg-own", app),
                    "backups": backup_and_archive("after", sizes, "after")}
    save()

    M.log("a cluster made on %s, with both kinds of Pooler" % v["TO_VERSION"])
    M.apply(cluster_doc("new", instances=1))
    M.wait_ready("new", instances=1)
    new_app = secret_value("new-app", "password")
    M.make_outsider("new", outsider)
    pooler("new-pooler", "new")
    own_auth_pooler("new-own", "new", auth, grant=plant == "granted")
    new = {"app_builtin": login("new", "new-pooler", "app", "app", new_app, 12),
           "outsider_direct": login("new", "new-rw", "outsider", "app", outsider)}
    # The role with no grant, through the built-in Pooler: first with a client
    # ready to wait, to see what it is told and when, then as before.
    t0 = time.time()
    first = login("new", "new-pooler", "outsider", "app", outsider, patience=180)
    first["seconds"] = round(time.time() - t0, 1)
    M.log("a role with no grant, through the built-in Pooler: %s" % first)
    new["outsider_first_attempt"] = first
    new["outsider_builtin"] = login("new", "new-pooler", "outsider", "app", outsider, 3)
    new["outsider_log_refusals"] = pooler_refusals("new-pooler", "app")
    new["app_own_auth"] = login("new", "new-own", "app", "app", new_app, 6)
    new["own_auth_log_refusals"] = pooler_refusals("new-own", "postgres")
    new["builtin_role_may_connect_postgres"] = M.psql(
        "new", "select has_database_privilege('cnpg_pooler_pgbouncer', 'postgres', 'CONNECT');\n") == "t"
    new["own_role_may_connect_postgres"] = M.psql(
        "new", "select has_database_privilege('pooler_auth', 'postgres', 'CONNECT');\n") == "t"
    M.psql("new", "grant connect on database postgres to pooler_auth;\n")
    new["app_own_auth_after_grant"] = login("new", "new-own", "app", "app", new_app, 18)
    res["new"] = new


# --- import ----------------------------------------------------------------------

class Capture(threading.Thread):
    """Follows the log of every container of one cluster's Pods, the bootstrap
    Job's included. The lines stay in memory."""

    def __init__(self, cluster):
        super().__init__(daemon=True)
        self.cluster, self.done = cluster, threading.Event()
        self.lines, self.followers = {}, []

    def follow(self, key):
        proc = subprocess.Popen(["kubectl", "-n", NS, "logs", "-f", key[0], "-c", key[1]],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, errors="replace")

        def read():
            for line in proc.stdout:
                self.lines[key].append(line)

        thread = threading.Thread(target=read, daemon=True)
        thread.start()
        self.followers.append((proc, thread))

    def look(self):
        for p in M.kjson("-n", NS, "get", "pods", "-l", "cnpg.io/cluster=" + self.cluster)["items"]:
            st = p.get("status", {})
            for s in st.get("initContainerStatuses", []) + st.get("containerStatuses", []):
                key = (p["metadata"]["name"], s["name"])
                if key not in self.lines and "waiting" not in s.get("state", {}):
                    self.lines[key] = []
                    self.follow(key)

    def run(self):
        while not self.done.is_set():
            try:
                self.look()
            except Exception as e:  # never the content: only what kind of error
                print("capture: %s" % type(e).__name__, file=sys.stderr)
            self.done.wait(0.3)

    def finish(self):
        self.done.set()
        self.join(60)
        for proc, thread in self.followers:
            proc.terminate()
            thread.join(30)
        # Pods that are still there are read once more, whole.
        for key in list(self.lines):
            whole = M.run(["kubectl", "-n", NS, "logs", key[0], "-c", key[1]], quiet=True, check=False, timeout=300)
            if whole.returncode == 0:
                new = whole.stdout.splitlines(True)
                if len(new) >= len(self.lines[key]):
                    self.lines[key] = new
        return self.lines


def scan(lines, verifiers):
    """Which roles' verifiers these lines hold. Names and counts only."""
    blob = "".join(lines).replace("\\/", "/")
    return {"lines": len(lines),
            "mentions_shop": sum(1 for ln in lines if "shop" in ln),
            "roles_found": sorted(name for name, value in verifiers.items() if value in blob),
            "lines_with_a_verifier": sum(1 for ln in lines if VERIFIER.search(ln))}


def import_(res, plant, save):
    install(res["version"], plugin=False)
    res["operator_image"] = M.operator_image()
    M.apply(bare_cluster("src", {"enableSuperuserAccess": True,
                                 "bootstrap": {"initdb": {"database": "app", "owner": "app"}}}))
    M.wait_ready("src", instances=1)
    passwords = {name: secrets.token_urlsafe(24) for name in ("moved", "left_one", "left_two")}
    M.psql("src", "".join("create role %s login password '%s';\n" % kv for kv in passwords.items()), quiet=True)
    M.psql("src", "create database shop;\n")
    M.psql("src", "create table orders (id int);\ninsert into orders select generate_series(1, 10);\n", db="shop")
    rows = M.psql("src", "select rolname || ' ' || rolpassword from pg_authid "
                         "where oid >= 16384 and rolpassword is not null;\n", quiet=True)
    verifiers = dict(ln.split(" ", 1) for ln in rows.splitlines())
    res["source_roles_with_a_password"] = sorted(verifiers)

    roles = ["moved"]
    if plant == "no-roles":
        M.log("PLANT: no role named in the import")
        roles = []
    capture = Capture("dst")
    capture.start()
    M.apply(bare_cluster("dst", {
        "bootstrap": {"initdb": {"import": {"type": "monolith", "databases": ["shop"], "roles": roles,
                                            "source": {"externalCluster": "src"}}}},
        "externalClusters": [{"name": "src",
                              "connectionParameters": {"host": "src-rw", "user": "postgres", "dbname": "postgres",
                                                       "sslmode": "require"},
                              "password": {"name": "src-superuser", "key": "password"}}]}))
    M.wait_ready("dst", instances=1)
    time.sleep(30)
    captured = capture.finish()

    sources = {"import": [], "instance": []}
    read = []
    for (pod, container), lines in sorted(captured.items()):
        where = "import" if container in ("import", "bootstrap-instance") else "instance"
        sources[where] += lines
        read.append([pod, container, len(lines)])
    res["containers_read"] = read
    sources["operator"] = M.run(["kubectl", "-n", "cnpg-system", "logs", "deployment/" + M.OPERATOR],
                                quiet=True, timeout=300).stdout.splitlines(True)
    sources["source"] = M.run(["kubectl", "-n", NS, "logs", M.primary("src"), "-c", "postgres"],
                              quiet=True, timeout=300).stdout.splitlines(True)
    res["logs"] = {where: scan(lines, verifiers) for where, lines in sources.items()}
    for where, got in sorted(res["logs"].items()):
        M.log("%s log: %d lines, verifiers of %s" % (where, got["lines"], got["roles_found"] or "no role"))
    save()

    have = M.psql("dst", "select rolname from pg_roles where oid >= 16384 order by 1;\n").split()
    res["imported"] = {
        "roles": have,
        "login": login("dst", "127.0.0.1", "moved", "shop", passwords["moved"]) if "moved" in have else
        {"ok": False, "message": "no such role"},
        "rows": M.psql("dst", "select count(*) from orders;\n", db="shop"),
    }


SCENARIOS = {"failover": (failover, "long-grace"), "restore": (restore, "late-target"),
             "access": (access, "granted"), "import": (import_, "no-roles")}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario", choices=sorted(SCENARIOS), required=True)
    ap.add_argument("--version", required=True)
    ap.add_argument("--plant", default="")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    fn, plant = SCENARIOS[args.scenario]
    if args.plant not in ("", plant):
        ap.error("%s can only be planted with %s" % (args.scenario, plant))
    release(args.version)  # an unknown version stops here
    res = {"scenario": args.scenario, "version": args.version, "plant": args.plant, "versions": M.V}

    def save():
        with open(args.out, "w") as f:
            json.dump(res, f, indent=1, sort_keys=True)

    fn(res, args.plant, save)
    save()
    M.log("recorded")


if __name__ == "__main__":
    main()
