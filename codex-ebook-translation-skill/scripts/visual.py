"""Align positioned OCR witnesses and create traceable visual review jobs."""
import argparse
from collections import defaultdict
from hashlib import sha256
from itertools import islice
import json
import math
from pathlib import Path
import re
import time
import unicodedata
from uuid import uuid4

from PIL import Image

from runtime import EFFORT, MODEL, NATIVE, NATIVE_ID, digest, encode, file_digest, lock, object_schema, read, write
from translate import STR, array


REVIEW_SCHEMA = object_schema({"regions": array(object_schema(
    {"id": STR, "reading": STR, "status": {"type": "string", "enum": ["verified", "uncertain", "needs_full_page"]},
     "note": STR}))})
COMPACT_REVIEW_SCHEMA = object_schema({"regions": array(object_schema(
    {**REVIEW_SCHEMA["properties"]["regions"]["items"]["properties"], "candidate_sha256": STR}))})
NON_BODY = {"header", "footer", "folio", "number", "library_mark", "margin"}
SPECIAL = {"note", "footnote", "endnote", "table", "formula", "figure", "caption", "heading", "column"}
RISK_PAGE_TYPES = SPECIAL | {"notes", "tables", "join", "page_join", "seam", "mixed", "mixed_layout",
                             "opening", "chapter_opening", "risk", "uncertain", "unconfirmed"}
VERTICAL_ORDERS = {"vertical-rtl", "vertical-rl"}
VISUAL_PHASES = {"visual", "visual_full", "visual_adjudication"}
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
    if (len(rect) != 4 or not all(isinstance(v, (int, float)) and math.isfinite(v) for v in rect)
            or area(rect) <= 0 or rect[0] < 0 or rect[1] < 0
            or rect[2] > size[0] or rect[3] > size[1]):
        raise ValueError(f"OCR geometry is outside its original raster: {rect} / {size}")


def case(page, identifier, kind, rectangle, witnesses, *, full=False, context=(), order=None):
    region = {"page": page["page"], "bbox": rectangle, "image": page["image"]}
    if context:
        region["context_bboxes"] = [list(bbox) for bbox in dict.fromkeys(tuple(bbox) for bbox in context)]
    result = {"id": f"p{page['page']}-{identifier}", "page_type": page["page_type"], "stratum": kind,
              "task": f"Transcribe this {kind} region and its original note or layout marker if present.",
              "regions": [region], "witness": witnesses, "proof": page["ocr_versions"]}
    if full:
        result["requires_full_page"] = True
    if order:
        result["reading_order"] = order
    return result


def column_order(block):
    left, top, right, bottom = block["bbox"]
    return (-(left + right), top, -right, bottom, block["role"], block["text"])


def column_overlap(a, b):
    width = min(a[2], b[2]) - max(a[0], b[0])
    height = min(a[3], b[3]) - max(a[1], b[1])
    return (width >= 0.45 * min(a[2] - a[0], b[2] - b[0])
            and height >= 0.25 * min(a[3] - a[1], b[3] - b[1]))


def same_column(a, b):
    return all(r[3] - r[1] > r[2] - r[0] for r in (a, b)) and intersection(a, b) >= 0.65 * max(area(a), area(b))


def unambiguous_column(block, hits, reverse):
    if len(hits) != 1:
        return False
    index, other = hits[0]
    return (len(reverse[index]) == 1 and block.get("column_count", 1) == other.get("column_count", 1) == 1
            and same_column(block["bbox"], other["bbox"]))


def risk_page(item):
    page_type = re.sub(r"[\s-]+", "_", item.get("page_type", "").lower())
    return bool(item.get("requires_full_page") or page_type in RISK_PAGE_TYPES
                or item.get("stratum") in SPECIAL
                or item.get("stratum") in {"join", "page join", "page_join", "seam", "secondary-only",
                                           "single witness", "ambiguous columns", "unconfirmed page / single witness"}
                or len(item["regions"]) > 1)


def ordinary_crop(item):
    return not risk_page(item) and item.get("stratum") in {"ordinary", "concordant", "material difference"}


