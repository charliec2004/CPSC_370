"""Run the agent on the 12 provost samples (4 generate-style checks across the
3 operations), check the interface with the provost's own checker, re-verify
hard constraints independently, and write ../evaluation.json.

    python tests/run_tests.py
"""
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from agent import Env, run_agent  # noqa: E402
from check_response import check_response  # noqa: E402


def violations(req, schedule):
    """Independent pairwise re-check of a full schedule."""
    env = Env(req["payload"])
    out, placed = [], {}
    for e in schedule:
        c = env.courses.get(e["course_id"])
        if c is None:
            out.append(f"unknown course {e['course_id']}")
            continue
        bad = env.check(c, e["timeslot_id"], e["room_id"], placed)
        if bad:
            out.append(f"{e['course_id']}: {bad}")
        placed[e["course_id"]] = (e["timeslot_id"], e["room_id"])
    return out


def main():
    rows, alts_total, alts_ok, changes = [], 0, 0, []
    for f in sorted((HERE / "samples").glob("*.request.json")):
        req = json.loads(f.read_text())
        t0 = time.time()
        resp = run_agent(req)
        secs = round(time.time() - t0, 3)
        iface = check_response(req, resp)
        res, op = resp.get("result", {}), req["operation"]
        hard = []
        if op != "evaluate_change":
            hard = violations(req, res.get("schedule", []))
            listed = {e["course_id"] for e in res.get("schedule", [])} | {
                u["course_id"] if isinstance(u, dict) else u for u in res.get("unresolved", [])}
            hard += [f"silently dropped {c}" for c in Env(req["payload"]).courses if c not in listed]
        else:
            p = req["payload"]
            env = Env(p)
            cid = p["proposed_change"]["course_id"]
            placed = {e["course_id"]: (e["timeslot_id"], e["room_id"]) for e in p["current_schedule"] if e["course_id"] != cid}
            for a in res.get("alternatives", []):
                alts_total += 1
                alts_ok += not env.check(env.courses[cid], a["timeslot_id"], a["room_id"], placed)
        if op == "repair_schedule":
            changes.append(res.get("change_count", 0))
        rows.append({"case": f.name.replace(".request.json", ""), "operation": op, "status": resp["status"],
                     "decision": res.get("decision"), "change_count": res.get("change_count"),
                     "unresolved": len(res.get("unresolved", [])), "interface_issues": iface,
                     "hard_violations": hard, "seconds": secs})
        print(f"{rows[-1]['case']:<50} {resp['status']:<9} iface={len(iface)} hard={len(hard)} {secs}s"
              + (f" decision={res.get('decision')}" if op == "evaluate_change" else "")
              + (f" changes={res.get('change_count')}" if op == "repair_schedule" else ""))
    n = len(rows)
    sched = [r for r in rows if r["operation"] != "evaluate_change"]
    metrics = {
        "interface_compliance": sum(not r["interface_issues"] for r in rows) / n,
        "hard_constraint_compliance": sum(not r["hard_violations"] for r in sched) / len(sched),
        "task_completion": sum(r["status"] in ("completed", "partial") for r in rows) / n,
        "alternative_validity": alts_ok / alts_total if alts_total else None,
        "avg_repair_changes": sum(changes) / len(changes),
    }
    (HERE.parent / "evaluation.json").write_text(json.dumps({"metrics": metrics, "cases": rows}, indent=2) + "\n")
    print(json.dumps(metrics, indent=2))
    ok = metrics["interface_compliance"] == 1 and metrics["hard_constraint_compliance"] == 1 and metrics["task_completion"] == 1
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
