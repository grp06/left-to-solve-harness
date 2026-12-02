from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from lean_proof_harness import left_to_solve as live, queue as h

BASE = Path(__file__).resolve().parents[1]
CLI = [sys.executable, "-m", "lean_proof_harness"]
LEADERBOARD = "https://example.invalid/leaderboard"

class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.db = self.root / "queue.sqlite3"
        self.evidence = self.root / "observed.json"
        self.evidence.write_text("{}")

    def call(self, *args, expected=0):
        result = subprocess.run([*CLI, "queue", "--db", str(self.db), *args],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        if result.stdout:
            return json.loads(result.stdout)
        return result.stderr

    def offer(self, problem, lane="points", points="60", expect_clear=True, *,
              write="20", verify="10", p_route="0.5", p_first="0.8", milestone=None,
              next_step="Inspect source"):
        extra = ("--p-milestone", milestone) if milestone is not None else ()
        self.call("offer", problem, "--statement", f"theorem {problem} : True",
                  "--lane", lane, "--points", points, "--price-source", str(self.evidence),
                  "--p-route", p_route, "--p-first", p_first, "--write", write, "--verify", verify,
                  "--basis", "Known local bridge", "--next", next_step, *extra)
        if expect_clear:
            self.call("competition", problem, "--clear", "--source", str(self.evidence))

    def test_collect_ready_requires_matching_digest_and_current_assignment(self):
        self.offer("target")
        self.call("assign", "target", "worker", "--budget", "10")
        inbox = self.root / "worker-inbox" / "target" / "1"
        inbox.mkdir(parents=True)
        candidate = inbox / "proof.lean"
        candidate.write_text("candidate")
        self.assertEqual(self.call("collect-ready")["collected"], [])
        marker = inbox / "ready.sha256"
        marker.write_text("0" * 64)
        self.assertEqual(len(self.call("collect-ready")["issues"]), 1)
        self.assertEqual(self.call("show", "target")["state"], "assigned")
        marker.write_text(h.file_digest(candidate))
        self.call("competition", "target", "--open", "77", "--source", str(self.evidence))
        self.assertEqual(self.call("collect-ready")["collected"], [])
        self.call("competition", "target", "--clear", "--source", str(self.evidence))
        self.assertEqual(self.call("collect-ready")["collected"][0]["sha256"], h.file_digest(candidate))
        self.assertEqual(self.call("collect-ready")["collected"], [])

    def test_imported_exact_competition_blocks_assignment(self):
        self.offer("race")
        location = self.root / "screens"
        location.mkdir()
        (location / "race.json").write_text(json.dumps({
            "id": "race", "observed_at": h.now(), "gate": "exact-duplicate",
            "exact_prs": [{"number": 712, "state": "OPEN"}],
        }))
        self.call("screen-log", str(location))
        self.call("assign", "race", "worker", "--budget", "10", expected=2)
        self.assertEqual(self.call("show", "race")["state"], "queued")

    def test_desk_conflict_survives_clear_github_scan_and_restart(self):
        self.offer("reserve")
        conflict = self.root / "conflict.json"
        conflict.write_text(json.dumps({"problem": "reserve", "error": "proof_pending", "pr": None}))
        self.call("desk", "reserve", str(conflict))
        self.call("competition", "reserve", "--clear", "--source", str(self.evidence))
        self.assertEqual(self.call("rank"), [])
        self.call("assign", "reserve", "worker", "--budget", "5", expected=1)
        claim = self.root / "claim.tsv"
        claim.write_text("other\t45\tlead\n")
        self.call("desk", "reserve", str(claim), expected=1)
        claim.write_text("reserve\t45\tlead\n")
        self.call("desk", "reserve", str(claim))
        self.assertEqual(self.call("assign", "reserve", "worker", "--budget", "5")["state"], "assigned")

    def test_exact_ids_rate_estimate_and_competition(self):
        self.offer("X.root")
        self.offer("X.root.variant", points="90")
        self.assertEqual([r["id"] for r in self.call("rank")], ["X.root.variant", "X.root"])
        self.assertEqual(self.call("rank")[0]["points_per_worker_hour"], 72)
        self.call("competition", "X.root.variant", "--open", "123", "--source", str(self.evidence))
        self.assertEqual([r["id"] for r in self.call("rank")], ["X.root"])
        self.call("assign", "X.root.variant", "worker", "--budget", "15", expected=2)
        self.call("assign", "X.root.variant", "worker", "--budget", "15", expected=2)
        self.assertEqual(self.call("metrics")["duplicate_assignment_attempts_prevented"], 1)
        self.offer("X.root.variant", points="100", expect_clear=False)
        self.assertEqual(self.call("show", "X.root.variant")["competition"]["open"], [123])

    def test_modes_choose_different_routes_and_keep_partial_checks_distinct(self):
        self.offer("Quick", points="10", write="4", verify="1", p_route="0.9")
        self.offer("Valuable", points="100", write="12", verify="3", p_route="0.8")
        self.offer("TooLong", points="1000", write="35", verify="10")
        self.offer("BigQuestion", lane="hard", write="100", p_route="0", p_first="0",
                   milestone="0.9", next_step="Prove the finite bridge lemma")
        self.offer("LegacyHard", lane="hard", p_route="0.6")
        self.offer("Duplicate", points="1000", write="1", verify="1")
        self.call("competition", "Duplicate", "--open", "42", "--source", str(self.evidence))

        self.assertEqual([row["id"] for row in self.call("rank", "--mode", "first-proof")],
                         ["Quick", "Valuable"])
        self.assertEqual(self.call("rank", "--mode", "points")[0]["id"], "Valuable")
        self.assertEqual(self.call("rank", "--mode", "points", "--budget", "60")[0]["id"], "TooLong")
        self.assertEqual([row["id"] for row in self.call("rank", "--mode", "hard")],
                         ["BigQuestion", "LegacyHard"])
        self.assertEqual(self.call("rank")[0]["id"], "TooLong")
        all_first = {row["id"]: row for row in self.call("rank", "--mode", "first-proof", "--all")}
        self.assertIn("budget", all_first["TooLong"]["mode_block"])
        self.assertEqual(all_first["Duplicate"]["block"], "exact proof PR open")

        first = self.call("next", "new-worker")
        self.assertEqual(first["id"], "Quick")
        self.assertEqual(first["assignment"]["mode"], "first-proof")
        self.assertEqual(first["assignment"]["budget_min"], 20)
        self.assertEqual(self.call("next", "new-worker"), first)
        self.assertIn("before changing modes", self.call("next", "new-worker", "--mode", "points", expected=1))
        points = self.call("next", "ranked-worker", "--mode", "points", "--budget", "25")
        self.assertEqual((points["id"], points["assignment"]["mode"], points["assignment"]["budget_min"]),
                         ("Valuable", "points", 25))
        hard = self.call("next", "research-worker", "--mode", "hard")
        self.assertEqual((hard["id"], hard["assignment"]["mode"], hard["assignment"]["budget_min"]),
                         ("BigQuestion", "hard", 60))
        self.assertIn("refused", self.call("next", "another-worker", "--mode", "hard", expected=2))
        prompt = subprocess.check_output([*CLI, "queue", "--db", str(self.db), "prompt", "BigQuestion"], text=True)
        self.assertIn("finite bridge lemma", prompt)
        self.assertIn("checked lemma, counterexample, or reduction", prompt)
        self.call("note", "BigQuestion", "implication", "Checked just the bridge", "--evidence", str(self.evidence))
        self.call("stop", "BigQuestion", "--reason", "milestone reached", "--next", "Work on the converse")
        self.assertEqual(self.call("next", "research-worker", "--mode", "hard")["id"], "LegacyHard")
        self.assertIsNone(self.call("show", "BigQuestion")["accepted"])
        self.assertEqual(self.call("metrics")["checked_unpublished_quotes"], {})

    def test_next_workers_atomically_take_distinct_targets(self):
        self.offer("Fast", write="4", verify="1")
        self.offer("Second", write="10", verify="2")

        def reserve(worker):
            return subprocess.run([*CLI, "queue", "--db", str(self.db), "next", worker],
                                  capture_output=True, text=True)

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(reserve, ["worker-a", "worker-b"]))
        self.assertEqual([result.returncode for result in results], [0, 0])
        self.assertEqual({json.loads(result.stdout)["id"] for result in results}, {"Fast", "Second"})
        self.assertIn("refused", self.call("next", "worker-c", expected=2))

    def test_concurrent_assignment_and_idempotence(self):
        self.offer("X")
        def reserve(worker):
            return subprocess.run([*CLI, "queue", "--db", str(self.db),
                                   "assign", "X", worker, "--budget", "15"], capture_output=True, text=True)
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(reserve, ["worker-a", "worker-b"]))
        self.assertEqual(sorted(r.returncode for r in results), [0, 2])
        winner = self.call("show", "X")["worker"]
        linked = self.call("assign", "X", winner, "--budget", "15", "--thread", "desktop-uuid")
        self.assertEqual(linked["assignment"]["thread"], "desktop-uuid")
        self.assertEqual(self.call("metrics")["duplicate_assignment_attempts_prevented"], 1)

    def test_stale_exact_state_and_worker_cap(self):
        self.offer("Stale", expect_clear=False)
        self.call("competition", "Stale", "--clear", "--at", "2024-01-01T00:00:00Z", "--source", str(self.evidence))
        self.call("assign", "Stale", "worker-0", "--budget", "15", expected=1)
        self.offer("Hard1", lane="hard")
        self.offer("Hard2", lane="hard")
        self.call("assign", "Hard1", "worker-hard", "--budget", "15")
        self.call("assign", "Hard2", "worker-hard-2", "--budget", "15", expected=1)
        for i in range(4):
            self.offer(f"P{i}")
            self.call("assign", f"P{i}", f"worker-{i}", "--budget", "15")
        self.offer("P5")
        self.call("assign", "P5", "worker-5", "--budget", "15", expected=1)
        draft = self.root / "same-worker.lean"
        draft.write_text("proof")
        self.call("artifact", "P0", "worker-0", str(draft))
        self.call("assign", "P5", "worker-0", "--budget", "15")
        self.call("assign", "P0", "worker-0", "--budget", "15", expected=2)

    def make_check(self, problem, verdict_type="proof", verdict_status="accepted"):
        proof = self.root / "draft.lean"
        proof.write_text("example : True := by trivial\n")
        self.offer(problem)
        self.call("assign", problem, "worker", "--budget", "15")
        artifact = self.call("artifact", problem, "worker", str(proof))
        proof.write_text("different bytes after collection")
        verdict = self.root / "verdict.json"
        verdict.write_text(json.dumps({"ok": verdict_status != "rejected", "verdict": verdict_status,
                                       "type": verdict_type, "problem": problem, "file": f"proofs/{problem}.lean"}))
        receipt = self.root / "receipt.json"
        receipt.write_text(json.dumps({
            "id": problem, "proof": artifact["path"], "sha256": artifact["sha256"],
            "verdict_path": str(verdict), "verdict_sha256": h.file_digest(verdict),
            "finished_at": h.now(), "exit_code": 0 if verdict_status == "accepted" else 1,
            "checker_seconds": 5, "lock_wait_seconds": 3
        }))
        return receipt, verdict

    def test_lifecycle_and_actual_score(self):
        receipt, verdict = self.make_check("X.R1.H1", "step")
        self.call("merged", "X.R1.H1", "123", "--evidence", str(self.evidence), expected=1)
        self.assertEqual(self.call("checked", "X.R1.H1", str(receipt))["type"], "step")
        line = subprocess.check_output([*CLI, "queue", "--db", str(self.db),
                                        "ready-line", "X.R1.H1"], text=True).strip().split("\t")
        self.assertEqual(line[:2], ["60", "X.R1.H1"])
        self.assertEqual(Path(line[3]), verdict)
        self.assertEqual(h.file_digest(line[2]), line[4])
        self.call("published", "X.R1.H1", "123", "--evidence", str(self.evidence))
        self.call("merged", "X.R1.H1", "123", "--evidence", str(self.evidence))
        self.assertEqual(self.call("metrics")["merged_with_credit_pending"], ["X.R1.H1"])
        self.call("credited", "X.R1.H1", "123", "--points", "55", "--evidence", str(self.evidence))
        self.call("leaderboard", "15", "--at", "2024-01-01T00:00:00Z", "--evidence", LEADERBOARD)
        self.call("leaderboard", "70", "--at", "2024-01-01T01:00:00Z", "--evidence", LEADERBOARD)
        metrics = self.call("metrics")
        self.assertEqual(metrics["actual_account_points_per_hour"], 55)
        self.assertEqual(metrics["attributed_credited_points"], 55)
        self.assertEqual(metrics["time_to_checked_proof"]["X.R1.H1"]["checker_seconds"], 5)

    def test_rejected_retains_candidate_and_restart(self):
        receipt, _ = self.make_check("X", verdict_status="rejected")
        self.assertEqual(self.call("checked", "X", str(receipt))["verdict"], "rejected")
        self.assertEqual(self.call("pending")[0]["state"], "artifact")
        self.call("stop", "X", "--reason", "lint", "--next", "Use the prescribed import")
        self.call("requeue", "X", "--reason", "retry", "--next", "Use the prescribed import")
        assign = self.call("assign", "X", "worker-2", "--budget", "10")
        self.assertEqual(assign["assignment"]["sequence"], 2)

    def test_competing_pr_keeps_checked_proof_out_of_pending_quotes(self):
        receipt, _ = self.make_check("X")
        self.call("checked", "X", str(receipt))
        self.assertIn("X", self.call("metrics")["checked_unpublished_quotes"])
        self.call("competition", "X", "--open", "123", "--source", str(self.evidence))
        self.call("ready-line", "X", expected=1)
        metrics = self.call("metrics")
        self.assertIn("X", metrics["time_to_checked_proof"])
        self.assertNotIn("X", metrics["checked_unpublished_quotes"])
        self.assertEqual(metrics["checked_blocked_by_competition"]["X"]["competition"]["open"], [123])
        self.call("competition", "X", "--clear", "--source", str(self.evidence))
        self.assertIn("X", self.call("metrics")["checked_unpublished_quotes"])

    def test_wrong_bytes_and_verdict_rejected(self):
        receipt, verdict = self.make_check("X")
        verdict.write_text("{}")
        self.call("checked", "X", str(receipt), expected=1)
        data = h.obj(receipt)
        data["verdict_sha256"] = h.file_digest(verdict)
        receipt.write_text(json.dumps(data))
        self.call("checked", "X", str(receipt), expected=1)
        self.assertEqual(self.call("show", "X")["state"], "artifact")

    def test_replay_never_opens_db_and_status_journal_import_is_repeatable(self):
        fixture = BASE / "examples/offline/replay.json"
        self.assertEqual(self.call("replay", str(fixture))["validated"]["verdict"], "accepted")
        self.assertFalse(self.db.exists())
        journal = self.root / "scores.jsonl"
        rows = [{"utc": f"2024-01-01T0{i}:00:00Z", "points": points}
                for i, points in enumerate((20, 20, 25))]
        journal.write_text("\n".join(map(json.dumps, rows)))
        until = "2024-01-01T01:00:00Z"
        self.assertEqual(self.call("leaderboard-log", str(journal), "--until", until)["recorded"], 2)
        self.assertEqual(self.call("leaderboard-log", str(journal), "--until", until)["recorded"], 0)
        self.assertEqual(self.call("metrics")["leaderboard_delta"], 0)

    def test_screen_log_counts_exact_targets_across_observation_batches(self):
        folder = self.root / "screenings"
        for batch, stamp, gate in (
            ("a", "2026-01-01T00:00:00Z", "eligible-before-claim"),
            ("b", "2026-01-01T00:01:00Z", "exact-duplicate"),
        ):
            target = folder / batch / "X.json"
            target.parent.mkdir(parents=True)
            target.write_text(json.dumps({"id": "X", "observed_at": stamp, "gate": gate,
                                          "exact_prs": [{"number": 123, "state": "OPEN"}] if batch == "b" else []}))
        self.assertEqual(self.call("screen-log", str(folder))["recorded"], 2)
        self.assertEqual(self.call("screen-log", str(folder))["recorded"], 0)
        result = self.call("metrics")
        self.assertEqual(result["latest_screening_by_gate"], {"exact-duplicate": 1})
        self.assertEqual(result["duplicate_assignment_attempts_prevented"], 0)

    def test_retry_timing_includes_the_initial_attempt(self):
        history = [{"event": "assign", "assignment": {"at": "2024-01-01T00:00:00Z", "sequence": 1}},
                   {"event": "assign", "assignment": {"at": "2024-01-01T00:10:00Z", "sequence": 2}}]
        accepted = {"verdict": "accepted", "at": "2024-01-01T00:15:00Z", "checker_seconds": 5}
        history.append({"event": "checker", "result": accepted, "assignment": history[-1]["assignment"]})
        timing = h.check_timing({"history": history, "accepted": accepted})
        self.assertEqual(timing["first_assignment_to_acceptance_seconds"], 900)
        self.assertEqual(timing["successful_attempt_assignment_to_acceptance_seconds"], 300)

    def test_completed_reduction_survives_an_inconclusive_screen(self):
        complete = "Example.root"
        self.offer(complete)
        observations = self.root / "observations"
        observations.mkdir()
        snapshot = observations / f"{complete}.json"
        snapshot.write_text(json.dumps({
            "id": complete, "observed_at": "2024-01-01T00:00:00Z", "gate": "reduction-complete",
            "main_tree_sha": "tree",
            "reduction_status": {"status": "complete", "branches": [
                {"status": "complete", "sha": "blob", "registration": "https://example.invalid/pull/1"}
            ]},
        }))
        self.assertEqual(self.call("screen-log", str(observations))["completed_reductions_recorded"], 1)
        snapshot.write_text(json.dumps({
            "id": complete, "observed_at": h.now(), "gate": "reduction-unknown",
        }))
        self.call("screen-log", str(observations))
        self.assertEqual(self.call("show", complete)["screening"]["gate"], "reduction-unknown")
        self.assertEqual(self.call("rank"), [])
        self.assertIn("registered reduction already complete",
                      self.call("assign", complete, "worker", "--budget", "10", expected=1))
        self.assertEqual(self.call("metrics")["confirmed_completed_reductions"], 1)

    def test_fresh_public_screen_supplies_exact_pr_status(self):
        self.offer("Test", expect_clear=False)
        self.assertEqual(self.call("rank"), [])
        location = self.root / "screens"
        location.mkdir()
        (location / "Test.json").write_text(json.dumps({
            "id": "Test", "observed_at": h.now(), "gate": "eligible-before-claim",
        }))
        self.call("screen-log", str(location))
        self.assertEqual(self.call("rank")[0]["id"], "Test")
        self.assertEqual(self.call("assign", "Test", "worker", "--budget", "10")["state"], "assigned")

    def test_race_adjustment_preserves_base_ranking_by_default(self):
        self.offer("Short")
        base = self.call("rank")[0]
        journal = self.root / "journal.jsonl"
        journal.write_text("")
        adjusted = self.call("rank", "--race-journal", str(journal))[0]
        self.assertEqual(base["points_per_worker_hour"], 48)
        self.assertLess(adjusted["points_per_worker_hour"], base["points_per_worker_hour"])
        self.assertGreater(adjusted["p_no_new_competitor"], 0)
        self.assertEqual(self.call("rank")[0], base)

    def test_reduction_polarity_failed_lookups_and_missing_hypotheses(self):
        parent, rid = "Example.root", "Example.root.R1"
        steps = [{"parent": parent, "reduction": rid, "k": i, "id": f"{rid}.H{i}",
                  "solved": i == 1, "reduction_pr": f"https://github.com/{live.UPSTREAM}/pull/123"}
                 for i in (1, 2)]
        files = {f"reductions/{rid}.lean": "reduction", f"proofs/{rid}.H1.lean": "h1"}
        blobs = {
            "reduction": "def H1 : Prop := True\ndef H2 : Prop := False\n",
            "h1": "theorem OMA.solution : OMA.R_Example_root_R1.H1 := by trivial",
            "h2": "/- theorem OMA.solution : OMA.R_Example_root_R1.H2 := by trivial -/\n"
                  "theorem OMA.disproof : ¬ (OMA.R_Example_root_R1.H2) := by trivial",
        }
        partial = live.reduction_status(parent, steps, files, blobs.__getitem__)
        self.assertEqual(partial["status"], "partial")
        files[f"proofs/{rid}.H2.lean"] = "h2"
        refuted = live.reduction_status(parent, steps, files, blobs.__getitem__)
        self.assertEqual(refuted["status"], "refuted")
        self.assertEqual(refuted["branches"][0]["hypotheses"][1]["status"], "disproved")
        files[f"proofs/{rid}.H2.lean"] = "unreadable"
        self.assertEqual(live.reduction_status(parent, steps, files, blobs.__getitem__)["status"], "unknown")
        self.assertEqual(live.reduction_status(parent, steps[:1], files, blobs.__getitem__)["status"], "unknown")
        del files[f"proofs/{rid}.H1.lean"]
        self.assertEqual(live.reduction_status(parent, steps, files, blobs.__getitem__)["status"], "partial")
        files[f"proofs/{rid}.H1.lean"] = "h1"
        with patch.object(live, "catalog", return_value={"url": "test", "http": 200,
                                                        "problem": {"id": parent, "points": 42, "steps": steps}}), \
                patch.object(live, "exact_pull_requests", return_value=([], 0, True, [])):
            self.assertEqual(live.observe(parent, "tree", files, read_blob=blobs.__getitem__)["gate"], "reduction-unknown")
            del files[f"proofs/{rid}.H2.lean"]
            self.assertEqual(live.observe(parent, "tree", files, read_blob=blobs.__getitem__)["gate"], "eligible-before-claim")

    def test_screen_checks_exact_paths_at_a_pinned_git_commit(self):
        repo = self.root / "upstream"
        repo.mkdir()
        self.git(repo, "init", "-q")
        (repo / "reductions").mkdir()
        reduction = repo / "reductions/X.R1.lean"
        reduction.touch()
        self.git(repo, "add", ".")
        self.git(repo, "commit", "-qm", "fixture")
        commit, tree, files = live.main_tree(repo, "HEAD")
        self.assertEqual(tree, self.git(repo, "rev-parse", "HEAD^{tree}"))
        self.assertEqual(set(files), {"reductions/X.R1.lean"})
        (repo / "proofs").mkdir()
        (repo / "proofs/X.lean").touch()
        self.git(repo, "add", ".")
        self.git(repo, "commit", "-qm", "later proof")
        self.assertEqual(live.lean_files(repo, commit, "proofs/X.lean"), {})
        self.assertIn("proofs/X.lean", live.lean_files(repo, "HEAD", "proofs/X.lean"))

    def test_screen_checks_exact_rest_pr_files(self):
        changes = [[{"filename": "proofs/X.lean", "status": "added"},
                    {"filename": "proofs/X-more.lean", "status": "added"}]]
        pulls = {"incomplete_results": False, "total_count": 1, "items": [{"number": 112, "state": "open"}]}
        with patch.object(live, "github", side_effect=map(json.dumps, (pulls, changes))):
            self.assertEqual(live.exact_pull_requests("X", "proofs/X.lean"),
                             ([{"number": 112, "state": "OPEN"}], 1, True, []))
        with patch.object(live, "github", side_effect=[json.dumps(pulls), OSError("Unavailable")]):
            self.assertEqual(live.exact_pull_requests("X", "proofs/X.lean"), ([], 1, False, [112]))

    def test_nested_reduction_closes_only_its_exact_hypothesis(self):
        parent, rid = "Example.root", "Example.root.R1"
        child, child_rid = f"{rid}.H2", f"{rid}.H2.R1"
        steps = [{"parent": target, "reduction": branch, "k": i, "id": f"{branch}.H{i}",
                  "reduction_pr": f"https://github.com/{live.UPSTREAM}/pull/{pr}"}
                 for target, branch, pr in ((parent, rid, 123), (child, child_rid, 456)) for i in (1, 2)]
        files = {f"reductions/{rid}.lean": "reduction", f"reductions/{child_rid}.lean": "reduction",
                 f"proofs/{rid}.H1.lean": "h1", f"proofs/{child_rid}.H1.lean": "child1",
                 f"proofs/{child_rid}.H2.lean": "child2"}
        blobs = {"reduction": "def H1 : Prop := True\ndef H2 : Prop := True\n",
                 "h1": "theorem OMA.solution : OMA.R_Example_root_R1.H1 := by trivial",
                 "child1": "theorem OMA.solution : OMA.R_Example_root_R1_H2_R1.H1 := by trivial",
                 "child2": "theorem OMA.solution : OMA.R_Example_root_R1_H2_R1.H2 := by trivial"}
        self.assertEqual(live.reduction_status(parent, steps, files, blobs.__getitem__)["status"], "complete")
        del files[f"proofs/{rid}.H1.lean"]
        self.assertEqual(live.reduction_status(parent, steps, files, blobs.__getitem__)["status"], "partial")

    def git(self, path, *args):
        return subprocess.check_output(
            ["git", "-C", str(path), "-c", "user.name=Harness test",
             "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false", *args],
            text=True, stderr=subprocess.STDOUT).strip()

    def test_checker_copies_cache_and_binds_receipt_to_candidate(self):
        cache = self.root / "source-cache"
        cache.mkdir()
        self.git(cache, "init", "-q")
        (cache / "lean-toolchain").write_text("leanprover/lean4:test\n")
        self.git(cache, "add", ".")
        self.git(cache, "commit", "-qm", "fixture")
        repo = self.root / "upstream"
        (repo / "tools").mkdir(parents=True)
        (repo / "data").mkdir()
        revision = self.git(cache, "rev-parse", "HEAD")
        (repo / "data" / "catalog.json").write_text(json.dumps({"meta": {"upstreamCommit": revision}}))
        for filename in ("lint.py", "oma_audit.lean", "oma_stage.lean"):
            (repo / "tools" / filename).touch()
        verdict = json.dumps({"problem": "X", "file": "proofs/X.lean", "type": "proof",
                              "verdict": "accepted", "ok": True})
        (repo / "tools" / "check.sh").write_text(
            "#!/bin/bash\nset -eu\n"
            "test -f tools/oma_stage.lean\n"
            'test -z "${OMA_FC_TEMPLATE:-}"\n'
            'test -z "${PARALLEL_API_KEY:-}"\n'
            'touch "$OMA_FC/checker-was-here"\n'
            f"""printf '%s\\n' '{verdict}' > "$2"\n"""
        )
        elan = self.root / "elan"
        bins = elan / "toolchains/leanprover--lean4---test/bin"
        bins.mkdir(parents=True)
        for executable in ("lean", "lake"):
            (bins / executable).touch()
        proof = self.root / "candidate.lean"
        proof.write_text("theorem demo : True := by trivial\n")
        result = self.root / "result"
        base = [*CLI, "check", "X", str(proof), str(result), "--repo", str(repo), "--cache", str(cache)]
        env = {**os.environ, "ELAN_HOME": str(elan), "OMA_FC_TEMPLATE": "/dev/null",
               "PARALLEL_API_KEY": "test-key"}
        subprocess.run(base, env=env, check=True, capture_output=True, text=True)
        receipt = h.obj(result / "receipt.json")
        self.assertEqual(receipt["sha256"], h.file_digest(proof))
        self.assertEqual(receipt["verdict_sha256"], h.file_digest(result / "verdict.json"))
        self.assertEqual(receipt["formal_conjectures_commit"], revision)
        self.assertTrue((cache.parent / "lean.lock").is_file())
        self.assertFalse((result / "snapshot").exists())
        self.assertFalse((cache / "checker-was-here").exists())
        (repo / "data" / "catalog.json").write_text(json.dumps({"meta": {"upstreamCommit": "0" * 40}}))
        mismatch = self.root / "mismatch"
        base[6] = str(mismatch)
        run = subprocess.run(base, env=env, capture_output=True, text=True)
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("expected", run.stderr)
        self.assertEqual(h.obj(mismatch / "receipt.json")["exit_code"], 2)

    def test_match_reports_pinned_textual_leads(self):
        repo = self.root / "upstream"
        repo.mkdir()
        self.git(repo, "init", "-q")
        proposition = "(1 + 2 : Nat) = (4 - 1 : Nat)"
        for folder, name, declaration in (
            ("statements", "sample", "main"),
            ("proofs", "donor", "exampleLemma"),
        ):
            (repo / folder).mkdir()
            (repo / folder / f"{name}.lean").write_text(
                f"theorem {declaration} : {proposition} := by decide\n")
        self.git(repo, "add", ".")
        self.git(repo, "commit", "-qm", "fixture")
        output = self.root / "match.json"
        subprocess.run([*CLI, "match", "--repo", str(repo), "--output", str(output)],
                       check=True, capture_output=True, text=True)
        match = h.obj(output)["candidates"]["sample"][0]
        self.assertEqual(match["donor_revision"], self.git(repo, "rev-parse", "HEAD"))
        self.assertEqual(match["donor_blob"], self.git(repo, "rev-parse", "HEAD:proofs/donor.lean"))
        self.assertEqual(match["match"], "textual")


if __name__ == "__main__":
    unittest.main(verbosity=2)
