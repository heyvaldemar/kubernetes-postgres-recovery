#!/usr/bin/env python3
"""measure.py --variant upgrade|control|inplace|mitigations [--plant NAME] --out FILE

Builds clusters on CloudNativePG FROM (versions.env), upgrades the operator to
TO, and records what happened to the clusters that were already there and to
ones made afterwards. It judges nothing: tests/upgrade/judge.py does.

  upgrade   the operator goes from FROM to TO with its defaults
  inplace   the same, with ENABLE_INSTANCE_MANAGER_INPLACE_UPDATES=true set
            on the operator from the start
  control   the operator is restarted on FROM and nothing else changes: what
            the upgrade is compared with

Four clusters exist before the upgrade, each the repository's database
(manifests/database/cluster.yaml) under another name:

  c-default     as declared
  c-held        as declared, with one client that holds a session open
  c-supervised  primaryUpdateStrategy: supervised
  c-frozen      annotated cnpg.io/reconcilePodSpec: disabled

The variant "mitigations" upgrades three others, each with a session held,
and stops after them:

  c-held        as above, what the other two are compared with
  c-switchover  primaryUpdateMethod: switchover
  c-prepared    patched to smartShutdownTimeout: 0 before the upgrade

Needs a kind cluster where `SKIP_CNPG=1 scripts/install.sh` ran, kubectl, helm
and python3 with PyYAML. Destructive to the database namespace.

A role "outsider" with no grant stands for every role nobody thought about.
Its password is made here, travels only on stdin and is never written down.
"""
import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
NS = "database"
CHARTS = "https://cloudnative-pg.github.io/charts"
OPERATOR = "cnpg-cloudnative-pg"
OLD = ["c-default", "c-held", "c-supervised", "c-frozen"]
# The variant "mitigations": the cluster with a held session, and two ways of
# not waiting for that session.
MITIGATIONS = ["c-held", "c-switchover", "c-prepared"]
HELD = {"c-held", "c-switchover", "c-prepared"}
INPLACE_KEY = "config.data.ENABLE_INSTANCE_MANAGER_INPLACE_UPDATES=true"
DATABASES = ("app", "postgres", "template1")
INSTANCES = 3


def versions():
    out = {}
    for line in open(os.path.join(HERE, "versions.env")):
        line = line.strip()
        if line and not line.startswith("#"):
            k, _, v = line.partition("=")
            out[k] = v
    return out


V = versions()


def log(msg):
    print("%s %s" % (time.strftime("%H:%M:%SZ", time.gmtime()), msg), flush=True)


