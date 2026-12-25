#!/usr/bin/env python3
"""beside_judge.py RESULT.json          every claim about that run, PASS or FAIL
   beside_judge.py --selftest           every claim can fail
   beside_judge.py --table RESULT...    the measured numbers of several runs

The claims are what docs/cloudnative-pg-1.30-beside-1.31.md says; beside.py
only records. A run with --plant was sabotaged on purpose: it passes only if
the claim aimed at failed. --selftest runs in the verify workflow.
"""
import copy
import json
import os
import sys

from judge import evaluate, put

FROM, FIX, TO = "1.30.2", "1.30.3", "1.31.0"
# The versions each scenario is measured on. access upgrades FROM to TO.
VERSIONS = {"failover": (FROM, TO), "restore": (FROM, TO), "access": (TO,), "import": (FROM, FIX, TO)}
PLANTS = {"long-grace": "hung-new-primary-after-31", "late-target": "pitr-exact",
          "granted": "own-pooler-needs-grant", "no-roles": "verifiers-logged-before-fix"}
JOB_LEGS = ("latest", "pitr")
CHECKS = []


def check(cid, scenario, text, breaks, versions=None):
    def add(fn):
        CHECKS.append({"id": cid, "scenario": scenario, "text": text, "fn": fn, "breaks": breaks,
                       "versions": versions or VERSIONS[scenario]})
        return fn
    return add


for _scenario in VERSIONS:
    @check("operator-is-that-version-" + _scenario, _scenario, "the operator ran the version named",
           put("operator_image", "x:0"))
    def _(r):
        return ":" + r["version"] in r["operator_image"], r["operator_image"].split("@")[0]


# --- failover --------------------------------------------------------------------

@check("control-untouched", "failover", "the cluster left alone kept its primary and never stopped for 5 s",
       put("control", "writer", "longest_gap_s", 30.0))
def _(r):
    c = r["control"]
    ok = (c["primary_before"] == c["primary_after"] and c["writer"]["longest_gap_s"] < 5
          and c["writer"]["writes_seen"] > 100)
    return ok, "%s -> %s, longest stop %ss" % (c["primary_before"], c["primary_after"], c["writer"]["longest_gap_s"])


@check("deleted-promotes", "failover", "a force deleted primary is replaced within 60 s",
       put("clusters", "deleted", "new_primary_s", None))
def _(r):
    got = r["clusters"]["deleted"]["new_primary_s"]
    return got is not None and got <= 60, "new primary after %ss" % got


@check("killed-writes-resume", "failover", "after SIGKILL to the instance manager writes resume within 120 s",
       put("clusters", "killed", "writer", "longest_gap_s", 500.0))
def _(r):
    c = r["clusters"]["killed"]
    return c["writer"]["longest_gap_s"] < 120, "longest stop %ss, new primary after %ss" % (
        c["writer"]["longest_gap_s"], c["new_primary_s"])


@check("hung-no-primary-before-31", "failover",
       "on 1.30 a stopped instance manager leaves the cluster without a new primary for 180 s",
       put("clusters", "hung", "new_primary_s", 40.0), versions=(FROM,))
def _(r):
    c = r["clusters"]["hung"]
    ok = c["new_primary_s"] is None and c["watched_s"] >= 180 and c["liveness_grace"] is None and c["pod_grace"] == 1800
    return ok, "new primary after %ss, watched %ss, liveness grace %s, Pod grace %s" % (
        c["new_primary_s"], c["watched_s"], c["liveness_grace"], c["pod_grace"])


@check("hung-new-primary-after-31", "failover", "on 1.31 it has a new primary within 90 s",
       put("clusters", "hung", "new_primary_s", None), versions=(TO,))
def _(r):
    c = r["clusters"]["hung"]
    got = c["new_primary_s"]
    return got is not None and got <= 90, "new primary after %ss, liveness grace %s" % (got, c["liveness_grace"])


@check("no-acknowledged-write-lost", "failover", "no acknowledged write was lost in any of the three failures",
       put("clusters", "hung", "acknowledged_and_lost", 3))
def _(r):
    got = {k: (c["acknowledged_and_lost"], c["acknowledged"]) for k, c in r["clusters"].items()}
    return all(lost == 0 and acked > 100 for lost, acked in got.values()), "lost, acknowledged: %s" % got


