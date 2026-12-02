#!/usr/bin/env python3
"""Local queue for exact Left to Solve proof targets."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from tempfile import NamedTemporaryFile

from . import race

DEFAULT_DB = Path(".lean-proof/queue.sqlite3")
UPSTREAM = "lefttosolve2/open-math-agents"
REPO = f"https://github.com/{UPSTREAM}"
EXACT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.'-]*")
TERMINAL = {"published", "merged", "credited"}
EXACT_BLOCKS = {"exact proof PR open", "exact proof already merged", "exact proof already submitted"}
REDUCTION_BLOCKS = {"reduction-complete": "registered reduction already complete",
                    "reduction-unknown": "registered reduction status unknown"}
MODE_BUDGETS = {"first-proof": 20, "points": 30, "hard": 60}
MODE_INSTRUCTIONS = {
    "first-proof": "Take the shortest credible route to an accepted proof. If it stalls, save the exact goal so the queue can move on.",
    "points": "Use the time budget to finish and check this proof. If the route no longer fits, save the blocker so the queue can move on.",
    "hard": "Start with the named milestone. Aim for a full proof or save a checked lemma, counterexample, or reduction with its exact scope.",
}


def identifier(value):
    if not EXACT.fullmatch(value):
        raise ValueError(f"invalid exact problem identifier: {value}")
    return value


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def stamp(value):
    value = value or now()
    when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if when.tzinfo is None:
        raise ValueError("timestamps need an explicit offset")
    return when.astimezone(timezone.utc).isoformat(timespec="seconds")


def elapsed(start, finish):
    return (datetime.fromisoformat(finish.replace("Z", "+00:00"))
            - datetime.fromisoformat(start.replace("Z", "+00:00"))).total_seconds()


def observation_time(value):
    value = stamp(value)
    if elapsed(now(), value) > 5:
        raise ValueError("observation is in the future")
    return value


def obj(path):
    return json.loads(Path(path).read_text())


def dump(value):
    print(json.dumps(value, indent=2, ensure_ascii=False))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def file_digest(path):
    return digest(Path(path).read_bytes())


def local_path(value):
    return str(Path(value).expanduser().resolve(strict=True))


def evidence_path(value):
    return value if value.startswith(("https://", "http://")) else local_path(value)


def checked_verdict(path, problem, kind="proof"):
    verdict = obj(path)
    folder = "reductions" if kind == "reduction" else "proofs"
    types = {"reduction"} if kind == "reduction" else {"proof", "step"}
    if (
        verdict.get("problem") != problem
        or verdict.get("file") != f"{folder}/{problem}.lean"
        or verdict.get("type") not in types
        or (verdict.get("verdict") == "accepted" and verdict.get("ok") is not True)
        or verdict.get("verdict") not in {"accepted", "rejected", "fault"}
    ):
        raise ValueError("verdict does not identify the exact proof file and target")
    return {"verdict": verdict["verdict"], "type": verdict["type"],
            "reason": verdict.get("reason"), "path": local_path(path)}


@contextmanager
def database(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path, timeout=15, isolation_level=None) as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS queue (id TEXT PRIMARY KEY, record TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS prevented (
                id TEXT NOT NULL, fingerprint TEXT NOT NULL, event TEXT NOT NULL,
                PRIMARY KEY (id, fingerprint)
            );
            CREATE TABLE IF NOT EXISTS leaderboard (
                observed_at TEXT PRIMARY KEY, points INTEGER NOT NULL, evidence TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS screening (
                id TEXT PRIMARY KEY, observed_at TEXT NOT NULL, gate TEXT NOT NULL, evidence TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS completed_reductions (
                id TEXT PRIMARY KEY, observed_at TEXT NOT NULL, evidence TEXT NOT NULL
            );
        """)
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.rollback()
            raise
        else:
            conn.commit()


def records(conn):
    return [json.loads(row[0]) for row in conn.execute("SELECT record FROM queue ORDER BY id")]


def get(conn, problem):
    row = conn.execute("SELECT record FROM queue WHERE id = ?", (problem,)).fetchone()
    if row is None:
        raise ValueError(f"{problem} is absent; add it with offer")
    return json.loads(row[0])


def save(conn, row):
    conn.execute(
        "INSERT INTO queue VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET record = excluded.record",
        (row["id"], json.dumps(row, ensure_ascii=False, allow_nan=False)),
    )


def add_event(row, kind, **data):
    row["history"].append({"at": now(), "event": kind, **data})


