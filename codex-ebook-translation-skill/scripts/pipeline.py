"""Release approved chapters to translation as their source preparation completes."""
import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
import threading
import time

from runtime import JobError, Runtime, digest, encode, file_digest, lock, read, write
from source_map import check_source_map
from translate import RepairJoin, packet_identity, packets, pin_neighborhood, translate_packet
from visual import adjudication_cases, current_decisions, expanded_page_types, identify, visual_packets


CHECKS = ("source", "notes", "terminology")


def check_files(witnesses):
    for item in witnesses:
        path = Path(item["path"])
        if not path.is_file() or file_digest(path) != item["sha256"]:
            raise JobError("witness_changed")


def approval_revision(path):
    if not path:
        return None
    try:
        stat = Path(path).stat()
    except FileNotFoundError:
        return None
    return stat.st_mtime_ns, stat.st_ino


def review_source_pages(source, runtime, directory, batch_size, share_pages):
    def review(jobs):
        with ThreadPoolExecutor(max_workers=min(len(jobs) or 1, 3)) as pool:
            list(pool.map(runtime.run, jobs))

    expanded = set()
    while True:
        cases = identify(source, expanded)
        decisions = current_decisions(runtime.directory, cases)
        review(visual_packets([item for item in cases if item["id"] not in decisions], directory,
                              batch_size, "full", "visual_full", share_pages))
        decisions = current_decisions(runtime.directory, cases)
        conflicts = adjudication_cases(cases, decisions)
        if conflicts:
            review(visual_packets(conflicts, directory, batch_size, "full", "visual_adjudication",
                                  adjudications={item["id"]: decisions[item["id"]]
                                                 for item in conflicts}))
            decisions = current_decisions(runtime.directory, cases)
        extra = expanded_page_types(cases, decisions) - expanded
        if not extra:
            return cases, decisions
        expanded.update(extra)


def plan_chapter(chapter, runtime, share_pages):
    """Prepare a trusted chapter descriptor and verify its current source proof."""
    if runtime.stop():
        raise JobError("paused")
    marker = chapter.get("approval_file")
    edition_sha = chapter.get("expected_edition_sha256")
    ready = marker is None or Path(marker).is_file()
    if marker and ready:
        path = Path(marker)
        prepared = read(path)
        # Keep the original descriptor's job identity and expected count pinned.
        if prepared.get("id") != chapter["id"]:
            raise JobError("approval_for_wrong_chapter")
        chapter = {**chapter, **prepared}
    check_files(chapter.get("witnesses", []))
    if path := chapter.get("positioned_witnesses"):
        source = read(Path(path))
        if edition_sha is not None and source.get("edition_sha256") != edition_sha:
            raise JobError("visual_witness_for_wrong_edition")
        related = runtime.directory / "source" / file_digest(Path(path))
        cases, reviews = review_source_pages(source, runtime, related, chapter.get("visual_batch", 3), share_pages)
        if any(reviews.get(item["id"], {}).get("status") != "verified" for item in cases):
            raise JobError("source_visual_hold")
        expected_receipts = chapter.get("approved_visual_receipts")
        if expected_receipts is None or any(
            reviews[item["id"]]["receipt_key"] != expected_receipts.get(item["id"]) for item in cases
        ):
            raise JobError("awaiting_visual_source_approval")
    if not ready:
        raise JobError("awaiting_chapter_approval")
    if chapter.get("source_holds") or any(chapter.get("approval", {}).get(key) is not True for key in CHECKS):
        raise JobError("source_or_terms_hold")
    return chapter


