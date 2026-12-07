"""Pack approved source units and schedule independent Luna translation and review."""
import argparse
from collections import Counter
from concurrent.futures import Future
import math
from pathlib import Path
import re
import threading
import time

from runtime import EFFORT, MODEL, JobError, Runtime, digest, encode, file_digest, object_schema, read, write
from terminology import matches, normalized


STR = {"type": "string"}


def array(item):
    return {"type": "array", "items": item}


DRAFT_SCHEMA = object_schema({"units": array(object_schema({"id": STR, "zh": STR}))})
REVIEW_SCHEMA = object_schema({"passed_ids": array(STR), "issues": array(object_schema(
    {"id": STR, "status": {"type": "string", "enum": ["material_issue", "source_uncertain", "inconclusive"]},
     "anchor_side": {"type": "string", "enum": ["source", "candidate"]},
     "anchor": STR, "finding": STR}))})
DRAFT_INSTRUCTIONS = (
    "Translate every supplied exact source unit into natural, precise Chinese, one complete result per ID. "
    "Preserve argument, qualifications, voices, quotations, source emphasis, chapter numbering, facts, "
    "note and asset anchors, and table structure. Use scoped terminology where it applies. "
    "Context clarifies the passage and is not translated separately. A verified annotation is allowed "
    "only when explicitly supplied with its assigned anchor. Return JSON only."
)
REVIEW_INSTRUCTIONS = (
    "Independently compare each current Chinese candidate with its entire exact source. Check faithful "
    "meaning, register, natural Chinese, continuity, scoped terminology, all names and works, notes, "
    "numbers, formatting and table content. Classify every ID once. Pass only if the current version "
    "can be used. For a material issue give a verbatim anchor from the current candidate, or an exact "
    "source quote when explaining a specific omission. Mark source uncertainty or inability to decide "
    "as a hold. Previous findings are hypotheses. Use the actual version in this request. Return JSON only."
)
ANCHORS = re.compile(r"\[\^[^\]\n]+\]|\{\{(?:image|asset):[^}]+\}\}")
NUMBER = re.compile(r"[+-−]?[0-9]+(?:[.,][0-9]+)*(?:\s*%)?")
UNIT_FIELDS = ("id", "text", "section", "kind", "context", "structure", "required_literals",
               "verified_annotations", "table_shape", "table_number_map")


def approximate_tokens(value):
    # A stable conservative budgeting heuristic, not model usage.
    return math.ceil(len(encode(value).encode("utf-8")) / 2.8)


def worker_unit(unit):
    return {key: unit[key] for key in UNIT_FIELDS if key in unit}


def term_rows(units, terms, focused):
    text = normalized("\n".join(u["text"] for u in units))
    explicit = {term_id for unit in units for term_id in unit.get("term_ids", [])}
    scopes = {unit["section"] for unit in units}
    selected = {}
    for entry in terms:
        if entry.get("status", "web-verified") not in {"web-verified", "project-verified"}:
            continue
        if entry.get("sections") and not scopes.intersection(entry["sections"]):
            continue
        forms = [entry["term"]] + [f["term"] for f in entry.get("forms", []) if f.get("relation") == "direct"]
        if focused and entry.get("id") not in explicit and not any(matches(form, text) for form in forms):
            continue
        rule = {key: entry[key] for key in ("term", "chinese", "scope") if key in entry}
        if "forms" in entry:
            rule["forms"] = entry["forms"]
        selected.setdefault(encode(rule), rule)
    return list(selected.values())


def relevant_terms(units, terms):
    return term_rows(units, terms, True)


def language_payload(units, terms, focused=False):
    return {"units": [worker_unit(u) for u in units], "terminology": term_rows(units, terms, focused)}


def packets(units, terms, budget, focused=False):
    seen = set()
    packet = []
    pool = None
    for unit in units:
        uid = unit["id"]
        if uid in seen or not unit["text"].strip() or unit.get("source_state", "verified") != "verified":
            raise ValueError(f"{uid}: duplicate, empty, or unverified source")
        seen.add(uid)
        kind = unit.get("kind")
        band = "index" if kind in {"index", "index_entry", "caption", "figure_caption"} else "text"
        group = (unit["section"], band)
        limit = 48 if band == "index" else 24
        proposed = packet + [unit]
        # Include the anticipated Chinese candidate and its ID in review budgeting.
        review_budget = approximate_tokens(language_payload(proposed, terms, focused))
        review_budget += sum(math.ceil(len(u["text"].encode()) * 1.15 / 2.8) + 32 for u in proposed)
        if packet and (pool != group or review_budget > budget or len(packet) >= limit):
            yield packet
            packet = []
        packet.append(unit)
        pool = group
    if packet:
        yield packet