def linked_context(primary, secondary, index, hits):
    # Keep explicit note calls, table labels/units and their adjacent positioned lines.
    boxes = []
    for blocks, selected in ((primary, (index,)), (secondary, tuple(i for i, _ in hits))):
        for i in selected:
            boxes.extend(blocks[i].get("context_bboxes", []))
            boxes.extend(blocks[j]["bbox"] for j in (i - 1, i + 1) if 0 <= j < len(blocks))
    return boxes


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
                for context in block.get("context_bboxes", []):
                    validate_rect(context, image.size)
        if file_digest(Path(page["image"])) != page["image_sha256"]:
            raise ValueError(f"source raster changed on physical page {page['page']}")
        primary = [b for b in page["primary"] if b["role"] not in NON_BODY]
        secondary = [b for b in page["secondary"] if b["role"] not in NON_BODY]
        vertical = bool({page.get("reading_order"), page.get("writing_mode")} & VERTICAL_ORDERS)
        order = "vertical-rtl" if vertical else None
        overlap = column_overlap if vertical else same_region
        if vertical:
            primary.sort(key=column_order)
            secondary.sort(key=column_order)
        full_page = risk_page({**page, "regions": []}) or any(
            b["role"] in SPECIAL or b.get("context_bboxes") for b in [*primary, *secondary])
        if not primary or not secondary:
            context = [rect for block in [*primary, *secondary] for rect in block.get("context_bboxes", [])]
            required.append(case(page, "unconfirmed", "unconfirmed page / single witness", span,
                                 ["\n".join(b["text"] for b in side) for side in (primary, secondary)],
                                 full=True, context=context, order=order))
            continue
        required_before_page = len(required)
        matches = [[(i, s) for i, s in enumerate(secondary) if overlap(block["bbox"], s["bbox"])]
                   for block in primary]
        reverse = defaultdict(list)
        for index, hits in enumerate(matches):
            for i, _ in hits:
                reverse[i].append(index)
        full_page |= any(not hits for hits in matches) or len(reverse) != len(secondary)
        if vertical:
            full_page |= any(not unambiguous_column(block, hits, reverse) for block, hits in zip(primary, matches))
        claimed = set()
        for index, (block, hits) in enumerate(zip(primary, matches)):
            bbox = block["bbox"]
            claimed.update(i for i, _ in hits)
            other = "\n".join(s["text"] for _, s in hits)
            text = block["text"]
            kind = block["role"]
            full = full_page
            context = [*block.get("context_bboxes", []),
                       *(rect for _, other_block in hits for rect in other_block.get("context_bboxes", []))]
            if kind in SPECIAL or any(s["role"] in SPECIAL for _, s in hits):
                kind = kind if kind in SPECIAL else next(s["role"] for _, s in hits if s["role"] in SPECIAL)
                context = linked_context(primary, secondary, index, hits)
                if vertical:
                    # Keep the target distinct from note markers, table cells and other context.
                    context = [*context, *(s["bbox"] for _, s in hits)]
                else:
                    bbox = enclosing([bbox, *block.get("context_bboxes", []), *(s["bbox"] for _, s in hits)])
            elif vertical and not hits:
                kind, full = "single witness", True
            elif vertical and not unambiguous_column(block, hits, reverse):
                kind, full = "ambiguous columns", True
                context.extend(s["bbox"] for _, s in hits)
            elif not context and normalized(text) == normalized(other) and normalized(text):
                kind = "concordant"
            else:
                kind = "material difference"  # Conservative candidate, even if ultimately typographic.
                bbox = enclosing([bbox, *(s["bbox"] for _, s in hits)])
            item = case(page, f"body-{index}", kind, bbox, [text, other], full=full, context=context, order=order)
            if kind == "concordant":
                agreement[page["page_type"]].append(item)
            else:
                required.append(item)
        for index, block in enumerate(secondary):
            if index not in claimed:
                required.append(case(page, f"secondary-{index}", "secondary-only", block["bbox"],
                                     ["", block["text"]], full=True, context=block.get("context_bboxes", []),
                                     order=order))
        if full_page and len(required) == required_before_page:
            layout = case(page, "layout", "risk layout", span, [], full=True, order=order)
            layout["task"] = ("Read the whole original page and record its layout, labels, and any note, figure or "
                              "table relationships that affect the source reading. State any item that is unclear.")
            required.append(layout)
    for page_type, items in agreement.items():
        sampled = sorted(items, key=lambda row: digest([manifest["edition_sha256"], row["id"]]))
        required.extend(sampled if page_type in expanded_types else sampled[:math.ceil(len(sampled) * 0.05)])
    originals = {page["page"]: page["image_sha256"] for page in pages}
    join_hashes = {}
    for join in manifest.get("joins", []):
        locations = {(region["page"], tuple(region["bbox"])) for region in join["regions"]}
        if not locations:
            raise ValueError(f"visual join {join['id']} needs an original page locator")
        for region in join["regions"]:
            original = originals.get(region["page"], region.get("image_sha256"))
            if original and raster_hash(region["image"], join_hashes) != original:
                raise ValueError(f"visual join {join['id']} references a changed original raster")
        item = {**join, "requires_full_page": True}
        if len(locations) < 2:
            item["missing_context"] = "The opposite original join endpoint is missing."
        required.append(item)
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
        pixels = image.crop(tuple(actual))
        if output.is_file():
            try:
                with Image.open(output) as saved:
                    if (saved.size, saved.mode, saved.tobytes()) == (pixels.size, pixels.mode, pixels.tobytes()):
                        return actual
            except OSError:
                pass
        output.parent.mkdir(parents=True, exist_ok=True)
        staging = output.with_name(f".{output.name}.{uuid4().hex}")
        try:
            pixels.save(staging, format="PNG")
            staging.replace(output)
        finally:
            staging.unlink(missing_ok=True)
        return actual


