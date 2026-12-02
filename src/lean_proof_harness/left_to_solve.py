#!/usr/bin/env python3
"""Save public evidence for shortlisting an exact Left to Solve proof target."""

import argparse
from functools import cache
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import quote

from .proof_matches import git, revision
from .queue import UPSTREAM, identifier, now


SITE = "https://lefttosolve.com"
PR_LIMIT = 100
STEP_SUFFIX = re.compile(r"(?:\.R\d{1,2}\.H[1-4])+$")
REGISTRATION = re.compile(r"https://github\.com/(?:lefttosolve2|GuillaumeBAUD-coder)/open-math-agents/pull/[1-9]\d*", re.I)
READ_ERRORS = (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError)


def github(*args):
    return subprocess.run(
        ["gh", *args], capture_output=True, text=True, timeout=25, check=True
    ).stdout


def lean_files(repo, commit, path):
    listing = git(repo, "ls-tree", "-rz", "--full-tree", commit, "--", path).decode()
    files = {}
    for entry in listing.split("\0"):
        if not entry:
            continue
        metadata, filename = entry.split("\t", 1)
        mode, kind, sha = metadata.split()
        if kind == "blob" and mode in {"100644", "100755"} and filename.endswith(".lean"):
            files[filename] = sha
    return files


def main_tree(repo, ref):
    # The committed tree is coherent across a whole batch and avoids downloading
    # a recursive GitHub tree that can be truncated on large repositories.
    commit = revision(repo, ref)
    tree = git(repo, "rev-parse", f"{commit}^{{tree}}").decode().strip()
    return commit, tree, lean_files(repo, commit, "reductions")


def exact_pull_requests(problem_id, path):
    search = json.loads(github(
        "api", "-X", "GET", "search/issues",
        "-f", f'q=repo:{UPSTREAM} is:pr base:main "{problem_id}"',
        "-F", f"per_page={PR_LIMIT}",
    ))
    items = search["items"]
    complete = search["incomplete_results"] is False and search["total_count"] == len(items)
    exact, unavailable = [], []
    for item in items:
        state = "OPEN" if item["state"] == "open" else (
            "MERGED" if item["pull_request"].get("merged_at") else None)
        if state is None:
            continue
        number = item["number"]
        endpoint = f"repos/{UPSTREAM}/pulls/{number}/files?per_page=100"
        try:
            pages = json.loads(github("api", "--paginate", "--slurp", endpoint))
            changed = [entry for page in pages for entry in page]
            if any(entry["filename"] == path and entry["status"] != "removed" for entry in changed):
                exact.append({"number": number, "state": state})
            # GitHub caps this endpoint at 3,000 files.
            complete = complete and len(changed) < 3000
        except READ_ERRORS:
            complete = False
            unavailable.append(number)
    return exact, len(items), complete, unavailable


@cache
def catalog(problem_id):
    url = f"{SITE}/api/problems/{quote(problem_id, safe='')}"
    target = {"url": url}
    try:
        response = subprocess.run(
            ["curl", "-sSL", "--max-time", "15", "-w", "\n%{http_code}", url],
            capture_output=True, text=True, timeout=20, check=True,
        )
        body, _, status = response.stdout.rpartition("\n")
        target["http"] = int(status)
        if target["http"] == 200:
            problem = json.loads(body)
            if not isinstance(problem, dict) or problem.get("id") != problem_id:
                raise ValueError("The catalog did not return the exact problem.")
            target["problem"] = problem
    except READ_ERRORS as error:
        target["site_error"] = str(error)
    return target


def strip_comments(source):
    """Ignore Lean line comments and nested block comments, as the checker does."""
    out = []
    depth = 0
    index = 0
    while index < len(source):
        if depth == 0 and source.startswith("--", index):
            end = source.find("\n", index)
            index = len(source) if end == -1 else end
        elif source.startswith("/-", index):
            depth += 1
            index += 2
        elif depth and source.startswith("-/", index):
            depth -= 1
            index += 2
        else:
            if not depth:
                out.append(source[index])
            index += 1
    if depth:
        raise ValueError("unclosed Lean comment")
    return "".join(out)