def offer(conn, a):
    old = conn.execute("SELECT 1 FROM queue WHERE id = ?", (a.id,)).fetchone()
    row = get(conn, a.id) if old else {
        "id": a.id, "state": "queued", "worker": None, "assignment": None,
        "candidate": None, "accepted": None, "competition": None,
        "publication": None, "merge": None, "credit": None, "notes": [], "history": [],
    }
    for label in ("p_route", "p_first"):
        value = getattr(a, label)
        if not 0 <= value <= 1:
            raise ValueError(f"{label} must be in [0, 1]")
    if a.p_milestone is not None and (a.lane != "hard" or not 0 <= a.p_milestone <= 1):
        raise ValueError("--p-milestone must be in [0, 1] and is for the hard lane")
    if a.points <= 0 or not 0 < a.write + a.verify < 1e6 or min(a.write, a.verify) <= 0:
        raise ValueError("price and writing/verification minutes must be positive and finite")
    if a.brief:
        path = local_path(a.brief)
        row["source"] = {"path": path, "text": Path(path).read_text(encoding="utf-8")}
    if a.statement:
        row["source"] = {"text": a.statement}
    if not row.get("source", {}).get("text", "").strip():
        raise ValueError("provide --brief or --statement with the exact pinned target")
    next_step = a.next
    row.pop("scout_review", None)
    if a.scout_review:
        from .scout import ready_review

        review = ready_review(a.scout_review, a.id, row["source"]["text"])
        row["scout_review"] = review
        next_step = review["next"]
    if a.lane == "hard" and not next_step.strip():
        raise ValueError("give the hard target a concrete first milestone")
    if (row["state"] == "assigned" and a.lane == "hard" and row.get("lane") != "hard"
            and sum(r["state"] == "assigned" and r["lane"] == "hard" for r in records(conn)) >= a.hard_slots):
        raise ValueError("all hard-problem slots are occupied")
    price_source = evidence_path(a.price_source)
    prior = row.get("price", {})
    same_quote = prior.get("points") == a.points and prior.get("source") == price_source
    checked_at = prior["checked_at"] if not a.at and same_quote else observation_time(a.at)
    estimates = {"p_route": a.p_route, "p_first": a.p_first, "write_min": a.write,
                 "verify_min": a.verify, "basis": a.basis}
    if a.p_milestone is not None:
        estimates["p_milestone"] = a.p_milestone
    row.update(lane=a.lane, price={"points": a.points, "checked_at": checked_at,
                                  "source": price_source}, estimates=estimates, next_step=next_step)
    add_event(row, "estimate", price=row["price"], estimates=row["estimates"],
              **({"scout_review": row["scout_review"]} if a.scout_review else {}))
    save(conn, row)
    return {"id": a.id, "state": row["state"]}


def competitor_block(row, at, max_age):
    snapshot = row["competition"]
    if snapshot is None:
        return "exact PR status missing"
    if snapshot["merged"]:
        return "exact proof already merged"
    if elapsed(snapshot["at"], at) > max_age * 60:
        return "exact PR status stale"
    if snapshot["open"]:
        return "exact proof PR open"
    return None


def get_screening(conn, problem):
    raw = conn.execute("SELECT observed_at, gate, evidence FROM screening WHERE id = ?", (problem,)).fetchone()
    if not raw:
        return None
    screening = dict(zip(("at", "gate", "source"), raw))
    completed = conn.execute("SELECT observed_at, evidence FROM completed_reductions WHERE id = ?", (problem,)).fetchone()
    if completed:
        screening["completed_reduction"] = dict(zip(("at", "source"), completed))
    return screening


def shortlist_block(row, at, max_age, screening):
    if row.get("desk", {}).get("status") == "proof_pending":
        return "desk reports a pending submission"
    exact = competitor_block(row, at, max_age)
    if exact == "exact proof already merged":
        return exact
    if not screening:
        return exact
    if screening.get("completed_reduction"):
        return REDUCTION_BLOCKS["reduction-complete"]
    gate = screening["gate"]
    if gate in REDUCTION_BLOCKS:
        return REDUCTION_BLOCKS[gate]
    competition = row["competition"]
    if competition is not None and screening["at"] < competition["at"]:
        return exact
    if gate == "exact-duplicate":
        return "exact proof already submitted"
    if gate != "eligible-before-claim":
        return f"latest screening did not clear the target ({gate})"
    if elapsed(screening["at"], at) > max_age * 60:
        return "exact PR status stale"
    return None


def ranked(row, at, max_age, screening, race_observations=None):
    e = row["estimates"]
    c = row["competition"]
    minutes = e["write_min"] + e["verify_min"]
    p_first = e["p_first"]
    race_fields = {}
    if race_observations is not None:
        minutes += race_observations["publish_minutes"]
        survive = race.survival(row["id"], minutes, race_observations)
        p_first *= survive
        race_fields = {"race_minutes": round(minutes, 2), "p_no_new_competitor": round(survive, 3)}
    expected = row["price"]["points"] * e["p_route"] * p_first * 60 / minutes
    block = shortlist_block(row, at, max_age, screening)
    if block in EXACT_BLOCKS or block == REDUCTION_BLOCKS["reduction-complete"]:
        score = 0
    else:
        score = None if block else round(expected, 2)
    return {"id": row["id"], "state": row["state"], "lane": row["lane"], "worker": row["worker"],
            "points_per_worker_hour": score, "before_exact_pr_gate": round(expected, 2),
            "estimates": e, "points": row["price"], "competition": c,
            "screening": screening, "block": block,
            "next_step": row["next_step"], **race_fields}


def mode_rank(row, mode, budget):
    e = row["estimates"]
    minutes = e["write_min"] + e["verify_min"]
    has_route = e["p_route"] and e["p_first"]
    if mode == "first-proof":
        score = 60 * e["p_route"] / minutes
        block = "hard lane" if row["lane"] == "hard" else None
    elif mode == "hard":
        score = e.get("p_milestone", e["p_route"])
        has_route = score > 0
        block = "target is outside the hard lane" if row["lane"] != "hard" else None
    else:
        score = row["before_exact_pr_gate"]
        block = None
    if not block and mode != "hard" and minutes > budget:
        block = "estimated proof and check time exceeds the attempt budget"
    if not block and not has_route:
        block = "route has no positive eligibility estimate"
    row.update(mode=mode, mode_score=score, mode_block=block)
    return row


