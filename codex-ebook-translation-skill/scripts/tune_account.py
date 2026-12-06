"""Measure equal live workloads at increasing, shared account limits."""
import argparse
from pathlib import Path
import time

from runtime import AccountQueue, JobError, Runtime, account_directory, credits, encode, read, records, write


def measure(directory, jobs, wall, cap):
    events = [row for row in records(directory / "usage.jsonl") if row["event"] == "finished"]
    usage = [credits(row.get("model"), row["usage"]) for row in events]
    times = []
    for row in events:
        if row.get("timestamp") is not None and row.get("elapsed_seconds"):
            start = row["timestamp"]
            times.extend([(start, 1), (start + row["elapsed_seconds"], -1)])
    inflight, full = 0, 0
    for _, delta in sorted(times):
        inflight += delta
        if delta == 1 and inflight == cap:
            full += 1
    completed = sum(receipt is not None for _, receipt, _ in jobs)
    cache_buckets = {}
    for row, cost in zip(events, usage):
        cached = row["usage"].get("cached_input_tokens")
        kind = "unknown" if cached is None else "warm" if cached else "cold"
        bucket = cache_buckets.setdefault(kind, {"calls": 0, "known_credits": 0.0, "worker_seconds": 0.0})
        bucket["calls"] += 1
        bucket["known_credits"] += cost or 0
        bucket["worker_seconds"] += row.get("elapsed_seconds") or 0
    return {"limit": cap, "completed": completed, "scheduled": len(jobs),
            "wall_seconds": wall, "jobs_per_minute": 60 * completed / max(wall, .001),
            "credits_per_completed": sum(usage) / completed if completed and None not in usage else None,
            "limited": sum(row["outcome"] in {"quota", "rate_limited"} for row in events),
            "attempts": len(events), "full_refills": full, "warm_calls": sum(
                (row["usage"].get("cached_input_tokens") or 0) > 0 for row in events),
            "fresh": len(events) >= len(jobs), "cache_buckets": cache_buckets}


def permitted(previous, current):
    cost = current["credits_per_completed"]
    old_cost = previous["credits_per_completed"]
    return (current["completed"] == current["scheduled"] and current["fresh"]
            and current["full_refills"] >= 2 and previous["full_refills"] >= 2
            and current["limited"] <= previous["limited"] == 0
            and cost is not None and old_cost is not None and cost <= old_cost
            and current["jobs_per_minute"] >= previous["jobs_per_minute"] * 1.10)


def calibrate(jobs, state, account, runtime_factory=Runtime, highest=6):
    if not 3 <= highest <= 6 or len(jobs) < 2 * highest or len({job["scope"] for job in jobs}) != len(jobs):
        raise ValueError("use at least two fresh waves of distinct, identical across-arm jobs")
    rows = []
    recommended = 3
    for cap in range(3, highest + 1):
        directory = state / f"workers-{cap}"
        if (directory / "usage.jsonl").exists():
            raise ValueError("use a new state directory for a fresh timing comparison")
        account.configure(cap)
        runtime = runtime_factory(directory, account=account)
        started = time.monotonic()
        returned = runtime.map(jobs, runtime.run, cap)
        data = measure(directory, returned, time.monotonic() - started, cap)
        data["eligible"] = permitted(rows[-1], data) if rows else None
        rows.append(data)
        if data["eligible"]:
            recommended = cap
        write(state / "calibration.json", {"observed": rows, "recommended": recommended})
        if (cap > 3 and not data["eligible"]) or data["limited"] or data["completed"] < len(jobs):
            break
    try:
        # Production adoption is a separate decision after end-to-end gates.
        account.configure(3)
    except JobError:
        pass
    return {"observed": rows, "recommended": recommended}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("jobs", type=Path)
    parser.add_argument("state", type=Path)
    parser.add_argument("--highest", default=6, type=int)
    args = parser.parse_args()
    print(encode(calibrate(read(args.jobs), args.state, AccountQueue(account_directory()), highest=args.highest)))