# --- restore ---------------------------------------------------------------------

@check("restores-ready", "restore", "the restore to the end and the one to a point in time both became ready",
       put("restores", "pitr", "ready_s", None))
def _(r):
    got = {k: r["restores"][k]["ready_s"] for k in JOB_LEGS}
    return all(v is not None for v in got.values()), "ready after, s: %s" % got


@check("pitr-exact", "restore", "the point in time holds the 100 rows before it and not the 101st",
       put("restores", "pitr", "rows", "100|1"))
def _(r):
    pitr, latest = r["restores"]["pitr"], r["restores"]["latest"]
    ok = (r["archived_after_drop"] and pitr["table_gone"] is False and pitr["rows"] == "100|0"
          and latest["table_gone"] is True)
    return ok, "rows before|after %s; table gone at the end of WAL: %s" % (pitr.get("rows"), latest["table_gone"])


def job_of(leg):
    return "r-%s-1-full-recovery" % leg


@check("restore-is-a-job-before-31", "restore", "on 1.30 each restore runs as a Job a script can wait for",
       put("restores", "latest", "waiter", "created", False), versions=(FROM,))
def _(r):
    got = {k: (job_of(k) in r["restores"][k]["jobs"], r["restores"][k]["waiter"]["created"],
               r["restores"][k]["waiter"]["completed"]) for k in JOB_LEGS}
    return all(all(v) for v in got.values()), "Job seen, waiter saw it, saw it complete: %s" % got


@check("restore-has-no-job-after-31", "restore",
       "on 1.31 there is no Job: waiting for it times out on a restore that succeeded, and an init container did the work",
       put("restores", "latest", "jobs", "r-latest-1-full-recovery", {}), versions=(TO,))
def _(r):
    legs = r["restores"]
    jobs = {k: sorted(v["jobs"]) for k, v in legs.items()}
    waited = {k: v["waiter"]["created"] for k, v in legs.items()}
    inits = {k: legs[k]["pods"]["r-%s-1" % k]["init_containers"] for k in JOB_LEGS}
    ok = (not any(jobs.values()) and not any(waited.values())
          and all("bootstrap-instance" in v for v in inits.values()))
    return ok, "Jobs %s; waiter saw one %s; init containers %s" % (jobs, waited, inits["latest"])


@check("broken-never-ready", "restore", "a restore with nothing to restore from never becomes ready",
       put("restores", "broken", "ready_s", 30.0))
def _(r):
    got = r["restores"]["broken"]["ready_s"]
    return got is None, "ready after %s" % got


@check("broken-job-before-31", "restore", "on 1.30 the failure is a Job that never succeeds",
       put("restores", "broken", "jobs", "r-broken-1-full-recovery", "succeeded", 1), versions=(FROM,))
def _(r):
    job = r["restores"]["broken"]["jobs"].get(job_of("broken"))
    return bool(job) and not job["succeeded"], "Job %s; phases %s" % (
        job, [p for _, p in r["restores"]["broken"]["phases"]])


@check("broken-in-the-status-after-31", "restore", "on 1.31 the Cluster's phase says it is unrecoverable",
       put("restores", "broken", "phases", [[1.0, "Setting up primary"]]), versions=(TO,))
def _(r):
    got = [p for _, p in r["restores"]["broken"]["phases"]]
    return any("unrecoverable" in p for p in got), "phases %s" % got


# --- access ----------------------------------------------------------------------

def with_token(tokens, kind, cluster=None):
    """{pod: containers that mount a token} for the Pods of one kind."""
    return {n: sorted(c for c, has in p["containers"].items() if has)
            for n, p in tokens.items() if p["kind"] == kind and (cluster is None or p["cluster"] == cluster)}


def every_container(tokens, kind):
    pods = [p for p in tokens.values() if p["kind"] == kind]
    return bool(pods) and all(all(p["containers"].values()) for p in pods)


def put_container(*path, value):
    def f(r):
        node = r
        for key in path:
            node = node[key]
        for name in node:
            node[name] = value
    return f


@check("upgraded-and-settled", "access", "the operator went from 1.30.2 to 1.31.0 and the clusters settled",
       put("settled", False))
