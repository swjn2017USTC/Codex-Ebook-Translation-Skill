"""Align positioned OCR witnesses and create traceable visual review jobs."""
import argparse
from collections import defaultdict
from itertools import islice
import math
from pathlib import Path
import re
import unicodedata

from PIL import Image

from runtime import EFFORT, MODEL, digest, encode, file_digest, object_schema, read, write
from translate import STR, array


REVIEW_SCHEMA = object_schema({"regions": array(object_schema(
    {"id": STR, "reading": STR, "status": {"type": "string", "enum": ["verified", "uncertain", "needs_full_page"]},
     "note": STR}))})
NON_BODY = {"header", "footer", "folio", "number", "library_mark", "margin"}
SPECIAL = {"note", "footnote", "endnote", "table", "formula", "figure", "caption", "heading", "column"}
PROMPT = (
    "Read only the specified parts of the original pages, using the images as authority. Preserve "
    "exact names, diacritics, superscripts, numerals, note labels, table associations and words on "
    "both sides of joins. A matching pair of machine witnesses can still be wrong. Characters outside "
    "the requested region are context only. For each id give the requested reading or an explicit hold. "
    "Declare needs_full_page if the attached crop fails to establish the layout or endpoint. Return JSON only."
)


def normalized(text):
    return " ".join(unicodedata.normalize("NFC", text).replace("\N{SOFT HYPHEN}", "").split())


def area(rect):
    left, top, right, bottom = rect
    return max(0, right - left) * max(0, bottom - top)


def intersection(a, b):
    return area((max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])))


def same_region(primary, secondary):
    # Secondary witnesses can be a line, block or larger layout zone.
    overlap = intersection(primary, secondary)
    return overlap >= 0.62 * min(area(primary), area(secondary))


def enclosing(rectangles):
    return [min(r[0] for r in rectangles), min(r[1] for r in rectangles),
            max(r[2] for r in rectangles), max(r[3] for r in rectangles)]


def validate_rect(rect, size):
    if (len(rect) != 4 or area(rect) <= 0 or rect[0] < 0 or rect[1] < 0
            or rect[2] > size[0] or rect[3] > size[1]):
        raise ValueError(f"OCR geometry is outside its original raster: {rect} / {size}")


def case(page, identifier, kind, rectangle, witnesses):
    return {"id": f"p{page['page']}-{identifier}", "page_type": page["page_type"], "stratum": kind,
            "task": f"Transcribe this {kind} region and its original note or layout marker if present.",
            "regions": [{"page": page["page"], "bbox": rectangle, "image": page["image"]}],
            "witness": witnesses, "proof": page["ocr_versions"]}


def identify(manifest, expanded_types=()):
    required, agreement = [], defaultdict(list)
    pages = manifest["pages"]
    seen_page = set()
    for page in pages:
        if page["page"] in seen_page:
            raise ValueError("duplicate physical page in visual manifest")
        seen_page.add(page["page"])
        with Image.open(page["image"]) as image:
            span = [0, 0, *image.size]
            for block in [*page["primary"], *page["secondary"]]:
                validate_rect(block["bbox"], image.size)
        if file_digest(Path(page["image"])) != page["image_sha256"]:
            raise ValueError(f"source raster changed on physical page {page['page']}")
        primary = [b for b in page["primary"] if b["role"] not in NON_BODY]
        secondary = [b for b in page["secondary"] if b["role"] not in NON_BODY]
        if not primary or not secondary:
            required.append(case(page, "unconfirmed", "unconfirmed page / single witness", span,
                                 ["\n".join(b["text"] for b in side) for side in (primary, secondary)]))
            continue
        claimed = set()
        for index, block in enumerate(primary):
            bbox = block["bbox"]
            hits = [(i, s) for i, s in enumerate(secondary) if same_region(bbox, s["bbox"])]
            claimed.update(i for i, _ in hits)
            other = "\n".join(s["text"] for _, s in hits)
            text = block["text"]
            kind = block["role"]
            if kind in SPECIAL or any(s["role"] in SPECIAL for _, s in hits):
                kind = kind if kind in SPECIAL else next(s["role"] for _, s in hits if s["role"] in SPECIAL)
                # Additional context can explicitly include table headers, units,
                # note calls or labels separated spatially from the OCR result.
                bbox = enclosing([bbox, *block.get("context_bboxes", []), *(s["bbox"] for _, s in hits)])
            elif normalized(text) == normalized(other) and normalized(text):
                kind = "concordant"
            else:
                kind = "material difference"  # Conservative candidate, even if ultimately typographic.
                bbox = enclosing([bbox, *(s["bbox"] for _, s in hits)])
            item = case(page, f"body-{index}", kind, bbox, [text, other])
            if kind == "concordant":
                agreement[page["page_type"]].append(item)
            else:
                required.append(item)
        for index, block in enumerate(secondary):
            if index not in claimed:
                required.append(case(page, f"secondary-{index}", "secondary-only", block["bbox"],
                                     ["", block["text"]]))
    for page_type, items in agreement.items():
        sampled = sorted(items, key=lambda row: digest([manifest["edition_sha256"], row["id"]]))
        required.extend(sampled if page_type in expanded_types else sampled[:math.ceil(len(sampled) * 0.05)])
    required.extend(manifest.get("joins", []))
    ids = [row["id"] for row in required]
    if len(set(ids)) != len(ids):
        raise ValueError("visual areas and joins must have distinct IDs")
    return required


