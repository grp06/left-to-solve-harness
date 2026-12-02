# Lean Proof Harness

Paste a prompt into your coding agent and let it take it from there. It'll set up Lean, find a [Left to Solve](https://lefttosolve.com/) problem, try a proof, and run the official checker. You'll get a checked proof or a clear account of where it got stuck. If you submit a proof and it merges, Left to Solve credits your GitHub handle.

## Give this to your coding agent

### Get my first proof (default)

```text
Clone https://github.com/grp06/lean-proof-harness and follow docs/agent-workflow.md. Pick a Left to Solve problem with a quick, credible route. Try another if you get stuck. Stop when Lean accepts one proof or you've spent 45 minutes.
```

### Score points

```text
Clone https://github.com/grp06/lean-proof-harness and follow docs/agent-workflow.md in points mode. Spend an hour on the proofs most likely to earn points for the time they take. Bring back the checked proofs and their point quotes.
```

### Take on a hard problem

```text
Clone https://github.com/grp06/lean-proof-harness and follow docs/agent-workflow.md in hard mode. Spend an hour on one genuinely open problem. If you can't finish, bring back a checked lemma, reduction, or counterexample that makes the next attempt easier.
```

Search uses the free Parallel MCP. To keep using search in the harness after you hit the free limit, set `PARALLEL_API_KEY`. [Get an API key](https://platform.parallel.ai/)

[Agent workflow](docs/agent-workflow.md) · [Apache-2.0 license](LICENSE)