def _(r):
    before = r["operator_image_before"]
    return r["settled"] is True and ":" + FROM in before, "from %s, settled %s" % (before.split("@")[0], r["settled"])


@check("token-everywhere-before", "access",
       "before, every container of every instance and Pooler Pod mounts the token",
       put_container("before", "tokens", "pg-1", "containers", value=False))
def _(r):
    t = r["before"]["tokens"]
    return every_container(t, "instance") and every_container(t, "pooler"), "instance %s" % with_token(t, "instance")


@check("instances-keep-a-token", "access",
       "after, every replaced instance Pod has automount off and its postgres container still mounts a token",
       put_container("after", "tokens", "pg-1", "containers", value=False))
def _(r):
    pods = {n: p for n, p in r["after"]["tokens"].items() if p["kind"] == "instance" and p["cluster"] == "pg"}
    ok = len(pods) == 3 and all(p["automount"] is False and p["containers"]["postgres"] for p in pods.values())
    return ok, "automount %s; mounts %s" % (sorted({str(p["automount"]) for p in pods.values()}),
                                            with_token(r["after"]["tokens"], "instance", "pg"))


@check("poolers-keep-a-token", "access", "after, every Pooler Pod still mounts a token",
       put_container("after", "tokens", "pg-pooler-x", "containers", value=False))
def _(r):
    got = with_token(r["after"]["tokens"], "pooler")
    return bool(got) and all("pgbouncer" in v for v in got.values()), "mounts %s" % got


@check("borrowed-account-loses-token", "access",
       "a Pod of your own under the cluster's ServiceAccount got a token before and gets none after",
       put_container("after", "tokens", "borrower-after", "containers", value=True))
def _(r):
    before = r["before"]["tokens"]["borrower-before"]["containers"]
    after = r["after"]["tokens"]["borrower-after"]["containers"]
    return all(before.values()) and not any(after.values()), "before %s, after %s" % (before, after)


@check("backups-and-wal-survive", "access",
       "base backups complete and WAL is archived before and after, replaced and held back clusters alike",
       put("after", "backups", "held", "backup_completed", False))
def _(r):
    got = {w: r[w]["backups"] for w in ("before", "after")}
    ok = all(c["backup_completed"] and c["wal_archived"] for b in got.values() for c in b.values())
    return ok and all(sorted(b) == ["held", "pg"] for b in got.values()), str(got)


@check("old-cluster-poolers-work", "access",
       "on the cluster that existed, both Poolers let the app through, and the built-in one a role with no grant",
       put("after", "poolers", "app_own_auth", "ok", False))
def _(r):
    got = {w: {k: v["ok"] for k, v in r[w]["poolers"].items()} for w in ("before", "after")}
    return all(all(v.values()) for v in got.values()), str(got)


@check("new-cluster-builtin-pooler", "access",
       "on a new cluster the built-in Pooler lets the app through and never a role with no grant, "
       "whose refusal by the server is in the Pooler's log",
       put("new", "outsider_builtin", "ok", True))
def _(r):
    n = r["new"]
    first = n["outsider_first_attempt"]
    ok = (n["app_builtin"]["ok"] and not n["outsider_builtin"]["ok"] and not first["ok"]
          and not n["outsider_direct"]["ok"] and "permission denied" in n["outsider_direct"]["message"]
          and n["outsider_log_refusals"] > 0 and n["builtin_role_may_connect_postgres"])
    return ok, "app %s; refusals in the log %d; the first attempt ended after %s s: %s" % (
        n["app_builtin"]["ok"], n["outsider_log_refusals"], first["seconds"], first["message"][-110:])


@check("own-pooler-needs-grant", "access",
       "on a new cluster a Pooler with your own auth_query lets nobody in until its role is granted CONNECT on postgres",
       put("new", "app_own_auth", "ok", True))
def _(r):
    n = r["new"]
    ok = (not n["app_own_auth"]["ok"] and not n["own_role_may_connect_postgres"] and n["own_auth_log_refusals"] > 0
          and n["app_own_auth_after_grant"]["ok"])
    return ok, "before the grant %s (%s); after %s" % (
        n["app_own_auth"]["ok"], n["app_own_auth"]["message"][-90:], n["app_own_auth_after_grant"]["ok"])


# --- import ----------------------------------------------------------------------

