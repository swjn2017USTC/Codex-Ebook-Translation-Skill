---
name: codex-ebook-translation-skill
description: Translate complete books into Chinese, especially politics, history, philosophy, and social theory. Reconstruct source editions, research and reuse terminology, independently review translations, and deliver EPUB and XeLaTeX PDF. Also use to resume or correct a book produced with this workflow. Skip short excerpt translation.
metadata:
  short-description: Full-book Chinese translation with source and edition checks
---

# Codex Ebook Translation Skill

Work from the user's edition. Keep the original, source readings, terminology decisions, reviewed translation, and reading files identifiable and recoverable.

## 原生执行入口

默认按[原生队列与按证据复用](references/native-v2.md)执行。只用原生 GPT-6 Luna high 会话认领译校，主对话负责预算、争议和交付。首选已有交接清单、已验收单元和冻结主稿。原文、译文和完整回执只写项目目录。保留全文终审和出版验收。未获翻译授权的电子化成果停留在交接阶段。

## Start or resume

- Use the user's project location. Find an existing book project before starting another. Otherwise use a separate directory per book under a shared `book-translations/` folder in the chosen workspace. Keep credentials and book data out of installed skill folders and shared repositories.
- Confirm what files and formats the task calls for. Check where the actual source, known checkpoints, and requested deliverables are. Record editions, source hashes, output formats, and any OCR upload authorization. Rehash changed inputs before resuming.
- The main agent coordinates and integrates. Give terminology research, visual reading, translation, and independent review to delegated workers. Prefer GPT-6 Luna at high reasoning when available. Respect a specified model and effort, verify the route once with a small test, and obtain agreement before changing an explicitly required route. For an explicitly requested native subagent route, use the native launcher for each delegated stage and queue pending units if that route is temporarily unavailable. Keep translator and reviewer in separate sessions. An independent review receives the original and the candidate, with scope and terms, so it can make its own judgment.
- **Always pass `--disable plugins` when launching a batch worker with `codex exec`.** Each CLI cold start can download the remote plugin catalog again. The bundled runner applies the flag by default. This applies to batch CLI workers launched from a desktop chat as well. See [execution](references/execution.md#调度用量和续跑) for custom launchers.
- For multi-chapter work, use the [ready-chapter queue](references/execution.md#桌面原生委派) with native desktop workers (the CLI queue is for legacy workflows). Let workers write receipts directly and use compact progress checkpoints. Release each approved chapter while source preparation runs ahead. Keep full-volume review and edition QA after chapter coverage. Use matched pilots before changing model input, visual scopes or concurrency.

## Establish the source

1. For EPUB, follow the spine and inspect contents, HTML, effective emphasis, note links, and assets. For an editable document, extract text and compare headings, footnotes, tables, and other content that conversion may drop. Skip OCR for usable digital text unless the user asks for an independent OCR witness. For PDF, test the text layer on normal pages, headings, and notes before selecting a route. A selectable-text layer can itself be OCR.
2. Use an authorized cloud OCR provider such as PaddleOCR-VL when requested and available. Process locally if local-only was requested or the user allows a local fallback. Get authorization that covers the actual books and service before a cloud upload. Keep original pages and tool identifiers, page coverage and failed ranges. Match independent OCR witnesses in the original raster coordinates. Keep full-page evidence for risky layouts and use only crop routes that passed a matched pilot. See [source and review](references/source-and-review.md) for coverage and exceptions.
3. Give each paragraph, heading, note and asset a stable ID and exact locator. Preserve a diplomatic source reading and a separate reader structure. Match the actual printed contents and chapter openings to their source IDs. Keep the original Roman-numeral form, including case and delimiter, at the correct level. Where the two original labels differ, record both and use the agreed reader policy. Separate real introductory bylines or editorial blocks by source role. Keep running headers, folios, and scan markings outside the reading text.

## Translate and review

4. Load the relevant [terminology partitions](references/terminology-library.md). Research names, events, concepts and titles of books, papers and articles before freezing decisions that affect many chapters. Keep sources and applicability with each decision. For philosophical concepts, check available published translations, including English when a Chinese form is uncertain. Record whether a mapping is direct, contextual, distinct, or unresolved. Batch new research and freeze a small, dated snapshot for the next units.
5. Assign bounded, disjoint units, with nearby original context when it affects meaning. Require one complete Chinese result per source ID. Preserve claims, qualifications, voices, quotations, emphasis and all source material. Add a labeled translator note only where it helps readers understand a concrete reference or difficulty. Cite evidence for factual annotations and keep their IDs separate from original notes.
6. Preflight IDs, anchors, numbering and table data. Independently compare each complete batch against its original and active terms. Require findings grounded in the current wording or a precise source omission. Send only affected units to revision and fresh independent review. Resolve recurring disagreements from the exact current text and scoped terms. Before release, have each volume reviewed as a whole, including joins, hierarchy and concordances. Report drafted, independently accepted, and total units. Mark provisional totals explicitly.

## Produce, repair and deliver

7. Assemble one accepted Chinese master and build the requested reading editions from it. Default to original image-generated cover art with the exact title, subtitle and author separately typeset. Place the translation notice and any available source copyright page on separate reading pages. Start chapters on fresh pages, flow subsections within their chapter, and indent all Chinese prose paragraphs by two characters, including chapter and section openings. Make every formal heading independently reachable. Use the PDF footnote number itself to link back to the body reference and retain EPUB note round trips. Verify the final covers, page openings, navigation and notes using [editions and QA](references/editions-and-qa.md).
8. Preserve an accepted release before revising it. Bind corrections to the exact old version, rebuild affected artifacts from the corrected master, and verify the specific changed title, text, note, or layout in the final outputs. Reuse independent review evidence for unchanged scopes. Deliver the requested outputs at the agreed location. For a local desktop workflow, use the user's Downloads directory if requested or customary, with the Chinese title, volume and subtitle as the filename stem. Check the final paths and hashes. When a file differs, retain it or preserve a prior revision before replacing a verified copy that belongs to this task.

Save a progress record with accepted counts, current holds, stage inputs and output hashes. On interrupted work, check pending job IDs and reuse accepted results whose exact inputs still match. Stop when the user pauses, preserve completed work and resume only at their direction. Distinguish an unverified source reading, a translator choice, and a pending file check in the report.