def rank_queue(conn, rows, a, at, observations):
    ranks = [ranked(row, at, a.max_age, get_screening(conn, row["id"]), observations) for row in rows]
    show_all = getattr(a, "all", False)
    if a.mode is None:  # Preserve the original points leaderboard for existing callers.
        if not show_all:
            ranks = [row for row in ranks if row["state"] == "queued" and row["block"] is None]
        return sorted(ranks, key=lambda row: (row["block"] is not None, -(row["points_per_worker_hour"] or 0), row["id"]))

    budget = a.budget or MODE_BUDGETS[a.mode]
    ranks = [mode_rank(row, a.mode, budget) for row in ranks]
    if not show_all:
        ranks = [row for row in ranks if row["state"] == "queued" and not (row["block"] or row["mode_block"])]
    return sorted(ranks, key=lambda row: (
        bool(row["block"] or row["mode_block"]), -row["mode_score"],
        row["estimates"]["write_min"] + row["estimates"]["verify_min"], row["id"],
    ))


def competition(conn, a):
    row = get(conn, a.id)
    if not (a.clear or a.open or a.merged) or (a.clear and (a.open or a.merged)):
        raise ValueError("specify --clear for a successful empty check, or list matching PRs")
    if min(a.open + a.merged, default=1) <= 0 or set(a.open) & set(a.merged):
        raise ValueError("PR numbers must be positive and in just one state")
    at = observation_time(a.at)
    current = row["competition"]
    if current and at < current["at"]:
        raise ValueError("competition observation is older than the saved one")
    row["competition"] = {"at": at, "open": sorted(set(a.open)), "merged": sorted(set(a.merged)),
                          "source": evidence_path(a.source)}
    add_event(row, "competition", snapshot=row["competition"])
    save(conn, row)
    return ranked(row, now(), a.max_age, get_screening(conn, a.id))


def desk_receipt(conn, a):
    row = get(conn, a.id)
    path = Path(local_path(a.evidence))
    at = observation_time(a.at or datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat())
    previous = row.get("desk")
    if previous and at < previous["at"]:
        raise ValueError("desk observation predates the saved receipt")
    raw = path.read_text().strip()
    if raw.startswith("{"):
        reply = json.loads(raw)
        if reply.get("problem") != a.id or reply.get("error") != "proof_pending":
            raise ValueError("expected an exact desk proof_pending response")
        detail = {"status": "proof_pending", "pr": reply.get("pr")}
    else:
        fields = raw.split("\t")
        if (len(fields) != 3 or fields[0] != a.id or not fields[1].isascii()
                or not fields[1].isdigit() or int(fields[1]) <= 0
                or fields[2] not in {"lead", "checker", "scout", "splitter", "helper"}):
            raise ValueError("expected exact id, positive claim price, and desk role")
        detail = {"status": "claimed", "points": int(fields[1]), "role": fields[2]}
    entry = {**detail, "at": at, "evidence": str(path)}
    if previous != entry:
        row["desk"] = entry
        add_event(row, "desk", observation=entry)
        save(conn, row)
    return entry


def prevented(conn, row, reason, a, signature):
    stored = {"id": row["id"], "at": now(), "worker": a.worker, "reason": reason, "detail": signature}
    key = json.dumps([a.worker, reason, signature])
    conn.execute("INSERT OR IGNORE INTO prevented VALUES (?, ?, ?)", (row["id"], key, json.dumps(stored)))
    return {"refused": reason, **stored}


def assign(conn, a):
    row = get(conn, a.id)
    if row["state"] == "assigned":
        if row["worker"] == a.worker:
            current_thread = row["assignment"]["thread"]
            if a.thread and current_thread not in (None, a.thread):
                raise ValueError("the current assignment already links to a different task")
            if a.thread and current_thread is None:
                row["assignment"]["thread"] = a.thread
                add_event(row, "link_worker_task", assignment=row["assignment"])
                save(conn, row)
            return {"id": row["id"], "state": row["state"], "assignment": row["assignment"]}
        return prevented(conn, row, "target already assigned", a, row["assignment"]["sequence"])
    if row["state"] == "artifact":
        return prevented(conn, row, "exact proof already collected", a, row["candidate"]["sha256"])
    if row["state"] in TERMINAL:
        return prevented(conn, row, "target already published", a, row["publication"]["pr"])
    if row["state"] != "queued":
        raise ValueError(f"{row['state']} target cannot take a worker; see pending or requeue")
    block = shortlist_block(row, now(), a.max_age, get_screening(conn, a.id))
    if block in EXACT_BLOCKS:
        c = row["competition"]
        return prevented(conn, row, block, a, [c["open"], c["merged"]] if c else [])
    if block:
        raise ValueError(block)
    mode = getattr(a, "mode", None)
    estimates = row["estimates"]
    has_route = (estimates.get("p_milestone", estimates["p_route"]) if mode == "hard"
                 else estimates["p_first"] and estimates["p_route"])
    if not has_route:
        raise ValueError("update proof or first-eligibility estimates before assigning")
    active = [r for r in records(conn) if r["state"] == "assigned"]
    if any(r["worker"] == a.worker for r in active):
        raise ValueError(f"{a.worker} already owns a different active target")
    if len(active) >= a.slots:
        raise ValueError("all proof slots are occupied")
    if row["lane"] == "hard" and sum(r["lane"] == "hard" for r in active) >= a.hard_slots:
        raise ValueError("all hard-problem slots are occupied")
    assignment = {"at": now(), "worker": a.worker, "thread": a.thread,
                  "budget_min": a.budget, "sequence": 1 + sum(e["event"] == "assign" for e in row["history"])}
    if mode:
        assignment["mode"] = mode
    row.update(state="assigned", worker=a.worker, assignment=assignment)
    add_event(row, "assign", assignment=assignment)
    save(conn, row)
    return {"id": row["id"], "state": row["state"], "assignment": assignment}