@check("import-moves-one-role", "import", "the import brought the named role, its password and the database, and no other role",
       put("imported", "rows", "0"))
def _(r):
    i = r["imported"]
    ok = ("moved" in i["roles"] and not {"left_one", "left_two"} & set(i["roles"]) and i["login"]["ok"]
          and i["rows"] == "10")
    return ok, "roles %s, login %s, rows %s" % (i["roles"], i["login"]["ok"], i["rows"])


@check("import-log-was-read", "import", "the log of the import was read", put("logs", "import", "mentions_shop", 0))
def _(r):
    got = r["logs"]["import"]
    return got["lines"] > 20 and got["mentions_shop"] > 0, "%d lines, %d naming the database" % (
        got["lines"], got["mentions_shop"])


@check("verifiers-logged-before-fix", "import",
       "on 1.30.2 the import's log holds the verifier of every source role that has a password, named or not",
       put("logs", "import", "roles_found", ["moved"]), versions=(FROM,))
def _(r):
    got, have = r["logs"]["import"]["roles_found"], r["source_roles_with_a_password"]
    return got == have and have == ["app", "left_one", "left_two", "moved"], "in the log %s of %s" % (got, have)


@check("no-verifier-logged-after-fix", "import", "on 1.30.3 and 1.31.0 no log read holds any verifier",
       put("logs", "import", "lines_with_a_verifier", 1), versions=(FIX, TO))
def _(r):
    got = {w: (v["roles_found"], v["lines_with_a_verifier"]) for w, v in r["logs"].items()}
    return all(not found and n == 0 for found, n in got.values()), str(got)


@check("operator-log-clean", "import", "the operator's own log holds no verifier",
       put("logs", "operator", "roles_found", ["moved"]))
def _(r):
    got = r["logs"]["operator"]
    return got["lines"] > 0 and not got["roles_found"], "%d lines, %s" % (got["lines"], got["roles_found"])


# --- judging ---------------------------------------------------------------------

def applies(c, r):
    return c["scenario"] == r["scenario"] and r["version"] in c["versions"]


def judge(path):
    r = json.load(open(path))
    plant = r.get("plant") or ""
    title = "%s on %s%s" % (r["scenario"], r["version"], ", planted %s" % plant if plant else "")
    lines = ["### " + title, "", "| | Claim | Measured |", "|---|---|---|"]
    failed = []
    print(title)
    for c in CHECKS:
        if not applies(c, r):
            continue
        ok, seen = evaluate(c, r)
        if not ok:
            failed.append(c["id"])
        print("%s  %-32s %s [%s]" % ("PASS" if ok else "FAIL", c["id"], c["text"], seen))
        lines.append("| %s | %s | %s |" % ("pass" if ok else "**FAIL**", c["text"], str(seen).replace("|", "/")))
    if plant:
        caught = PLANTS[plant] in failed
        verdict = ("the planted error was caught by %s" % PLANTS[plant] if caught
                   else "THE PLANTED ERROR WAS NOT CAUGHT (%s passed)" % PLANTS[plant])
    else:
        caught = not failed
        verdict = "every claim held" if caught else "failed: %s" % ", ".join(failed)
    print(verdict)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write("\n".join(lines) + "\n\n%s\n" % verdict)
    return 0 if caught else 1


# --- the table -------------------------------------------------------------------