def table_digits(cell):
    return tuple(re.sub(r"\s", "", m).replace("−", "-").replace(",", ".") for m in NUMBER.findall(cell))


def structure_check(unit, zh):
    if not zh.strip():
        return "missing Chinese candidate"
    required = Counter(ANCHORS.findall(unit["text"]))
    optional = Counter(a["marker"] for a in unit.get("verified_annotations", []))
    found = Counter(ANCHORS.findall(zh))
    if required - found or found - required - optional:
        return "restore exact source/authorized footnote and asset anchors"
    if prefix := (unit.get("structure") or {}).get("printed_prefix"):
        if not zh.lstrip().startswith(prefix):
            return f"preserve the verified numbering prefix {prefix!r}"
    for literal in unit.get("required_literals", []):
        if literal not in zh:
            return f"preserve exact literal {literal!r}"
    if shape := unit.get("table_shape"):
        rows, columns = shape
        target = [line.split("\t") for line in zh.splitlines()]
        original = [line.split("\t") for line in unit["text"].splitlines()]
        if any(len(tab) != rows or any(len(row) != columns for row in tab) for tab in (target, original)):
            return "restore the verified table rectangle"
        exceptions = unit.get("table_number_map", {})
        for i, (src, dst) in enumerate(zip(original, target)):
            for j, (left, right) in enumerate(zip(src, dst)):
                expected = exceptions.get(f"{i},{j}", table_digits(left))
                if tuple(expected) != table_digits(right):
                    return f"restore the verified table numeric content in cell {i + 1},{j + 1}"
    return None


def call(runtime, phase, scope, instructions, schema, payload, evidence, stable=False):
    if stable and "terminology" in payload:
        prefix = "\n\nFrozen terminology (applies according to scope):\n" + encode(payload["terminology"])
        body = {key: value for key, value in payload.items() if key != "terminology"}
        prompt = instructions + prefix + "\n\nUnits and evidence for this task:\n" + encode(body)
    else:
        prompt = instructions + "\n\n" + encode(payload)
    return runtime.run({"phase": phase, "scope": scope, "schema": schema, "evidence": evidence,
                        "prompt": prompt})


class RepairJoin:
    """Coalesce adjacent small repair requests with byte-identical glossary snapshots."""
    def __init__(self, runtime, window=.5):
        self.runtime, self.window = runtime, window
        self.lock = threading.Lock()
        self.batches = {}

    def submit(self, scope, payload, evidence):
        if len(payload["units"]) > 8 or approximate_tokens(payload) > 4000:
            return call(self.runtime, "targeted_repair", scope, DRAFT_INSTRUCTIONS, DRAFT_SCHEMA, payload, evidence, True)
        key = digest(payload["terminology"])
        future = Future()
        with self.lock:
            leader = key not in self.batches
            self.batches.setdefault(key, []).append((scope, payload, evidence, future))
        if leader:
            time.sleep(self.window)
            with self.lock:
                pending = sorted(self.batches.pop(key), key=lambda row: row[0])
            groups, group, units, tokens = [], [], 0, 0
            for entry in pending:
                size = len(entry[1]["units"])
                cost = approximate_tokens(entry[1])
                if group and (units + size > 8 or tokens + cost > 6500):
                    groups.append(group)
                    group, units, tokens = [], 0, 0
                group.append(entry)
                units, tokens = units + size, tokens + cost
            groups.append(group)
            for group in groups:
                try:
                    self.send(group)
                except Exception as error:
                    for _, _, _, waiter in group:
                        if not waiter.done():
                            waiter.set_exception(error)
        return future.result()

    def send(self, group):
        if len(group) == 1:
            scope, payload, evidence, future = group[0]
            future.set_result(call(self.runtime, "targeted_repair", scope, DRAFT_INSTRUCTIONS,
                                   DRAFT_SCHEMA, payload, evidence, True))
            return
        packets = [{"scope": scope, "evidence": evidence} for scope, _, evidence, _ in group]
        units = [row for _, payload, _, _ in group for row in payload["units"]]
        ids = {row["id"] for row in units}
        if len(ids) != len(units):
            raise JobError("invalid_combined_repair_scope")
        payload = {"units": units, "terminology": group[0][1]["terminology"]}
        for field in ("candidate", "findings"):
            payload[field] = {uid: value for _, packet, _, _ in group for uid, value in packet[field].items()}
        combined = call(self.runtime, "targeted_repair", digest(packets)[:24], DRAFT_INSTRUCTIONS, DRAFT_SCHEMA,
                        payload, {"packets": packets}, True)
        rows = exact_candidates(combined["result"], ids)
        for _, packet, _, future in group:
            selected = [{"id": uid, "zh": rows[uid]} for unit in packet["units"]
                        if (uid := unit["id"]) in rows]
            future.set_result({**combined, "result": {"units": selected}})