def assign_next(conn, a, at, observations):
    rows = records(conn)
    active = [row for row in rows if row["state"] == "assigned"]
    for row in active:
        if row["worker"] == a.worker:
            if row["assignment"].get("mode") != a.mode:
                raise ValueError(f"{a.worker} already owns {row['id']}. Finish or stop it before changing modes.")
            a.id = row["id"]
            return assign(conn, a)
    if len(active) >= a.slots:
        raise ValueError("all proof slots are occupied")
    ranks = rank_queue(conn, rows, a, at, observations)
    if sum(row["lane"] == "hard" for row in active) >= a.hard_slots:
        ranks = [row for row in ranks if row["lane"] != "hard"]
    if not ranks:
        return {"refused": f"no eligible {a.mode} target with an available slot", "mode": a.mode}
    a.id = ranks[0]["id"]
    a.budget = a.budget or MODE_BUDGETS[a.mode]
    return assign(conn, a)


def stop_or_requeue(conn, a):
    row = get(conn, a.id)
    if a.command == "stop":
        if row["state"] not in {"assigned", "artifact", "queued", "checked"}:
            raise ValueError(f"cannot pause a {row['state']} target")
        row.update(state="paused", worker=None)
    else:
        if row["state"] != "paused":
            raise ValueError("only paused records can be requeued")
        row.update(state="checked" if row["accepted"] else "queued", worker=None)
    row["next_step"] = a.next
    add_event(row, a.command, reason=a.reason)
    save(conn, row)
    return {"id": a.id, "state": row["state"], "next_step": row["next_step"]}


def note(conn, a):
    row = get(conn, a.id)
    if a.kind in {"screen", "implication"} and not a.evidence:
        raise ValueError("supply local evidence for a screen or implication")
    links = [evidence_path(p) for p in a.evidence]
    if a.kind in {"screen", "implication"} and not any(Path(p).is_file() for p in links):
        raise ValueError("supply at least one local evidence file")
    if a.kind == "route" and (a.budget is None or a.outcome is None):
        raise ValueError("route notes require a budget and outcome")
    if a.kind == "route" and a.outcome in {"stopped", "failed"} and not a.stop_reason:
        raise ValueError("record why this route stopped")
    if a.spent is not None and not 0 <= a.spent < 1e6:
        raise ValueError("elapsed minutes must be nonnegative and finite")
    entry = {"at": now(), "kind": a.kind, "summary": a.summary, "evidence": links,
             "budget_min": a.budget, "spent_min": a.spent, "outcome": a.outcome,
             "stop_reason": a.stop_reason}
    if a.next:
        row["next_step"] = a.next
    row["notes"].append(entry)
    save(conn, row)
    return entry


def artifact(conn, a, *, expected_hash=None):
    row = get(conn, a.id)
    if row["state"] != "assigned" or row["worker"] != a.worker:
        raise ValueError("the artifact must come from the current worker on an active target")
    source = local_path(a.proof)
    data = Path(source).read_bytes()
    if not data.strip():
        raise ValueError("proof file is empty")
    sha = digest(data)
    if expected_hash is not None and sha != expected_hash:
        raise ValueError("worker readiness digest differs from the candidate")
    target = a.db.parent / "artifacts" / a.id / sha / "proofs" / f"{a.id}.lean"
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and file_digest(target) != sha:
        raise ValueError(f"stored artifact hash mismatch: {target}")
    if not target.exists():
        with NamedTemporaryFile(dir=target.parent, delete=False) as out:
            pending = Path(out.name)
            try:
                out.write(data)
                out.flush()
                pending.replace(target)
            finally:
                pending.unlink(missing_ok=True)
    candidate = {"path": str(target), "sha256": sha, "source": source, "at": now()}
    row.update(candidate=candidate, state="artifact", accepted=None, worker=None)
    add_event(row, "artifact", artifact=candidate, assignment=row["assignment"])
    save(conn, row)
    return candidate


def collect_ready(conn, a):
    collected, issues = [], []
    for row in records(conn):
        if row["state"] != "assigned":
            continue
        sequence = row["assignment"]["sequence"]
        inbox = a.db.parent / "worker-inbox" / row["id"] / str(sequence)
        receipt = inbox / "ready.sha256"
        if not receipt.is_file():
            continue
        try:
            block = shortlist_block(row, now(), a.max_age, get_screening(conn, row["id"]))
            if block:
                issues.append({"id": row["id"], "reason": block})
                continue
            expected = receipt.read_text().strip()
            if not re.fullmatch(r"[a-f0-9]{64}", expected):
                raise ValueError("invalid worker readiness digest")
            source = argparse.Namespace(db=a.db, id=row["id"], worker=row["worker"], proof=inbox / "proof.lean")
            candidate = artifact(conn, source, expected_hash=expected)
            collected.append({"id": row["id"], "sequence": sequence, **candidate})
        except (OSError, ValueError) as exc:
            issues.append({"id": row["id"], "reason": str(exc)})
    return {"collected": collected, "issues": issues}


