"""Run a blinded paired pilot on frozen translation units or visual regions."""
import argparse
from collections import Counter
import math
from pathlib import Path
import re
import time

from runtime import Runtime, digest, encode, lock, object_schema, read, report, write
from terminology import matches, normalized
from translate import (DRAFT_INSTRUCTIONS, DRAFT_SCHEMA, STR, array, exact_candidates, structure_check,
                       term_rows, worker_unit)
from visual import PROMPT, exact_candidate, risk_page, visual_groups, visual_job


JUDGMENT = object_schema({"judgments": array(object_schema(
    {"id": STR, "material_a": {"type": "boolean"}, "material_b": {"type": "boolean"},
     "preference": {"type": "string", "enum": ["A", "B", "tie"]}, "finding": STR}))})


def legacy_lines(cases):
    return list(dict.fromkeys(line for item in cases for line in item.get("legacy_terms", "").splitlines()
                               if line.strip()))


def scoped_legacy(cases):
    # Legacy data has heterogeneous headings and project-proven terminology.
    # Preserve unstructured instructions and restrict only parseable term rows.
    text = normalized("\n".join(row["text"] for row in cases))
    text_words = set(re.findall(r"[^\W\d_]+", text))
    lines = []
    for line in legacy_lines(cases):
        cells = [part.strip() for part in line.strip("|").split("|")]
        if len(cells) < 3 or not re.search(r"[а-яё]{2}", cells[0], re.I):
            lines.append(line)
            continue
        forms = re.findall(r"[а-яё]+", normalized(cells[0]))
        if matches(cells[0], text) or (forms and all(
            any(word == form or (len(form) >= 5 and word.startswith(form[:-2])) for word in text_words)
            for form in forms
        )):
            lines.append(line)
    return lines


def jobs_for(groups, state, lane, arm, translation_protocol=None, visual_protocol=None, terms=()):
    for numbered, group in enumerate(groups, 1):
        phase = f"{lane}_{arm}"
        scope = f"pilot-{numbered:02d}"
        if lane == "visual":
            style = "full" if arm == "control" or visual_protocol == "compact" else "crop"
            response = "compact" if arm == "candidate" and visual_protocol == "compact" else "legacy"
            yield visual_job(group, state, scope, style, phase, response=response)
            continue
        units = {"units": [worker_unit(row) for row in group]}
        if translation_protocol == "stable-terms":
            glossary = term_rows(group, terms, False) if terms else legacy_lines(group)
            if arm == "candidate":
                prompt = (DRAFT_INSTRUCTIONS + "\n\nFrozen terminology (applies according to scope):\n" +
                          encode(glossary) + "\n\nUnits and evidence for this task:\n" + encode(units))
            else:
                prompt = DRAFT_INSTRUCTIONS + "\n\n" + encode({**units, "terminology": glossary})
        else:
            glossary = scoped_legacy(group) if arm == "candidate" else legacy_lines(group)
            prompt = DRAFT_INSTRUCTIONS + "\n\n" + encode({**units, "terminology": glossary})
        yield {"scope": scope, "phase": phase, "prompt": prompt,
               "schema": DRAFT_SCHEMA, "evidence": [row.get("proof") for row in group]}


def trial(runtime, jobs, workers):
    start = time.monotonic()
    future = runtime.map(jobs, runtime.run, workers)
    return {job["scope"]: (receipt, error) for job, receipt, error in future}, time.monotonic() - start


def row_outputs(result, lane, group):
    cases = {row["id"]: row for row in group}
    if lane == "translation":
        return exact_candidates(result["result"], cases)
    from visual import review_reading

    findings = result["result"]["regions"]
    if {r["id"] for r in findings} - set(cases) or len({r["id"] for r in findings}) != len(findings):
        return {}
    return {r["id"]: reading for r in findings if (reading := review_reading(cases[r["id"]], r))}