def measured(r):
    out = []
    if r["scenario"] == "failover":
        for kind, c in r["clusters"].items():
            out.append(("%s: new primary after, s" % kind, c["new_primary_s"] or "none in %ds" % c["watched_s"]))
            out.append(("%s: longest stop in new-connection writes, s" % kind, c["writer"]["longest_gap_s"]))
            out.append(("%s: longest stop in the held session's writes, s" % kind, c["holder"]["longest_gap_s"]))
            out.append(("%s: failover marked pending after, s" % kind, c["pending_s"]))
            out.append(("%s: container restarts" % kind, c.get("restarts_in_window")))
            out.append(("%s: acknowledged writes lost" % kind, "%d of %d" % (c["acknowledged_and_lost"],
                                                                             c["acknowledged"])))
        out.append(("left alone: longest stop in new-connection writes, s", r["control"]["writer"]["longest_gap_s"]))
    elif r["scenario"] == "restore":
        for leg, v in r["restores"].items():
            out.append(("%s: ready after, s" % leg, v["ready_s"] or "not ready"))
            out.append(("%s: Jobs" % leg, ", ".join(sorted(v["jobs"])) or "none"))
            out.append(("%s: Pods" % leg, ", ".join(sorted(v["pods"]))))
            one = v["pods"].get("r-%s-1" % leg)
            out.append(("%s: init containers of the instance Pod, Pod by Pod" % leg, " then ".join(
                "+".join(i) for i in one["init_by_pod"]) if one else "no instance Pod"))
            out.append(("%s: waiter" % leg, "completed" if v["waiter"]["completed"] else
                        "saw the Job, never completed" if v["waiter"]["created"] else "never saw a Job"))
            out.append(("%s: phases" % leg, " / ".join(p for _, p in v["phases"])))
    elif r["scenario"] == "access":
        for when in ("before", "after"):
            t = r[when]["tokens"]
            for kind in ("instance", "pooler", "borrower"):
                pods = {n: p for n, p in t.items() if p["kind"] == kind and (when == "before" or n != "borrower-before")}
                out.append(("%s: %s Pods mounting a token" % (when, kind), "%d of %d" % (
                    sum(1 for p in pods.values() if any(p["containers"].values())), len(pods))))
                out.append(("%s: %s containers mounting a token" % (when, kind), "%d of %d" % (
                    sum(sum(p["containers"].values()) for p in pods.values()),
                    sum(len(p["containers"]) for p in pods.values()))))
        for k, v in r["new"].items():
            out.append(("new cluster: %s" % k, v["ok"] if isinstance(v, dict) else v))
        first = r["new"]["outsider_first_attempt"]
        out.append(("new cluster: a refused role's first attempt through the built-in Pooler, s", first["seconds"]))
        out.append(("new cluster: what that attempt was told", first["message"][-110:]))
    else:
        out.append(("source roles with a password", len(r["source_roles_with_a_password"])))
        for where, v in sorted(r["logs"].items()):
            out.append(("%s log: roles whose verifier it holds" % where, len(v["roles_found"])))
            out.append(("%s log: lines with a verifier" % where, v["lines_with_a_verifier"]))
    return out


def table(paths):
    runs = [json.load(open(p)) for p in paths]
    runs = sorted((r for r in runs if not r.get("plant")), key=lambda r: (r["scenario"], r["version"]))
    for scenario in VERSIONS:
        mine = [r for r in runs if r["scenario"] == scenario]
        if not mine:
            continue
        names, rows, seen = [], {}, {}
        for r in mine:
            seen[r["version"]] = seen.get(r["version"], 0) + 1
            names.append("%s run %d" % (r["version"], seen[r["version"]]))
        for i, r in enumerate(mine):
            for key, value in measured(r):
                rows.setdefault(key, ["-"] * len(mine))[i] = value
        print("\n### %s\n" % scenario)
        print("| Measured | %s |" % " | ".join(names))
        print("|---|%s" % ("---|" * len(names)))
        for key, values in rows.items():
            print("| %s | %s |" % (key, " | ".join(str(v) for v in values)))


# --- the selftest ----------------------------------------------------------------

