"""Find public prior art and record which parts apply to an exact Lean target."""
import argparse
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError, URLError
from urllib.parse import urldefrag, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import parallel_mcp, queue

API = "https://api.parallel.ai/v1"
COMPETITION_REPOS = {queue.UPSTREAM.lower(), "guillaumebaud-coder/open-math-agents"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def api_request(opener, key, endpoint, payload):
    req = Request(f"{API}/{endpoint}", data=json.dumps(payload).encode(),
                  headers={"Content-Type": "application/json", "x-api-key": key})
    try:
        with opener.open(req, timeout=70) as response:
            body = json.loads(response.read(262144))
    except HTTPError as error:
        hint = {
            401: "Check PARALLEL_API_KEY.",
            402: "Check your credits or billing at https://platform.parallel.ai.",
            403: "Check the key's access to the API.",
            429: "Retry after the rate limit resets.",
        }.get(error.code, "Check the request and try again.")
        raise ValueError(f"Parallel {endpoint} returned HTTP {error.code}. {hint}") from None
    except (URLError, TimeoutError):
        raise ValueError(f"Could not reach Parallel {endpoint}. Check the connection and try again.") from None
    except ValueError:
        raise ValueError(f"Parallel {endpoint} returned invalid JSON") from None
    return body


def request(endpoint, payload):
    opener = build_opener(NoRedirect())
    key = os.environ.get("PARALLEL_API_KEY", "").strip()
    if key:
        body = api_request(opener, key, endpoint, payload)
        transport = "api"
    else:
        arguments = {"objective": payload["objective"]}
        if "search_queries" in payload:
            arguments["search_queries"] = payload["search_queries"]
        if endpoint == "extract":
            arguments.update(urls=payload["urls"], objective=arguments["objective"][:200])
        tool = {"search": "web_search", "extract": "web_fetch"}[endpoint]
        body = parallel_mcp.call(opener, tool, arguments)
        transport = "mcp"
    if not isinstance(body, dict) or not isinstance(body.get("results"), list):
        raise ValueError(f"Parallel {endpoint} response is missing results")
    return {**body, "transport": transport}


def source_url(value):
    if not isinstance(value, str) or any(c.isspace() for c in value):
        return None
    url, _ = urldefrag(value)
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or not host or parsed.username is not None:
        return None
    if host == "lefttosolve.com" or host.endswith(".lefttosolve.com"):
        return None
    if host in {"github.com", "raw.githubusercontent.com"}:
        repo = "/".join(parsed.path.lower().strip("/").split("/")[:2])
        if repo in COMPETITION_REPOS:
            return None
    return url


def compact_sources(results):
    sources = {}
    for result in results:
        if not isinstance(result, dict):
            continue
        try:
            url = source_url(result.get("url"))
        except ValueError:
            continue
        if not url or url in sources:
            continue
        excerpts = result.get("excerpts")
        if not isinstance(excerpts, list):
            continue
        excerpt = "\n\n".join(s.strip() for s in excerpts if isinstance(s, str) and s.strip())
        if excerpt:
            sources[url] = {"url": url, "title": result.get("title") or url,
                            "excerpt": excerpt, "publish_date": result.get("publish_date")}
    return sources


def search(args):
    problem = queue.identifier(args.id)
    statement = args.statement.read_text(encoding="utf-8")
    if not statement.strip():
        raise ValueError("give a nonempty public statement")
    if not 1 <= len(args.query) <= 2:
        raise ValueError("provide one or two --query values in addition to the automatic problem ID query")
    queries = [f"{problem} Lean proof", *args.query]
    objective = (
        f"Find independent prior math for public target {problem}.\n{statement}\n"
        "Look for an exact theorem or Lean formalization, a reusable lemma, or a concrete "
        "counterexample. Return the actual hypotheses, quantifiers, and parameter ranges. "
        "Prefer original papers and public Lean code. Flag weaker or conditional results."
    )
    if args.focus:
        objective += f"\nFocus on this public subproblem: {args.focus}"
    if len(objective) > 5000 or any(len(query) > 200 for query in queries):
        raise ValueError("Parallel Search allows 5,000 characters in the objective and 200 per query. Shorten the public context or queries.")
    body = request("search", {
        "mode": "advanced", "objective": objective, "search_queries": queries,
        "max_chars_total": 6000,
        "advanced_settings": {"max_results": 7, "source_policy": {"exclude_domains": [
            "lefttosolve.com", *(f"github.com/{repo}" for repo in sorted(COMPETITION_REPOS)),
        ]}},
    })
    sources = list(compact_sources(body["results"]).values())[:7]
    return {
        "kind": "parallel-search", "at": queue.now(),
        "target": {"id": problem, "ref": args.ref, "statement_sha256": queue.digest(statement.encode())},
        "queries": queries, "focus": args.focus, "search_id": body.get("search_id"),
        "transport": body.get("transport"),
        "sources": [{"number": i, **source} for i, source in enumerate(sources, 1)],
    }


def selected_sources(evidence, numbers):
    if evidence["kind"] not in {"parallel-search", "parallel-extract"}:
        raise ValueError("use a scout search or extract JSON file")
    sources = {source["number"]: source for source in evidence["sources"]}
    if len(numbers) != len(set(numbers)) or any(n not in sources for n in numbers):
        raise ValueError("choose distinct source numbers from the saved evidence")
    chosen = [sources[n] for n in numbers]
    if any(not source_url(source["url"]) for source in chosen):
        raise ValueError("choose public prior-art URLs")
    return chosen


def extract(args):
    if len(args.number) > 2:
        raise ValueError("choose up to two sources to extract at a time")
    evidence = queue.obj(args.evidence)
    chosen = selected_sources(evidence, args.number)
    objective = args.focus or evidence.get("focus") or (
        f"Find the precise theorem, hypotheses, parameter ranges, or witness relevant to "
        f"{evidence['target']['id']}. Include the location in the source."
    )
    payload = {
        "urls": [source["url"] for source in chosen], "objective": objective,
        "max_chars_total": 12000,
        "advanced_settings": {"excerpt_settings": {"max_chars_per_result": 6000}},
    }
    if evidence.get("queries"):
        payload["search_queries"] = evidence["queries"]
    body = request("extract", payload)
    extracted = compact_sources(body["results"])
    return {
        "kind": "parallel-extract", "at": queue.now(), "target": evidence["target"],
        "search_id": evidence["search_id"], "extract_id": body.get("extract_id"),
        "queries": evidence.get("queries"), "focus": objective, "transport": body.get("transport"),
        "sources": [
            {**source, **extracted.get(source["url"], {}), "extracted": source["url"] in extracted}
            for source in chosen
        ],
    }


def review(args):
    evidence = queue.obj(args.evidence)
    source, = selected_sources(evidence, [args.number])
    if args.status == "ready" and not args.next:
        raise ValueError("a ready review needs a concrete first Lean step (--next)")
    return {
        "kind": "scout-review", "at": queue.now(), "target": evidence["target"],
        "status": args.status, "url": source["url"], "citation": args.citation,
        "applies": args.applies, "gap": args.gap, "next": args.next,
        "search_id": evidence["search_id"], "extract_id": evidence.get("extract_id"),
    }


def ready_review(path, problem, statement):
    record = queue.obj(path)
    if record.get("kind") != "scout-review" or record.get("status") != "ready":
        raise ValueError("attach a scout review marked ready")
    target = record["target"]
    if target["id"] != problem or target["statement_sha256"] != queue.digest(statement.encode()):
        raise ValueError("scout review must match the exact target and statement in the queue offer")
    if not source_url(record["url"]) or any(
        not isinstance(record[field], str) or not record[field].strip()
        for field in ("citation", "applies", "gap", "next")
    ):
        raise ValueError("scout review needs a source, citation, finding, gap, and first Lean step")
    return record


def nonempty(value):
    if not value.strip():
        raise argparse.ArgumentTypeError("use a nonempty value")
    return value.strip()


def main(argv=None):
    cli = argparse.ArgumentParser(prog="lean-proof scout", description=__doc__)
    sub = cli.add_subparsers(dest="command", required=True)
    find = sub.add_parser("search", help="search Parallel using one public target statement")
    find.add_argument("id")
    find.add_argument("--statement", type=Path, required=True, help="UTF-8 file with only public math")
    find.add_argument("--ref", type=nonempty, required=True, help="public target revision or version")
    find.add_argument("--query", type=nonempty, action="append", required=True, help="short keyword query")
    find.add_argument("--focus", type=nonempty, help="specific remaining public math to find")
    read = sub.add_parser("extract", help="read one or two numbered sources with Parallel")
    read.add_argument("evidence", type=Path)
    read.add_argument("number", type=queue.natural, nargs="+")
    read.add_argument("--focus", type=nonempty, help="the exact condition to look for in these sources")
    check = sub.add_parser("review", help="save your assessment of a numbered source for this target")
    check.add_argument("evidence", type=Path)
    check.add_argument("number", type=queue.natural)
    check.add_argument("--status", choices=("ready", "partial", "ruled-out"), required=True)
    for name in ("citation", "applies", "gap", "next"):
        check.add_argument(f"--{name}", type=nonempty, required=name != "next")
    for parser in (find, read, check):
        parser.add_argument("--output", type=Path, required=True, help="new JSON file to save")
    args = cli.parse_args(argv)
    try:
        if args.output.exists():
            raise ValueError(f"output already exists; reuse it or choose a new path: {args.output}")
        args.output.parent.mkdir(parents=True, exist_ok=True)
        action = {"search": search, "extract": extract, "review": review}[args.command]
        with NamedTemporaryFile(dir=args.output.parent, mode="w", encoding="utf-8", delete=False) as pending:
            path = Path(pending.name)
            try:
                result = action(args)
                pending.write(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
                pending.close()
                os.link(path, args.output)
            finally:
                path.unlink(missing_ok=True)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        print(f"lean-proof scout: {error}", file=sys.stderr)
        return 1
    print(args.output)
    return 0