def check_timing(row):
    accepted = [(event["result"], event.get("assignment")) for event in row["history"]
                if event["event"] == "checker" and event["result"]["verdict"] == "accepted"]
    if accepted:
        first, attempt = min(accepted, key=lambda item: item[0]["at"])
    elif row["accepted"]:
        first, attempt = row["accepted"], None
    else:
        return None
    finish = first["at"]
    assignments = [event["assignment"] for event in row["history"] if event["event"] == "assign"
                   and event["assignment"].get("sequence", 1) == 1 and event["assignment"]["at"] <= finish]
    start = min((assignment["at"] for assignment in assignments), default=None)
    if start is None and attempt and attempt.get("sequence") == 1:
        start = attempt["at"]
    attempt_at = attempt["at"] if attempt else None
    attempt_seconds = elapsed(attempt_at, finish) if attempt_at else first.get("assignment_to_check_seconds")
    return {
        "first_assignment_at": start, "first_official_acceptance_at": finish,
        "first_assignment_to_acceptance_seconds": elapsed(start, finish) if start else None,
        "successful_attempt_assignment_at": attempt_at,
        "successful_attempt_assignment_to_acceptance_seconds": attempt_seconds,
        "assignment_to_check_seconds": attempt_seconds,
        "checker_seconds": first.get("checker_seconds"), "lock_wait_seconds": first.get("lock_wait_seconds"),
        "receipt": first.get("receipt"),
    }


def ingest_check(conn, a):
    row = get(conn, a.id)
    report = obj(a.receipt)
    candidate = row["candidate"]
    if row["state"] not in {"artifact", "checked"} or not candidate:
        raise ValueError("collect the current proof artifact before recording a verdict")
    if (
        report["id"] != row["id"] or report.get("kind", "proof") != "proof"
        or report["sha256"] != candidate["sha256"]
        or file_digest(report["proof"]) != candidate["sha256"]
        or file_digest(candidate["path"]) != candidate["sha256"]
        or file_digest(report["verdict_path"]) != report["verdict_sha256"]
    ):
        raise ValueError("checker receipt does not match the collected proof bytes")
    verdict = checked_verdict(report["verdict_path"], row["id"])
    if verdict["verdict"] == "accepted" and report["exit_code"] != 0:
        raise ValueError("a nonzero checker exit cannot establish local acceptance")
    if row["state"] == "checked":
        if row["accepted"]["receipt"] == local_path(a.receipt):
            return {**row["accepted"], "time_to_checked_proof": check_timing(row)}
        raise ValueError("proof already has a saved accepted check")
    assign_at = row["assignment"]["at"]
    finish = observation_time(report["finished_at"])
    if elapsed(assign_at, finish) < 0:
        raise ValueError("verdict predates the current assignment")
    checked = {**verdict, "receipt": local_path(a.receipt), "at": finish,
               "sha256": report["sha256"], "assignment_to_check_seconds": elapsed(assign_at, finish),
               "checker_seconds": report["checker_seconds"], "lock_wait_seconds": report["lock_wait_seconds"]}
    add_event(row, "checker", result=checked, assignment=row["assignment"])
    if verdict["verdict"] == "accepted":
        row.update(state="checked", accepted=checked, worker=None,
                   next_step="Coordinator: refresh exact PRs and lease, then follow the upstream submission workflow.")
    save(conn, row)
    return {**checked, "time_to_checked_proof": check_timing(row)} if verdict["verdict"] == "accepted" else checked


def lifecycle(conn, a):
    row = get(conn, a.id)
    evidence = evidence_path(a.evidence)
    at = observation_time(a.at)
    if a.pr <= 0:
        raise ValueError("invalid PR number")
    expected_url = f"{a.repo_url.rstrip('/')}/pull/{a.pr}"
    if a.command == "published":
        if row["publication"] and row["publication"]["pr"] == a.pr:
            return row["publication"]
        if row["state"] != "checked" or at < row["accepted"]["at"]:
            raise ValueError("record an accepted local check first")
        detail = {"at": at, "pr": a.pr, "url": expected_url, "evidence": evidence,
                  "sha256": row["accepted"]["sha256"]}
        row.update(state="published", publication=detail, next_step="Monitor GitHub verdict and merge.")
    else:
        if not row["publication"] or row["publication"]["pr"] != a.pr:
            raise ValueError("the PR must match the recorded publication")
        if a.command == "merged":
            if row["merge"]:
                return row["merge"]
            if row["state"] != "published" or at < row["publication"]["at"]:
                raise ValueError("merge must follow publication")
            detail = {"at": at, "pr": a.pr, "evidence": evidence}
            row.update(state="merged", merge=detail, next_step="Wait for exact credit on the leaderboard.")
        else:
            if a.points <= 0 or row["state"] not in {"merged", "credited"} or at < row["merge"]["at"]:
                raise ValueError("exact credited points require a matching merge and positive leaderboard evidence")
            if row["credit"]:
                if row["credit"]["points"] != a.points:
                    raise ValueError("credit already recorded with a different amount")
                return row["credit"]
            detail = {"at": at, "pr": a.pr, "points": a.points, "evidence": evidence}
            row.update(state="credited", credit=detail, next_step="Complete.")
    add_event(row, a.command, detail=detail)
    save(conn, row)
    return detail


def leaderboard(conn, a):
    if a.points < 0:
        raise ValueError("leaderboard points must be nonnegative")
    at = observation_time(a.at)
    source = evidence_path(a.evidence)
    conn.execute("INSERT INTO leaderboard VALUES (?, ?, ?) ON CONFLICT(observed_at) DO NOTHING", (at, a.points, source))
    result = conn.execute("SELECT points, evidence FROM leaderboard WHERE observed_at = ?", (at,)).fetchone()
    if result != (a.points, source):
        raise ValueError("a different snapshot already exists at that time")
    return {"at": at, "points": a.points, "evidence": source}


