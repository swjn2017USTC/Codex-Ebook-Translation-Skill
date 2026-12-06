"""Inspect native book witnesses and verify reading-edition link targets locally."""
import argparse
from collections import Counter
import posixpath
from pathlib import Path
import re
import subprocess
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from runtime import encode, file_digest, read, write


NUMBERING = re.compile(r"^(?:(?:chapter|part|book|chapitre|глава|часть)\s+)?(?:[（(]\s*)?"
                       r"(?P<label>[IVXLCDMivxlcdm]+[.)、]?|[0-9]+[.)、]?)(?=\s|$)", re.I)


def title_row(label, locator):
    number = NUMBERING.match(label)
    return {"text": label, "locator": locator, "printed_number_candidate": number["label"] if number else None}


def local(tag):
    return tag.rsplit("}", 1)[-1]


def text(element):
    return " ".join("".join(element.itertext()).split())


def native_pdf(path):
    import fitz

    with fitz.open(path) as document:
        pages = []
        sample = sorted({0, max(0, document.page_count // 12), document.page_count // 3,
                         document.page_count * 2 // 3, max(0, document.page_count - 1)})
        for index in sample:
            page = document[index]
            blocks = [b for b in page.get_text("blocks") if b[6] == 0]
            contents = page.get_text(sort=True)
            pages.append({"physical_page": index + 1, "chars": len(contents.strip()),
                          "replacement_chars": contents.count("�"), "text_blocks": len(blocks),
                          "bottom_text_blocks": sum(b[1] > .72 * page.rect.height for b in blocks)})
        outline = [{**title_row(label, page), "level": level} for level, label, page in document.get_toc()]
        return {"physical_pages": document.page_count, "samples": pages, "embedded_outline": outline,
                "text_layer_candidate": any(row["chars"] > 80 for row in pages),
                "source_trust": "requires representative visual/text comparison"}


def package(book):
    root = ET.fromstring(book.read("META-INF/container.xml"))
    package_path = next(node.get("full-path") for node in root.iter() if local(node.tag) == "rootfile")
    opf = ET.fromstring(book.read(package_path))
    items = {node.get("id"): node for node in opf.iter() if local(node.tag) == "item"}
    base = posixpath.dirname(package_path)
    return opf, items, base


def link_target(origin, href):
    value = urlsplit(href)
    if value.scheme or value.netloc:
        return None
    target = posixpath.normpath(posixpath.join(posixpath.dirname(origin), unquote(value.path))) if value.path else origin
    return target, unquote(value.fragment)


def epub(path, check_links):
    with ZipFile(path) as book:
        if check_links and (bad := book.testzip()):
            raise ValueError(f"unreadable EPUB archive member: {bad}")
        opf, items, base = package(book)
        path_of = lambda item: posixpath.normpath(posixpath.join(base, unquote(item.get("href"))))
        spine = [path_of(items[node.get("idref")]) for node in opf.iter() if local(node.tag) == "itemref"]
        html_items = [path_of(item) for item in items.values() if item.get("media-type") == "application/xhtml+xml"]
        documents = {name: ET.fromstring(book.read(name)) for name in dict.fromkeys(spine + html_items)}
        navigation = [path_of(item) for item in items.values() if "nav" in item.get("properties", "").split()]
        roles = Counter()
        headings, indexed, targets = [], {}, []
        note_returns = {}
        for name, root in documents.items():
            anchors = [node.get("id") for node in root.iter() if node.get("id")]
            indexed[name] = Counter(anchors)
            for node in root.iter():
                tag = local(node.tag)
                role = node.get("{http://www.idpf.org/2007/ops}type", "").split()
                roles.update(role)
                if re.fullmatch("h[1-6]", tag):
                    headings.append({**title_row(text(node), [name, node.get("id")]), "level": int(tag[1])})
                if tag == "a" and node.get("href"):
                    target = link_target(name, node.get("href"))
                    if target:
                        targets.append((name, node.get("id"), target, role))
                if check_links and node.get("id") and (
                    {"footnote", "endnote"}.intersection(role)
                    or node.get("role") in {"doc-footnote", "doc-endnote"}
                    or (tag in {"aside", "li"} and node.get("id").startswith("fn"))
                ):
                    note_returns[name, node.get("id")] = {
                        link_target(name, link.get("href")) for link in node.iter()
                        if local(link.tag) == "a" and link.get("href")
                    }
        nav = []
        for name in navigation:
            for node in documents[name].iter():
                if local(node.tag) == "nav" and "toc" in node.get("{http://www.idpf.org/2007/ops}type", "").split():
                    nav.extend(title_row(text(item), link_target(name, item.get("href"))) for item in node.iter()
                               if local(item.tag) == "a" and item.get("href"))
        if not navigation:
            spine_node = next(node for node in opf.iter() if local(node.tag) == "spine")
            ncx = items.get(spine_node.get("toc"))
            if ncx is not None:
                name = path_of(ncx)
                for node in ET.fromstring(book.read(name)).iter():
                    if local(node.tag) == "navPoint":
                        label = next(child for child in node if local(child.tag) == "navLabel")
                        content = next(child for child in node if local(child.tag) == "content")
                        nav.append(title_row(text(label), link_target(name, content.get("src"))))
        result = {"spine": spine, "toc": nav, "body_headings": headings, "semantic_roles": roles}
        if check_links:
            names = set(book.namelist())
            bad = [target for _, _, target, _ in targets
                   if target[0] not in names or (target[1] and target[0] in indexed and indexed[target[0]][target[1]] != 1)]
            unreturned = [dst for origin, own, dst, role in targets if "noteref" in role
                          and (not own or (origin, own) not in note_returns.get(dst, set()))]
            result["link_check"] = {"links": len(targets), "toc_count": len(nav), "broken_targets": bad,
                                    "noterefs_missing_return": unreturned}
        return result


def fb2(path):
    root = ET.parse(path).getroot()
    sections = []
    for body in (node for node in root if local(node.tag) == "body"):
        for section in (node for node in body.iter() if local(node.tag) == "section"):
            title = next((node for node in section if local(node.tag) == "title"), None)
            if title is not None:
                sections.append({**title_row(text(title), section.get("id")), "body": body.get("name", "")})
    return {"sections": sections, "native_text_chars": sum(len(e.text or "") for e in root.iter() if local(e.tag) == "p")}


def delivery(epub_path, pdf_path):
    import fitz

    release = epub(epub_path, True)
    with fitz.open(pdf_path) as document:
        outline = document.get_toc(simple=False)
        unlinked = [label for _, label, page, target in outline if page < 1 and not target.get("uri")]
        destinations = document.resolve_names() if hasattr(document, "resolve_names") else {}
        internal = 0
        unresolved = []
        for page in document:
            for link in page.get_links():
                if link.get("kind") not in {fitz.LINK_GOTO, fitz.LINK_NAMED}:
                    continue
                target = link.get("page", -1)
                name = link.get("nameddest", link.get("name"))
                if target < 0 and name in destinations:
                    target = destinations[name].get("page", -1)
                if 0 <= target < document.page_count:
                    internal += 1
                else:
                    unresolved.append({"page": page.number + 1, "destination": name})
        result = {"epub": {"sha256": file_digest(epub_path), **release["link_check"]},
                  "pdf": {"sha256": file_digest(pdf_path), "bookmarks": len(outline),
                          "unlinked_bookmarks": unlinked, "internal_links": internal,
                          "unresolved_destinations": unresolved}}
    return result


def concordance(manifest, accepted):
    from translate import relevant_terms, structure_check

    units = manifest["units"]
    source_ids = [row["id"] for row in units]
    target_ids = [row["id"] for row in accepted]
    if source_ids != target_ids or len(set(source_ids)) != len(source_ids):
        raise ValueError("untranslated, repeated, or out-of-order unit in the accepted master")
    flags = []
    structure = []
    terms = manifest.get("terms", [])
    for source, target in zip(units, accepted):
        zh = target["zh"]
        if (issue := structure_check(source, zh)) is not None:
            structure.append({"id": source["id"], "finding": issue})
        for term in relevant_terms([source], terms):
            chinese = term["chinese"]
            options = chinese if isinstance(chinese, list) else [chinese]
            flags.append({"id": source["id"], "section": source["section"], "term": term["term"],
                          "scope": term.get("scope"), "expected": options,
                          "present": any(option in zh for option in options)})
    return {"total": len(units), "structural_holds": structure, "term_occurrences": flags,
            "term_flags": [row for row in flags if not row["present"]],
            "independent_whole_volume_review": "separate evidence required"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--edition-pdf", type=Path)
    parser.add_argument("--accepted", type=Path)
    args = parser.parse_args()
    path = args.source
    if args.accepted:
        out = concordance(read(path), read(args.accepted))
    elif args.edition_pdf:
        out = delivery(path, args.edition_pdf)
    else:
        suffix = path.suffix.casefold()
        if suffix == ".epub":
            witness = epub(path, False)
        elif suffix == ".fb2":
            witness = fb2(path)
        elif suffix == ".pdf":
            witness = native_pdf(path)
        elif suffix == ".doc":
            parsed = subprocess.run(["antiword", str(path)], text=True, capture_output=True, check=True).stdout
            witness = {"native_text_chars": len(parsed.strip()), "notes_tables_headings": "compare with source rendering"}
        else:
            parser.error("supported extensions: .epub .fb2 .pdf .doc")
        out = {"source_sha256": file_digest(path), "witness": witness}
    if args.out:
        write(args.out, out)
    else:
        print(encode(out))


if __name__ == "__main__":
    main()
