"""Index textual Lean signatures for source review. No match certifies a proof."""
import argparse
from collections import defaultdict
import fcntl
import json
import os
import re
import sys
import subprocess
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote

from .queue import REPO, EXACT

UPSTREAM_URL = f"{REPO}/blob"
MATHLIB_URL = "https://github.com/leanprover-community/mathlib4/blob"
SHA = re.compile(r"[a-f0-9]{40}\Z")
DECL = re.compile(
    r"^(?:@\[[^\n]*\]\s+)?(?:private |protected |local |noncomputable )*"
    r"(theorem|lemma|def)\s+([\w'.]+)\b", re.M,
)
COMMAND = re.compile(r"^\S", re.M)
SPECIAL = re.compile(r'"(?:\\.|[^"\\])*"|--[^\n]*|/-|-/')
TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|[\w\']+|[^\s\w]')
MAX_BLOB = 512 * 1024
MAX_PAIRS = 1200


def git(repo, *args, **kwargs):
    return subprocess.check_output(
        ["git", "-C", str(repo), *args], stderr=subprocess.DEVNULL, timeout=18, **kwargs
    )


def revision(repo, ref):
    value = git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode().strip()
    if not SHA.fullmatch(value):
        raise ValueError("Unexpected Git revision")
    return value


def listing(repo, ref, *roots):
    entries = {}
    for line in git(repo, "ls-tree", "-rlz", ref, "--", *roots).decode().split("\0"):
        metadata, _, path = line.partition("\t")
        if not path.endswith(".lean"):
            continue
        _, kind, blob, size = metadata.split()
        if kind == "blob" and int(size) <= MAX_BLOB:
            entries[path] = (blob, int(size))
    return entries


def read_blobs(repo, entries):
    paths = list(entries)
    # Bounded batches even when individual merged proofs are large.
    for start in range(0, len(paths), 64):
        names = paths[start:start + 64]
        raw = git(repo, "cat-file", "--batch",
                  input="".join(entries[name][0] + "\n" for name in names).encode())
        pos = 0
        for name in names:
            end = raw.index(b"\n", pos)
            blob, kind, size = raw[pos:end].decode().split()
            if kind != "blob" or (blob, int(size)) != entries[name]:
                raise ValueError("Git returned different source bytes")
            pos = end + 1 + int(size)
            yield name, raw[end + 1:pos].decode(errors="replace")
            pos += 1


def strip_comments(text):
    parts = []
    end = 0
    depth = 0
    for match in SPECIAL.finditer(text):
        value = match[0]
        if not depth:
            parts.append(text[end:match.start()])
            if value == "/-":
                depth = 1
                parts.append(" ")
            elif not value.startswith("--"):
                parts.append(value)
        else:
            parts.append("\n" * text.count("\n", end, match.start()))
            if value == "/-":
                depth += 1
            elif value == "-/":
                depth -= 1
            else:
                # Comment markers inside apparent strings/comments still nest in Lean.
                depth += value.count("/-") - value.count("-/")
                parts.append("\n" * value.count("\n"))
                if depth <= 0:
                    # Ambiguous boundary. Skip this file rather than index the remainder.
                    return ""
        end = match.end()
    return "".join(parts) + text[end:] if depth == 0 else ""


def declarations(text):
    clean = strip_comments(text)
    for match in DECL.finditer(clean):
        end = COMMAND.search(clean, match.end())
        header = clean[match.end():min(end.start() if end else len(clean), match.end() + 8000)]
        kind, name = match.groups()
        if kind == "def":
            if not re.fullmatch(r"H[1-9][0-9]*", name):
                continue
            tokens = TOKEN.findall(header)
            if tokens[:4] != [":", "Prop", ":", "="]:
                continue
            body = tokens[4:]
        else:
            # Explicit binders are kept. Callee names and local definitions are never erased.
            depth = 0
            colon = None
            body = []
            tokens = []
            for item in TOKEN.finditer(header):
                token = item[0]
                if token == ":" and depth == 0:
                    if colon is None:
                        colon = len(tokens)
                    elif header[item.end():item.end() + 1] == "=":
                        body = tokens[colon + 1:]
                        if colon:
                            body = ["∀", *tokens[:colon], ",", *body]
                        break
                tokens.append(token)
                if len(tokens) > 400:
                    break
                depth += (token in "([{") - (token in ")]}") if len(token) == 1 else 0
        if 7 <= len(body) <= 400:
            yield name, tuple(body), clean.count("\n", 0, match.start()) + 1