def leaderboard_log(conn, a):
    source = local_path(a.path)
    since = stamp(a.since) if a.since else ""
    until = stamp(a.until) if a.until else now()
    count, skipped = 0, 0
    for line in Path(source).read_text().splitlines():
        try:
            snapshot = json.loads(line)
        except json.JSONDecodeError:
            skipped += 1
            continue
        points = snapshot.get("points")
        if type(points) is not int or points < 0:
            skipped += 1
            continue
        at = observation_time(snapshot["utc"])
        if since <= at <= until:
            current = conn.execute("SELECT points FROM leaderboard WHERE observed_at = ?", (at,)).fetchone()
            if current and current[0] != points:
                raise ValueError(f"conflicting score for {at}")
            if not current:
                conn.execute("INSERT INTO leaderboard VALUES (?, ?, ?)", (at, points, source))
                count += 1
    return {"recorded": count, "skipped_without_valid_score": skipped, "source": source}


def screen_log(conn, a):
    """Persist shortlist decisions by exact target, including ones never assigned."""
    gates = {"eligible-before-claim", "exact-duplicate", "catalog-missing", "catalog-ineligible", "unknown"}
    gates.update(REDUCTION_BLOCKS)
    recorded = completed = 0
    for path in sorted(Path(a.path).expanduser().resolve(strict=True).rglob("*.json")):
        snapshot = obj(path)
        problem = identifier(snapshot["id"])
        at = observation_time(snapshot["observed_at"])
        gate = snapshot["gate"]
        if gate not in gates or path.stem != problem:
            raise ValueError(f"invalid screening snapshot: {path}")
        if gate == "exact-duplicate" and not (snapshot.get("exact_prs") or snapshot.get("main_sha")):
            raise ValueError(f"exact duplicate lacks GitHub evidence: {path}")
        reduction = snapshot.get("reduction_status", {})
        if gate == "reduction-complete" or reduction.get("status") == "complete":
            if reduction.get("status") != "complete" or not snapshot.get("main_tree_sha") or not any(
                branch.get("status") == "complete" and branch.get("sha") and branch.get("registration")
                for branch in reduction.get("branches", [])
            ):
                raise ValueError(f"completed reduction lacks merged branch evidence: {path}")
            update = conn.execute("""
                INSERT INTO completed_reductions VALUES (?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET observed_at = excluded.observed_at, evidence = excluded.evidence
                WHERE excluded.observed_at > completed_reductions.observed_at
            """, (problem, at, str(path)))
            completed += update.rowcount
        update = conn.execute("""
            INSERT INTO screening VALUES (?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET observed_at = excluded.observed_at,
                gate = excluded.gate, evidence = excluded.evidence
            WHERE excluded.observed_at > screening.observed_at
        """, (problem, at, gate, str(path)))
        recorded += update.rowcount
    return {"recorded": recorded, "completed_reductions_recorded": completed}


def metrics(conn, a):
    rows = records(conn)
    snapshots = conn.execute("SELECT observed_at, points, evidence FROM leaderboard ORDER BY observed_at").fetchall()
    start, finish = (snapshots[0], snapshots[-1]) if snapshots else (None, None)
    window = elapsed(start[0], finish[0]) / 3600 if start != finish else None
    delta = finish[1] - start[1] if window else None
    prevented_rows = [json.loads(row[0]) for row in conn.execute("SELECT event FROM prevented ORDER BY id")]
    checks = [r for r in rows if r["accepted"]]
    timings = {r["id"]: timing for r in rows if (timing := check_timing(r))}
    blocked_checks = {
        r["id"]: {"price": r["price"], "competition": r["competition"]}
        for r in checks if not r["publication"] and r["competition"]
        and (r["competition"]["open"] or r["competition"]["merged"])
    }
    reduction_blocked_checks = {
        r["id"]: screening for r in checks if not r["publication"]
        and (screening := get_screening(conn, r["id"]))
        and (screening.get("completed_reduction") or screening["gate"] in REDUCTION_BLOCKS)
    }
    return {
        "states": {s: sum(r["state"] == s for r in rows) for s in sorted({r["state"] for r in rows})},
        "time_to_checked_proof": timings,
        "duplicate_assignment_attempts_prevented": len(prevented_rows),
        "prevention_evidence": prevented_rows,
        "latest_screening_by_gate": dict(conn.execute("SELECT gate, count(*) FROM screening GROUP BY gate")),
        "confirmed_completed_reductions": conn.execute("SELECT count(*) FROM completed_reductions").fetchone()[0],
        "checked_unpublished_quotes": {
            r["id"]: r["price"] for r in checks if r["state"] == "checked"
            and r["id"] not in blocked_checks and r["id"] not in reduction_blocked_checks
        },
        "checked_blocked_by_competition": blocked_checks,
        "checked_blocked_by_reduction": reduction_blocked_checks,
        "published_awaiting_merge": [r["id"] for r in rows if r["state"] == "published"],
        "attributed_credited_points": sum(r["credit"]["points"] for r in rows if r["credit"]),
        "merged_with_credit_pending": [r["id"] for r in rows if r["merge"] and not r["credit"]],
        "leaderboard_url": finish[2] if finish and finish[2].startswith(("https://", "http://")) else None, "leaderboard_baseline": start, "leaderboard_latest": finish,
        "leaderboard_delta": delta, "leaderboard_window_hours": window,
        "actual_account_points_per_hour": round(delta / window, 2) if window else None,
    }