def crop(source, bbox, output):
    with Image.open(source) as image:
        validate_rect(bbox, image.size)
        x0, y0, x1, y1 = bbox
        dx = max(10, math.ceil((x1 - x0) * 0.04))
        dy = max(12, math.ceil((y1 - y0) * 0.12))
        actual = [max(0, math.floor(x0) - dx), max(0, math.floor(y0) - dy),
                  min(image.width, math.ceil(x1) + dx), min(image.height, math.ceil(y1) + dy)]
        if not output.exists():
            output.parent.mkdir(parents=True, exist_ok=True)
            image.crop(tuple(actual)).save(output)
        return actual


def raster_hash(path, cache):
    source = Path(path).resolve()
    if source not in cache:
        cache[source] = file_digest(source)
    return cache[source]


def case_proof(item, image_hashes=None):
    image_hashes = {} if image_hashes is None else image_hashes
    return digest({"id": item["id"], "task": item["task"], "proof": item.get("proof"),
                   "witness": item.get("witness", []),
                   "regions": [(region["page"], region["bbox"], raster_hash(region["image"], image_hashes))
                               for region in item["regions"]], "schema": REVIEW_SCHEMA, "prompt": PROMPT})


def nearby_crops(cases):
    """Share one attachment for regions that are close on the same physical raster."""
    pages = defaultdict(list)
    for item in cases:
        for region in item["regions"]:
            key = (Path(region["image"]).resolve(), region["page"])
            bbox = tuple(region["bbox"])
            if bbox not in pages[key]:
                pages[key].append(bbox)
    lookup = {}
    for key, boxes in pages.items():
        groups = []
        for bbox in sorted(boxes, key=lambda rect: (rect[1], rect[0])):
            if groups:
                previous = groups[-1]
                span = enclosing([*previous, bbox])
                if area(span) <= 1.15 * sum(area(rect) for rect in [*previous, bbox]):
                    previous.append(bbox)
                    continue
            groups.append([bbox])
        for group in groups:
            span = enclosing(group)
            for bbox in group:
                lookup[(*key, bbox)] = span
    return lookup