def run_pipeline(manifest, runtime, workers=3, budget=7200, optimized=False, share_pages=False,
                 serial_prep=False, prepare=plan_chapter, *, reuse_units=False):
    if workers < 1:
        raise ValueError("workers must be positive")
    edition = manifest["edition"]
    check_files([edition])
    if source_map := manifest.get("source_map"):
        check_source_map(edition, source_map)
    chapters = manifest["chapters"]
    identifiers = [chapter["id"] for chapter in chapters]
    if not chapters or len(set(identifiers)) != len(identifiers):
        raise ValueError("chapter manifest is empty or has repeated IDs")
    expected = {}
    seen = set()
    for chapter in chapters:
        roster = chapter.get("unit_ids")
        if roster is None:
            roster = [row["id"] for row in chapter.get("units", [])]
        if not roster or len(set(roster)) != len(roster) or seen.intersection(roster):
            raise ValueError(f"{chapter['id']}: missing or duplicate source IDs")
        expected[chapter["id"]] = roster
        seen.update(roster)
    if runtime.stop():
        existing = runtime.directory / "progress.json"
        if existing.is_file():
            return {**read(existing), "paused": True, "ready_for_volume_review": False}
        return {"paused": True, "total": len(seen), "accepted": 0, "drafted": 0,
                "ready_for_volume_review": False}

    delays = {}
    states = {uid: "preparing" for uid in identifiers}
    results = {}
    packet_checks = {}
    first_accepted = None
    clock_start = time.monotonic()
    mutex = threading.Lock()
    chapter_errors = {}
    in_progress = {}
    deferred = {}
    descriptors = {chapter["id"]: chapter for chapter in chapters}
    attempted_revisions = {}

    def publish():
        accepted_count = sum(row["accepted"] for row in packet_checks.values())
        data = {"total": len(seen), "drafted": sum(row["drafted"] for row in packet_checks.values()),
                "accepted": accepted_count, "model_holds": sum(row["held"] for row in packet_checks.values()),
                "chapters": states, "chapter_errors": chapter_errors, "preparation_seconds": delays,
                "first_accepted_seconds": first_accepted, "elapsed_seconds": time.monotonic() - clock_start,
                "ready_for_volume_review": accepted_count == len(seen) and all(s == "reviewed" for s in states.values())}
        write(runtime.directory / "progress.json", data)
        return data

    def stage(scope, counts):
        nonlocal first_accepted
        with mutex:
            previous = packet_checks.get(scope, {})
            if counts["accepted"] >= previous.get("accepted", 0):
                packet_checks[scope] = counts
            if counts["accepted"] and first_accepted is None:
                first_accepted = time.monotonic() - clock_start
            publish()

    def prepare_one(chapter):
        started = time.monotonic()
        attempted_revisions[chapter["id"]] = approval_revision(chapter.get("approval_file"))
        try:
            return prepare({**chapter, "expected_edition_sha256": edition["sha256"]}, runtime, share_pages)
        finally:
            with mutex:
                delays[chapter["id"]] = time.monotonic() - started

    def run_packet(batch, terms, repair):
        result = translate_packet(runtime, edition["sha256"], batch, terms, stage,
                                  stable=optimized, repair_join=repair, reuse_units=reuse_units)
        scope, _ = packet_identity(edition["sha256"], batch, terms, stable=optimized)
        stage(scope, {"drafted": result["drafted"], "accepted": len(result["accepted"]),
                      "held": len(result["holds"])})
        return result

    with lock(runtime.directory / ".queue.lock", nonblocking=True):
        publish()
        with ThreadPoolExecutor(max_workers=2) as source_pool, ThreadPoolExecutor(
                max_workers=workers if serial_prep else 2 * workers) as model_pool:
            preparing = {source_pool.submit(prepare_one, chapter): chapter["id"] for chapter in chapters}
            if serial_prep:
                wait(preparing)
            try:
                while preparing or in_progress:
                    complete, _ = wait([*preparing, *in_progress], timeout=.5 if deferred else None,
                                       return_when=FIRST_COMPLETED)
                    for future in complete:
                        if future in preparing:
                            uid = preparing.pop(future)
                            try:
                                plan = future.result()
                            except (OSError, ValueError, JobError) as error:
                                outcome = getattr(error, "outcome", str(error))
                                marker = descriptors[uid].get("approval_file")
                                if marker and outcome in {"awaiting_chapter_approval", "awaiting_visual_source_approval",
                                                          "source_visual_hold", "source_or_terms_hold"}:
                                    marker = Path(marker)
                                    deferred[uid] = (marker, attempted_revisions[uid])
                                with mutex:
                                    states[uid] = "held"
                                    chapter_errors[uid] = outcome
                                    publish()
                                continue
                            if [item["id"] for item in plan["units"]] != expected[uid]:
                                raise ValueError(f"{uid}: approval changed the frozen source roster")
                            terms = plan.get("terms", [])
                            units = pin_neighborhood(plan["units"]) if optimized or reuse_units else plan["units"]
                            attempts = list(packets(units, terms, budget))
                            repair = RepairJoin(runtime) if optimized else None
                            results[uid] = {}
                            with mutex:
                                states[uid] = "translating"
                                chapter_errors.pop(uid, None)
                                publish()
                            for batch in attempts:
                                job = model_pool.submit(run_packet, batch, terms, repair)
                                in_progress[job] = uid, len(attempts), batch[0]["id"]
                        else:
                            uid, total, packet_id = in_progress.pop(future)
                            try:
                                results[uid][packet_id] = future.result()
                            except JobError as error:
                                results[uid][packet_id] = None
                                with mutex:
                                    chapter_errors[uid] = error.outcome
                            if len(results[uid]) == total:
                                good = all(result and not result["holds"] for result in results[uid].values())
                                with mutex:
                                    states[uid] = "reviewed" if good else "held"
                                    publish()
                    for uid, (marker, stamp) in list(deferred.items()):
                        revision = approval_revision(marker)
                        if not runtime.stop() and revision is not None and revision != stamp:
                            del deferred[uid]
                            with mutex:
                                states[uid] = "preparing"
                            preparing[source_pool.submit(prepare_one, descriptors[uid])] = uid
            except BaseException:
                runtime.stop_event.set()
                raise
        accepted = {row["id"]: row for chapter in results.values()
                    for packet in chapter.values() if packet for row in packet["accepted"]}
        ordered = [accepted[unit] for roster in expected.values() for unit in roster if unit in accepted]
        write(runtime.directory / "accepted-units.json", ordered)
        progress = publish()
        if runtime.stop():
            progress["paused"] = True
            progress["ready_for_volume_review"] = False
            write(runtime.directory / "progress.json", progress)
        return progress


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("state", type=Path)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--budget", type=int, default=7200)
    parser.add_argument("--experimental-payloads", action="store_true")
    parser.add_argument("--reuse-reviewed-units", action="store_true")
    parser.add_argument("--experimental-share-pages", action="store_true")
    parser.add_argument("--serial-prep", action="store_true", help=argparse.SUPPRESS)
    options = parser.parse_args()
    progress = run_pipeline(read(options.manifest), Runtime(options.state), options.workers,
                            options.budget, options.experimental_payloads,
                            options.experimental_share_pages, options.serial_prep,
                            reuse_units=options.reuse_reviewed_units)
    print(encode(progress))
    if not progress["ready_for_volume_review"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