def run(args, stdin=None, check=True, timeout=1200, quiet=False):
    r = subprocess.run(args, input=stdin, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        # quiet: the input or output may name a password, so neither is shown.
        detail = "(output withheld)" if quiet else (r.stderr or r.stdout)[-800:]
        raise RuntimeError("%s exited %d: %s" % (" ".join(args[:6]), r.returncode, detail))
    return r


def kubectl(*args, **kw):
    return run(["kubectl", *args], **kw).stdout


def kjson(*args):
    return json.loads(kubectl(*args, "-o", "json"))


def apply(doc, verb="apply"):
    return kubectl(verb, "-f", "-", stdin=yaml.safe_dump(doc))


def cluster_obj(name):
    return kjson("-n", NS, "get", "cluster", name)


def primary(name):
    return cluster_obj(name)["status"]["currentPrimary"]


def psql(cluster, sql, db="postgres", quiet=False):
    pod = primary(cluster)
    return kubectl("-n", NS, "exec", "-i", pod, "-c", "postgres", "--",
                   "psql", "-d", db, "-v", "ON_ERROR_STOP=1", "-qtA", stdin=sql, quiet=quiet).strip()


# --- operator ------------------------------------------------------------------

def operator(chart, image, inplace):
    args = ["helm", "upgrade", "--install", "cnpg", "cloudnative-pg", "--repo", CHARTS,
            "--version", chart, "-n", "cnpg-system", "--create-namespace",
            "--wait", "--timeout", "10m", "--set-string", "image.tag=" + image]
    if inplace:
        args += ["--set-string", INPLACE_KEY]
    run(args)


def plugin():
    run(["helm", "upgrade", "--install", "plugin-barman-cloud", "plugin-barman-cloud", "--repo", CHARTS,
         "--version", V["PLUGIN_CHART"], "-n", "cnpg-system", "--wait", "--timeout", "10m",
         "-f", os.path.join(HERE, "plugin-values.yaml")])
    kubectl("-n", "cnpg-system", "rollout", "status", "deployment/plugin-barman-cloud", "--timeout=300s")


def operator_image():
    return kubectl("-n", "cnpg-system", "get", "deployment", OPERATOR,
                   "-o", "jsonpath={.spec.template.spec.containers[0].image}")


# --- clusters ------------------------------------------------------------------

def declared_cluster():
    with open(os.path.join(ROOT, "manifests/database/cluster.yaml")) as f:
        return next(d for d in yaml.safe_load_all(f) if d)


def manifest(name):
    doc = declared_cluster()
    doc["metadata"]["name"] = name
    if name == "c-supervised":
        doc["spec"]["primaryUpdateStrategy"] = "supervised"
    if name == "c-switchover":
        doc["spec"]["primaryUpdateMethod"] = "switchover"
    if name == "c-frozen":
        doc["metadata"].setdefault("annotations", {})["cnpg.io/reconcilePodSpec"] = "disabled"
    return doc


def healthy(name, instances=INSTANCES):
    st = cluster_obj(name).get("status", {})
    return st.get("readyInstances") == instances


def wait_ready(name, instances=INSTANCES, timeout=900):
    end = time.time() + timeout
    while time.time() < end:
        try:
            st = cluster_obj(name).get("status", {})
            ready = {c["type"]: c["status"] for c in st.get("conditions", [])}.get("Ready")
            if st.get("readyInstances") == instances and ready == "True":
                return
        except (RuntimeError, KeyError):
            pass
        time.sleep(5)
    raise RuntimeError("%s is not Ready with %d instances after %ds" % (name, instances, timeout))


def pods():
    out = {}
    for p in kjson("-n", NS, "get", "pods", "-l", "cnpg.io/cluster")["items"]:
        md, spec = p["metadata"], p["spec"]
        main = next((c for c in spec["containers"] if c["name"] == "postgres"), None)
        if main is None:
            continue
        ready = any(c["type"] == "Ready" and c["status"] == "True" for c in p.get("status", {}).get("conditions", []))
        out[md["name"]] = {
            "uid": md["uid"],
            "cluster": md["labels"]["cnpg.io/cluster"],
            "role": md["labels"].get("cnpg.io/instanceRole"),
            "automount": spec.get("automountServiceAccountToken"),
            "liveness_grace": main.get("livenessProbe", {}).get("terminationGracePeriodSeconds"),
            "ready": ready,
            "deleting": "deletionTimestamp" in md,
        }
    return out


def manager_version(pod):
    out = kubectl("-n", NS, "exec", pod, "-c", "postgres", "--", "/controller/manager", "version", check=False)
    m = re.search(r"Version:\s*([0-9][^\s,}]*)", out)
    return m.group(1) if m else None


def snapshot(name):
    c = cluster_obj(name)
    mine = {n: p for n, p in pods().items() if p["cluster"] == name}
    for n, p in mine.items():
        p["manager"] = manager_version(n)
    st = c.get("status", {})
    return {
        "smart_shutdown": c["spec"].get("smartShutdownTimeout"),
        "primary": st.get("currentPrimary"),
        "phase": st.get("phase"),
        "phase_reason": st.get("phaseReason"),
        "ready_instances": st.get("readyInstances"),
        "pods": mine,
    }


# --- the outsider role -----------------------------------------------------------

def make_outsider(cluster, password):
    psql(cluster, "create role outsider login password '%s';\n" % password, quiet=True)


def privileges(cluster, databases=DATABASES):
    out = {}
    for db in databases:
        got = psql(cluster, "select has_database_privilege('outsider', '%s', 'CONNECT');\n" % db)
        out[db] = got == "t"
    return out


def connect(cluster, db, password):
    """A real connection as the outsider, password on stdin."""
    pod = primary(cluster)
    script = ('IFS= read -r PGPASSWORD; export PGPASSWORD; '
              'psql "host=127.0.0.1 user=outsider dbname=$1 connect_timeout=5" -qtAc "select 1" 2>&1')
    r = run(["kubectl", "-n", NS, "exec", "-i", pod, "-c", "postgres", "--", "bash", "-c", script, "bash", db],
            stdin=password + "\n", check=False, quiet=True)
    text = r.stdout.strip()
    if r.returncode == 0 and text == "1":
        return {"ok": True, "message": ""}
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return {"ok": False, "message": " ".join(lines)[:240]}


def privilege_report(cluster, password):
    return {"privileges": privileges(cluster), "connect_app": connect(cluster, "app", password)}


# --- clients ---------------------------------------------------------------------

def client_pod(kind, cluster, image):
    """writer: a new connection for every insert, the application that
    reconnects. holder: one session that stays open and inserts over it, the
    application with a pool."""
    if kind == "writer":
        script = """
i=0
while :; do
  i=$((i + 1))
  if out="$(psql "$URI" -qtAc "insert into heartbeat (id) values ($i)" 2>&1)"; then
    echo "ok $i $(date +%s.%N)"
  else
    echo "err $i $(date +%s.%N) $(head -1 <<<"$out" | cut -c1-200)"
  fi
  sleep 0.2
done
"""
    else:
        script = """
while :; do
  echo "session $(date +%s.%N)"
  printf 'insert into held default values \\\\watch 0.2\\n' | psql "$URI" -qtA -v ON_ERROR_STOP=1 >/dev/null 2>&1
  echo "lost $(date +%s.%N)"
  sleep 1
done
"""
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": "%s-%s" % (kind, cluster), "namespace": NS},
        "spec": {
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "securityContext": {"runAsNonRoot": True, "runAsUser": 26, "seccompProfile": {"type": "RuntimeDefault"}},
            "containers": [{
                "name": "client",
                "image": image,
                "env": [
                    {"name": "URI", "valueFrom": {"secretKeyRef": {"name": cluster + "-app", "key": "uri"}}},
                    {"name": "PGCONNECT_TIMEOUT", "value": "3"},
                ],
                "command": ["bash", "-c"],
                "args": [script],
                "resources": {"requests": {"cpu": "10m", "memory": "32Mi"}, "limits": {"memory": "128Mi"}},
                "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                    "capabilities": {"drop": ["ALL"]}},
            }],
        },
    }


