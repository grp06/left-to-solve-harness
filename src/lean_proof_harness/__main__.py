"""Command-line entry point for the harness."""
import argparse
import sys

from . import checker, left_to_solve, proof_matches, queue, scout


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(
        prog="lean-proof", description="Coordinate and verify Lean proofs.")
    parser.add_argument("tool", choices=("queue", "check", "screen", "match", "scout"),
                        help="coordinate proofs, screen and check targets, or look for prior work")
    if not args or args[0] in {"-h", "--help"}:
        parser.print_help()
        return 0
    tool = parser.parse_args(args[:1]).tool
    tools = {"queue": queue.main, "check": checker.main,
             "screen": left_to_solve.main, "match": proof_matches.main, "scout": scout.main}
    return tools[tool](args[1:])


if __name__ == "__main__":
    raise SystemExit(main())