def branch_files(problem_id, files):
    prefix = f"reductions/{problem_id}.R"
    return {path[len("reductions/"):-len(".lean")]: sha for path, sha in files.items()
            if path.startswith(prefix) and re.fullmatch(r"\d{1,2}\.lean", path[len(prefix):])}


def proof_status(source, reduction_id, number):
    namespace = re.escape("OMA.R_" + re.sub(r"[^A-Za-z0-9]", "_", reduction_id))
    target = rf"{namespace}\.H{number}"
    code = strip_comments(source)
    declarations = re.findall(r"\btheorem\s+OMA\.(solution|disproof)\b", code)
    if declarations == ["solution"] and re.search(
        rf"\btheorem\s+OMA\.solution\s*:\s*{target}\s*:=", code
    ):
        return "proved"
    if declarations == ["disproof"] and re.search(
        rf"\btheorem\s+OMA\.disproof\s*:\s*¬\s*(?:\(\s*{target}\s*\)|{target})\s*:=", code
    ):
        return "disproved"
    return "unknown"


def reduction_status(problem_id, steps, files, read_blob, *, proof_lookup=None):
    proof_lookup = proof_lookup or files.get
    registered = {}
    for step in steps if isinstance(steps, list) else ():
        if not isinstance(step, dict) or not isinstance(step.get("parent"), str):
            continue
        parent, reduction, number = step["parent"], step.get("reduction"), step.get("k")
        pr = step.get("reduction_pr")
        if (isinstance(reduction, str) and re.fullmatch(re.escape(parent) + r"\.R\d{1,2}", reduction)
                and type(number) is int and 1 <= number <= 4 and step.get("id") == f"{reduction}.H{number}"
                and isinstance(pr, str) and REGISTRATION.fullmatch(pr)):
            registered.setdefault(parent, {}).setdefault(reduction, {})[number] = pr

    def descend(target):
        merged = branch_files(target, files)
        registry = registered.get(target, {})
        branches = []
        for rid in sorted(merged.keys() | registry.keys()):
            sha, registration = merged.get(rid), registry.get(rid, {})
            branch = {"id": rid, "sha": sha, "status": "unknown"}
            branches.append(branch)
            if not sha or not registration:
                branch["reason"] = "Merged reduction file or catalog registration is missing."
                continue
            try:
                source = strip_comments(read_blob(sha))
                numbers = sorted(int(n) for n in re.findall(r"^\s*def\s+H([1-9])\s*:\s*Prop\s*:=", source, re.M))
                if not (2 <= len(numbers) <= 4 and numbers == list(range(1, len(numbers) + 1))
                        and numbers == sorted(registration) and len(set(registration.values())) == 1):
                    raise ValueError("Registered hypotheses differ from the merged reduction.")
                branch["registration"] = next(iter(registration.values()))
            except READ_ERRORS as error:
                branch["reason"] = str(error)
                continue
            hypotheses = []
            for number in numbers:
                step = f"{rid}.H{number}"
                try:
                    step_sha = proof_lookup(f"proofs/{step}.lean")
                except READ_ERRORS as error:
                    hypotheses.append({"id": step, "status": "unknown", "reason": str(error)})
                    continue
                evidence = {"id": step, "sha": step_sha}
                if step_sha:
                    try:
                        evidence["status"] = proof_status(read_blob(step_sha), rid, number)
                    except READ_ERRORS as error:
                        evidence.update(status="unknown", reason=str(error))
                else:
                    nested = descend(step)
                    evidence["status"] = {"complete": "proved", "unknown": "unknown"}.get(nested["status"], "missing")
                    if nested["branches"]:
                        evidence["reduction_status"] = nested
                hypotheses.append(evidence)
            states = {hypothesis["status"] for hypothesis in hypotheses}
            branch["hypotheses"] = hypotheses
            if "disproved" in states:
                branch["status"] = "refuted"
            elif "missing" in states:
                branch["status"] = "partial"
            elif "unknown" in states:
                branch["status"] = "unknown"
            else:
                branch["status"] = "complete"
        statuses = {branch["status"] for branch in branches}
        status = next((s for s in ("complete", "unknown", "partial", "refuted") if s in statuses), "none")
        if status == "none" and target == problem_id and not isinstance(steps, list):
            status = "unknown"
        return {"status": status, "branches": branches}

    return descend(problem_id)