def start_clients(kinds, cluster, image):
    psql(cluster, "create table if not exists heartbeat (id int primary key, at timestamptz not null default clock_timestamp());\n"
                  "create table if not exists held (at timestamptz not null default clock_timestamp());\n"
                  "alter table heartbeat owner to app;\nalter table held owner to app;\n", db="app")
    for kind in kinds:
        apply(client_pod(kind, cluster, image))
        kubectl("-n", NS, "wait", "--for=condition=Ready", "pod/%s-%s" % (kind, cluster), "--timeout=120s")


def client_log(kind, cluster):
    return kubectl("-n", NS, "logs", "%s-%s" % (kind, cluster), check=False, timeout=300)


def writer_stats(cluster, start, end):
    oks, errs, first_error = [], 0, ""
    for line in client_log("writer", cluster).splitlines():
        parts = line.split(" ", 3)
        if len(parts) < 3:
            continue
        t = float(parts[2])
        if parts[0] == "ok":
            oks.append(t)
        elif parts[0] == "err" and start <= t <= end:
            errs += 1
            if not first_error and len(parts) > 3:
                first_error = parts[3]
    stats = gaps(oks, start, end)
    stats.update(errors=errs, first_error=first_error)
    return stats


def holder_stats(cluster, start, end):
    """The held session's own writes, timed by the server, and when it was cut."""
    rows = psql(cluster, "select extract(epoch from at) from held order by at;\n", db="app")
    stats = gaps([float(x) for x in rows.splitlines() if x], start, end)
    lost = [float(x.split()[1]) for x in client_log("holder", cluster).splitlines() if x.startswith("lost ")]
    stats["lost_after_s"] = [round(t - start, 1) for t in lost if start <= t <= end]
    return stats


def gaps(times, start, end):
    """The longest stretch in [start, end] without a write, in seconds."""
    times = sorted(times)
    longest = 0.0
    for a, b in zip(times, times[1:]):
        if b >= start and a <= end:
            longest = max(longest, b - a)
    before = [t for t in times if t <= end]
    if before:
        longest = max(longest, end - before[-1])
    return {"longest_gap_s": round(longest, 1), "writes_seen": sum(1 for t in times if start <= t <= end)}


# --- timeline --------------------------------------------------------------------

