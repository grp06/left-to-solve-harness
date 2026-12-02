"""Estimate the chance a competing proof arrives during a lead's remaining work."""
from collections import defaultdict
from datetime import datetime
import json
import math
import statistics

PRIOR_MINUTES = 180
PRIOR_RATE = math.log(2) / 90
MAX_EXPOSURE_MINUTES = 120


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo is not None else 0
    except (AttributeError, TypeError, ValueError, OverflowError):
        return 0


def cohort(target):
    if ".R" in target and ".H" in target:
        return "step"
    return "sequence" if target.lower().startswith("oeis") else "other"


def outcomes(rows, now):
    active = {}
    exposure = defaultdict(lambda: [0, 0.0])
    preclaim = defaultdict(int)
    accepted = {}
    published = set()
    publication_delays = []

    def finish(target, at, lost=False):
        start = active.pop(target, None)
        if start is None or at < start:
            return
        minutes = (at - start) / 60
        group = exposure[cohort(target)]
        group[0] += int(lost and minutes <= MAX_EXPOSURE_MINUTES)
        group[1] += min(MAX_EXPOSURE_MINUTES, minutes)

    for row in rows:
        target = row.get("target")
        if not isinstance(target, str) or not (0 < (at := timestamp(row.get("utc"))) <= now):
            continue
        cmd, status, event = row.get("command"), row.get("status"), row.get("event")
        if cmd == "claim":
            if status == "claimed" and row.get("role") in {None, "lead"}:
                active.setdefault(target, at)
            elif status in {"exact-duplicate", "desk-refused", "catalog-ineligible", "catalog-missing"}:
                preclaim[status] += 1
        elif cmd == "check" and status == "accepted":
            accepted[target] = at
        elif cmd == "publish" and status == "submitted":
            published.add(target)
            if target in accepted and accepted[target] <= at:
                publication_delays.append((at - accepted[target]) / 60)
            finish(target, at)
        elif (cmd == "publish" or event == "active-screen") and status in {"exact-duplicate", "reduction-complete"}:
            finish(target, at, lost=True)
        elif (event in {"release", "beat", "deadline-release"} and status in {"released", "stopped"}):
            finish(target, at)
    for target in list(active):
        finish(target, now)

    return {
        "exposure": dict(exposure), "preclaim": dict(preclaim),
        "accepted": len(accepted), "published": len(published),
        "publish_minutes": max(0.5, min(10, statistics.median(publication_delays))) if publication_delays else 1.0,
    }


def observe(path, now):
    rows = []
    with path.open("rb") as stream:
        size = stream.seek(0, 2)
        stream.seek(max(0, size - 2_000_000))
        if size > 2_000_000:
            stream.readline()
        for line in stream:
            try:
                row = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if isinstance(row, dict):
                rows.append(row)
    return outcomes(rows, timestamp(now))


def survival(target, minutes, observations):
    exposure = observations["exposure"]
    losses, exposed = exposure.get(cohort(target), (0, 0.0))
    other_losses = sum(row[0] for row in exposure.values()) - losses
    other_minutes = sum(row[1] for row in exposure.values()) - exposed
    pooled = (other_losses + PRIOR_MINUTES * PRIOR_RATE) / (other_minutes + PRIOR_MINUTES)
    hazard = (losses + PRIOR_MINUTES * pooled) / (exposed + PRIOR_MINUTES)
    return math.exp(-hazard * max(0, minutes))