def observe(problem_id, tree_sha, files, *, read_blob, proof_lookup=None, commit=None):
    lookup = proof_lookup or files.get
    target = {"id": problem_id, **catalog(problem_id)}
    path = f"proofs/{problem_id}.lean"
    exact_prs = []
    try:
        exact_prs, count, complete, unavailable = exact_pull_requests(problem_id, path)
        target.update(exact_prs=exact_prs, pr_results=count, pr_complete=complete)
        if unavailable:
            target["pr_files_unavailable"] = unavailable
    except READ_ERRORS as error:
        target["pr_error"] = str(error)

    reductions = {"status": "unknown", "branches": []}
    target["main_tree_sha"] = tree_sha
    if commit:
        target["main_commit_sha"] = commit
    try:
        exact = lookup(path)
        if exact:
            target["main_sha"] = exact
        else:
            target["main_http"] = 404
    except READ_ERRORS as error:
        target["main_error"] = str(error)
    root = STEP_SUFFIX.sub("", problem_id)
    if root != problem_id and not branch_files(problem_id, files):
        reductions["status"] = "none"
    else:
        registry = target if root == problem_id else catalog(root)
        reductions = reduction_status(problem_id, registry.get("problem", {}).get("steps"), files,
                                      read_blob, proof_lookup=lookup)
        reductions["catalog"] = registry["url"]

    problem = target.get("problem", {})
    if exact_prs or target.get("main_sha"):
        gate = "exact-duplicate"
    elif reductions["status"] == "complete":
        gate = "reduction-complete"
    elif target.get("http") == 404:
        gate = "catalog-missing"
    elif problem.get("kind") == "unformalized" or problem.get("solution") or problem.get("solved") is True:
        gate = "catalog-ineligible"
    elif reductions["status"] == "unknown":
        gate = "reduction-unknown"
    elif (type(problem.get("points")) is int and problem["points"] > 0
          and target.get("main_http") == 404 and target.get("pr_complete") is True):
        gate = "eligible-before-claim"
    else:
        gate = "unknown"
    target.update(observed_at=now(), gate=gate, reduction_status=reductions)
    return target


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(prog="lean-proof screen", description=__doc__)
    parser.add_argument("--repo", type=Path, required=True, help="local Open Math Agents Git checkout")
    parser.add_argument("--ref", default="HEAD", help="ref to screen for merged proofs; refresh it before screening")
    parser.add_argument("--output", type=Path, required=True, help="new evidence directory")
    parser.add_argument("ids", nargs="+")
    args = parser.parse_args(argv)
    try:
        for problem_id in args.ids:
            identifier(problem_id)
        commit, tree_sha, files = main_tree(args.repo, args.ref)
        args.output.mkdir(parents=True, exist_ok=False)
    except READ_ERRORS as error:
        parser.error(str(error))

    @cache
    def read_blob(sha):
        return git(args.repo, "cat-file", "blob", sha).decode()

    @cache
    def lookup(path):
        return lean_files(args.repo, commit, path).get(path)

    for index, problem_id in enumerate(dict.fromkeys(args.ids)):
        if index:
            time.sleep(3)
        try:
            snapshot = observe(problem_id, tree_sha, files, read_blob=read_blob, proof_lookup=lookup, commit=commit)
        except READ_ERRORS as error:
            snapshot = {"id": problem_id, "gate": "unknown", "observed_at": now(), "error": str(error)}
        path = args.output / f"{problem_id}.json"
        pending = path.with_suffix(".tmp")
        pending.write_text(json.dumps(snapshot, indent=2) + "\n")
        pending.replace(path)
        print(json.dumps({k: snapshot[k] for k in ("id", "gate", "observed_at")}
                         | {"evidence": str(path.resolve()), "exact_prs": snapshot.get("exact_prs", []),
                            "reduction_status": snapshot.get("reduction_status", {}).get("status")}),
              flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