class Watcher(threading.Thread):
    """Every second: which instance Pods exist, and every two seconds what each
    Cluster says about itself. Keeps the changes, not the polls."""

    def __init__(self):
        super().__init__(daemon=True)
        self.lock = threading.Lock()
        self.pods = {}      # uid -> {name, cluster, first_seen, deleting_seen, gone, ready_seen}
        self.phases = {}    # cluster -> [[t, phase, reason, primary]]
        self.done = threading.Event()

    def run(self):
        n = 0
        while not self.done.is_set():
            try:
                now = time.time()
                current = pods()
                with self.lock:
                    seen = set()
                    for name, p in current.items():
                        seen.add(p["uid"])
                        e = self.pods.setdefault(p["uid"], {"name": name, "cluster": p["cluster"], "first_seen": now,
                                                            "deleting_seen": None, "gone": None, "ready_seen": None})
                        if p["deleting"] and e["deleting_seen"] is None:
                            e["deleting_seen"] = now
                        if p["ready"] and e["ready_seen"] is None:
                            e["ready_seen"] = now
                    for uid, e in self.pods.items():
                        if uid not in seen and e["gone"] is None:
                            e["gone"] = now
                if n % 2 == 0:
                    for c in kjson("-n", NS, "get", "clusters.postgresql.cnpg.io")["items"]:
                        st = c.get("status", {})
                        row = [now, st.get("phase"), st.get("phaseReason"), st.get("currentPrimary")]
                        with self.lock:
                            rows = self.phases.setdefault(c["metadata"]["name"], [])
                            if not rows or rows[-1][1:] != row[1:]:
                                rows.append(row)
            except Exception as e:  # a restarting API or webhook must not end the record
                print("watcher: %s" % e, file=sys.stderr)
            n += 1
            self.done.wait(1)

    def entry(self, uid):
        with self.lock:
            return dict(self.pods.get(uid) or {})

    def last_change(self, cluster_names):
        with self.lock:
            times = [0.0]
            for e in self.pods.values():
                if e["cluster"] in cluster_names:
                    times += [e["first_seen"], e["deleting_seen"] or 0.0, e["gone"] or 0.0, e["ready_seen"] or 0.0]
            return max(times)


def settle(watcher, names, t0, minimum=240, quiet=90, timeout=900):
    """Waits until the clusters stop changing: none of their Pods created,
    deleted or made ready for `quiet` seconds, and every instance ready. It
    expects nothing, so a cluster that never restarts settles like one that
    restarts every Pod."""
    while True:
        now = time.time()
        if now - t0 >= minimum and now - watcher.last_change(names) >= quiet:
            try:
                if all(healthy(n) for n in names) and not any(
                        p["deleting"] for p in pods().values() if p["cluster"] in names):
                    return round(now - t0, 1), True
            except RuntimeError as e:
                print("settle: %s" % e, file=sys.stderr)
        if now - t0 >= timeout:
            return round(now - t0, 1), False
        time.sleep(5)


def recreated(watcher, before, after, t0):
    """How many of a cluster's instances were replaced, and when."""
    out = {"recreated": [], "kept": [], "first_deleted_s": None, "last_ready_s": None}
    for name, b in before["pods"].items():
        a = after["pods"].get(name)
        if a is None or a["uid"] != b["uid"]:
            out["recreated"].append(name)
            old, new = watcher.entry(b["uid"]), watcher.entry(a["uid"]) if a else {}
            if old.get("deleting_seen") or old.get("gone"):
                t = (old.get("deleting_seen") or old["gone"]) - t0
                out["first_deleted_s"] = round(min(t, out["first_deleted_s"] if out["first_deleted_s"] is not None else t), 1)
            if new.get("ready_seen"):
                t = new["ready_seen"] - t0
                out["last_ready_s"] = round(max(t, out["last_ready_s"] or 0.0), 1)
        else:
            out["kept"].append(name)
    return out


# --- the experiments -------------------------------------------------------------

