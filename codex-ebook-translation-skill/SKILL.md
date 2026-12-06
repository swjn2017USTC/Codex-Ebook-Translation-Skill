---
name: codex-ebook-translation-skill
description: Translate complete books into Chinese, especially politics, history, philosophy, and social theory. Reconstruct source editions, research and reuse terminology, independently review translations, and deliver EPUB and XeLaTeX PDF. Also use to resume or correct a book produced with this workflow. Skip short excerpt translation.
metadata:
  short-description: Full-book Chinese translation with source and edition checks
---

# Codex Ebook Translation Skill

Work from the user's edition. Keep the original, source readings, terminology decisions, reviewed translation, and reading files identifiable and recoverable.

## Start or resume

- Use the user's project location. Find an existing book project before starting another. Otherwise use a separate directory per book under a shared `book-translations/` folder in the chosen workspace. Keep credentials and book data out of installed skill folders and shared repositories.
- Confirm what files and formats the task calls for. Check where the actual source, known checkpoints, and requested deliverables are. Record editions, source hashes, output formats, and any OCR upload authorization. Rehash changed inputs before resuming.
- The main agent coordinates and integrates. Give terminology research, visual reading, translation, and independent review to delegated workers. Prefer GPT-6 Luna at high reasoning when available. Respect a specified model and effort, verify the route once with a small test, and obtain agreement before changing an explicitly required route. Keep translator and reviewer in separate sessions. An independent review receives the original and the candidate, with scope and terms, so it can make its own judgment.
- For multi-chapter work, use the [chapter pipeline and shared account queue](references/execution.md#按章流水线). Release each approved chapter to translation while source preparation runs ahead. Read compact stage summaries and reuse exact receipts. Keep full-volume review and edition QA after chapter coverage. Enable alternative batching and higher concurrency with matched pilot evidence.

## Establish the source

1. For EPUB, follow the spine and inspect contents, HTML, effective emphasis, note links, and assets. For an editable document, extract text and compare headings, footnotes, tables, and other content that conversion may drop. Skip OCR for usable digital text unless the user asks for an independent OCR witness. For PDF, test the text layer on normal pages, headings, and notes before selecting a route. A selectable-text layer can itself be OCR.
2. Use an authorized cloud OCR provider such as PaddleOCR-VL when requested and available. Process locally if local-only was requested or the user allows a local fallback. Get authorization that covers the actual books and service before a cloud upload. Keep original pages and tool identifiers, page coverage and failed ranges. Recheck only missing or suspect pages. Compare positioned witnesses locally and send proven regions with their note, join, and table context when that route passes its pilot. See [source and review](references/source-and-review.md) for coverage and exceptions.
3. Give each paragraph, heading, note and asset a stable ID and exact locator. Preserve a diplomatic source reading and a separate reader structure. Match the actual printed contents and chapter openings to their source IDs. Keep the original Roman-numeral form, including case and delimiter, at the correct level. Where the two original labels differ, record both and use the agreed reader policy. Separate real introductory bylines or editorial blocks by source role. Keep running headers, folios, and scan markings outside the reading text.

## Translate and review

4. Load the relevant [terminology partitions](references/terminology-library.md). Research names, events, concepts and titles of books, papers and articles before freezing decisions that affect many chapters. Keep sources and applicability with each decision. For philosophical concepts, check available published translations, including English when a Chinese form is uncertain. Record whether a mapping is direct, contextual, distinct, or unresolved. Batch new research and freeze a small, dated snapshot for the next units.
5. Assign bounded, disjoint units, with nearby original context when it affects meaning. Require one complete Chinese result per source ID. Preserve claims, qualifications, voices, quotations, emphasis and all source material. Add a labeled translator note only where it helps readers understand a concrete reference or difficulty. Cite evidence for factual annotations and keep their IDs separate from original notes.
6. Preflight IDs, anchors, numbering and table data. Independently compare each complete batch against its original and active terms. Require findings grounded in the current wording or a precise source omission. Send only affected units to revision and fresh independent review. Resolve recurring disagreements from the exact current text and scoped terms. Before release, have each volume reviewed as a whole, including joins, hierarchy and concordances. Report drafted, independently accepted, and total units. Mark provisional totals explicitly.

## Produce, repair and deliver

7. Assemble one accepted Chinese master. Build each requested reading edition from that master. Arrange chapter-end EPUB notes with return links and a clickable PDF contents page when making those formats. Exercise the actual files as described in [editions and QA](references/editions-and-qa.md). Use commissioned or generated cover artwork if requested and typeset its text separately. Add the author's name, title and subtitle in the forms requested by the user.
8. Preserve an accepted release before revising it. Bind corrections to the exact old version, rebuild affected artifacts from the corrected master, and verify the specific changed title, text, note, or layout in the final outputs. Reuse independent review evidence for unchanged scopes. Deliver the requested outputs at the agreed location. For a local desktop workflow, use the user's Downloads directory if requested or customary, with the Chinese title, volume and subtitle as the filename stem. Check the final paths and hashes. When a file differs, retain it or preserve a prior revision before replacing a verified copy that belongs to this task.

Save a progress record with accepted counts, current holds, stage inputs and output hashes. On interrupted work, check pending job IDs and reuse accepted results whose exact inputs still match. Stop when the user pauses, preserve completed work and resume only at their direction. Distinguish an unverified source reading, a translator choice, and a pending file check in the report.