def validation_jobs(groups, state, lane, control, candidate, translation_protocol=None, terms=()):
    for i, group in enumerate(groups, 1):
        scope = f"pilot-{i:02d}"
        by_arm = [control[scope][0], candidate[scope][0]]
        if any(value is None for value in by_arm):
            continue
        controls, candidates = [row_outputs(x, lane, group) for x in by_arm]
        blind, rows, structural = {}, [], {}
        for case in group:
            uid = case["id"]
            original = controls.get(uid, "")
            replacement = candidates.get(uid, "")
            flip = int(digest([lane, uid]), 16) % 2 == 1
            blind[uid] = flip
            this, other = (replacement, original) if flip else (original, replacement)
            row = {"id": uid, "A": this, "B": other}
            if lane == "translation":
                if translation_protocol == "stable-terms":
                    glossary = term_rows(group, terms, False) if terms else legacy_lines(group)
                else:
                    glossary = scoped_legacy([case])
                row.update(source=worker_unit(case), reference=case["accepted"],
                           terminology=glossary)
                structural[uid] = [bool(structure_check(case, original)), bool(structure_check(case, replacement))]
            else:
                row["reference"] = case.get("reference")
                structural[uid] = [not original, not replacement]
            rows.append(row)
        prompt = (
            "Independently judge the paired anonymous answers one by one. Mark a material error for "
            "omission, unsupported meaning or reading, wrong number, identity, terminology, anchor, "
            "structure, or factual detail. An empty answer is incomplete. In translation, compare "
            "faithfulness, natural Chinese and register; a sound alternative can differ from the reference. "
            "For visual cases the source image is decisive; a reference may be incomplete. Choose tie "
            "when both are equivalent or when preference is not justified. Return all IDs once."
        )
        job = {"scope": scope, "phase": f"{lane}_blind", "schema": JUDGMENT}
        if lane == "visual":
            sources = visual_job(group, state, scope, "full")
            job.update(images=sources["images"], regions=sources["regions"], evidence=sources["evidence"])
            prompt += "\nQuestion locations and image references follow.\n" + sources["prompt"][len(PROMPT):]
        else:
            job["evidence"] = [c.get("proof") for c in group]
        job["prompt"] = prompt + "\n\n" + encode(rows)
        yield job, blind, structural


def arm_metrics(results, wall, ledger, phase, fallback=None):
    events = [row for label, row in ledger.items() if label.split(" / ", 1)[0] in {phase, phase + "_fallback"}]
    failed = sum(not receipt for receipt, _ in results.values())
    return {"wall_seconds": round(wall, 1), "calls": sum(row["calls"] for row in events),
            "failed_jobs": failed, "unknown_usage": sum(row["unknown_usage"] for row in events),
            "credits": sum(row["credits_known_only"] for row in events),
            "queue_wait_seconds": round(sum(row["queue_wait_seconds"] for row in events), 2),
            "image_count": sum(receipt["meter"]["image_count"] for arm in (results, fallback or {})
                               for receipt, _ in arm.values() if receipt),
            "fallback_jobs": len(fallback or {}),
            "input_tokens": sum(row["input_tokens"] for row in events),
            "output_tokens": sum(row["output_tokens"] for row in events)}


def comparison_view(groups, results):
    rows = {row["id"]: row for receipt, _ in results.values()
            if receipt for row in receipt["result"]["regions"]}
    return {f"pilot-{i:02d}": ({"result": {"regions": [rows[row["id"]] for row in group if row["id"] in rows]}},
                              None)
            for i, group in enumerate(groups, 1)}


def recorded_control(directory, jobs):
    results = {}
    by_scope = {job["scope"]: job for job in jobs}
    for path in (directory / "jobs").glob("*/receipt.json"):
        receipt = read(path)
        actor = receipt["meter"]
        if actor["phase"] != "visual_control" or actor["scope"] not in by_scope:
            continue
        job = by_scope[actor["scope"]]
        if (actor["input_sha256"] == digest(job["prompt"])
                and actor["evidence_sha256"] == digest(job["evidence"])
                and actor["schema_sha256"] == digest(job["schema"])
                and actor["model"] == "gpt-6-luna" and actor["effort"] == "high"):
            results[actor["scope"]] = (receipt, None)
    if set(results) != set(by_scope):
        raise ValueError("the prior control is incomplete or used different inputs")
    meters = [receipt["meter"] for receipt, _ in results.values()]
    seconds = max(r["timestamp"] + r["elapsed_seconds"] for r in meters) - min(r["timestamp"] for r in meters)
    return results, seconds