def projections(signature):
    if "∧" not in signature:
        return ()
    depth = 0
    joins = []
    for index, token in enumerate(signature):
        depth += (token in "([{") - (token in ")]}") if len(token) == 1 else 0
        if depth == 0:
            if token in {"∀", "∃", "→", "↔", "∨", "if", "let"}:
                return ()
            if token == "∧":
                joins.append(index)
    if len(joins) == 1:
        split = joins[0]
        return signature[:split], signature[split + 1:]
    return ()


def scan(repo, ref, mathlib, *, include_solved=False):
    start = time.monotonic()
    oma_rev = revision(repo, ref)
    math_rev = revision(mathlib, "HEAD") if mathlib else None
    oma = listing(repo, oma_rev, "statements", "reductions", "proofs")
    targets = defaultdict(list)
    proved = {Path(path).stem for path in oma if path.startswith("proofs/")}
    candidates = {}
    for path, source in read_blobs(repo, {p: b for p, b in oma.items() if not p.startswith("proofs/")}):
        is_step = path.startswith("reductions/")
        for decl, key, _ in declarations(source):
            if (is_step and not decl.startswith("H")) or (not is_step and decl != "main"):
                continue
            target = Path(path).stem + (f".{decl}" if is_step else "")
            if not EXACT.fullmatch(target) or (not include_solved and target in proved):
                continue
            targets[key].append((target, path))

    for donor_repo, rev, files, base, kind in (
        (repo, oma_rev, {p: b for p, b in oma.items() if p.startswith("proofs/")}, UPSTREAM_URL, "merged-proof"),
        (mathlib, math_rev, listing(mathlib, math_rev, "Mathlib") if math_rev else {}, MATHLIB_URL, "mathlib"),
    ):
        for path, source in read_blobs(donor_repo, files):
            for decl, key, line in declarations(source):
                for mode, signature in [("textual", key), *[("conjunction-projection", p) for p in projections(key)]]:
                    # Common signatures are cheap to match and expensive to review.
                    group = targets.get(signature, [])
                    if len(group) > 8:
                        continue
                    for target, target_file in group:
                        if path == f"proofs/{target}.lean":
                            continue
                        previous = candidates.get(target, [])
                        if len(previous) >= 3 or len(candidates) >= MAX_PAIRS and not previous:
                            continue
                        candidates.setdefault(target, []).append({
                            "id": target, "target_path": target_file, "target_blob": oma[target_file][0],
                            "donor_path": path, "donor_blob": files[path][0], "donor_revision": rev,
                            "donor_kind": kind, "declaration": decl, "match": mode,
                            "donor_url": f"{base}/{rev}/{quote(path)}#L{line}",
                        })
    return {
        "revision": oma_rev, "mathlib_revision": math_rev,
        "checked": time.time(), "seconds": round(time.monotonic() - start, 2),
        "targets": sum(map(len, targets.values())), "candidates": candidates,
    }


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(prog="lean-proof match", description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--ref", default="HEAD")
    parser.add_argument("--mathlib", type=Path, help="optional Mathlib Git checkout")
    parser.add_argument("--include-solved", action="store_true", help="include already-proved targets")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.with_name(args.output.name + ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = scan(args.repo, args.ref, args.mathlib, include_solved=args.include_solved)
            with NamedTemporaryFile(dir=args.output.parent, mode="w", delete=False) as pending:
                temporary = Path(pending.name)
                try:
                    json.dump(result, pending, indent=2)
                    pending.write("\n")
                    pending.close()
                    temporary.replace(args.output)
                finally:
                    temporary.unlink(missing_ok=True)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"lean-proof match: {error}", file=sys.stderr)
        return 1
    print(f"Scanned {result['targets']} targets. {len(result['candidates'])} have review leads.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
