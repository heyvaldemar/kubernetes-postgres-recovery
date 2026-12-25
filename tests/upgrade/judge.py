#!/usr/bin/env python3
"""judge.py RESULT.json          every claim about that run, PASS or FAIL
   judge.py --selftest           every claim can fail
   judge.py --table RESULT...    the measured numbers of several runs

The claims are what docs/operator-upgrade-1.31.md says; measure.py only
records. --selftest runs in the verify workflow. A run with --plant was
sabotaged on purpose: it passes only if the claim aimed at failed.
"""
import copy
import json
import os
import sys

OLD = ("c-default", "c-held", "c-supervised", "c-frozen")
MITIGATIONS = ("c-held", "c-switchover", "c-prepared")
UP = ("upgrade", "inplace")
ALL = ("upgrade", "inplace", "control")
EVERY = ALL + ("mitigations",)
PLANTS = {"restart-in-control": "control-nothing-replaced",
          "grant-public": "new-cluster-private",
          "short-smart": "old-primary-slow-to-go"}
CHECKS = []


def check(cid, variants, text, breaks):
    """breaks(result) edits a good result so that the claim must fail."""
    def add(fn):
        CHECKS.append({"id": cid, "variants": variants, "text": text, "fn": fn, "breaks": breaks})
        return fn
    return add


def replaced(r, name):
    d = r["old"][name]
    return len(d["recreated"]), len(d["before"]["pods"])


def pods_after(r, name, which):
    d = r["old"][name]
    return [d["after"]["pods"][n] for n in d[which]]


# --- the breaks ------------------------------------------------------------------

def put(*path_and_value):
    *path, value = path_and_value

    def f(r):
        node = r
        for k in path[:-1]:
            node = node[k]
        node[path[-1]] = value
    return f


def keep_one(name):
    def f(r):
        d = r["old"][name]
        d["kept"].append(d["recreated"].pop())
    return f


def replace_one(name):
    def f(r):
        d = r["old"][name]
        d["recreated"].append(d["kept"].pop())
    return f


def old_spec(r):
    pods_after(r, "c-default", "recreated")[0]["automount"] = None


def old_manager(r):
    pods_after(r, "c-default", "recreated")[0]["manager"] = r["versions"]["FROM_VERSION"]


# --- the claims ------------------------------------------------------------------

@check("settled", EVERY, "the clusters stopped changing before anything was read", put("settled", False))
def _(r):
    return r["settled"] is True, "after %ss" % r["settled_after_s"]


@check("writes-measured", EVERY, "every writer wrote throughout the window",
       put("old", "c-held", "writer", "writes_seen", 0))
def _(r):
    seen = {n: d["writer"]["writes_seen"] for n, d in r["old"].items()}
    return all(v > 100 for v in seen.values()), str(seen)


@check("operator-upgraded", UP + ("mitigations",), "the operator went from FROM to TO",
       put("operator_image_after", "x:0"))
def _(r):
    v = r["versions"]
    before, after = r["operator_image_before"], r["operator_image_after"]
    return ":" + v["FROM_VERSION"] in before and ":" + v["TO_VERSION"] in after, "%s -> %s" % (
        before.split("@")[0], after.split("@")[0])


@check("control-same-operator", ("control",), "the control kept the operator's version", put("operator_image_after", "x:0"))
def _(r):
    before, after = r["operator_image_before"], r["operator_image_after"]
    return before == after and ":" + r["versions"]["FROM_VERSION"] in after, after.split("@")[0]


@check("control-nothing-replaced", ("control",), "restarting the operator replaces no instance",
       replace_one("c-default"))
def _(r):
    got = {n: replaced(r, n)[0] for n in OLD}
    return not any(got.values()), "replaced %s" % got


@check("control-no-downtime", ("control",), "restarting the operator stops no writes for 5 s",
       put("old", "c-held", "writer", "longest_gap_s", 30.0))
def _(r):
    gaps = {n: r["old"][n]["writer"]["longest_gap_s"] for n in OLD}
    return all(g < 5 for g in gaps.values()), str(gaps)


@check("default-all-replaced", UP, "a cluster with default settings has every instance replaced, unasked",
       keep_one("c-default"))
def _(r):
    n, of = replaced(r, "c-default")
    held, held_of = replaced(r, "c-held")
    return n == of == 3 and held == held_of == 3, "c-default %d/%d, c-held %d/%d" % (n, of, held, held_of)


@check("supervised-primary-waits", UP, "primaryUpdateStrategy supervised replaces the replicas and leaves the primary",
       put("old", "c-supervised", "after", "phase", "Cluster in healthy state"))
