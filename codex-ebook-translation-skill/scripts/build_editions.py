"""Build and validate independent EPUB and PDF outputs from one pinned master."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import posixpath
import subprocess
import time
from urllib.parse import quote, unquote
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from inventory import delivery, link_target, local, package
from runtime import JobError, digest, encode, file_digest, lock, read, write


def ensure_epub_returns(path):
    """Supply return links for explicit Pandoc noteref targets without guessing notes."""
    html, epub = "http://www.w3.org/1999/xhtml", "http://www.idpf.org/2007/ops"
    ET.register_namespace("", html)
    ET.register_namespace("epub", epub)
    staging = path.with_name(f".{path.stem}-{uuid4().hex}.epub")
    try:
        with ZipFile(path) as source:
            _, items, base = package(source)
            docs = {name: ET.fromstring(source.read(name)) for item in items.values()
                    if item.get("media-type") == "application/xhtml+xml"
                    if (name := posixpath.normpath(posixpath.join(base, unquote(item.get("href")))))}
            anchors, calls = {}, []
            for name, doc in docs.items():
                for node in doc.iter():
                    role = node.get(f"{{{epub}}}type", "").split()
                    uid = node.get("id")
                    if uid and ({"footnote", "endnote"}.intersection(role)
                                or node.get("role") in {"doc-footnote", "doc-endnote"}):
                        key = name, uid
                        if key in anchors:
                            raise JobError("ambiguous_epub_note")
                        anchors[key] = node
                    if uid and local(node.tag) == "a" and "noteref" in role and node.get("href"):
                        calls.append((name, uid, link_target(name, node.get("href"))))
            touched = set()
            for origin, uid, target in calls:
                if target not in anchors:
                    continue
                note = anchors[target]
                found = {link_target(target[0], row.get("href")) for row in note.iter()
                         if local(row.tag) == "a" and row.get("href")}
                if (origin, uid) in found:
                    continue
                href = "#" + quote(uid)
                if origin != target[0]:
                    href = quote(posixpath.relpath(origin, posixpath.dirname(target[0])), safe="/") + href
                line = ET.SubElement(note, f"{{{html}}}p")
                ET.SubElement(line, f"{{{html}}}a", {"href": href, "role": "doc-backlink",
                                                     "aria-label": "返回正文"}).text = "↩"
                touched.add(target[0])
            if not touched:
                return
            with ZipFile(staging, "w") as archive:
                for item in source.infolist():
                    data = (ET.tostring(docs[item.filename], encoding="utf-8", xml_declaration=True)
                            if item.filename in touched else source.read(item.filename))
                    archive.writestr(item, data)
        staging.replace(path)
    finally:
        staging.unlink(missing_ok=True)


def run_builder(master, output, arguments, state, volume_required):
    state.mkdir(parents=True, exist_ok=True)
    artifact = state / output
    if not artifact.is_file():
        staging = artifact.with_name(f".{artifact.stem}-{uuid4().hex}{artifact.suffix}")
        argv = [arg.replace("{master}", str(master)).replace("{output}", str(staging)) for arg in arguments]
        if not any("{output}" in part for part in arguments) or not any("{master}" in part for part in arguments):
            raise ValueError("the edition command requires {master} and {output}")
        started = time.monotonic()
        try:
            result = subprocess.run(argv, cwd=state, capture_output=True, text=True, timeout=600)
            (state / "build.log").write_text(result.stdout + result.stderr, encoding="utf-8")
            if result.returncode or not staging.is_file() or file_digest(master) != volume_required:
                raise JobError(f"{output}_build_failed")
            staging.replace(artifact)
        finally:
            staging.unlink(missing_ok=True)
        build_time = time.monotonic() - started
    else:
        build_time = 0.0
    check_time = 0.0
    if artifact.suffix == ".epub":
        started = time.monotonic()
        ensure_epub_returns(artifact)
        result = subprocess.run(["epubcheck", str(artifact)], cwd=state, capture_output=True,
                                text=True, timeout=180)
        (state / "epubcheck.log").write_text(result.stdout + result.stderr, encoding="utf-8")
        if result.returncode:
            raise JobError("epubcheck_failed")
        check_time = time.monotonic() - started
    if not artifact.is_file() or file_digest(master) != volume_required:
        raise JobError("edition_build_did_not_preserve_master")
    return artifact, {"build_seconds": build_time, "format_check_seconds": check_time}


def verified_file(reference):
    path = Path(reference["path"])
    if not path.is_absolute() or not path.is_file() or file_digest(path) != reference["sha256"]:
        raise JobError(f"edition_dependency_mismatch: {path}")
    return path


def pdf_review_pages(previous, current):
    import fitz

    with fitz.open(previous) as before, fitz.open(current) as after:
        if len(before) != len(after):
            return {"status": "pagination_changed", "pages_before": len(before), "pages_after": len(after)}
        changed = []
        for index, (old, new) in enumerate(zip(before, after), 1):
            if old.rect != new.rect or old.get_pixmap(dpi=96).digest != new.get_pixmap(dpi=96).digest:
                changed.append(index)
        neighbors = sorted({page + shift for page in changed for shift in (-1, 0, 1)
                            if 1 <= page + shift <= len(after)})
        return {"status": "review_in_reader", "changed_pages": changed, "pages_to_review": neighbors,
                "raster_dpi": 96}


def reader_evidence(kind, artifact, artifact_sha, baseline):
    if not baseline:
        return {"status": "pending"}
    previous = verified_file(baseline["artifact"])
    receipt = read(verified_file(baseline["review"]))
    previous_sha = baseline["artifact"]["sha256"]
    review_sha = receipt.get(f"{kind}_sha256") or receipt.get(kind, {}).get("sha256")
    if receipt.get("status") != "accepted" or review_sha != previous_sha:
        raise JobError(f"{kind}_reader_baseline_mismatch")
    result = {"status": "pending", "previous_artifact": baseline["artifact"],
              "previous_review": baseline["review"]}
    if artifact_sha == previous_sha:
        result["status"] = "reused_identical_artifact"
    elif kind == "pdf":
        result["raster_comparison"] = pdf_review_pages(previous, artifact)
    return result


def build(master, config, state, serial=False, specimen=False):
    with lock(state / ".edition-build.lock", nonblocking=True):
        return build_locked(master, config, state, serial, specimen)


def build_locked(master, config, state, serial, specimen):
    master = master.resolve()
    source_hash = file_digest(master)
    if source_hash != config["master_sha256"]:
        raise JobError("master_hash_mismatch")
    if not specimen:
        proof = read(Path(config["volume_review"]))
        progress = read(Path(config["chapter_progress"]))
        if (proof.get("status") != "accepted" or not proof.get("independent_review")
                or proof.get("master_sha256") != source_hash
                or not progress.get("ready_for_volume_review")
                or progress.get("accepted") != progress.get("total")
                or proof.get("unit_count") != progress.get("total")):
            raise JobError("whole_volume_review_required")
    folder = state / source_hash
    pinned = folder / "edition-build.json"
    commands = {kind: config[kind] for kind in ("epub", "pdf")}
    key = {"master_sha256": source_hash, "commands": commands, "specimen": specimen}
    dependencies = config.get("dependencies")
    if dependencies is None:
        if pinned.is_file() and read(pinned) != key:
            raise JobError("edition_build_recipe_changed")
        write(pinned, key)
    elif set(dependencies) != commands.keys() or not all(isinstance(refs, list) for refs in dependencies.values()):
        raise JobError("edition_dependencies_must_name_both_formats")
    started = time.monotonic()

    def one(kind):
        recipe_dir = folder / kind
        if dependencies is None:
            return run_builder(master, f"reader.{kind}", commands[kind], recipe_dir, source_hash)
        references = sorted(dependencies[kind], key=lambda row: row["path"])
        if len({row["path"] for row in references}) != len(references):
            raise JobError(f"duplicate_{kind}_edition_dependency")
        for reference in references:
            verified_file(reference)
        recipe = {"master_sha256": source_hash, "command": commands[kind], "specimen": specimen,
                  "dependencies": references, "builder_sha256": file_digest(Path(__file__))}
        identity = digest(recipe)
        recipe_dir = recipe_dir / identity
        frozen = recipe_dir / "recipe.json"
        seal = recipe_dir / "artifact.json"
        artifact = recipe_dir / f"reader.{kind}"
        if frozen.is_file() and read(frozen) != recipe:
            raise JobError(f"{kind}_recipe_conflict")
        if artifact.is_file() and (not seal.is_file() or file_digest(artifact) != read(seal).get("sha256")):
            artifact.rename(recipe_dir / f".unverified-{uuid4().hex}{artifact.suffix}")
        write(frozen, recipe)
        artifact, timing = run_builder(master, artifact.name, commands[kind], recipe_dir, source_hash)
        for reference in references:
            verified_file(reference)
        write(seal, {"path": str(artifact), "sha256": file_digest(artifact)})
        return artifact, {**timing, "recipe_sha256": identity}

    with ThreadPoolExecutor(max_workers=1 if serial else 2) as pool:
        a, b = list(pool.map(one, ("epub", "pdf")))
    (epub, epub_time), (pdf, pdf_time) = a, b
    audit = delivery(epub, pdf)
    e, p = audit["epub"], audit["pdf"]
    if (e["broken_targets"] or e["noterefs_missing_return"] or not e["toc_count"]
            or p["unlinked_bookmarks"] or p["unresolved_destinations"] or not p["bookmarks"]):
        raise JobError("edition_link_audit_failed")
    result = {"master_sha256": source_hash, "specimen": specimen, "elapsed_seconds": time.monotonic() - started,
              "epub": {"path": str(epub), **epub_time, **e}, "pdf": {"path": str(pdf), **pdf_time, **p},
              "reading_qa": "pending samples in readers", "publication_ready": False}
    if baselines := config.get("reader_baselines"):
        result["reader_evidence"] = {
            kind: reader_evidence(kind, path, result[kind]["sha256"], baselines.get(kind))
            for kind, path in (("epub", epub), ("pdf", pdf))
        }
        if not specimen and all(row["status"] == "reused_identical_artifact"
                                for row in result["reader_evidence"].values()):
            result["reading_qa"] = "inherited from exact reviewed artifacts"
    write(folder / "audit.json", result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("master", type=Path)
    parser.add_argument("config", type=Path)
    parser.add_argument("state", type=Path)
    parser.add_argument("--specimen", action="store_true")
    args = parser.parse_args()
    print(encode(build(args.master, read(args.config), args.state, specimen=args.specimen)))


if __name__ == "__main__":
    main()