def visual_job(cases, state, scope, style="crop", phase="visual", image_hashes=None):
    paths, index, descriptions, evidence = [], {}, [], []
    image_hashes = {} if image_hashes is None else image_hashes
    crop_boxes = nearby_crops(cases) if style == "crop" else {}
    for item in cases:
        description = {"id": item["id"], "task": item["task"],
                       "witness": item.get("witness", []), "regions": []}
        proof = {"id": item["id"], "regions": [], "case_sha256": case_proof(item, image_hashes)}
        for region in item["regions"]:
            source = Path(region["image"]).resolve()
            original_hash = raster_hash(source, image_hashes)
            bbox = region["bbox"]
            if style == "crop":
                shared = crop_boxes[source, region["page"], tuple(bbox)]
                image = state / "crops" / (digest([original_hash, shared, "padding-v1"]) + ".png")
                actual = crop(source, shared, image)
                local_bbox = [bbox[i] - actual[i % 2] for i in range(4)]
            else:
                image, local_bbox, actual = source, bbox, None
            asset = image if style == "crop" else original_hash
            if asset not in index:
                paths.append(str(image))
                index[asset] = len(paths)
            relative = {"image": index[asset], "page": region["page"], "bbox_in_image": local_bbox}
            description["regions"].append(relative)
            proof["regions"].append({"page": region["page"], "original_sha256": original_hash,
                                     "target_bbox": bbox, "crop_bbox": actual})
        evidence.append(proof)
        descriptions.append(description)
    return {"phase": phase, "scope": scope, "prompt": PROMPT + "\n\n" + encode(descriptions),
            "schema": REVIEW_SCHEMA, "images": paths, "evidence": evidence,
            "regions": evidence}


def visual_groups(cases, size, share_pages=False, image_hashes=None):
    # Group next to the same folio where possible. Linked regions always remain
    # together, even across physical pages.
    cases = sorted(cases, key=lambda item: (item["regions"][0]["page"], item["id"]))
    if size < 1:
        raise ValueError("visual batch size must be positive")
    if not share_pages:
        return [cases[i:i + size] for i in range(0, len(cases), size)]
    image_hashes = {} if image_hashes is None else image_hashes
    pages = [{raster_hash(region["image"], image_hashes) for region in row["regions"]} for row in cases]
    groups = []
    remaining = dict(enumerate(cases))
    while remaining:
        # A join stays an atomic case. Pack nearby cases that share an attachment.
        index = next(iter(remaining))
        group = [index]
        del remaining[index]
        attached = set(pages[index])
        while remaining and len(group) < size:
            candidates = list(islice(remaining, 3 * size))
            choice = min(candidates, key=lambda i: (-len(attached & pages[i]), i))
            group.append(choice)
            del remaining[choice]
            attached.update(pages[choice])
        groups.append(group)
    # Full batches near a page boundary can benefit from exchanging one pair
    # of cases. Only accept exchanges that strictly save whole-page attachments.
    for _ in range(2):
        for i, left in enumerate(groups):
            for right in groups[i + 1:i + 3]:
                a = set().union(*(pages[k] for k in left))
                b = set().union(*(pages[k] for k in right))
                if not a.intersection(b):
                    continue
                saving, swap = 0, None
                for x, u in enumerate(left):
                    other_left = set().union(*(pages[k] for k in left if k != u))
                    for y, v in enumerate(right):
                        other_right = set().union(*(pages[k] for k in right if k != v))
                        gain = len(a) + len(b) - len(other_left | pages[v]) - len(other_right | pages[u])
                        if gain > saving:
                            saving, swap = gain, (x, y)
                if swap:
                    x, y = swap
                    left[x], right[y] = right[y], left[x]
    return [[cases[i] for i in sorted(group)] for group in groups]


def visual_packets(cases, state, size, style="crop", phase="visual", share_pages=False):
    hashes = {}
    return [visual_job(group, state, digest([style, [row["id"] for row in group]])[:20], style, phase, hashes)
            for group in visual_groups(cases, size, share_pages and style == "full", hashes)]


def continue_ocr(manifest):
    active = {"submitted", "queued", "running"}
    jobs = []
    covered_pages = defaultdict(set)
    for job in manifest["jobs"]:
        intended = set(job["physical_pages"])
        covered = set(job.get("verified_pages", []))
        if not intended or not covered <= intended:
            raise ValueError("invalid physical page range or verified coverage")
        lane = job.get("lane", "default")
        covered_pages[lane].update(covered)
        jobs.append((job, intended, lane))
    reserved = defaultdict(set)
    for job, intended, lane in jobs:
        missing = intended - covered_pages[lane]
        status = job["status"]
        if status in active and missing:
            reserved[lane].update(missing)
            yield {"action": "poll" if job.get("job_id") else "recover_job_id",
                   "job_id": job.get("job_id"), "pages": sorted(missing), "lane": lane}
        elif status == "succeeded" and not job.get("archive_checked") and missing:
            reserved[lane].update(missing)
            yield {"action": "verify_existing_archive", "job_id": job.get("job_id"),
                   "pages": sorted(missing), "lane": lane}
    for job, intended, lane in jobs:
        missing = intended - covered_pages[lane] - reserved[lane]
        if missing:
            reserved[lane].update(missing)
            yield {"action": "submit_missing", "previous_job_id": job.get("job_id"),
                   "pages": sorted(missing), "lane": lane}