def _(r):
    d = r["old"]["c-supervised"]
    n, of = replaced(r, "c-supervised")
    primary_kept = d["before"]["primary"] in d["kept"]
    return n == 2 and of == 3 and primary_kept and d["after"]["phase"] == "Waiting for user action", (
        "%d/%d replaced, primary kept: %s, phase: %s" % (n, of, primary_kept, d["after"]["phase"]))


@check("frozen-untouched", UP, "cnpg.io/reconcilePodSpec: disabled keeps every instance", replace_one("c-frozen"))
def _(r):
    n, of = replaced(r, "c-frozen")
    return n == 0 and of == 3, "%d/%d replaced" % (n, of)


@check("replaced-pods-new-spec", UP, "replaced instances mount no API token by default and have a 5 s liveness grace",
       old_spec)
def _(r):
    before = [p for n in OLD for p in r["old"][n]["before"]["pods"].values()]
    after = [p for n in OLD for p in pods_after(r, n, "recreated")]
    ok = (bool(after) and all(p["automount"] is False and p["liveness_grace"] == 5 for p in after)
          and not any(p["automount"] is False for p in before))
    seen = lambda pods: sorted({"automount=%s grace=%s" % (p["automount"], p["liveness_grace"]) for p in pods})
    return ok, "before %s, replaced %s" % (seen(before), seen(after))


@check("replaced-pods-new-manager", UP, "replaced instances run the new instance manager", old_manager)
def _(r):
    got = sorted({str(p["manager"]) for n in OLD for p in pods_after(r, n, "recreated")})
    return got == [r["versions"]["TO_VERSION"]], str(got)


def kept_managers(r):
    return sorted({str(p["manager"]) for n in r["old"] for p in pods_after(r, n, "kept")})


def set_kept_manager(value):
    def f(r):
        pods_after(r, "c-frozen", "kept")[0]["manager"] = value
    return f


@check("kept-pods-keep-manager", ("upgrade",), "instances the upgrade did not replace keep the old instance manager",
       set_kept_manager("1.31.0"))
def _(r):
    return kept_managers(r) == [r["versions"]["FROM_VERSION"]], str(kept_managers(r))


def managers_of_kept(r, name):
    return sorted({str(p["manager"]) for p in pods_after(r, name, "kept")})


@check("frozen-updated-in-place", ("inplace",),
       "with in-place updates, the annotated cluster's instances get the new instance manager",
       set_kept_manager("1.30.2"))
def _(r):
    got = managers_of_kept(r, "c-frozen")
    return got == [r["versions"]["TO_VERSION"]], str(got)


def supervised_primary_updated(r):
    pods_after(r, "c-supervised", "kept")[0]["manager"] = r["versions"]["TO_VERSION"]


@check("supervised-primary-not-updated-in-place", ("inplace",),
       "with in-place updates, the supervised primary that waits keeps the old instance manager",
       supervised_primary_updated)
def _(r):
    got = managers_of_kept(r, "c-supervised")
    return got == [r["versions"]["FROM_VERSION"]], str(got)


@check("held-back-database-open", ("upgrade",),
       "on a cluster held back (supervised, frozen) a Database declared after the upgrade is still open to PUBLIC",
       put("held_back_database", "c-frozen", False))
def _(r):
    got = r["held_back_database"]
    return all(got.values()) and len(got) == 2, "outsider CONNECT: %s" % got


@check("inplace-database-follows-manager", ("inplace",),
       "with in-place updates, that Database is closed to PUBLIC on the annotated cluster and open on the supervised one",
       put("held_back_database", "c-frozen", True))
def _(r):
    got = r["held_back_database"]
    return got == {"c-frozen": False, "c-supervised": True}, "outsider CONNECT: %s" % got


@check("old-privileges-unchanged", ALL,"databases that existed keep CONNECT for a role with no grant",
       put("old", "c-default", "privileges_after", "privileges", "app", False))
def _(r):
    bad = []
    for n in OLD:
        before, after = r["old"][n]["privileges_before"], r["old"][n]["privileges_after"]
        if not (before["privileges"] == after["privileges"] and all(after["privileges"].values())
                and before["connect_app"]["ok"] and after["connect_app"]["ok"]):
            bad.append(n)
    return not bad, "changed or refused: %s; c-default after: %s" % (bad, r["old"]["c-default"]["privileges_after"]["privileges"])


@check("new-database-private", UP, "a Database declared on an old cluster after the upgrade is closed to PUBLIC",
       put("new_database", "reports", True))