def prompt(conn, a):
    row = get(conn, a.id)
    if row["state"] != "assigned":
        raise ValueError("reserve a worker slot before generating its prompt")
    assignment = row["assignment"]
    mode = assignment.get("mode")
    guidance = f"{MODE_INSTRUCTIONS[mode]}\n" if mode else ""
    inbox = a.db.parent / "worker-inbox" / a.id / str(assignment["sequence"])
    inbox.mkdir(parents=True, exist_ok=True)
    source = inbox / "target.txt"
    source.write_text(row["source"]["text"])
    prior_art = ""
    if review := row.get("scout_review"):
        notes = inbox / "prior-art.txt"
        notes.write_text(
            f"Target revision: {review['target']['ref']}\n"
            f"Source: {review['url']}\nCitation: {review['citation']}\n"
            f"What applies: {review['applies']}\nWhat remains: {review['gap']}\n",
            encoding="utf-8",
        )
        prior_art = f"Read the reviewed source and remaining gap at {notes}.\n"
    return (
        f"Exact problem: {a.id}\n"
        f"Read the preserved target at {source}.\n"
        f"{prior_art}"
        f"Attempt budget: {assignment['budget_min']} minutes. Start with: {row['next_step']}\n"
        f"{guidance}"
        "Compare prior results to every hypothesis and quantifier of this target. Use the pinned "
        "Lean project and report any counterexample screen with its domain, or a checked implication "
        "from smaller claims with the local proof and checker output. Coordinate any Lean runs "
        "with the operator so they use the same lock.\n"
        f"Write the single candidate Lean file to {inbox / 'proof.lean'} and return that path, "
        "the route and citations, what ran and how it finished, and the next step or stop reason. "
        f"Once your candidate is ready, write its lowercase SHA-256 alone to {inbox / 'ready.sha256'}. "
        "The coordinator handles official checks, claims, heartbeats, PRs, and points.\n"
    )


def ready_line(conn, a):
    row = get(conn, a.id)
    if row["state"] != "checked":
        raise ValueError("a checked proof is required")
    block = shortlist_block(row, now(), a.max_age, get_screening(conn, a.id))
    if block:
        raise ValueError(block)
    proof = row["candidate"]["path"]
    accepted = row["accepted"]
    verdict = checked_verdict(accepted["path"], a.id)
    receipt = obj(accepted["receipt"])
    if (file_digest(proof) != accepted["sha256"] or verdict["verdict"] != "accepted"
            or file_digest(verdict["path"]) != receipt["verdict_sha256"]):
        raise ValueError("stored proof or verdict has changed since the accepted check")
    priority = a.priority or row["price"]["points"]
    fields = [str(priority), a.id, proof, verdict["path"], accepted["sha256"]]
    if any(re.search(r"[\t\r\n]", field) for field in fields):
        raise ValueError("publication handoff requires ordinary TSV fields")
    return "\t".join(fields) + "\n"


def replay(a):
    path = Path(a.fixture).expanduser().resolve()
    fixture = obj(path)
    problem = identifier(fixture["id"])
    proof = path.parent / fixture["artifacts"]["proof"]
    if file_digest(proof) != fixture["proof_sha256"]:
        raise ValueError("historical proof no longer matches the recorded bytes")
    verdict_path = path.parent / fixture["artifacts"]["ci_verdict"]
    if fixture.get("verdict_sha256") and file_digest(verdict_path) != fixture["verdict_sha256"]:
        raise ValueError("verdict no longer matches the recorded bytes")
    verdict = checked_verdict(verdict_path, problem)
    if verdict["verdict"] != "accepted":
        raise ValueError("historical verdict is not accepted")
    return {**fixture, "validated": verdict, "mode": "historical evidence replay"}