def delete_primary(watcher, cluster):
    """A graceful delete of the primary's Pod. Not a node drain: there the
    operator may move the primary first."""
    pod = primary(cluster)
    uid = pods()[pod]["uid"]
    time.sleep(5)
    t0 = time.time()
    log("%s: deleting its primary %s" % (cluster, pod))
    kubectl("-n", NS, "delete", "pod", pod, "--wait=false")
    end = t0 + 600
    while time.time() < end and not watcher.entry(uid).get("gone"):
        time.sleep(1)
    gone = watcher.entry(uid).get("gone")
    # The status still says three ready for a moment after the Pod is gone.
    while time.time() < end:
        mine = [p for p in pods().values() if p["cluster"] == cluster]
        if len(mine) == INSTANCES and all(p["ready"] and not p["deleting"] and p["uid"] != uid for p in mine):
            break
        time.sleep(2)
    wait_ready(cluster, timeout=600)
    ready = time.time()
    time.sleep(15)
    t1 = time.time()
    return {
        "primary_before": pod,
        "primary_after": primary(cluster),
        "pod_gone_after_s": round(gone - t0, 1) if gone else None,
        "ready_after_s": round(ready - t0, 1),
        "writer": writer_stats(cluster, t0, t1),
        "holder": holder_stats(cluster, t0, t1),
    }


def restore_from(source, password):
    with open(os.path.join(ROOT, "manifests/recovery/latest.yaml")) as f:
        doc = next(d for d in yaml.safe_load_all(f) if d)
    doc["metadata"]["name"] = "c-restore"
    doc["spec"]["externalClusters"][0]["plugin"]["parameters"]["serverName"] = source
    apply(doc)
    wait_ready("c-restore", instances=1)
    return privilege_report("c-restore", password)


def backup(name, cluster):
    apply({"apiVersion": "postgresql.cnpg.io/v1", "kind": "Backup",
           "metadata": {"name": name, "namespace": NS},
           "spec": {"cluster": {"name": cluster}, "method": "plugin",
                    "pluginConfiguration": {"name": "barman-cloud.cloudnative-pg.io"}}})
    end = time.time() + 600
    while time.time() < end:
        phase = kjson("-n", NS, "get", "backups.postgresql.cnpg.io", name).get("status", {}).get("phase")
        if phase == "completed":
            return
        if phase == "failed":
            break
        time.sleep(5)
    raise RuntimeError("backup %s of %s did not complete" % (name, cluster))


def new_database(cluster, resource="reports"):
    """A database declared after the operator changed, in a cluster made before.
    It is the primary's instance manager that creates it, whatever its version."""
    apply({"apiVersion": "postgresql.cnpg.io/v1", "kind": "Database",
           "metadata": {"name": resource, "namespace": NS},
           "spec": {"name": "reports", "owner": "app", "cluster": {"name": cluster}}})
    kubectl("-n", NS, "wait", "--for=jsonpath={.status.applied}=true", "database.postgresql.cnpg.io/" + resource,
            "--timeout=300s")
    return privileges(cluster, ("reports",))


def apply_then_replace(cluster):
    """The same manifest, which does not set smartShutdownTimeout, sent twice:
    patched by apply, then put in place of the whole resource by replace."""
    def value():
        return cluster_obj(cluster)["spec"].get("smartShutdownTimeout")
    out = {"before": value()}
    apply(manifest(cluster))
    out["after_apply"] = value()
    apply(manifest(cluster), verb="replace")
    out["after_replace"] = value()
    return out