def visual_fallback(runtime, state, groups, candidate, workers):
    jobs = []
    expected = {}
    for i, group in enumerate(groups, 1):
        scope = f"pilot-{i:02d}"
        original = candidate[scope][0]
        found = row_outputs(original, "visual", group) if original else {}
        if missing := [case for case in group if case["id"] not in found]:
            jobs.append(visual_job(missing, state, scope, "full", "visual_candidate_fallback"))
            expected[scope] = {case["id"] for case in missing}
    if not jobs:
        return candidate, {}, 0.0
    fallback, elapsed = trial(runtime, jobs, workers)
    combined = dict(candidate)
    for scope, (receipt, _) in fallback.items():
        if not receipt:
            continue
        original = candidate[scope][0]
        replaced = {row["id"] for row in receipt["result"]["regions"]}
        if replaced != expected[scope] or len(receipt["result"]["regions"]) != len(replaced):
            continue
        group = groups[int(scope.rsplit("-", 1)[1]) - 1]
        usable = row_outputs(original, "visual", group) if original else {}
        rows = [row for row in original["result"]["regions"] if row["id"] in usable.keys() - replaced] if usable else []
        combined[scope] = ({"result": {"regions": rows + receipt["result"]["regions"]}}, None)
    return combined, fallback, elapsed


def run(fixture, lane, state, workers, expected_cases=60, whole_page_sharing=False, reuse_control=None,
        *, translation_protocol=None, visual_protocol=None):
    frozen = read(fixture)
    config = {"lane": lane, "translation_protocol": translation_protocol, "visual_protocol": visual_protocol,
              "workers": workers, "whole_page_sharing": whole_page_sharing,
              "recorded_control": str(reuse_control) if reuse_control else None}
    with lock(state / ".benchmark.lock", nonblocking=True):
        completed = state / "benchmark-report.json"
        if completed.is_file():
            previous = read(completed)
            if (previous.get("fixture_sha256") != digest(frozen) or
                    read(state / "benchmark-config.json") != config or len(frozen["cases"]) != expected_cases):
                raise ValueError("Use a distinct state directory for a different comparison")
            print(encode({key: value for key, value in previous.items() if key != "judgments"}))
            return
        execute_trial(frozen, config, state, expected_cases)


