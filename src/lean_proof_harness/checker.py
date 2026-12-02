"""Run the upstream Lean checker against a copied, pinned environment."""
import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from time import monotonic

from .queue import checked_verdict, file_digest, identifier, now

REQUIRED_TOOLS = ("check.sh", "lint.py", "oma_audit.lean")
OPTIONAL_TOOLS = ("oma_stage.lean", "proof_checkout.py")
DATA = ("catalog.json", "extra.json", "extra2.json", "extra3.json.gz", "placeholders.json")


def write_json(path, value):
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(value, indent=2) + "\n")
    pending.replace(path)


def create_checkout(source, root):
    (root / "tools").mkdir(parents=True)
    (root / "data").mkdir()
    for tool in REQUIRED_TOOLS + OPTIONAL_TOOLS:
        path = source / "tools" / tool
        if path.is_file() or tool in REQUIRED_TOOLS:
            shutil.copy2(path, root / "tools" / tool)
    for name in DATA:
        path = source / "data" / name
        if path.is_file() or name == "catalog.json":
            shutil.copy2(path, root / "data" / name)
    for folder in ("reductions", "statements"):
        entries = source / folder
        if entries.is_dir():
            target = root / folder
            target.mkdir()
            for entry in entries.glob("*.lean"):
                shutil.copy2(entry, target / entry.name)


def clone_cache(source, target):
    if sys.platform == "darwin" and source.stat().st_dev == target.parent.stat().st_dev:
        if subprocess.run(["/bin/cp", "-cRpP", str(source), str(target)],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
            return
        if target.exists():
            shutil.rmtree(target)
    shutil.copytree(source, target, symlinks=True)


@contextmanager
def lean_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def submission_path(problem, kind):
    identifier(problem)
    if kind == "reduction" and not re.search(r"\.R[1-9][0-9]?$", problem):
        raise ValueError("reduction IDs must end with .R1 through .R99")
    folder = "reductions" if kind == "reduction" else "proofs"
    return Path(folder) / f"{problem}.lean"


def run_check(args):
    relative = submission_path(args.id, args.kind)
    result = args.result.expanduser().resolve()
    source = args.proof.expanduser().resolve(strict=True)
    repo = args.repo.expanduser().resolve(strict=True)
    cache_source = args.cache or repo / ".oma" / "formal-conjectures"
    cache_source = cache_source.expanduser().resolve(strict=True)
    # Never put a working copy of the cache inside the source it will copy.
    if result.is_relative_to(cache_source):
        raise ValueError("use a result directory outside the Formal Conjectures cache")
    lock = (args.lock or cache_source.parent / "lean.lock").expanduser().resolve()

    result.mkdir(mode=0o700, parents=True, exist_ok=False)
    proof = result / relative
    proof.parent.mkdir()
    shutil.copy2(source, proof)
    request = {"id": args.id, "kind": args.kind, "sha256": file_digest(proof),
               "repo": str(repo), "cache": str(cache_source), "queued_at": now()}
    write_json(result / "request.json", request)

    print(f"Waiting for the Lean lock. Evidence directory: {result}", flush=True)
    enqueued = monotonic()
    with lean_lock(lock), (result / "checker.log").open("w") as log:
        entered = monotonic()
        timing = {"lock_wait_seconds": round(entered - enqueued, 3)}
        verdict = result / "verdict.json"
        scratch = result / "snapshot"
        code = 2
        details = None
        try:
            scratch.mkdir()
            root = scratch / "checker"
            cache = scratch / "formal-conjectures"
            create_checkout(repo, root)
            (root / relative).parent.mkdir(exist_ok=True)
            shutil.copy2(proof, root / relative)
            if file_digest(root / relative) != request["sha256"]:
                raise ValueError("candidate changed while waiting for the Lean lock")
            wanted = json.loads((root / "data" / "catalog.json").read_text())["meta"]["upstreamCommit"]
            actual = subprocess.check_output(
                ["git", "-C", str(cache_source), "rev-parse", "HEAD"], text=True).strip()
            if actual != wanted:
                raise ValueError(f"Formal Conjectures cache is at {actual}, expected {wanted}")
            timing["formal_conjectures_commit"] = actual

            toolchain = (cache_source / "lean-toolchain").read_text().strip()
            elan_home = Path(os.environ.get("ELAN_HOME", Path.home() / ".elan")).expanduser().resolve()
            installed = elan_home / "toolchains" / toolchain.replace("/", "--").replace(":", "---") / "bin"
            if not all((installed / binary).is_file() for binary in ("lean", "lake")):
                raise ValueError(f"install the pinned toolchain with elan: {toolchain}")
            timing["lean_toolchain"] = toolchain
            clone_cache(cache_source, cache)
            environment = {key: value for key, value in os.environ.items()
                           if key not in {"OMA_FC_TEMPLATE", "OMA_FC_SHARED_SOURCES",
                                          "OMA_CHECK_GIT_SOURCE", "LEAN_PATH", "LEAN_SRC_PATH",
                                          "PARALLEL_API_KEY"}}
            environment.update(OMA_FC=str(cache), ELAN_TOOLCHAIN=toolchain)
            environment["PATH"] = os.pathsep.join((str(installed), str(elan_home / "bin"), os.defpath
                                                  if "PATH" not in environment else environment["PATH"]))
            timing["snapshot_seconds"] = round(monotonic() - entered, 3)
            started = monotonic()
            timing["started_at"] = now()
            code = subprocess.run(
                ["bash", "tools/check.sh", str(relative), str(verdict)], cwd=root, env=environment,
                stdout=log, stderr=subprocess.STDOUT, check=False,
            ).returncode
            timing["finished_at"] = now()
            timing["checker_seconds"] = round(monotonic() - started, 3)
            if verdict.is_file():
                details = checked_verdict(verdict, args.id, args.kind)
                timing.update(verdict_path=str(verdict), verdict_sha256=file_digest(verdict))
                if (code == 0) != (details["verdict"] == "accepted"):
                    raise ValueError("checker exit status disagrees with its verdict")
            else:
                raise ValueError("checker produced no exact verdict")
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            print(error, file=log)
            print(f"lean-proof check: {error}. See {result / 'checker.log'}.", file=sys.stderr)
            code, details = 2, None
        finally:
            try:
                if scratch.exists():
                    shutil.rmtree(scratch)
            finally:
                write_json(result / "receipt.json", {
                    "id": args.id, "kind": args.kind, "proof": str(proof), "sha256": request["sha256"],
                    "queued_at": request["queued_at"], "exit_code": code, **timing,
                })

    if details:
        print(f"{details['verdict']}: {details['reason']}")
    print(f"Receipt: {result / 'receipt.json'}")
    return code if code >= 0 else 2


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(prog="lean-proof check", description=__doc__)
    parser.add_argument("id")
    parser.add_argument("proof", type=Path)
    parser.add_argument("result", type=Path, help="new evidence directory")
    parser.add_argument("--kind", choices=("proof", "reduction"), default="proof")
    parser.add_argument("--repo", type=Path, required=True, help="trusted Open Math Agents checkout")
    parser.add_argument("--cache", type=Path, help="pinned Formal Conjectures checkout, defaults to REPO/.oma/formal-conjectures")
    parser.add_argument("--lock", type=Path, help="shared flock file, defaults to lean.lock next to the cache")
    try:
        return run_check(parser.parse_args(argv))
    except (OSError, ValueError) as error:
        print(f"lean-proof check: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