def exact_candidates(result, expected):
    candidates = {}
    duplicate = set()
    for row in result["units"]:
        if row["id"] in candidates:
            duplicate.add(row["id"])
        candidates[row["id"]] = row["zh"]
    unexpected = set(candidates) - set(expected)
    # A changed namespace may indicate misalignment. Stop it before semantic review.
    if unexpected:
        return {}
    return {uid: value for uid, value in candidates.items() if uid not in duplicate}


def review_decisions(result, sources, candidates):
    decisions = {}
    for uid in result["passed_ids"]:
        if uid in decisions or uid not in candidates:
            raise JobError("invalid_review_coverage")
        decisions[uid] = {"status": "pass"}
    for issue in result["issues"]:
        uid = issue["id"]
        if uid in decisions or uid not in candidates:
            raise JobError("invalid_review_coverage")
        if issue["status"] == "material_issue":
            witness = candidates[uid] if issue["anchor_side"] == "candidate" else sources[uid]["text"]
            anchor = issue["anchor"]
            visible_anchor = ANCHORS.sub("", anchor).strip()
            located = (bool(anchor.strip()) and anchor in witness) or (
                bool(visible_anchor) and visible_anchor in ANCHORS.sub("", witness)
            )
            if not located or not issue["finding"].strip():
                issue = {**issue, "status": "inconclusive",
                         "verification": "The material finding could not be located in the current version"}
        decisions[uid] = issue
    if set(decisions) != set(candidates):
        raise JobError("invalid_review_coverage")
    return decisions


def packet_identity(book_sha, units, terms, focused=False, stable=False):
    evidence = {"edition_sha256": book_sha, "packet_sha256": digest(units),
                "terminology_sha256": digest(term_rows(units, terms, focused))}
    if stable:
        evidence["prompt_layout"] = "terminology-prefix-v1"
    return digest(evidence)[:24], evidence


def pin_neighborhood(units):
    protected = []
    for i, unit in enumerate(units):
        neighbors = [units[j] if 0 <= j < len(units) and units[j]["section"] == unit["section"] else None
                     for j in (i - 1, i + 1)]
        context = [None if row is None else [row["id"], row["text"], row.get("context")] for row in neighbors]
        protected.append({**unit, "neighbor_evidence_sha256": digest(context)})
    return protected


def reviewed_unit_path(runtime, book_sha, unit, glossary):
    identity = digest([book_sha, unit, glossary, DRAFT_INSTRUCTIONS, REVIEW_INSTRUCTIONS,
                       DRAFT_SCHEMA, REVIEW_SCHEMA, MODEL, EFFORT])
    return runtime.directory / "reviewed-units" / f"{identity}.json"


def load_reviewed_unit(runtime, path, unit):
    if not path.is_file():
        return None
    saved = read(path)
    accepted = saved["accepted"]
    receipt = runtime.directory / "jobs" / accepted["review_key"] / "receipt.json"
    if not receipt.is_file() or accepted["id"] != unit["id"] or structure_check(unit, accepted["zh"]):
        return None
    result = read(receipt)
    meter = result["meter"]
    evidence = saved["review_evidence"]
    independent = (meter["thread"] == accepted["review_thread"] != saved["draft_thread"]
                   and meter["model"] == MODEL and meter["effort"] == EFFORT)
    bound = (meter["evidence_sha256"] == digest(evidence)
             and evidence["candidates"][unit["id"]] == digest(accepted["zh"]))
    if independent and bound and unit["id"] in result["result"]["passed_ids"]:
        return accepted
    return None


