# Lean Proof Harness

A local coordinator for Lean proofs, built during a [Left to Solve](https://lefttosolve.com/) run. It keeps a queue of exact proof targets, gives each target one worker at a time, and tracks the proof from first attempt through checking, submission, merge, and leaderboard credit.

Use it with human contributors or any agent that can read a prompt and write a Lean file. The CLI has no Python runtime dependencies. Live screening and checking use the [Open Math Agents](https://github.com/lefttosolve2/open-math-agents) catalog and checker.

## Install

Use Python 3.10 or later on macOS or Linux. From the project directory:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
lean-proof --help
```

## Try it offline

This creates a temporary queue, ranks one example, assigns it, generates a worker prompt, collects a proof by hash, and replays a synthetic verdict.

```sh
sh examples/offline/run.sh
```

## Run a proof attempt

1. **Find a target and check for competition.** Install Git and `curl`, and authenticate a recent GitHub CLI (`gh`). Start with an exact target ID from Left to Solve. The screen saves the catalog quote, exact proof paths in matching PRs and on upstream `main`, and evidence of registered reductions with all hypotheses proved. Use a new output directory each time.

   ```sh
   git clone --depth 1 --filter=blob:none https://github.com/lefttosolve2/open-math-agents.git
   id='YOUR_EXACT_TARGET_ID'
   lean-proof screen --repo open-math-agents --ref origin/main \
     --output .lean-proof/screen-1 "$id"
   lean-proof queue screen-log .lean-proof/screen-1
   ```

   An `eligible-before-claim` screen can support a local assignment for ten minutes by default. Treat inconclusive screens as a reason to recheck. Run `git -C open-math-agents fetch origin main` before a later screen to refresh the shallow clone. GitHub search and the catalog are snapshots. Follow the project's current [participant instructions](https://lefttosolve.com/join.txt) for claiming, credit, and submission.

2. **Rank work and reserve a worker.** Set `quote` to the observed point value and save the exact statement and source notes in `target.txt`. Use the matching screen file as quote evidence.

   ```sh
   lean-proof queue offer "$id" --brief target.txt --lane points \
     --points "$quote" --price-source ".lean-proof/screen-1/$id.json" \
     --p-route 0.6 --p-first 0.8 --write 25 --verify 10 \
     --basis "A known lemma appears to cover the central case" \
     --next "Compare the lemma's assumptions to the exact target"
   lean-proof queue rank
   lean-proof queue assign "$id" worker-1 --budget 25
   lean-proof queue prompt "$id"
   ```

   Prompts name an attempt-specific inbox. The worker can write `proof.lean` and its SHA-256 to `ready.sha256` there so `lean-proof queue collect-ready` can pick it up. For a direct handoff, use `lean-proof queue artifact "$id" worker-1 path/to/proof.lean`. Both paths preserve the bytes and release the worker slot.

3. **Run the pinned checker.** Use a trusted Open Math Agents checkout that contains the target and any merged statements or reductions it imports. It requires Git, Bash, Elan, and the upstream checker's command-line tools, including GNU `timeout` (on macOS, install `coreutils` and add its `libexec/gnubin` directory to `PATH` if needed). Follow the upstream setup instructions or reuse an existing cache at the commit specified by `data/catalog.json`.

   ```sh
   (cd open-math-agents && bash tools/oma.sh setup)
   lean-proof check "$id" path/to/collected.lean .lean-proof/check-1 \
     --repo open-math-agents
   lean-proof queue checked "$id" .lean-proof/check-1/receipt.json
   ```

   The default Formal Conjectures cache is `REPO/.oma/formal-conjectures`. Set `--cache` to reuse another pinned checkout. Checks using the same cache share a lock by default. Set `--lock` when coordinating separate caches or other local Lean processes. The checker operates in a private copy, which can take several gigabytes on filesystems without copy-on-write. Run third-party candidate code only in an environment where you trust it or have isolated it.

4. **Hand off and reconcile.** Refresh the screen before handoff. `lean-proof queue ready-line "$id"` verifies the stored proof and verdict hashes and outputs a TSV row for the operator. Follow the upstream workflow to file a PR, then record `published`, `merged`, and `credited` as you observe each event. Pass the PR number and `--evidence` to each command and the confirmed award as `--points` to `credited`.

   ```sh
   lean-proof queue pending
   lean-proof queue metrics
   ```

## How ranking works

The base score is quoted points × route probability × first-submission probability × 60 ÷ total writing and verification minutes. Use `queue rank --all` to see why a target is blocked. If you have an operations journal, `queue rank --race-journal journal.jsonl` also estimates competition during the remaining work and adds an observed publication delay. Use a first-submission estimate that excludes that same race risk when enabling this option. The race estimate is a heuristic.

Each row of that journal is a JSON object with an exact `target`, a timezone-aware `utc` timestamp, a `status`, and a `command` or `event`. The estimator uses lead claims, accepted checks, submissions, and observed exact duplicates or reductions that close a target while it is being worked.

The default database is `.lean-proof/queue.sqlite3` relative to the current directory. Use `lean-proof queue --db PATH ...` for separate runs. Keep the database and its evidence directories together at their original paths. The queue defaults to five concurrent assignments, including at most one hard assignment. Set `--slots` and `--hard-slots` before the queue subcommand to choose limits for your run.

`lean-proof match --repo open-math-agents --ref HEAD --output .lean-proof/matches.json` scans committed Lean signatures for possible proof transfers. Add `--mathlib /path/to/mathlib` to include Mathlib. Each match points to the donor revision and source blob. Review the math, attribution, and reuse terms before adapting a match.

This release ships the local workflow and read-only screening. Worker launch, lease management, and publication are handled by the operator.

## Development

Run the offline tests with `python -m unittest discover -s tests -v` after installing the package. Tests use temporary databases, a mock checker, and local Git fixtures. For the toolchain integration, run the pinned checker workflow above against a real target.

Contributions are welcome. Include an exact target, a minimal reproduction, and the relevant public or synthetic evidence when reporting a bug. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
