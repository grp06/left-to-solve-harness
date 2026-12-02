# Lean Proof Harness

## Give this to your coding agent

Paste this into your coding agent to start a proof attempt. Free Parallel search is built in, so you can start without an account or API key.

```text
Take one Left to Solve problem and make a real Lean proof attempt.

Clone https://github.com/grp06/lean-proof-harness and install it in a virtualenv using the README. Read https://lefttosolve.com/join.txt, then open https://lefttosolve.com/#problems. Sort by Easiest first and pick the first open problem that already has a Lean statement and a concrete route you can try.

Read the problem's brief at https://lefttosolve.com/p/<exact-id>/agent.txt. Use `lean-proof screen` with a fresh Open Math Agents checkout to check whether the target is still available. If someone has already solved that exact problem or has a proof PR open, move to the next one.

Start with the prior work in the brief. Run `lean-proof scout search` to look for a useful theorem, Lean proof, or counterexample, then use `lean-proof scout extract` to read the best sources. The scout uses free Parallel MCP when there is no API key. If search is unavailable, keep working from the brief and local Lean libraries. If you hit the free limit, point me to the README's MCP sign-in instructions or https://platform.parallel.ai for more access.

Write the proof and run `lean-proof check` using the pinned Lean setup in the README. Reuse a local cache if you can. Give me a heads-up before a first Lean and Mathlib download, which is about 5 to 10 GB. Keep this first attempt local. Show me the problem link, the proof file, and the checker result. If you get stuck, save your attempt and tell me the exact Lean goal or setup step that blocked you.
```

## How it works