def good(scenario, version):
    """A result every claim of that scenario and version holds on, shaped as
    beside.py writes it."""
    before31 = version != TO
    r = {"scenario": scenario, "version": version, "operator_image": "ghcr.io/x:%s@sha256:a" % version}
    if scenario == "failover":
        def cluster(new, **more):
            return dict({"new_primary_s": new, "watched_s": 182.0, "writer": {"longest_gap_s": 20.0},
                         "holder": {"longest_gap_s": 20.0}, "acknowledged": 900, "acknowledged_and_lost": 0,
                         "liveness_grace": None if before31 else 5, "pod_grace": 1800}, **more)
        r["clusters"] = {"killed": cluster(None), "deleted": cluster(12.0),
                         "hung": cluster(None if before31 else 45.0)}
        r["control"] = {"primary_before": "c-control-1", "primary_after": "c-control-1",
                        "writer": {"longest_gap_s": 0.3, "writes_seen": 900}}
    elif scenario == "restore":
        def leg(name, ready):
            jobs = {job_of(name): {"succeeded": 1 if ready else 0, "failed": 0}} if before31 else {}
            return {"ready_s": ready, "jobs": jobs,
                    "pods": {"r-%s-1" % name: {"init_containers": ["bootstrap-controller"] if before31 else
                                               ["bootstrap-controller", "bootstrap-instance"]}},
                    "waiter": {"created": before31, "completed": before31 and bool(ready)},
                    "phases": [[1.0, "Setting up primary"],
                               [9.0, "Cluster is unrecoverable and needs manual intervention"]] if not ready else []}
        r["archived_after_drop"] = True
        r["restores"] = {"latest": dict(leg("latest", 50.0), table_gone=True),
                         "pitr": dict(leg("pitr", 50.0), table_gone=False, rows="100|0"),
                         "broken": leg("broken", None)}
    elif scenario == "access":
        def pod(kind, containers, has=True, automount=None, cluster="pg"):
            return {"kind": kind, "cluster": cluster, "automount": automount,
                    "containers": {c: has for c in containers}}

        def tokens(new):
            t = {"pg-%d" % i: pod("instance", ("bootstrap-controller", "postgres"), automount=False if new else None)
                 for i in (1, 2, 3)}
            t["pg-pooler-x"] = pod("pooler", ("bootstrap-controller", "pgbouncer"))
            t["borrower-before"] = pod("borrower", ("shell",))
            if new:
                t["borrower-after"] = pod("borrower", ("shell",), has=False)
            return t
        ok, no = {"ok": True, "message": ""}, {"ok": False, "message": 'FATAL: permission denied for database "app"'}
        backups = {n: {"backup_completed": True, "wal_archived": True} for n in ("pg", "held")}
        through = {"app_builtin": dict(ok), "app_own_auth": dict(ok), "outsider_builtin": dict(ok)}
        r.update(operator_image_before="ghcr.io/x:%s@sha256:b" % FROM, settled=True)
        for when in ("before", "after"):
            r[when] = {"tokens": tokens(when == "after"), "backups": copy.deepcopy(backups),
                       "poolers": copy.deepcopy(through)}
        late = {"ok": False, "message": "timeout expired"}
        r["new"] = {"app_builtin": dict(ok), "outsider_builtin": dict(late), "app_own_auth": dict(no),
                    "outsider_direct": dict(no), "outsider_first_attempt": dict(late, seconds=120.0),
                    "outsider_log_refusals": 3,
                    "app_own_auth_after_grant": dict(ok), "own_auth_log_refusals": 2,
                    "builtin_role_may_connect_postgres": True, "own_role_may_connect_postgres": False}
    else:
        roles = ["app", "left_one", "left_two", "moved"]
        found = roles if version == FROM else []

        def log(names, lines=200):
            return {"lines": lines, "mentions_shop": 4, "roles_found": list(names), "lines_with_a_verifier": len(names)}
        r["source_roles_with_a_password"] = roles
        r["logs"] = {"import": log(found), "instance": log([]), "operator": log([]), "source": log([])}
        r["imported"] = {"roles": ["app", "moved", "streaming_replica"], "login": {"ok": True, "message": ""},
                         "rows": "10"}
    return r


def selftest():
    bad = 0
    for c in CHECKS:
        for version in c["versions"]:
            r = good(c["scenario"], version)
            ok, seen = evaluate(c, r)
            if not ok:
                print("selftest: %s fails on a good %s result: %s" % (c["id"], version, seen))
                bad += 1
                continue
            broken = copy.deepcopy(r)
            c["breaks"](broken)
            if evaluate(c, broken)[0]:
                print("selftest: %s cannot fail on %s" % (c["id"], version))
                bad += 1
    for plant, target in PLANTS.items():
        if target not in {c["id"] for c in CHECKS}:
            print("selftest: plant %s aims at no claim" % plant)
            bad += 1
    print("selftest: %d claims, %s" % (len(CHECKS), "each holds on a good result and fails on a broken one"
                                       if not bad else "%d problems" % bad))
    return 1 if bad else 0


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == "--selftest":
        sys.exit(selftest())
    elif len(sys.argv) > 2 and sys.argv[1] == "--table":
        table(sys.argv[2:])
    elif len(sys.argv) == 2:
        sys.exit(judge(sys.argv[1]))
    else:
        sys.exit(__doc__)