def translate_packet(runtime, book_sha, units, terms, status_update=None, focused=False,
                     stable=False, repair_join=None, *, reuse_units=False):
    reuse_units = reuse_units or stable
    payload = language_payload(units, terms, focused)
    scope, evidence = packet_identity(book_sha, units, terms, focused, stable)
    output = runtime.directory / "packets" / scope / "acceptance.json"
    if output.is_file() and read(output)["evidence"] == evidence:
        saved = read(output)
        if not saved["holds"]:
            return saved
        # Held scopes require new evidence. Completed model calls are replayed
        # from their immutable receipts to reconstruct accepted rows.
    sources = {u["id"]: u for u in units}
    unit_proofs = {uid: reviewed_unit_path(runtime, book_sha, unit, term_rows([unit], terms, focused))
                   for uid, unit in sources.items()} if reuse_units else {}
    accepted = {uid: row for uid, proof in unit_proofs.items()
                if (row := load_reviewed_unit(runtime, proof, sources[uid]))}
    reused = len(accepted)
    draft_actors = {}
    pending = {uid: unit for uid, unit in sources.items() if uid not in accepted}
    candidates = {}
    if pending:
        if accepted:
            payload = language_payload(list(pending.values()), terms, focused)
        draft = call(runtime, "draft", scope, DRAFT_INSTRUCTIONS, DRAFT_SCHEMA, payload, evidence, stable)
        candidates = exact_candidates(draft["result"], pending)
        for uid in candidates:
            draft_actors[uid] = draft["meter"]["thread"]
    holds, history = {}, {}
    drafted = set(accepted) | {uid for uid, value in candidates.items() if value.strip()}
    checkpoint = output.parent / "packet-progress.json"

    def save_checkpoint():
        counts = {"drafted": len(drafted), "accepted": len(accepted), "held": len(holds)}
        write(checkpoint, {"evidence": evidence, "total": len(units), **counts,
                           "accepted_rows": list(accepted.values()), "holds": holds})
        if status_update:
            status_update(scope, counts)

    save_checkpoint()
    first_findings = None
    for step in range(3):
        failures = {uid: failure for uid in sources if uid not in accepted
                    if (failure := structure_check(sources[uid], candidates.get(uid, ""))) is not None}
        if failures and step == 0:
            focus = language_payload([sources[uid] for uid in failures], terms, focused)
            repair = call(runtime, "structural_repair", scope, DRAFT_INSTRUCTIONS, DRAFT_SCHEMA,
                          {**focus, "structural_findings": failures,
                           "candidate": {uid: candidates.get(uid, "") for uid in failures}}, evidence, stable)
            fixes = exact_candidates(repair["result"], failures)
            for uid, zh in fixes.items():
                candidates[uid] = zh
                draft_actors[uid] = repair["meter"]["thread"]
                if zh.strip():
                    drafted.add(uid)
                if structure_check(sources[uid], zh) is None:
                    failures.pop(uid)
            save_checkpoint()
        for uid, failure in failures.items():
            holds[uid] = {"status": "structural", "finding": failure}
        current = {uid: zh for uid, zh in candidates.items() if uid not in accepted and uid not in holds}
        if not current:
            break
        focus = language_payload([sources[uid] for uid in current], terms, focused)
        stage = "first_review" if step == 0 else "repair_review"
        review_evidence = ({**evidence, "candidates": {uid: digest(text) for uid, text in current.items()}}
                           if reuse_units else evidence)
        checked = call(runtime, stage, scope, REVIEW_INSTRUCTIONS, REVIEW_SCHEMA,
                       {**focus, "candidate": current}, review_evidence, stable)
        try:
            decisions = review_decisions(checked["result"], sources, current)
        except JobError:
            checked = call(runtime, stage + "_coverage_recovery", scope,
                           REVIEW_INSTRUCTIONS + " Return these exact IDs, each once.",
                           REVIEW_SCHEMA, {**focus, "candidate": current, "expected_ids": list(current)},
                           review_evidence, stable)
            decisions = review_decisions(checked["result"], sources, current)
        thread = checked["meter"]["thread"]
        if any(thread == draft_actors[uid] for uid in current):
            raise JobError("nonindependent_review")
        for uid, decision in decisions.items():
            if decision["status"] == "pass":
                accepted[uid] = {"id": uid, "zh": current[uid], "review_thread": thread,
                                 "review_key": checked["meter"]["key"]}
                if reuse_units:
                    write(unit_proofs[uid], {"accepted": accepted[uid], "draft_thread": draft_actors[uid],
                                            "review_evidence": review_evidence})
            else:
                history.setdefault(uid, []).append(decision)
                if decision["status"] != "material_issue":
                    holds[uid] = decision
        save_checkpoint()
        needed = {uid: d for uid, d in decisions.items() if d["status"] == "material_issue"}
        if not needed:
            break
        if step == 2:
            holds.update(needed)
            break
        if step == 0:
            first_findings = needed
        stage = "adjudication" if step == 1 else "targeted_repair"
        focus = language_payload([sources[uid] for uid in needed], terms, focused)
        adjudication = ("Resolve repeated review disagreement against the original and active terms. "
                        "Use the current wording if the current criticism is unsupported. "
                        if step == 1 else "")
        notes = {uid: [first_findings[uid], d] if step == 1 else [d] for uid, d in needed.items()}
        request = {**focus, "candidate": {uid: current[uid] for uid in needed}, "findings": notes}
        if stage == "targeted_repair" and repair_join is not None:
            correction = repair_join.submit(scope, request, evidence)
        else:
            correction = call(runtime, stage, scope, adjudication + DRAFT_INSTRUCTIONS, DRAFT_SCHEMA,
                              request, evidence, stable)
        fixed = exact_candidates(correction["result"], needed)
        for uid in needed:
            if uid in fixed and fixed[uid].strip():
                candidates[uid] = fixed[uid]
                draft_actors[uid] = correction["meter"]["thread"]
            else:
                holds[uid] = {"status": "inconclusive", "finding": "Repair omitted or duplicated the ID"}
    result = {"evidence": evidence, "total": len(units), "drafted": len(drafted), "reused": reused,
              "accepted": [accepted[uid] for uid in sources if uid in accepted], "holds": holds, "history": history}
    if set(accepted) | set(holds) != set(sources) or set(accepted) & set(holds):
        raise JobError("incomplete_acceptance")
    save_checkpoint()
    write(output, result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("state", type=Path)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--budget", type=int, default=7200)
    parser.add_argument("--experimental-focused-terms", action="store_true")
    parser.add_argument("--reuse-reviewed-units", action="store_true")
    args = parser.parse_args()
    manifest = read(args.manifest)
    edition = manifest["edition"]
    witnesses = [edition, *manifest.get("witnesses", [])]
    if any(file_digest(Path(x["path"])) != x["sha256"] for x in witnesses) or manifest.get("source_holds"):
        parser.error("edition digest mismatch or unresolved source holds")
    units = manifest["units"]
    if args.reuse_reviewed_units:
        units = pin_neighborhood(units)
    terms = manifest.get("terms", [])
    focused = args.experimental_focused_terms
    batches = list(packets(units, terms, args.budget, focused))
    runtime = Runtime(args.state)
    ongoing = {}
    progress_guard = threading.Lock()
    packet_counts = {}
    for batch in batches:
        scope, evidence = packet_identity(edition["sha256"], batch, terms, focused)
        folder = args.state / "packets" / scope
        final = folder / "acceptance.json"
        interim = folder / "packet-progress.json"
        if final.is_file() and (saved := read(final)).get("evidence") == evidence:
            packet_counts[scope] = {"drafted": saved["drafted"], "accepted": len(saved["accepted"]),
                                    "held": len(saved["holds"])}
        elif interim.is_file() and (saved := read(interim)).get("evidence") == evidence:
            packet_counts[scope] = {key: saved[key] for key in ("drafted", "accepted", "held")}

    def summary():
        results = ongoing.get("results", [])
        counts = {key: sum(row[key] for row in packet_counts.values()) for key in ("drafted", "accepted", "held")}
        progress = {"total": len(units), **counts, "packets": len(batches),
                    "packets_returned": len(results),
                    "incomplete_packets": [{"first_id": batch[0]["id"], "status": error}
                                           for batch, _, error in results if error]}
        write(args.state / "progress.json", progress)
        return progress

    def save_progress(results):
        with progress_guard:
            ongoing["results"] = list(results)
            return summary()

    def stage_progress(scope, counts):
        with progress_guard:
            previous = packet_counts.get(scope, {})
            if counts["accepted"] >= previous.get("accepted", 0):
                packet_counts[scope] = counts
            summary()

    def run(batch):
        return translate_packet(runtime, edition["sha256"], batch, terms, stage_progress, focused,
                                reuse_units=args.reuse_reviewed_units)

    results = runtime.map(batches, run, args.workers, update=save_progress)
    accepted = {unit["id"]: unit for _, result, _ in results if result for unit in result["accepted"]}
    progress = save_progress(results)
    write(args.state / "accepted-units.json", [accepted[u["id"]] for u in units if u["id"] in accepted])
    print(encode(progress))
    if len(accepted) != len(units):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