def raster_hash(path, cache):
    source = Path(path).resolve()
    if source not in cache:
        cache[source] = file_digest(source)
    return cache[source]


def case_proof(item, image_hashes=None):
    image_hashes = {} if image_hashes is None else image_hashes
    proof = {"id": item["id"], "task": item["task"], "proof": item.get("proof"),
             "witness": item.get("witness", []),
             "regions": [(region["page"], region["bbox"], raster_hash(region["image"], image_hashes))
                         for region in item["regions"]], "schema": REVIEW_SCHEMA, "prompt": PROMPT}
    if order := item.get("reading_order"):
        proof["reading_order"] = order
    if missing := item.get("missing_context"):
        proof["missing_context"] = missing
    if candidate := pinned_ocr_candidate(item, image_hashes):
        proof["ocr_candidate"] = candidate
    context = [region.get("context_bboxes", []) for region in item["regions"]]
    if any(context):
        proof["context_bboxes"] = context
    return digest(proof)


def pinned_ocr_candidate(item, hashes=None):
    candidate = item.get("ocr_candidate")
    if candidate is None:
        return None
    if not isinstance(candidate, dict) or not isinstance(candidate.get("text"), str) or not candidate["text"].strip():
        raise ValueError(f"visual case {item['id']} needs nonempty OCR candidate text")
    receipt = candidate.get("receipt")
    if (not isinstance(receipt, dict) or not isinstance(receipt.get("path"), str) or not receipt["path"]
            or not isinstance(receipt.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", receipt["sha256"])):
        raise ValueError(f"visual case {item['id']} needs an OCR candidate receipt path and SHA-256")
    try:
        actual = raster_hash(receipt["path"], {} if hashes is None else hashes)
    except OSError as error:
        raise ValueError(f"OCR candidate receipt is unavailable for visual case {item['id']}") from error
    if actual != receipt["sha256"]:
        raise ValueError(f"OCR candidate receipt changed for visual case {item['id']}")
    provenance = {key: candidate[key] for key in ("engine", "regions", "coordinate_space") if key in candidate}
    return {"text": candidate["text"], "receipt_sha256": actual, **provenance}


def exact_candidate(item, hashes=None):
    if item.get("missing_context"):
        return None, ""
    if candidate := pinned_ocr_candidate(item, hashes):
        reading = candidate["text"]
        return sha256(reading.encode("utf-8")).hexdigest(), reading
    witnesses = item.get("witness", [])
    if item.get("stratum") == "concordant" and len(witnesses) == 2 and witnesses[0] == witnesses[1] and witnesses[0].strip():
        reading = witnesses[0]
        return sha256(reading.encode("utf-8")).hexdigest(), reading
    return None, ""


def review_reading(item, row):
    """Reconstruct an exact confirmation while preserving full-text corrections."""
    reading = row.get("reading", "")
    if row.get("status") != "verified" or not isinstance(reading, str) or item.get("missing_context"):
        return ""
    if candidate_sha := row.get("candidate_sha256"):
        expected, candidate = exact_candidate(item)
        return candidate if candidate_sha == expected and not reading else ""
    return reading if reading.strip() else ""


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


def relative_bbox(bbox, actual):
    return [value - actual[i % 2] for i, value in enumerate(bbox)] if actual else bbox


def visual_job(cases, state, scope, style="crop", phase="visual", image_hashes=None, *,
               response="legacy", crop_mode="individual", adjudications=None):
    if style not in {"crop", "full"} or response not in {"legacy", "compact"} or crop_mode not in {"individual", "nearby"}:
        raise ValueError("unknown visual job style, response, or crop mode")
    if phase == "visual_adjudication" and (style != "full" or response != "legacy" or not adjudications):
        raise ValueError("adjudication needs whole original pages, full readings and a conflict chain")
    paths, index, descriptions, evidence = [], {}, [], []
    image_hashes = {} if image_hashes is None else image_hashes
    crop_boxes = nearby_crops([item for item in cases if not risk_page(item)]) if style == "crop" and crop_mode == "nearby" else {}
    for item in cases:
        description = {"id": item["id"], "task": item["task"],
                       "witness": item.get("witness", []), "regions": []}
        proof = {"id": item["id"], "regions": [], "case_sha256": case_proof(item, image_hashes)}
        if order := item.get("reading_order"):
            description["reading_order"] = order
        if missing := item.get("missing_context"):
            description["missing_context"] = missing
            description["task"] += " Keep this join unresolved until both original endpoints are supplied."
        if supplied := pinned_ocr_candidate(item, image_hashes):
            description["ocr_candidate"] = supplied["text"]
            proof["ocr_candidate_receipt_sha256"] = supplied["receipt_sha256"]
        if response == "compact":
            approved_candidate, _ = exact_candidate(item, image_hashes)
            if approved_candidate:
                description["candidate_sha256"] = proof["candidate_sha256"] = approved_candidate
        if phase == "visual_adjudication":
            prior = adjudications[item["id"]]["conflicting_receipts"]
            if len({r["receipt_key"] for r in prior}) < 2 or not all(r.get("thread") for r in prior):
                raise ValueError(f"visual conflict {item['id']} has no complete independent receipt chain")
            proof["adjudicates"] = sorted(r["receipt_key"] for r in prior)
            description["conflicting_readings"] = [{"receipt_key": r["receipt_key"], "reading": r["reading"]}
                                                   for r in sorted(prior, key=lambda row: row["receipt_key"])]
        for region in item["regions"]:
            source = Path(region["image"]).resolve()
            original_hash = raster_hash(source, image_hashes)
            bbox = region["bbox"]
            context = region.get("context_bboxes", [])
            if style == "crop" and not risk_page(item):
                shared = crop_boxes.get((source, region["page"], tuple(bbox)), bbox)
                if context:
                    shared = enclosing([shared, *context])
                image = (state / "crops" / (digest([original_hash, shared, "padding-v1"]) + ".png")).resolve()
                actual = crop(source, shared, image)
            else:
                image, actual = source, None
            with Image.open(source) as raster:
                for rect in [bbox, *context]:
                    validate_rect(rect, raster.size)
            asset = raster_hash(image, image_hashes)
            if asset not in index:
                paths.append(str(image))
                index[asset] = len(paths)
            relative = {"image": index[asset], "page": region["page"], "bbox_in_image": relative_bbox(bbox, actual)}
            if context:
                relative["context_bboxes_in_image"] = [relative_bbox(rect, actual) for rect in context]
            description["regions"].append(relative)
            location = {**relative, "attachment_sha256": asset, "original_sha256": original_hash,
                        "target_bbox": bbox, "crop_bbox": actual}
            if context:
                location["context_bboxes"] = context
            proof["regions"].append(location)
        evidence.append(proof)
        descriptions.append(description)
    prompt, schema = PROMPT, REVIEW_SCHEMA
    if response == "compact":
        schema = COMPACT_REVIEW_SCHEMA
        prompt += (" A verified exact confirmation may copy the shown candidate_sha256 with an empty reading. "
                   "For any correction, give the entire corrected reading and leave candidate_sha256 empty. "
                   "For uncertain or needs_full_page, leave candidate_sha256 empty and describe the unresolved "
                   "text, precise location and missing evidence in note. Keep any partial reading in reading.")
    if phase == "visual_adjudication":
        prompt += (" Resolve every conflicting reading against the whole original pages. For a verified result, "
                   "give the full exact reading and explain in note which visible evidence resolves the conflict. "
                   "Keep the conflict open if the images cannot establish the correct reading.")
    return {"phase": phase, "scope": scope, "prompt": prompt + "\n\n" + encode(descriptions),
            "schema": schema, "images": paths, "evidence": evidence,
            "regions": evidence}


def visual_groups(cases, size, share_pages=False, image_hashes=None):
    # Group next to the same folio where possible. Linked regions always remain
    # together, even across physical pages.
    def location(item):
        first = item["regions"][0]
        left, top, right, _ = first["bbox"]
        position = (-(left + right), top) if item.get("reading_order") in VERTICAL_ORDERS else (0, 0)
        return first["page"], position, item["id"]

    cases = sorted(cases, key=location)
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


def visual_packets(cases, state, size, style="crop", phase="visual", share_pages=False, *,
                   response="legacy", crop_mode="individual", adjudications=None):
    hashes = {}
    return [visual_job(group, state, digest([style, [row["id"] for row in group]])[:20], style, phase, hashes,
                       response=response, crop_mode=crop_mode, adjudications=adjudications)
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


def whole_originals(item, proof, meter, hashes):
    locations = proof.get("regions", [])
    return len(locations) == len(item["regions"]) and all(
        seen.get("crop_bbox", False) is None and seen.get("page") == location["page"]
        and seen.get("target_bbox") == location["bbox"]
        and seen.get("original_sha256") == raster_hash(location["image"], hashes)
        and seen.get("attachment_sha256", seen.get("original_sha256")) == seen.get("original_sha256")
        and seen.get("original_sha256") in meter.get("images_sha256", [])
        for location, seen in zip(item["regions"], locations))


def bound_attachments(item, proof, meter, hashes):
    locations = proof.get("regions", [])
    if not any("attachment_sha256" in seen for seen in locations):
        return True  # Legacy receipts predate attachment indices and crop byte hashes.
    images = meter.get("images_sha256", [])
    if len(locations) != len(item["regions"]):
        return False
    for source, seen in zip(item["regions"], locations):
        slot, crop_bbox = seen.get("image"), seen.get("crop_bbox")
        if not isinstance(slot, int) or not 1 <= slot <= len(images):
            return False
        original_sha = raster_hash(source["image"], hashes)
        if (seen.get("attachment_sha256") != images[slot - 1] or seen.get("original_sha256") != original_sha
                or (crop_bbox is None and images[slot - 1] != original_sha)
                or seen.get("page") != source["page"] or seen.get("target_bbox") != source["bbox"]
                or seen.get("bbox_in_image") != relative_bbox(source["bbox"], crop_bbox)):
            return False
        context = source.get("context_bboxes", [])
        if (seen.get("context_bboxes", []) != context
                or seen.get("context_bboxes_in_image", []) != [relative_bbox(rect, crop_bbox) for rect in context]):
            return False
    return True


def reading_forms(rows):
    return {unicodedata.normalize("NFC", row["reading"]) for row in rows if row["status"] == "verified"}


def replay_decision(rows):
    # Treat explicit adjudications as a graph. A later ordinary receipt cannot
    # erase an opposing receipt, and concurrent adjudications remain visible.
    unique = defaultdict(dict)
    for row in rows:
        unique[row["receipt_key"]][digest(row)] = row
    duplicates = sorted(key for key, copies in unique.items() if len(copies) != 1)
    if duplicates:
        return {"id": rows[0]["id"], "status": "uncertain", "phase": "visual_full", "reading": "",
                "receipt_key": duplicates[0], "note": "Stored visual receipt key has different records",
                "duplicated_receipt_keys": duplicates}
    rows = [next(iter(copies.values())) for copies in unique.values()]
    known = {r["receipt_key"]: r for r in rows if r["phase"] != "visual_adjudication"}
    ancestry = {key: {r["thread"]} for key, r in known.items()}
    pending = sorted((r for r in rows if r["phase"] == "visual_adjudication"), key=lambda r: r["receipt_key"])
    superseded, unresolved = set(), []
    while pending:
        deferred = []
        for row in pending:
            if not row["thread"] or not row["note"].strip():
                continue
            refs = row["proof"].get("adjudicates")
            if not isinstance(refs, list) or len(refs) < 2 or not all(isinstance(ref, str) for ref in refs):
                continue
            if any(ref not in known for ref in refs):
                deferred.append(row)
                continue
            threads = set().union(*(ancestry[ref] for ref in refs))
            parents = [known[ref] for ref in refs]
            if (None in threads or "" in threads or row["thread"] in threads
                    or any(parent["status"] != "verified" for parent in parents)
                    or len(reading_forms(parents)) < 2):
                continue
            if row["status"] != "verified":
                unresolved.append(row)
                continue
            known[row["receipt_key"]] = row
            ancestry[row["receipt_key"]] = threads | {row["thread"]}
            superseded.update(refs)
        if len(pending) == len(deferred):
            break
        pending = deferred
    active = [row for key, row in known.items() if key not in superseded]
    if not active:
        return None
    precedence = {"visual": 0, "visual_full": 1, "visual_adjudication": 2}
    chosen = max(active, key=lambda row: (precedence[row["phase"]], row["timestamp"], row["receipt_key"]))
    result = {k: v for k, v in chosen.items() if k != "timestamp"}
    if len(reading_forms(active)) > 1:
        records = [{field: row[field] for field in ("receipt_key", "thread", "reading", "phase")}
                   for row in sorted(active, key=lambda row: row["receipt_key"]) if row["status"] == "verified"]
        result.update(status="uncertain", reading="", note="Conflicting saved visual decisions",
                      conflicting_receipts=records)
        receipts = {r["receipt_key"] for r in records}
        prior_holds = [row for row in unresolved if set(row["proof"]["adjudicates"]) == receipts]
        if prior_holds:
            result["unresolved_adjudications"] = [{k: v for k, v in row.items() if k != "timestamp"}
                                                  for row in sorted(prior_holds, key=lambda row: row["receipt_key"])]
    return result


def current_decisions(state, cases):
    hashes = {}
    current = {item["id"]: (item, case_proof(item, hashes)) for item in cases}
    collected = defaultdict(list)
    for path in (state / "jobs").glob("*/receipt.json"):
        saved = read(path)
        meter = saved["meter"]
        phase = meter["phase"]
        if phase not in VISUAL_PHASES or meter["model"] != MODEL or meter["effort"] != EFFORT:
            continue
        listed = meter["regions"]
        expected = {item["id"]: item for item in listed}
        rows = saved["result"]["regions"]
        if len(listed) != len(expected) or len(rows) != len(expected) or {row["id"] for row in rows} != set(expected):
            continue  # Incomplete response cannot supply any regional coverage.
        for decision in rows:
            uid = decision["id"]
            if uid not in current:
                continue
            if (decision.get("status") not in {"verified", "uncertain", "needs_full_page"}
                    or not isinstance(decision.get("note"), str) or not isinstance(decision.get("reading"), str)):
                continue
            item, proof_sha = current[uid]
            proof = expected[uid]
            if proof.get("case_sha256") != proof_sha or not bound_attachments(item, proof, meter, hashes):
                continue
            if (risk_page(item) or phase == "visual_adjudication") and not whole_originals(item, proof, meter, hashes):
                continue
            if phase == "visual_adjudication" and meter.get("schema_sha256") != digest(REVIEW_SCHEMA):
                continue
            if decision["status"] == "verified":
                reading = review_reading(item, decision)
                if decision.get("candidate_sha256") and (meter.get("schema_sha256") != digest(COMPACT_REVIEW_SCHEMA)
                                                         or proof.get("candidate_sha256") != decision["candidate_sha256"]):
                    reading = ""
                if missing := item.get("missing_context"):
                    decision = {**decision, "status": "uncertain", "note": f"{missing} {decision['note']}".strip()}
                elif reading:
                    decision = {**decision, "reading": reading}
                else:
                    decision = {**decision, "status": "uncertain"}
            collected[uid].append({**decision, "phase": phase, "receipt_key": meter["key"], "proof": proof,
                                   "thread": meter.get("thread"), "timestamp": meter.get("timestamp", 0)})
    return {uid: result for uid, rows in sorted(collected.items()) if (result := replay_decision(rows)) is not None}


def adjudication_cases(cases, decisions):
    return [item for item in cases if (prior := decisions.get(item["id"], {}).get("conflicting_receipts"))
            and all(row.get("thread") for row in prior) and not decisions[item["id"]].get("unresolved_adjudications")]


def expanded_page_types(cases, decisions):
    return {item["page_type"] for item in cases if item["stratum"] == "concordant"
            if (decision := decisions.get(item["id"], {})).get("status") == "verified"
            and normalized(decision["reading"]) != normalized(item["witness"][0])}


def validate_crop_pilot(path, page_types):
    try:
        report = read(path)
    except (OSError, ValueError) as error:
        raise ValueError(f"cannot read crop pilot report {path}") from error
    if not isinstance(report, dict):
        raise ValueError("crop pilot report must be a JSON object")
    passed = report.get("passed_page_types")
    judged = report.get("judged")
    if (report.get("lane") != "visual" or report.get("visual_protocol") != "crop-ordinary"
            or report.get("gate") != "PASS" or not isinstance(judged, int) or judged < 60
            or not isinstance(passed, list) or not all(isinstance(value, str) and value for value in passed)
            or not set(page_types) <= set(passed)):
        raise ValueError("crop pilot must pass blind review on at least 60 regions and cover every selected page type")


def read_native_pin(ref, subject):
    if (not isinstance(ref, dict) or not isinstance(ref.get("path"), str) or not ref["path"]
            or not isinstance(ref.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", ref["sha256"])):
        raise ValueError(f"{subject} needs a file path and SHA-256")
    contents = Path(ref["path"]).read_bytes()
    if sha256(contents).hexdigest() != ref["sha256"]:
        raise ValueError(f"{subject} changed after it was pinned")
    return json.loads(contents)


def native_locations(job, images):
    proofs = job.get("regions")
    if not isinstance(proofs, list) or not proofs or job.get("evidence") != proofs:
        raise ValueError("visual job needs matching regional proof and evidence")
    listed = json.loads(job["prompt"].split("\n\n", 1)[-1])
    if not isinstance(listed, list) or len(listed) != len(proofs):
        raise ValueError("visual plan prompt and evidence disagree about its targets")
    dimensions = []
    for path in job["images"]:
        with Image.open(path) as attachment:
            dimensions.append(attachment.size)
    ids, used = set(), set()
    for shown, proof in zip(listed, proofs):
        if not isinstance(shown, dict) or not isinstance(proof, dict):
            raise ValueError("visual target must be an object with regional evidence")
        uid = proof["id"]
        if (not isinstance(uid, str) or not uid or uid in ids or shown["id"] != uid
                or not isinstance(proof.get("case_sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", proof["case_sha256"])
                or not proof["regions"] or len(proof["regions"]) != len(shown["regions"])):
            raise ValueError("visual plan must give each target a unique ID and its full regional proof")
        ids.add(uid)
        for visible, evidence in zip(shown["regions"], proof["regions"]):
            if not isinstance(visible, dict) or not isinstance(evidence, dict):
                raise ValueError(f"visual target {uid} needs an attachment locator")
            slot = evidence.get("image")
            if type(slot) is not int or not 1 <= slot <= len(images) or evidence.get("attachment_sha256") != images[slot - 1]:
                raise ValueError(f"visual attachment does not match target {uid}")
            used.add(slot)
            size = dimensions[slot - 1]
            crop_bbox = evidence.get("crop_bbox")
            if crop_bbox is None:
                if evidence.get("original_sha256") != images[slot - 1]:
                    raise ValueError(f"visual attachment is not the whole original for {uid}")
            elif (job["phase"] != "visual" or len(crop_bbox) != 4
                  or any(type(value) is not int for value in crop_bbox) or min(crop_bbox) < 0
                  or (crop_bbox[2] - crop_bbox[0], crop_bbox[3] - crop_bbox[1]) != size):
                raise ValueError(f"visual crop geometry does not match target {uid}")
            local = relative_bbox(evidence["target_bbox"], crop_bbox)
            context = [relative_bbox(rect, crop_bbox) for rect in evidence.get("context_bboxes", [])]
            for rect in [local, *context]:
                validate_rect(rect, size)
            if (any(visible.get(key) != evidence.get(key) for key in ("image", "page", "bbox_in_image", "context_bboxes_in_image"))
                    or visible.get("bbox_in_image") != local or visible.get("context_bboxes_in_image", []) != context):
                raise ValueError(f"visual prompt and attachment locators disagree for {uid}")
    if used != set(range(1, len(images) + 1)):
        raise ValueError("every visual attachment must have a stated target")
    return ids


def submit_native(claim, state):
    """Install an offline native review receipt without writing model usage."""
    if not isinstance(claim, dict):
        raise ValueError("native visual claim must be a JSON object")
    thread, scope = claim.get("thread"), claim.get("scope")
    if not isinstance(thread, str) or not NATIVE_ID.fullmatch(thread):
        raise ValueError("native visual claim needs a native thread UUID")
    if not isinstance(scope, str) or not scope or claim.get("model") != MODEL or claim.get("effort") != EFFORT:
        raise ValueError(f"native visual claim needs a scope and model {MODEL} at reasoning effort {EFFORT}")
    thread = thread.lower()
    jobs = read_native_pin(claim.get("plan"), "visual job plan")
    if not isinstance(jobs, list) or not all(isinstance(job, dict) for job in jobs):
        raise ValueError("visual job plan must be a list of planned jobs")
    matches = [job for job in jobs if job.get("scope") == scope
               and (claim.get("phase") is None or job.get("phase") == claim["phase"])]
    if len(matches) != 1:
        raise ValueError("native visual scope must identify one job in the pinned plan")
    job = matches[0]
    phase = job.get("phase")
    if (phase not in VISUAL_PHASES or job.get("schema") != REVIEW_SCHEMA or job.get("model", MODEL) != MODEL
            or job.get("effort", EFFORT) != EFFORT or not isinstance(job.get("prompt"), str)):
        raise ValueError("native visual receipts require a production visual job and the full-reading schema")
    attachments = job.get("images")
    if not isinstance(attachments, list) or not attachments or not all(isinstance(path, str) and path for path in attachments):
        raise ValueError("native visual job needs image attachment files")
    images = [file_digest(Path(path)) for path in attachments]
    if len(images) != len(set(images)) or claim.get("images_sha256") != images:
        raise ValueError("native visual claim must identify every actual attachment SHA-256 in order")
    try:
        ids = native_locations(job, images)
    except (TypeError, KeyError) as error:
        raise ValueError("native visual plan contains malformed regional evidence") from error
    if ("result" in claim) == ("result_file" in claim):
        raise ValueError("native visual claim needs exactly one result or pinned result_file")
    result = claim["result"] if "result" in claim else read_native_pin(claim["result_file"], "visual result")
    fields = REVIEW_SCHEMA["properties"]["regions"]["items"]["properties"]
    if not isinstance(result, dict) or set(result) != {"regions"} or not isinstance(result["regions"], list):
        raise ValueError("native visual result must list regional readings")
    rows = result["regions"]
    for row in rows:
        if (not isinstance(row, dict) or row.keys() != fields.keys() or not all(isinstance(v, str) for v in row.values())
                or row["status"] not in fields["status"]["enum"]):
            raise ValueError("native visual result must follow the full-reading schema")
        if row["status"] == "verified" and not row["reading"].strip():
            raise ValueError(f"native visual confirmation needs a full reading for {row['id']}")
        if (row["status"] != "verified" or phase == "visual_adjudication") and not row["note"].strip():
            raise ValueError(f"native visual hold or adjudication needs an evidence note for {row['id']}")
    if len(rows) != len(ids) or {row["id"] for row in rows} != ids:
        raise ValueError("native visual result must return each expected ID exactly once")
    canonical = {"regions": sorted(rows, key=lambda row: row["id"])}
    meter = {"phase": phase, "scope": scope, "model": MODEL, "effort": EFFORT, "transport": NATIVE,
             "thread": thread, "input_sha256": digest(job["prompt"]), "schema_sha256": digest(job["schema"]),
             "evidence_sha256": digest(job["evidence"]), "regions": job["regions"], "images_sha256": images,
             "image_count": len(images), "result_sha256": digest(canonical), "event": "finished", "outcome": "ok"}
    key = digest(meter)
    path = state.resolve() / "jobs" / key / "receipt.json"
    with lock(path.with_name(".lock")):
        replayed = path.is_file()
        if replayed:
            previous = read(path)
            if (previous["result"] != canonical or previous["meter"].get("key") != key
                    or any(previous["meter"].get(field) != value for field, value in meter.items())):
                raise ValueError("stored native visual receipt differs from its content address")
        else:
            write(path, {"meter": {**meter, "key": key, "timestamp": time.time(), "plan_sha256": claim["plan"]["sha256"]},
                         "result": canonical})
        receipt_sha = file_digest(path)
    return {"receipt_key": key, "path": str(path), "sha256": receipt_sha, "replayed": replayed,
            "scope": scope, "phase": phase}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["plan", "follow-up", "ocr-resume", "submit-native"])
    parser.add_argument("manifest", type=Path)
    parser.add_argument("state", type=Path)
    parser.add_argument("--batch", type=int, default=3)
    parser.add_argument("--crop-page-type", action="append", default=[],
                        help="Enable crops only for a page type cleared by the paired pilot")
    parser.add_argument("--crop-pilot-report", type=Path, help="Passing blind-review report for the selected page types")
    parser.add_argument("--share-pages", action="store_true", help="Pilot whole-page regrouping")
    args = parser.parse_args()
    manifest = read(args.manifest)
    if args.command == "submit-native":
        try:
            print(encode(submit_native(manifest, args.state)))
        except (OSError, ValueError) as error:
            parser.error(str(error))
        return
    if args.command == "ocr-resume":
        print(encode(list(continue_ocr(manifest))))
        return
    if args.batch < 1:
        parser.error("--batch must be positive")
    if args.crop_page_type:
        if args.crop_pilot_report is None:
            parser.error("--crop-page-type requires --crop-pilot-report")
        try:
            validate_crop_pilot(args.crop_pilot_report, args.crop_page_type)
        except ValueError as error:
            parser.error(str(error))
    cases = identify(manifest)
    decisions = current_decisions(args.state, cases)
    expanded = expanded_page_types(cases, decisions)
    if expanded:
        cases = identify(manifest, expanded)
        decisions = current_decisions(args.state, cases)
    new = [case for case in cases if case["id"] not in decisions]
    crop_types = set(args.crop_page_type)
    cropped = [case for case in new if case.get("page_type") in crop_types and ordinary_crop(case)]
    cropped_ids = {case["id"] for case in cropped}
    whole = [case for case in new if case["id"] not in cropped_ids]
    jobs = visual_packets(cropped, args.state, args.batch)
    full = [case for case in cases if (decision := decisions.get(case["id"], {})).get("phase") == "visual"
            and decision.get("status") != "verified" and not decision.get("conflicting_receipts")]
    jobs += visual_packets([*whole, *full], args.state, args.batch, "full", "visual_full", args.share_pages)
    jobs += visual_packets(adjudication_cases(cases, decisions), args.state, args.batch, "full", "visual_adjudication",
                           adjudications=decisions)
    filename = "visual-jobs.json" if args.command == "plan" else "visual-follow-up.json"
    write(args.state / "visual-cases.json", cases)
    write(args.state / "visual-decisions.json", decisions)
    write(args.state / filename, jobs)
    print(encode({"cases": len(cases), "verified": sum(r["status"] == "verified" for r in decisions.values()),
                  "holds": sum(r["status"] != "verified" for r in decisions.values()),
                  "jobs": len(jobs), "manifest": str(args.state / filename)}))


if __name__ == "__main__":
    main()
