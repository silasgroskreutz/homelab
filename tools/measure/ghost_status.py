#!/usr/bin/env python3
"""
One-shot status for the Ghost deployment.

Answers "where are we at?" from the board AND the live cluster, in a single
command, so the reply takes seconds instead of minutes of investigation.

    python3 tools/measure/ghost_status.py            # human-readable
    python3 tools/measure/ghost_status.py --json     # machine-readable
    python3 tools/measure/ghost_status.py --no-live  # board only (no kubectl)

Design notes
------------
Read-only. The board database is opened with ``file:...?mode=ro`` so a
concurrent dispatcher is never blocked (same rule as projects_report.py).

The board is the plan of record; the cluster is the truth. A card that says
"done" while the pod is crashlooping is a lie, so every phase that claims a
deployed thing gets checked against live state and the disagreement is
reported loudly rather than smoothed over.
"""

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

HERMES_HOME = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
BOARD_ROOT = HERMES_HOME / "kanban" / "boards"
BOARD_SLUG = "ghost-deploy"
CLUSTER_CONTEXT = os.environ.get("GHOST_KUBE_CONTEXT", "")
HOSTNAME = "ghost.silasgroskreutz.com"

# Phase -> (label, live probe key). A probe key of None means the phase has
# no live footprint to verify (decision/docs phases).
PROBES = {
    "P0": None,
    "P1": "flux_scaffolding",
    "P2": "mysql_pod",
    "P3": "ghost_pod",
    "P4": "ingress",
    "P5": None,
    "P6": None,
    "P7": "backup_cronjob",
}


def connect_ro(board_dir: Path) -> sqlite3.Connection:
    db = board_dir / "kanban.db"
    if not db.exists():
        raise FileNotFoundError(db)
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def phase_of(title: str):
    m = re.match(r"\s*(P\d+)\b", title or "")
    return m.group(1) if m else None


def load_board():
    """Return the phase cards in plan order, plus the parent/child chain."""
    board_dir = BOARD_ROOT / BOARD_SLUG
    if not (board_dir / "kanban.db").exists():
        raise SystemExit(
            f"board '{BOARD_SLUG}' not found at {board_dir}\n"
            "Run: hermes kanban boards list"
        )
    conn = connect_ro(board_dir)
    rows = [dict(r) for r in conn.execute(
        "SELECT id, title, body, status, assignee, created_at, completed_at "
        "FROM tasks ORDER BY created_at"
    )]
    links = [dict(r) for r in conn.execute(
        "SELECT parent_id, child_id FROM task_links"
    )]
    conn.close()

    phases = []
    for row in rows:
        ph = phase_of(row["title"])
        if not ph:
            continue
        row["phase"] = ph
        phases.append(row)
    phases.sort(key=lambda r: int(r["phase"][1:]))

    child_of = {l["child_id"]: l["parent_id"] for l in links}
    for row in phases:
        pid = child_of.get(row["id"])
        row["depends_on"] = pid
        for other in phases:
            if other["id"] == pid:
                row["depends_on_phase"] = other["phase"]
                break
        else:
            row["depends_on_phase"] = None
    return phases


def kubectl(*args, timeout=20):
    """Run kubectl and return (rc, stdout+stderr). Empty string if unavailable."""
    if not shutil.which("kubectl"):
        return 127, "kubectl not found"
    cmd = ["kubectl"]
    if CLUSTER_CONTEXT:
        cmd += ["--context", CLUSTER_CONTEXT]
    cmd += list(args)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "kubectl timed out"
    return p.returncode, (p.stdout + p.stderr).strip()


def probe_live():
    """Check the live cluster for the footprints each phase claims to create."""
    live = {}

    # P1 is about scaffolding existing: the namespace must exist in the
    # cluster AND the manifests must be in the GitOps repo. Checking the
    # global 'apps' Kustomization would be true before Ghost exists.
    ns_rc, ns_out = kubectl("get", "ns", "ghost", "-o", "jsonpath={.metadata.name}")
    ns_ok = ns_rc == 0 and ns_out.strip() == "ghost"
    repo_dir = Path.home() / "homelab" / "apps" / "staging" / "ghost"
    repo_ok = repo_dir.is_dir()
    live["flux_scaffolding"] = {
        "ok": ns_ok and repo_ok,
        "detail": (f"namespace={'yes' if ns_ok else 'no'} "
                   f"repo={'yes' if repo_ok else 'no'} "
                   f"({repo_dir})"),
    }

    # The chart labels the app pod app.kubernetes.io/name=ghost and the
    # bundled database app.kubernetes.io/name=mysql, so the two never
    # collide in a name match.
    rc, out = kubectl("get", "pods", "-n", "ghost",
                      "-l", "app.kubernetes.io/name=mysql",
                      "-o", "jsonpath={range .items[*]}{.metadata.name}{\":\"}{.status.phase}{\" \"}{end}")
    pods = out.strip()
    live["mysql_pod"] = {
        "ok": bool(pods) and "Running" in pods and "CrashLoop" not in pods,
        "detail": pods or "no mysql pod in ghost namespace",
    }

    rc, out = kubectl("get", "pods", "-n", "ghost",
                      "-l", "app.kubernetes.io/name=ghost",
                      "-o", "jsonpath={range .items[*]}{.metadata.name}{\":\"}{.status.phase}{\" \"}{end}")
    pods = out.strip()
    live["ghost_pod"] = {
        "ok": bool(pods) and "Running" in pods and "CrashLoop" not in pods,
        "detail": pods or "no ghost pod in ghost namespace",
    }

    rc, out = kubectl("get", "ingress", "-A", "-o",
                      "jsonpath={range .items[?(@.spec.rules[0].host==\"%s\")]}{.metadata.namespace}{\"/\"}{.metadata.name}{\" \"}{end}" % HOSTNAME)
    ing = out.strip()
    live["ingress"] = {
        "ok": bool(ing),
        "detail": ing or f"no ingress for {HOSTNAME}",
    }

    rc, out = kubectl("get", "cronjob", "-A", "-o",
                      "jsonpath={range .items[*]}{.metadata.namespace}{\"/\"}{.metadata.name}{\" \"}{end}")
    cjs = out.strip()
    ghost_cjs = [c for c in cjs.split() if "ghost" in c.lower()]
    live["backup_cronjob"] = {
        "ok": bool(ghost_cjs),
        "detail": (" ".join(ghost_cjs) if ghost_cjs
                   else (f"no ghost backup cronjob (existing: {cjs})" if cjs
                         else "no cronjobs found")),
    }
    return live