# --- main ------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--variant", choices=("upgrade", "control", "inplace", "mitigations"), required=True)
    ap.add_argument("--plant", default="", choices=("", "restart-in-control", "grant-public", "short-smart"))
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    inplace = args.variant == "inplace"
    olds = MITIGATIONS if args.variant == "mitigations" else OLD
    password = secrets.token_urlsafe(24)
    image = declared_cluster()["spec"]["imageName"]
    res = {"variant": args.variant, "plant": args.plant, "versions": V, "postgres_image": image}

    def save():
        with open(args.out, "w") as f:
            json.dump(res, f, indent=1, sort_keys=True)

    log("operator %s, then the plugin" % V["FROM_VERSION"])
    operator(V["FROM_CHART"], V["FROM_IMAGE"], inplace)
    plugin()
    apply(next(d for d in yaml.safe_load_all(open(os.path.join(ROOT, "manifests/database/objectstore.yaml"))) if d))
    for name in olds:
        apply(manifest(name))
    for name in olds:
        wait_ready(name)
        log("%s is ready" % name)
    res["operator_image_before"] = operator_image()

    log("outsider role, privileges and a first backup")
    res["old"] = {}
    if args.variant == "mitigations":
        # Set before the upgrade; does setting it replace anything by itself?
        uids = {n: p["uid"] for n, p in pods().items() if p["cluster"] == "c-prepared"}
        kubectl("-n", NS, "patch", "cluster", "c-prepared", "--type=merge", "-p", '{"spec":{"smartShutdownTimeout":0}}')
        time.sleep(90)
        now = {n: p["uid"] for n, p in pods().items() if p["cluster"] == "c-prepared"}
        res["prepared_patch_replaced"] = sum(1 for n, u in uids.items() if now.get(n) != u)
    for name in olds:
        make_outsider(name, password)
        res["old"][name] = {"before": snapshot(name), "privileges_before": privilege_report(name, password)}
    if args.variant == "upgrade":
        backup("c-default-before", "c-default")

    for name in olds:
        start_clients(("writer", "holder") if name in HELD else ("writer",), name, image)
    time.sleep(30)

    watcher = Watcher()
    watcher.start()
    time.sleep(5)
    t0 = time.time()
    res["t0"] = t0
    if args.variant == "control":
        log("control: restarting the operator, same version")
        kubectl("-n", "cnpg-system", "rollout", "restart", "deployment/" + OPERATOR)
        kubectl("-n", "cnpg-system", "rollout", "status", "deployment/" + OPERATOR, "--timeout=600s")
        if args.plant == "restart-in-control":
            victim = next(n for n, p in pods().items() if p["cluster"] == "c-default" and p["role"] == "replica")
            log("PLANT: deleting %s during the control" % victim)
            kubectl("-n", NS, "delete", "pod", victim, "--wait=false")
    else:
        log("upgrading the operator %s -> %s" % (V["FROM_VERSION"], V["TO_VERSION"]))
        operator(V["TO_CHART"], V["TO_IMAGE"], inplace)
    res["operator_upgraded_after_s"] = round(time.time() - t0, 1)
    res["operator_image_after"] = operator_image()

    res["settled_after_s"], res["settled"] = settle(watcher, olds, t0)
    t_end = time.time()
    log("clusters settled after %ss (%s)" % (res["settled_after_s"], res["settled"]))
    for name in olds:
        d = res["old"][name]
        d["after"] = snapshot(name)
        d.update(recreated(watcher, d["before"], d["after"], t0))
        d["writer"] = writer_stats(name, t0 - 5, t_end)
        if name in HELD:
            d["holder"] = holder_stats(name, t0 - 5, t_end)
        d["privileges_after"] = privilege_report(name, password)
        with watcher.lock:
            d["phases"] = [[round(t - t0, 1), p, r, pr] for t, p, r, pr in watcher.phases.get(name, []) if t >= t0 - 5]
        log("%s: %d of %d Pods replaced, longest write gap %ss" % (
            name, len(d["recreated"]), len(d["before"]["pods"]), d["writer"]["longest_gap_s"]))
    save()
    if args.variant == "mitigations":
        watcher.done.set()
        log("recorded")
        return

    log("a database declared on an old cluster, and a cluster made now")
    res["new_database"] = new_database("c-default")
    res["held_back_database"] = {name: new_database(name, "reports-" + name)["reports"]
                                 for name in ("c-supervised", "c-frozen")}
    apply(manifest("c-new"))
    wait_ready("c-new")
    make_outsider("c-new", password)
    if args.plant == "grant-public":
        log("PLANT: granting CONNECT on c-new's app to PUBLIC")
        psql("c-new", "grant connect on database app to public;\n")
    res["new_cluster"] = dict(privilege_report("c-new", password), snapshot=snapshot("c-new"))
    psql("c-new", "grant connect on database app to outsider;\n")
    res["new_cluster"]["connect_app_after_grant"] = connect("c-new", "app", password)
    save()

    if args.variant == "upgrade":
        log("a restore of the old cluster's backup")
        res["restore"] = restore_from("c-default", password)
        kubectl("-n", NS, "delete", "cluster", "c-restore", "--wait=true")
        save()

        log("deleting a primary: the old cluster, then the new one")
        start_clients(("writer", "holder"), "c-new", image)
        if args.plant == "short-smart":
            log("PLANT: smartShutdownTimeout 5 on c-held")
            kubectl("-n", NS, "patch", "cluster", "c-held", "--type=merge", "-p",
                    '{"spec":{"smartShutdownTimeout":5}}')
        time.sleep(30)
        res["delete_primary"] = {"c-held": delete_primary(watcher, "c-held"),
                                 "c-new": delete_primary(watcher, "c-new")}
        res["apply_replace"] = apply_then_replace("c-default")
    watcher.done.set()
    save()
    log("recorded")


if __name__ == "__main__":
    main()