def _(r):
    return r["new_database"]["reports"] is False, "outsider CONNECT on reports: %s" % r["new_database"]["reports"]


@check("control-new-database-open", ("control",), "on the old version that Database is open to PUBLIC",
       put("new_database", "reports", False))
def _(r):
    return r["new_database"]["reports"] is True, "outsider CONNECT on reports: %s" % r["new_database"]["reports"]


@check("new-cluster-private", UP, "a new cluster refuses a role with no grant, and admits it after GRANT",
       put("new_cluster", "privileges", "app", True))
def _(r):
    c = r["new_cluster"]
    ok = (not any(c["privileges"].values()) and not c["connect_app"]["ok"]
          and "permission denied" in c["connect_app"]["message"] and c["connect_app_after_grant"]["ok"])
    message = c["connect_app"]["message"]
    return ok, "%s; %s" % (c["privileges"], message[max(message.find("FATAL"), 0):][:120])


@check("control-new-cluster-open", ("control",), "on the old version a new cluster admits that role",
       put("new_cluster", "connect_app", "ok", False))
def _(r):
    c = r["new_cluster"]
    return all(c["privileges"].values()) and c["connect_app"]["ok"], str(c["privileges"])


@check("restore-keeps-privileges", ("upgrade",), "a restore on the new version keeps the source's open CONNECT",
       put("restore", "privileges", "app", False))
def _(r):
    got = r["restore"]["privileges"]
    return got == r["old"]["c-default"]["privileges_before"]["privileges"] and r["restore"]["connect_app"]["ok"], str(got)


@check("old-keeps-smart-180", ALL, "clusters made before keep smartShutdownTimeout 180",
       put("old", "c-default", "after", "smart_shutdown", 0))
def _(r):
    got = {n: r["old"][n]["after"]["smart_shutdown"] for n in OLD}
    return all(v == 180 for v in got.values()), str(got)


@check("new-smart-0", UP, "a cluster made after gets smartShutdownTimeout 0",
       put("new_cluster", "snapshot", "smart_shutdown", 180))
def _(r):
    got = r["new_cluster"]["snapshot"]["smart_shutdown"]
    return got == 0, str(got)


@check("control-new-smart-180", ("control",), "on the old version a new cluster gets 180",
       put("new_cluster", "snapshot", "smart_shutdown", 0))
def _(r):
    got = r["new_cluster"]["snapshot"]["smart_shutdown"]
    return got == 180, str(got)


@check("old-primary-slow-to-go", ("upgrade",), "with a session open, deleting an old cluster's primary takes about 180 s",
       put("delete_primary", "c-held", "pod_gone_after_s", 8.0))
def _(r):
    got = r["delete_primary"]["c-held"]["pod_gone_after_s"]
    return got is not None and 150 <= got <= 260, "Pod gone after %ss" % got


@check("new-primary-quick-to-go", ("upgrade",), "the same delete on a new cluster takes under a minute",
       put("delete_primary", "c-new", "pod_gone_after_s", 185.0))
def _(r):
    got = r["delete_primary"]["c-new"]["pod_gone_after_s"]
    return got is not None and got < 60, "Pod gone after %ss" % got


@check("apply-keeps-replace-resets", ("upgrade",), "kubectl apply keeps the stored 180; replace without the field gives 0",
       put("apply_replace", "after_apply", 0))
def _(r):
    got = r["apply_replace"]
    return (got["before"], got["after_apply"], got["after_replace"]) == (180, 180, 0), str(got)


@check("mitigations-all-replaced", ("mitigations",),
       "with any of the three settings the upgrade still replaces every instance", keep_one("c-switchover"))
def _(r):
    got = {n: replaced(r, n) for n in MITIGATIONS}
    return all(v == (3, 3) for v in got.values()), str(got)


@check("held-restart-slow", ("mitigations",), "with a session held, the default stops new-connection writes for over 150 s",
       put("old", "c-held", "writer", "longest_gap_s", 20.0))
def _(r):
    got = r["old"]["c-held"]["writer"]["longest_gap_s"]
    return got >= 150, "%ss" % got


@check("switchover-avoids-wait", ("mitigations",), "primaryUpdateMethod: switchover keeps that stop under a minute",
       put("old", "c-switchover", "writer", "longest_gap_s", 190.0))
def _(r):
    d = r["old"]["c-switchover"]
    got, moved = d["writer"]["longest_gap_s"], d["before"]["primary"] != d["after"]["primary"]
    return got < 60 and moved, "%ss, primary moved: %s" % (got, moved)