def natural(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("use a positive integer")
    return number


def parser():
    cli = argparse.ArgumentParser(prog="lean-proof queue", description=__doc__)
    cli.add_argument("--db", type=Path, default=DEFAULT_DB, help="private queue path")
    cli.add_argument("--max-age", type=natural, default=10, help="minutes before an exact-PR observation is stale")
    cli.add_argument("--slots", type=natural, default=5, help="active assignments per queue (default 5)")
    cli.add_argument("--hard-slots", type=natural, default=1, help="active hard assignments per queue (default 1)")
    cli.add_argument("--repo-url", default=REPO, help="GitHub repository for publication records")
    sub = cli.add_subparsers(dest="command", required=True)
    offer_p = sub.add_parser("offer", help="add or re-estimate one exact proof target")
    offer_p.add_argument("id")
    src = offer_p.add_mutually_exclusive_group()
    src.add_argument("--brief")
    src.add_argument("--statement")
    offer_p.add_argument("--lane", choices=("points", "hard"), required=True)
    offer_p.add_argument("--points", type=natural, required=True)
    offer_p.add_argument("--price-source", required=True)
    offer_p.add_argument("--at", help="price observation time")
    for name in ("p-route", "p-first", "write", "verify"):
        offer_p.add_argument(f"--{name}", type=float, required=True)
    offer_p.add_argument("--p-milestone", type=float, help="chance of reaching the first hard-lane milestone")
    offer_p.add_argument("--basis", required=True)
    route = offer_p.add_mutually_exclusive_group(required=True)
    route.add_argument("--next", help="first Lean step for the worker")
    route.add_argument("--scout-review", help="ready review matching this exact target and statement")
    cp = sub.add_parser("competition", help="save coordinator's exact open/merged PR check")
    cp.add_argument("id")
    cp.add_argument("--open", type=natural, action="append", default=[])
    cp.add_argument("--merged", type=natural, action="append", default=[])
    cp.add_argument("--clear", action="store_true")
    cp.add_argument("--source", required=True)
    cp.add_argument("--at")
    desk = sub.add_parser("desk", help="record an exact claim or pending response without a lease secret")
    desk.add_argument("id")
    desk.add_argument("evidence", help="sanitized claim-proof TSV or claim-conflict JSON")
    desk.add_argument("--at")
    rank = sub.add_parser("rank", help="show scores and eligibility")
    rank.add_argument("--all", action="store_true")
    next_p = sub.add_parser("next", help="reserve the highest-ranked eligible target for a worker")
    next_p.add_argument("worker")
    next_p.add_argument("--thread")
    for command in (rank, next_p):
        default_mode = "first-proof" if command is next_p else None
        command.add_argument("--mode", choices=MODE_BUDGETS, default=default_mode,
                             help="selection objective (default: first-proof)" if default_mode
                             else "preview a mode instead of the points leaderboard")
        command.add_argument("--budget", type=natural, help="set the attempt budget in minutes")
        command.add_argument("--race-journal", type=Path, help="apply a points race adjustment from an ops JSONL journal")
    sub.add_parser("pending", help="show existing assignments, checked proofs, and pending merges/credit")
    assign_p = sub.add_parser("assign", help="atomically reserve a local proof-worker slot")
    assign_p.add_argument("id")
    assign_p.add_argument("worker")
    assign_p.add_argument("--thread")
    assign_p.add_argument("--budget", type=natural, required=True)
    for command in ("stop", "requeue"):
        p = sub.add_parser(command)
        p.add_argument("id")
        p.add_argument("--reason", required=True)
        p.add_argument("--next", required=True)
    np = sub.add_parser("note", help="save research, proof attempts, or operational evidence")
    np.add_argument("id")
    np.add_argument("kind", choices=("prior", "route", "screen", "implication", "operations"))
    np.add_argument("summary")
    np.add_argument("--evidence", action="append", default=[])
    np.add_argument("--outcome", choices=("planned", "tried", "failed", "stopped", "verified"))
    np.add_argument("--budget", type=natural)
    np.add_argument("--spent", type=float)
    np.add_argument("--stop-reason")
    np.add_argument("--next")
    sub.add_parser("collect-ready", help="collect assigned candidates marked ready by their exact digest")
    ap = sub.add_parser("artifact", help="snapshot the worker's candidate by SHA-256")
    ap.add_argument("id")
    ap.add_argument("worker")
    ap.add_argument("proof")
    vp = sub.add_parser("checked", help="record the local check receipt tied to a candidate")
    vp.add_argument("id")
    vp.add_argument("receipt")
    for command in ("published", "merged", "credited"):
        p = sub.add_parser(command, help=f"record independently observed {command} state")
        p.add_argument("id")
        p.add_argument("pr", type=natural)
        p.add_argument("--evidence", required=True)
        p.add_argument("--at")
        if command == "credited":
            p.add_argument("--points", type=natural, required=True)
    board = sub.add_parser("leaderboard", help="record observed account points from the public board")
    board.add_argument("points", type=int)
    board.add_argument("--evidence", required=True)
    board.add_argument("--at")
    bl = sub.add_parser("leaderboard-log", help="import successful score observations from the sprint status journal")
    bl.add_argument("path")
    bl.add_argument("--since")
    bl.add_argument("--until")
    sub.add_parser("screen-log", help="import the latest shortlist decision for each exact target").add_argument("path")
    sub.add_parser("metrics")
    for command in ("show", "prompt"):
        p = sub.add_parser(command)
        p.add_argument("id")
    ready = sub.add_parser("ready-line", help="print one checked candidate as a TSV publication handoff")
    ready.add_argument("id")
    ready.add_argument("--priority", type=natural)
    sub.add_parser("replay", help="validate historical proof and CI verdict without opening the queue").add_argument("fixture")
    return cli


def run(a):
    if a.command == "replay":
        return replay(a)
    if a.command == "rank" and a.budget is not None and a.mode is None:
        raise ValueError("choose --mode when previewing an attempt budget")
    a.db = a.db.expanduser().resolve()
    if hasattr(a, "id"):
        identifier(a.id)
    handlers = {"offer": offer, "competition": competition, "desk": desk_receipt, "assign": assign,
                "stop": stop_or_requeue, "requeue": stop_or_requeue, "note": note,
                "collect-ready": collect_ready, "artifact": artifact, "checked": ingest_check, "published": lifecycle,
                "merged": lifecycle, "credited": lifecycle, "leaderboard": leaderboard,
                "leaderboard-log": leaderboard_log, "screen-log": screen_log, "metrics": metrics, "prompt": prompt,
                "ready-line": ready_line}
    at = now()
    race_journal = getattr(a, "race_journal", None)
    observations = race.observe(race_journal.expanduser(), at) if race_journal is not None else None
    with database(a.db) as conn:
        if a.command in handlers:
            return handlers[a.command](conn, a)
        if a.command == "show":
            row = get(conn, a.id)
            return {**row, "time_to_checked_proof": check_timing(row),
                    "screening": get_screening(conn, a.id)}
        if a.command == "pending":
            keys = ("id", "state", "worker", "assignment", "candidate", "competition", "publication", "next_step")
            return [{k: r[k] for k in keys} for r in records(conn) if r["state"] not in {"queued", "credited"}]
        if a.command == "next":
            return assign_next(conn, a, now(), observations)
        return rank_queue(conn, records(conn), a, now(), observations)


def main(argv=None):
    os.umask(0o077)
    try:
        result = run(parser().parse_args(argv))
    except (ValueError, OSError, KeyError, TypeError, sqlite3.Error) as error:
        print(f"lean-proof queue: {error}", file=sys.stderr)
        return 1
    if isinstance(result, str):
        print(result, end="")
    else:
        dump(result)
    return 2 if isinstance(result, dict) and "refused" in result else 0


if __name__ == "__main__":
    raise SystemExit(main())