def current_decisions(state, cases):
    hashes = {}
    proofs = {item["id"]: case_proof(item, hashes) for item in cases}
    decisions = {}
    for path in (state / "jobs").glob("*/receipt.json"):
        saved = read(path)
        meter = saved["meter"]
        phase = meter["phase"]
        if phase not in {"visual", "visual_full"} or meter["model"] != MODEL or meter["effort"] != EFFORT:
            continue
        expected = {item["id"]: item for item in meter["regions"]}
        rows = saved["result"]["regions"]
        if len(rows) != len(expected) or {row["id"] for row in rows} != set(expected):
            continue  # Incomplete response cannot supply any regional coverage.
        for decision in rows:
            uid = decision["id"]
            if uid not in proofs or expected[uid].get("case_sha256") != proofs[uid]:
                continue
            if decision["status"] == "verified" and not decision["reading"].strip():
                decision = {**decision, "status": "uncertain"}
            previous = decisions.get(uid)
            if previous and previous["phase"] == "visual_full" and phase == "visual":
                continue
            if (previous and previous["status"] == decision["status"] == "verified"
                    and normalized(previous["reading"]) != normalized(decision["reading"])):
                decision = {**decision, "status": "uncertain", "note": "Conflicting saved visual decisions"}
            decisions[uid] = {**decision, "phase": phase, "receipt_key": meter["key"], "proof": expected[uid]}
    return decisions


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["plan", "follow-up", "ocr-resume"])
    parser.add_argument("manifest", type=Path)
    parser.add_argument("state", type=Path)
    parser.add_argument("--batch", type=int, default=3)
    parser.add_argument("--crop-page-type", action="append", default=[],
                        help="Enable crops only for a page type cleared by the paired pilot")
    parser.add_argument("--share-pages", action="store_true", help="Pilot whole-page regrouping")
    args = parser.parse_args()
    manifest = read(args.manifest)
    if args.command == "ocr-resume":
        print(encode(list(continue_ocr(manifest))))
        return
    if args.batch < 1:
        parser.error("--batch must be positive")
    cases = identify(manifest)
    decisions = current_decisions(args.state, cases)
    expanded = {item["page_type"] for item in cases if item["stratum"] == "concordant"
                if (decision := decisions.get(item["id"], {})).get("status") == "verified"
                and normalized(decision["reading"]) != normalized(item["witness"][0])}
    if expanded:
        cases = identify(manifest, expanded)
        decisions = current_decisions(args.state, cases)
    new = [case for case in cases if case["id"] not in decisions]
    crop_types = set(args.crop_page_type)
    cropped = [case for case in new if case.get("page_type") in crop_types]
    whole = [case for case in new if case.get("page_type") not in crop_types]
    jobs = visual_packets(cropped, args.state, args.batch)
    full = [case for case in cases if (decision := decisions.get(case["id"], {})).get("phase") == "visual"
            and decision.get("status") != "verified"]
    jobs += visual_packets([*whole, *full], args.state, args.batch, "full", "visual_full", args.share_pages)
    filename = "visual-jobs.json" if args.command == "plan" else "visual-follow-up.json"
    write(args.state / "visual-cases.json", cases)
    write(args.state / "visual-decisions.json", decisions)
    write(args.state / filename, jobs)
    print(encode({"cases": len(cases), "verified": sum(r["status"] == "verified" for r in decisions.values()),
                  "holds": sum(r["status"] != "verified" for r in decisions.values()),
                  "jobs": len(jobs), "manifest": str(args.state / filename)}))


if __name__ == "__main__":
    main()