@check("smart-zero-avoids-wait", ("mitigations",),
       "smartShutdownTimeout: 0, set before the upgrade, keeps that stop under a minute",
       put("old", "c-prepared", "writer", "longest_gap_s", 190.0))
def _(r):
    d = r["old"]["c-prepared"]
    got, stored = d["writer"]["longest_gap_s"], d["before"]["smart_shutdown"]
    return got < 60 and stored == 0, "%ss, smartShutdownTimeout %s" % (got, stored)


@check("smart-zero-patch-restarts-nothing", ("mitigations",),
       "setting smartShutdownTimeout replaces no instance by itself", put("prepared_patch_replaced", 1))
def _(r):
    got = r["prepared_patch_replaced"]
    return got == 0, "%s replaced" % got


# --- judging ---------------------------------------------------------------------

def evaluate(c, r):
    try:
        ok, seen = c["fn"](r)
        return bool(ok), seen
    except (KeyError, IndexError, TypeError) as e:
        return False, "not recorded: %r" % e


def judge(path):
    r = json.load(open(path))
    plant = r.get("plant") or ""
    lines = ["### Operator upgrade: %s%s" % (r["variant"], ", planted %s" % plant if plant else ""),
             "", "| | Claim | Measured |", "|---|---|---|"]
    failed = []
    for c in CHECKS:
        if r["variant"] not in c["variants"]:
            continue
        ok, seen = evaluate(c, r)
        if not ok:
            failed.append(c["id"])
        print("%s  %-28s %s [%s]" % ("PASS" if ok else "FAIL", c["id"], c["text"], seen))
        lines.append("| %s | %s | %s |" % ("pass" if ok else "**FAIL**", c["text"], seen.replace("|", "/")))
    if plant:
        target = PLANTS[plant]
        caught = target in failed
        verdict = "the planted error was caught by %s" % target if caught else "THE PLANTED ERROR WAS NOT CAUGHT (%s passed)" % target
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
    for n in OLD + ("c-switchover", "c-prepared"):
        if n not in r["old"]:
            continue
        d = r["old"][n]
        out.append(("%s: instances replaced" % n, "%d/%d" % replaced(r, n)))
        out.append(("%s: primary afterwards" % n, "same" if d["before"]["primary"] == d["after"]["primary"] else "moved"))
        out.append(("%s: longest stop in new-connection writes, s" % n, d["writer"]["longest_gap_s"]))
        if "holder" in d:
            out.append(("%s: longest stop in the held session's writes, s" % n, d["holder"]["longest_gap_s"]))
            # The client retries every second afterwards, and each failure is logged.
            cut = d["holder"]["lost_after_s"]
            out.append(("%s: held session first cut, s from 5 s before the upgrade" % n, cut[0] if cut else "never"))
    out.append(("clusters settled after, s", r["settled_after_s"]))
    out.append(("instance manager where no instance was replaced", ", ".join(kept_managers(r)) or "-"))
    refused = r["old"]["c-held"]["writer"].get("first_error") or ""
    out.append(("c-held: first refused new connection says", refused[max(refused.find("FATAL"), 0):][:80].strip() or "-"))
    if "new_cluster" not in r:  # the mitigations runs make nothing afterwards
        return out
    yes = lambda v: "yes" if v else "no"  # noqa: E731
    out.append(("role with no grant can connect: databases that existed", yes(all(
        all(r["old"][n]["privileges_after"]["privileges"].values()) for n in OLD))))
    out.append(("role with no grant can connect: app of a cluster made after", yes(r["new_cluster"]["connect_app"]["ok"])))
    out.append(("role with no grant can connect: Database declared after, cluster replaced", yes(r["new_database"]["reports"])))
    for n, v in sorted(r.get("held_back_database", {}).items()):
        out.append(("role with no grant can connect: Database declared after, %s" % n, yes(v)))
    out.append(("smartShutdownTimeout: old clusters / new cluster", "%s / %s" % (
        r["old"]["c-default"]["after"]["smart_shutdown"], r["new_cluster"]["snapshot"]["smart_shutdown"])))
    for n, d in sorted(r.get("delete_primary", {}).items()):
        out.append(("delete %s primary: Pod gone after, s" % n, d["pod_gone_after_s"]))
        out.append(("delete %s primary: stop in new-connection writes, s" % n, d["writer"]["longest_gap_s"]))
        out.append(("delete %s primary: stop in the held session's writes, s" % n, d["holder"]["longest_gap_s"]))
    return out