I built this during a [Left to Solve](https://lefttosolve.com/) run. We'd get a big list of Lean problems, and the first question was always the same. Which one is worth spending the next half hour on?

The harness keeps track of who's working on what, runs the official Lean checker, and records what got submitted, merged, and credited. The [Parallel](https://parallel.ai/) scout helps with the earlier part. Give it a public problem and it'll look for a paper, a Lean theorem, or a counterexample that changes your plan. Once you've read the source, you can hand the worker the citation, the gap, and the first thing to try in Lean.

## Get it running

You'll need Python 3.10 or newer on macOS or Linux.

```sh
git clone https://github.com/grp06/lean-proof-harness.git
cd lean-proof-harness
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
lean-proof --help
```

If you want to see the queue and handoff first, run `sh examples/offline/run.sh`. It uses a temporary queue and a saved example verdict. You can use the queue and checker without a Parallel key.

## Try Parallel Search

The scout can search and read pages for free through Parallel MCP. Just install the harness and run the commands below. If you've already exported `PARALLEL_API_KEY`, the same commands use your key for Advanced Search and Extract. [Parallel MCP](https://docs.parallel.ai/integrations/mcp/quickstart) · [Parallel pricing](https://docs.parallel.ai/getting-started/pricing)

### Search for a way into the problem

Try this with [Erdős 306](https://www.erdosproblems.com/306). The problem starts with a positive rational whose denominator is squarefree, meaning it has no repeated prime factor.

```sh
mkdir -p .lean-proof/scout
cat > .lean-proof/scout/erdos-306.txt <<'STATEMENT'
Can every positive rational a/b with squarefree b be written as a finite sum of distinct reciprocals 1/n, where each n is the product of two distinct primes?
STATEMENT

lean-proof scout search erdos-306 \
  --statement .lean-proof/scout/erdos-306.txt \
  --ref https://www.erdosproblems.com/306 \
  --query "Egyptian fractions semiprime denominators" \
  --query "Erdos 306 Lean formalization" \
  --output .lean-proof/scout/306-search.json
cat .lean-proof/scout/306-search.json
```

Search adds the problem ID as a keyword query and gives Parallel the statement as context. One query for the underlying math and another for a Lean theorem or a witness usually give it more to work with. For a real attempt, use the exact public Lean statement and put its commit or version in `--ref`. Use a file containing only public math and the definitions needed to understand it. The statement, queries, and any `--focus` text go to the API.

### Read the source before handing it off

Find Li's paper (`arxiv.org/html/2609.32140v1`) in the numbered results. It came up first when I ran this through the free MCP. Set `source_number` to its number in your results, which may come back in a different order. You can pass two numbers to Extract if you want to compare routes.

```sh
source_number=1
lean-proof scout extract .lean-proof/scout/306-search.json "$source_number" \
  --focus "Find the theorem, its hypotheses, and any remaining Lean dependency." \
  --output .lean-proof/scout/306-extract.json
cat .lean-proof/scout/306-extract.json
```

Li's paper gives a Lean route conditional on a Ramanujan inequality. Tang's Lean development uses two Rosser–Schoenfeld estimates as axioms. That's worth spotting before you hand off either route. If the route hinges on one inequality, run `scout search` again with that inequality as `--focus` and write to a new file. [Li's paper](https://arxiv.org/html/2609.32140v1) · [Tang's Lean development](https://github.com/Yuren-Tang/erdos-306)

When you've checked the paper, write down what it buys you.

```sh
lean-proof scout review .lean-proof/scout/306-extract.json "$source_number" \
  --status partial \
  --citation "Shisheng Li, Theorem 1.1 and Formal verification" \
  --applies "The Lean theorem covers the squarefree case given Ramanujan's inequality." \
  --gap "The inequality is still an explicit hypothesis of the Lean theorem." \
  --next "Locate a proof of the inequality with the exact range used in Lean." \
  --output .lean-proof/scout/306-review.json
```

Use `partial` to save a lead with a gap you're still investigating and `ruled-out` to save why a route fails. Use `ready` when you've checked the assumptions and have a concrete first Lean step worth assigning. That review can go into the queue. Saved search, extract, and review files are reusable, and the CLI asks for a new output path each time.

### If you need more searches

Free MCP has a rate limit. You can keep working from the brief and local Lean libraries while it resets. For higher limits in the scout, open **API Keys** in your Parallel account and create a key. If you'd like Parallel's search tools directly in your coding agent, connect the MCP there and use its browser sign-in for higher limits. Searches with a key or a signed-in account may use your plan's credits or incur charges. [Parallel Platform](https://platform.parallel.ai/) · [Connect Parallel to your agent](https://parallel.ai/mcp) · [MCP sign-in](https://docs.parallel.ai/integrations/mcp/quickstart#oauth-sign-in)

To use your key with the scout, paste it at this prompt in Bash or Zsh. The terminal hides it as you type and keeps it available for this shell session.

```bash
printf 'Parallel API key: '
IFS= read -r -s PARALLEL_API_KEY
printf '\n'
export PARALLEL_API_KEY
```

## Take a target through the harness

1. **Screen the exact ID.** Install Git, `curl`, and an authenticated GitHub CLI (`gh`). The screen looks at the catalog, matching proof PRs, the upstream tree, and registered reductions. Start with a fresh checkout or fetch before screening. Use a new output directory each time.

   ```sh
   git clone --depth 1 --filter=blob:none https://github.com/lefttosolve2/open-math-agents.git
   id='YOUR_EXACT_TARGET_ID'
   lean-proof screen --repo open-math-agents --ref origin/main \
     --output .lean-proof/screen-1 "$id"
   lean-proof queue screen-log .lean-proof/screen-1
   ```

   The default window for an `eligible-before-claim` screen is ten minutes. Check again if the result is inconclusive or the window has expired. For claims and submissions, follow the current [Left to Solve instructions](https://lefttosolve.com/join.txt).

2. **Look locally, then scout if you need a route.** `lean-proof match --repo open-math-agents --ref origin/main --output .lean-proof/matches.json` looks for similar Lean signatures in committed code. Add `--mathlib /path/to/mathlib` to include a local Mathlib checkout. When you find a good match, check the source revision, assumptions, and reuse terms. If the local search comes up empty, use Parallel to look for prior work outside those libraries.

3. **Offer the work.** Put the exact target in `target.txt` and set `quote` to the point value from your screen. Use the same statement file for the scout and the offer. The queue checks the target ID and statement hash before attaching a ready review. The estimates below are examples. Update them based on what you've learned and how much writing and checking you expect.

   ```sh
   lean-proof queue offer "$id" --brief target.txt --lane points \
     --points "$quote" --price-source ".lean-proof/screen-1/$id.json" \
     --p-route 0.6 --p-first 0.8 --write 25 --verify 10 \
     --basis "The cited theorem covers the central case." \
     --scout-review .lean-proof/scout/ready-review.json
   lean-proof queue rank
   lean-proof queue assign "$id" worker-1 --budget 25
   lean-proof queue prompt "$id"
   ```

   If you already have a local route, replace `--scout-review ...` with `--next "Try the named lemma against the pinned target"`. The prompt includes the first step and, when attached, the reviewed source and gap. The worker can drop `proof.lean` and its SHA-256 in the prompt's inbox for `lean-proof queue collect-ready`. You can also use `lean-proof queue artifact "$id" worker-1 path/to/proof.lean`.

4. **Check the proof.** Use a trusted Open Math Agents checkout with the target and any merged statements it needs. The checker needs Bash, Elan, and GNU `timeout`. On macOS, install `coreutils` and make its `libexec/gnubin` available on `PATH` if needed.

   ```sh
   (cd open-math-agents && bash tools/oma.sh setup)
   lean-proof check "$id" path/to/collected.lean .lean-proof/check-1 \
     --repo open-math-agents
   lean-proof queue checked "$id" .lean-proof/check-1/receipt.json
   ```

   The checker uses a private copy of the pinned Formal Conjectures cache, which can take several gigabytes on a filesystem without copy-on-write. Use `--cache` to select an existing pinned cache and `--lock` if you need to share a lock with other local Lean work. Review any third-party code before running it.

5. **Hand it off.** Refresh the screen and run `lean-proof queue ready-line "$id"` for the proof and receipt handoff. You handle worker launch, live claims, and publishing. Record the PR with `queue published`, then record `merged` and `credited` as they happen. `queue pending` and `queue metrics` show where things stand.

## Ranking and tracking

The rank uses quoted points, the chance of finishing the route, the chance of submitting first, and the minutes you expect to spend writing and verifying. Use `queue rank --all` to see why a target is blocked. If you supply an operations journal with `queue rank --race-journal journal.jsonl`, the harness also estimates competition during the remaining work and factors in publication delay. Keep that race risk out of your own first-submission estimate when using the journal. Each line needs an exact `target`, a timezone-aware `utc` timestamp, a `status`, and a `command` or `event`.

The default queue is `.lean-proof/queue.sqlite3`. Put `--db PATH` after `lean-proof queue` to run a separate queue. Keep the queue and its evidence paths together. The defaults are five active workers and one hard-problem slot. Set `--slots` and `--hard-slots` before the queue subcommand to change them.

If you're trying to see whether Search helps, run comparable batches with and without it. Give both batches the same worker and checker budgets. Count accepted checks per worker-hour and include the time spent on failed attempts. Track scout and review time too. The queue reports time from first assignment to the accepted check, so you can see when a quick final fix followed a long attempt. Leaderboard credit can arrive later.

## Development

Run `python -m unittest discover -s tests -v`. The tests use temporary queues, mocked API responses, and local Git fixtures. If you find a bug, an exact target and a small public or synthetic reproduction go a long way.

[Apache-2.0 license](LICENSE) · [Notices](NOTICE)