def host_resolves():
    """Does the public hostname resolve? Cheap DNS check, no cluster needed."""
    dig = shutil.which("dig")
    if not dig:
        return None, "dig not found"
    try:
        p = subprocess.run(["dig", "+short", HOSTNAME, "@1.1.1.1"],
                           capture_output=True, text=True, timeout=10)
    except subprocess.TimeoutExpired:
        return False, "dig timed out"
    out = p.stdout.strip()
    return (bool(out), out or "no A record")

# Status -> human label and whether it means "this phase is under way".
STATUS_LABEL = {
    "ready": "NEXT",
    "running": "IN PROGRESS",
    "todo": "waiting",
    "blocked": "BLOCKED",
    "review": "AWAITING REVIEW",
    "done": "done",
    "scheduled": "scheduled",
    "archived": "archived",
}


def build_report(live=True):
    phases = load_board()
    live_state = probe_live() if live else {}

    dns_ok, dns_detail = host_resolves() if live else (None, "not checked")

    items = []
    contradictions = []
    for row in phases:
        ph = row["phase"]
        probe_key = PROBES.get(ph)
        live_line = None
        if probe_key and live_state:
            info = live_state[probe_key]
            live_line = f"{'live' if info['ok'] else 'NOT live'} ({info['detail'][:110]})"
            # The card claims the phase is complete but the cluster disagrees.
            if row["status"] == "done" and not info["ok"]:
                contradictions.append(
                    f"{ph} is marked done but {probe_key} is not live: {info['detail'][:140]}"
                )
        elif live and probe_key is None:
            live_line = "no cluster footprint"

        items.append({
            "phase": ph,
            "id": row["id"],
            "title": row["title"],
            "status": row["status"],
            "status_label": STATUS_LABEL.get(row["status"], row["status"]),
            "assignee": row["assignee"] or "",
            "depends_on_phase": row.get("depends_on_phase"),
            "live": live_line,
        })

    done = [i for i in items if i["status"] == "done"]
    current = next((i for i in items if i["status"] in ("ready", "running", "review")), None)
    blocked = [i for i in items if i["status"] == "blocked"]

    return {
        "board": BOARD_SLUG,
        "hostname": HOSTNAME,
        "total_phases": len(items),
        "done_count": len(done),
        "current_phase": current,
        "blocked_phases": [i["phase"] for i in blocked],
        "phases": items,
        "dns_resolves": dns_ok,
        "dns_detail": dns_detail,
        "contradictions": contradictions,
    }


def print_report(rep) -> None:
    print(f"GHOST DEPLOYMENT - {rep['board']}")
    print(f"Host: {rep['hostname']}   Phases: {rep['done_count']}/{rep['total_phases']} done")
    if rep["dns_resolves"] is not None:
        state = "resolves" if rep["dns_resolves"] else "DOES NOT RESOLVE"
        print(f"DNS: {state} ({rep['dns_detail'][:80]})")
    print()
    for item in rep["phases"]:
        marker = {"done": "x", "running": ">", "ready": ">", "review": "r",
                  "blocked": "!", "todo": " "}.get(item["status"], " ")
        dep = f" (after {item['depends_on_phase']})" if item["depends_on_phase"] else ""
        print(f"  [{marker}] {item['phase']:<3} {item['status_label']:<16} {item['title']}{dep}")
        if item["live"]:
            print(f"        {item['live']}")
    print()
    if rep["current_phase"]:
        c = rep["current_phase"]
        print(f"CURRENT: {c['phase']} - {c['title']}")
    if rep["blocked_phases"]:
        print(f"BLOCKED ON SILAS: {', '.join(rep['blocked_phases'])}")
    if rep["contradictions"]:
        print()
        print("CONTRADICTIONS (board says done, cluster disagrees):")
        for c in rep["contradictions"]:
            print(f"  ! {c}")
    print()
    print(f"Next: hermes kanban --board {rep['board']} show <id>   (full phase detail)")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", action="store_true", help="emit JSON instead of a text report")
    ap.add_argument("--no-live", action="store_true", help="board only; skip kubectl and DNS checks")
    args = ap.parse_args()

    rep = build_report(live=not args.no_live)
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        print_report(rep)
    return 0


if __name__ == "__main__":
    sys.exit(main())
