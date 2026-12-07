"""Pin verified PDF page, note, and contents locators before chapter dispatch."""
import argparse
from pathlib import Path

from runtime import JobError, file_digest, read, write


def validate_location(location, pages):
    number = location.get("page")
    if type(number) is not int or number not in pages:
        raise JobError("source_locator_outside_edition")
    page = pages[number]
    if "printed" in location and location["printed"] != page.get("printed"):
        raise JobError(f"source_locator_printed_page_mismatch: {number}")
    if "bbox" in location:
        bbox = location["bbox"]
        frame = page.get("pixels")
        if (not frame or not isinstance(bbox, list) or len(bbox) != 4 or
                any(type(value) is not int for value in bbox)):
            raise JobError(f"source_locator_missing_pixel_frame: {number}")
        left, top, right, bottom = bbox
        if not (0 <= left < right <= frame[0] and 0 <= top < bottom <= frame[1]):
            raise JobError(f"source_locator_outside_raster: {number}")


def validate_map(edition, mapping):
    import fitz

    path = Path(edition["path"])
    if file_digest(path) != edition["sha256"] or mapping["edition_sha256"] != edition["sha256"]:
        raise JobError("source_map_edition_changed")
    with fitz.open(path) as pdf:
        page_count = len(pdf)
    pages = mapping["pages"]
    numbers = [row["page"] for row in pages]
    if (any(type(number) is not int for number in numbers) or
            numbers != list(range(1, page_count + 1))):
        raise JobError("source_map_must_cover_each_physical_page_in_order")
    for page in pages:
        if "printed" not in page or (page["printed"] is not None and type(page["printed"]) not in (str, int)):
            raise JobError(f"source_map_missing_printed_page_record: {page['page']}")
        if "pixels" in page and (len(page["pixels"]) != 2 or
                                 any(type(x) is not int or x < 1 for x in page["pixels"])):
            raise JobError(f"source_map_invalid_pixel_frame: {page['page']}")
    indexed = dict(zip(numbers, pages))
    for kind in ("notes", "contents"):
        rows = mapping.get(kind, [])
        ids = [row.get("id") for row in rows]
        if any(not isinstance(uid, str) or not uid for uid in ids) or len(set(ids)) != len(ids):
            raise JobError(f"duplicate_or_missing_source_{kind}_id")
        for row in rows:
            if kind == "notes":
                if type(row.get("number")) is not int or row["number"] < 1:
                    raise JobError(f"invalid_original_note_number: {row['id']}")
                validate_location(row["note"], indexed)
                if not row.get("anchors") and not row.get("hold"):
                    raise JobError(f"missing_original_note_anchor_or_hold: {row['id']}")
                for anchor in row.get("anchors", []):
                    validate_location(anchor, indexed)
            else:
                validate_location(row["origin"], indexed)
                validate_location(row["target"], indexed)
    return indexed


def check_source_map(edition, reference):
    path = Path(reference["path"])
    if file_digest(path) != reference["sha256"]:
        raise JobError("source_map_evidence_changed")
    mapping = read(path)
    validate_map(edition, mapping)
    return mapping


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("edition", type=Path)
    parser.add_argument("locators", type=Path, help="Accepted locators with edition_sha256, pages, notes and contents")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    edition_path = args.edition.resolve()
    edition = {"path": str(edition_path), "sha256": file_digest(edition_path)}
    mapping = read(args.locators)
    validate_map(edition, mapping)
    write(args.output, mapping)
    print(file_digest(args.output))


if __name__ == "__main__":
    main()