def table(paths):
    runs = sorted((json.load(open(p)) for p in paths), key=lambda r: (r["variant"], r.get("plant") or ""))
    runs = [r for r in runs if not r.get("plant")]
    names, rows, seen = [], {}, {}
    for r in runs:
        seen[r["variant"]] = seen.get(r["variant"], 0) + 1
        names.append("%s %d" % (r["variant"], seen[r["variant"]]))
    for i, r in enumerate(runs):
        for key, value in measured(r):
            rows.setdefault(key, ["-"] * len(runs))[i] = value
    print("| Measured | %s |" % " | ".join(names))
    print("|---|%s" % ("---|" * len(names)))
    for key, values in rows.items():
        print("| %s | %s |" % (key, " | ".join(str(v) for v in values)))


# --- the selftest ----------------------------------------------------------------

def good(variant):
    """A result every claim of that variant holds on, shaped as measure.py writes it."""
    up = variant != "control"
    v = {"FROM_VERSION": "1.30.2", "TO_VERSION": "1.31.0"}
    old_pod = {"automount": None, "liveness_grace": None, "manager": "1.30.2"}
    new_pod = {"automount": False, "liveness_grace": 5, "manager": "1.31.0"}
    open_db = {"app": True, "postgres": True, "template1": True}
    closed = {"app": False, "postgres": False, "template1": False}
    yes = {"ok": True, "message": ""}
    old = {}
    for name in MITIGATIONS if variant == "mitigations" else OLD:
        pods = ["%s-%d" % (name, i) for i in (1, 2, 3)]
        gone = []
        if up:
            gone = {"c-supervised": pods[1:], "c-frozen": []}.get(name, pods)
        old[name] = {
            "before": {"primary": pods[0], "pods": {p: dict(old_pod) for p in pods}},
            "after": {"primary": pods[0], "smart_shutdown": 180,
                      "phase": "Waiting for user action" if up and name == "c-supervised" else "Cluster in healthy state",
                      "pods": {p: dict(new_pod if p in gone else
                                       dict(old_pod, manager="1.31.0")
                                       if variant == "inplace" and name != "c-supervised" else old_pod)
                               for p in pods}},
            "recreated": list(gone),
            "kept": [p for p in pods if p not in gone],
            "writer": {"writes_seen": 900, "longest_gap_s": 0.4},
            "privileges_before": {"privileges": dict(open_db), "connect_app": dict(yes)},
            "privileges_after": {"privileges": dict(open_db), "connect_app": dict(yes)},
        }
    if variant == "mitigations":
        old["c-held"]["writer"]["longest_gap_s"] = 196.0
        old["c-switchover"]["after"]["primary"] = "c-switchover-2"
        old["c-prepared"]["before"]["smart_shutdown"] = 0
    refused = {"ok": False, "message": 'FATAL: permission denied for database "app"'}
    return {
        "variant": variant, "versions": v, "settled": True, "settled_after_s": 300.0,
        "prepared_patch_replaced": 0,
        "operator_image_before": "ghcr.io/x:1.30.2@sha256:a",
        "operator_image_after": "ghcr.io/x:1.31.0@sha256:b" if up else "ghcr.io/x:1.30.2@sha256:a",
        "old": old,
        "new_database": {"reports": not up},
        "held_back_database": {"c-supervised": True, "c-frozen": variant != "inplace"},
        "new_cluster": {"privileges": dict(closed if up else open_db), "connect_app": dict(refused if up else yes),
                        "connect_app_after_grant": dict(yes), "snapshot": {"smart_shutdown": 0 if up else 180}},
        "restore": {"privileges": dict(open_db), "connect_app": dict(yes)},
        "delete_primary": {"c-held": {"pod_gone_after_s": 184.0}, "c-new": {"pod_gone_after_s": 9.0}},
        "apply_replace": {"before": 180, "after_apply": 180, "after_replace": 0},
    }


def selftest():
    bad = 0
    for c in CHECKS:
        for variant in c["variants"]:
            r = good(variant)
            ok, seen = evaluate(c, r)
            if not ok:
                print("selftest: %s fails on a good %s result: %s" % (c["id"], variant, seen))
                bad += 1
                continue
            broken = copy.deepcopy(r)
            c["breaks"](broken)
            if evaluate(c, broken)[0]:
                print("selftest: %s cannot fail on %s" % (c["id"], variant))
                bad += 1
    for plant, target in PLANTS.items():
        if target not in {c["id"] for c in CHECKS}:
            print("selftest: plant %s aims at no claim" % plant)
            bad += 1
    print("selftest: %d claims, %s" % (len(CHECKS), "each holds on a good result and fails on a broken one" if not bad else "%d problems" % bad))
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