def execute_trial(frozen, config, state, expected_cases):
    lane, workers = config["lane"], config["workers"]
    translation_protocol, visual_protocol = config["translation_protocol"], config["visual_protocol"]
    whole_page_sharing = config["whole_page_sharing"]
    reuse_control = Path(config["recorded_control"]) if config["recorded_control"] else None
    terms = frozen.get("terms", [])
    if ((translation_protocol and lane != "translation") or (visual_protocol and lane != "visual") or
            (visual_protocol and whole_page_sharing)):
        raise ValueError("Use exactly one trial protocol for the requested lane")
    if (translation_protocol or visual_protocol) and expected_cases < 60:
        raise ValueError("A publication pilot requires at least 60 distinct cases")
    snapshot = state / "frozen-fixture.json"
    if snapshot.is_file() and read(snapshot) != frozen:
        raise ValueError("the fixture changed; create a new state directory for a new comparison")
    write(snapshot, frozen)
    cases = list(frozen["cases"])
    if len(cases) != expected_cases or len({case["id"] for case in cases}) != expected_cases:
        raise ValueError(f"the benchmark requires exactly {expected_cases} individually identified cases")
    if lane == "visual":
        cases.sort(key=lambda c: (c["regions"][0]["page"], c["id"]))
        from PIL import Image
        whole = {}
        for case in cases:
            for region in case["regions"]:
                image = region["image"]
                if image not in whole:
                    with Image.open(image) as raster:
                        whole[image] = [0, 0, *raster.size]
                if region["bbox"] == whole[image] and not region.get("whole_page_justified"):
                    raise ValueError(f"{case['id']}: control image must be an original page with a targeted region")
    if visual_protocol == "crop-ordinary" and (len({case.get("page_type") for case in cases}) != 1 or any(
        risk_page(case) or (case.get("stratum") != "ordinary_concordant" and not case.get("crop_eligible"))
        or not case.get("page_type") for case in cases
    )):
        raise ValueError("A crop pilot requires explicitly eligible ordinary prose from known page types")
    compact_eligible = sum(bool(exact_candidate(case)[0]) for case in cases) if visual_protocol == "compact" else 0
    if visual_protocol == "compact" and not compact_eligible:
        raise ValueError("A compact pilot needs at least one grounded candidate that can be verified by hash")
    if translation_protocol == "stable-terms" and not (terms or legacy_lines(cases)):
        raise ValueError("A terminology layout pilot requires the approved glossary")
    config_path = state / "benchmark-config.json"
    if config_path.is_file() and read(config_path) != config:
        raise ValueError("Use a distinct state directory for a different comparison")
    write(config_path, config)
    size = 6 if lane == "visual" else 8
    groups = [cases[i:i + size] for i in range(0, len(cases), size)]
    runtime = Runtime(state)
    resumed = any((state / "jobs").glob("*/receipt.json"))
    if whole_page_sharing:
        if lane != "visual":
            raise ValueError("whole-page sharing requires a visual fixture")
        base_jobs = [visual_job(group, state, f"pilot-{i:02d}", "full", "visual_control")
                     for i, group in enumerate(groups, 1)]
        changed_jobs = [visual_job(group, state, f"packed-{i:02d}", "full", "visual_candidate")
                        for i, group in enumerate(visual_groups(cases, size, True), 1)]
    else:
        base_jobs = list(jobs_for(groups, state, lane, "control", translation_protocol, visual_protocol, terms))
        changed_jobs = list(jobs_for(groups, state, lane, "candidate", translation_protocol, visual_protocol, terms))
    if reuse_control and not whole_page_sharing:
        raise ValueError("a recorded control can only be reused in whole-page sharing mode")
    control, control_wall = (recorded_control(reuse_control, base_jobs) if reuse_control
                             else trial(runtime, base_jobs, workers))
    candidate, candidate_wall = trial(runtime, changed_jobs, workers)
    candidate_readings, fallback = candidate, {}
    if visual_protocol:
        candidate_readings, fallback, fallback_wall = visual_fallback(runtime, state, groups, candidate, workers)
        candidate_wall += fallback_wall
    compact_confirmations = 0
    if visual_protocol == "compact":
        for i, group in enumerate(groups, 1):
            if receipt := candidate[f"pilot-{i:02d}"][0]:
                validated = row_outputs(receipt, "visual", group)
                compact_confirmations += sum(row["id"] in validated and bool(row.get("candidate_sha256"))
                                             and not row["reading"].strip() for row in receipt["result"]["regions"])
    draft_threads = {receipt["meter"]["thread"] for arm in (control, candidate, fallback)
                     for receipt, _ in arm.values() if receipt}
    checks = ((comparison_view(groups, control), comparison_view(groups, candidate_readings))
              if whole_page_sharing else (control, candidate_readings))
    unreturned = set()
    if translation_protocol or lane == "visual":
        for i, group in enumerate(groups, 1):
            all_ids = {case["id"] for case in group}
            for arm in checks:
                receipt = arm[f"pilot-{i:02d}"][0]
                found = row_outputs(receipt, lane, group) if receipt else {}
                unreturned.update(all_ids - found.keys())
    comparisons = list(validation_jobs(groups, state, lane, *checks, translation_protocol, terms))
    verdicts, blind_wall = trial(runtime, [job for job, _, _ in comparisons], workers)
    judged = []
    holds = []
    for job, blind, structural in comparisons:
        scope = job["scope"]
        receipt, error = verdicts[scope]
        if error or receipt["meter"]["thread"] in draft_threads:
            holds.extend(blind)
            continue
        rows = receipt["result"]["judgments"]
        if len(rows) != len(blind) or {row["id"] for row in rows} != set(blind):
            holds.extend(blind)
            continue
        for row in rows:
            uid = row["id"]
            winner = row["preference"]
            old_error, new_error = (row["material_a"], row["material_b"])
            if blind[uid]:
                old_error, new_error = new_error, old_error
                winner = {"A": "B", "B": "A", "tie": "tie"}[winner]
            judged.append({"id": uid, "control_material": old_error or structural[uid][0],
                           "candidate_material": new_error or structural[uid][1],
                           "preference": {"A": "control", "B": "candidate", "tie": "tie"}[winner],
                           "finding": row["finding"]})
    usage = report(runtime.ledger)
    prior = report(reuse_control / "usage.jsonl") if reuse_control else usage
    a = arm_metrics(control, control_wall, prior, f"{lane}_control")
    b = arm_metrics(candidate, candidate_wall, usage, f"{lane}_candidate", fallback)
    blind_metrics = arm_metrics(verdicts, blind_wall, usage, f"{lane}_blind")
    preferences = Counter(row["preference"] for row in judged)
    new_errors = [row["id"] for row in judged if row["candidate_material"] and not row["control_material"]]
    enough = len(judged) == len(cases) and not holds and not unreturned
    shared_cost = blind_metrics["credits"] / 2 if translation_protocol or visual_protocol else 0
    shared_wall = blind_wall / 2 if translation_protocol or visual_protocol else 0
    unknown_cost = a["unknown_usage"] or b["unknown_usage"] or (
        blind_metrics["unknown_usage"] if translation_protocol or visual_protocol else 0)
    cost_ratio = (b["credits"] + shared_cost) / (a["credits"] + shared_cost) if a["credits"] and not unknown_cost else None
    wall_ratio = ((candidate_wall + shared_wall) / (control_wall + shared_wall)
                  if control_wall and not resumed else None)
    quality_gate = len(cases) >= 60 and enough and not new_errors and preferences["candidate"] >= preferences["control"]
    max_cost, max_wall = (.85, .9) if whole_page_sharing else (.85, 1.15)
    release = (quality_gate and (visual_protocol != "compact" or compact_confirmations) and
               not blind_metrics["failed_jobs"] and cost_ratio is not None and cost_ratio <= max_cost and
               wall_ratio is not None and wall_ratio <= max_wall)
    strata = {item["id"]: item["stratum"] for item in cases}
    by_stratum = {}
    for row in judged:
        kind = strata[row["id"]]
        counts = by_stratum.setdefault(kind, Counter())
        counts.update(judged=1, control_material=int(row["control_material"]),
                      candidate_material=int(row["candidate_material"]),
                      new_material=int(row["candidate_material"] and not row["control_material"]))
        counts.update([row["preference"]])
    result = {**config, "fixture_sha256": digest(frozen),
              "strata": Counter(c["stratum"] for c in cases), "judged": len(judged), "holds": holds,
              "unreturned_ids": sorted(unreturned),
              "compact_eligible": compact_eligible, "compact_confirmations": compact_confirmations,
              "control": a, "candidate": b, "blind": blind_metrics,
              "preferences": preferences, "new_material_errors": new_errors,
              "control_material_errors": sum(row["control_material"] for row in judged),
              "candidate_material_errors": sum(row["candidate_material"] for row in judged),
              "cost_ratio": cost_ratio, "wall_ratio": wall_ratio, "resumed": resumed,
              "quality_gate": quality_gate, "whole_page_sharing": whole_page_sharing,
              "recorded_control": str(reuse_control) if reuse_control else None,
              "gate": "PASS" if release else "HOLD",
              "passed_page_types": sorted({case["page_type"] for case in cases})
              if release and visual_protocol == "crop-ordinary" else [],
              "by_stratum": by_stratum, "judgments": judged}
    write(state / "benchmark-report.json", result)
    print(encode({key: value for key, value in result.items() if key != "judgments"}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lane", choices=["translation", "visual"])
    parser.add_argument("fixture", type=Path)
    parser.add_argument("state", type=Path)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--expected-cases", type=int, default=60, help="Override for a follow-up on one page type")
    parser.add_argument("--whole-page-sharing", action="store_true")
    parser.add_argument("--reuse-control", type=Path)
    parser.add_argument("--translation-protocol", choices=["stable-terms"])
    parser.add_argument("--visual-protocol", choices=["compact", "crop-ordinary"])
    args = parser.parse_args()
    run(args.fixture, args.lane, args.state, args.workers, args.expected_cases,
        args.whole_page_sharing, args.reuse_control,
        translation_protocol=args.translation_protocol, visual_protocol=args.visual_protocol)
