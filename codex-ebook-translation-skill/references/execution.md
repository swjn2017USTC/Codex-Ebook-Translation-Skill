# 本地批处理和复核

各命令中的 `scripts/` 相对本 skill。项目状态目录位于书籍工作目录内。调度代理提交队列后读阶段摘要，等待完成或具体阻塞。源图、输入、回执以及用量账本留在本地。可诊断的低风险异常由执行器恢复；未决的读法、认证和套餐额度交由主对话处理。

## 按章流水线

```bash
python3 scripts/pipeline.py book-manifest.json path/to/book-state --workers 3
python3 scripts/runtime.py status path/to/book-state
python3 scripts/runtime.py account-status path/to/book-state
```

书级清单有 `edition: {path, sha256}` 及依原书顺序列出的 `chapters`。每章用稳定 `id`，带既有 `units, terms, witnesses, source_holds` 及 `approval: {source, notes, terminology}`。三项核准后进入译校。等待局部源文或脚注证据时只暂停相关章。需要独立准备的章可固定 `unit_ids`，用 `approval_file` 指向原子写入的核准清单。其它章节运行期间，执行器能接纳已更新的核准文件。尚无就绪任务时保存断点，下一项核准后续跑。所有章通过后进度标为 `ready_for_volume_review`，由不同会话完成整卷审校。

如需同时做视觉源证，把 `positioned_witnesses` 指向该章定位清单。原页坐标全部保留。待审区域由默认整页任务进入同一账户队列；证实读法后，由源文审校员在核准文件中记录每个区域的 `approved_visual_receipts`。复用已核实的 OCR 文件和作业号。来源有实质差异时先解决读法再准入该章。

所有使用本执行器的项目共享账户执行位。独立复审优先；等待较久的底本与初译任务按等待时间获得执行位。429 会降档、冷却并腾出执行位，套餐用量耗尽时保留回执并暂停新派发。恢复账户前核实额度，使用 `resume-account` 的账户命令和独立的书籍续跑。默认保守档为 3。用 `tune_account.py jobs.json pilot-state` 在无其它任务占用时检查 3、4、5、6 的同载荷吞吐。每档达到至少两次满载，吞吐增长至少 10%、折算用量持平且无额度异常才继续。试验结束恢复基准档；只有端到端验收通过才采用更高档。未接入本执行器的 Codex 任务仍可能占用同一账户的额度。

完整核定术语是标准输入。试验用 `--experimental-payloads` 可使用稳定术语前缀、同章同快照的少量定向返工合并，以及重分包后的严格单元证据复用。复用要求同版次、原文及上下文、术语相同、候选文本哈希和独立复审回执匹配。使用新分包或新输入时先盲审至少 60 个有代表性的单元。视觉的 `--share-pages` 与流水线的 `--experimental-share-pages` 只变更整页分组，跨页对和区域坐标保持完整；启用前独立核查至少 60 个区域。

## 调度、用量和续跑

```bash
python3 scripts/runtime.py queue path/to/state path/to/jobs.json --workers 3
python3 scripts/runtime.py status path/to/state
python3 scripts/runtime.py report path/to/state
python3 scripts/runtime.py import path/to/state path/to/legacy-receipts.json
python3 scripts/runtime.py pause path/to/state
python3 scripts/runtime.py resume path/to/state
```

任务是 JSON 数组。每项含 `phase`、`scope`、`prompt` 和 `schema`，可另带 `images`（绝对路径）、`regions`（物理页与范围）和 `evidence`（输入版本或证明）。默认使用 ChatGPT 登录的独立 Codex 会话、GPT‑6 Luna high。模型改为对照时明确指定 `model` 和 `effort`。一次启动多个独立任务，同一状态目录使用一把队列锁。瞬时 429 和连接错误有界退避。遇套餐额度耗尽，暂停继续派发；当前调用若已返回完整回执，仍可复用。用户暂停时写入 `PAUSED`，待明确恢复后清除此标记并运行原命令。

账本按尝试记录 token、缓存和输出、耗时、阶段、线程、版本哈希及重试。报告按真实线程去重。已完成调用可以从回执修复中断的账本。推理 token 已含在输出中。折算只用于同费率对照，实际套餐扣减独立读取。关注每千独立验收单元或每万源字符的已知折算消耗，也记录表格、脚注密度和阶段墙钟耗时。

旧回执和外部事件导入清单每项含 `path`、`phase`、`scope`、`transport`。可以另带 `model`、`outcome`、`provider_job_id`、`billed_pages`。把 PaddleOCR、封面生图、主会话和译校各阶段分别记账，未提供的 token 保留为未知。账本文件只记输入摘要及关联范围；禁止写入凭据。预算和抽检以项目实际量校准。

## 原生底本、译校与终审

```bash
python3 scripts/inventory.py original.pdf --out native-witness.json
python3 scripts/translate.py approved-source.json path/to/translation-state --workers 3
python3 scripts/inventory.py approved-source.json --accepted path/to/translation-state/accepted-units.json --out concordance.json
python3 scripts/inventory.py reader.epub --edition-pdf reader.pdf --out edition-links.json
```

- `inventory.py` 支持 PDF、EPUB、FB2、旧 DOC。PDF 需要 PyMuPDF，旧 DOC 使用 antiword。程序列出 PDF 抽样文字层和书签、EPUB spine 和导航、FB2 原生章节。打印目录、正文标题、脚注和表格还须对底本核对。
- 确证的章节编号用 `structure.printed_prefix` 存下作者的精确形式，包含大小写及分隔号。它作为目标标题的前缀检查。正文印刷标题与导航编号有异文时，选择依据单独留存。
- `approved-source.json` 含 `edition: {path, sha256}`、可选的 `witnesses: [{path, sha256}]`、`source_holds: []`、有序 `units` 和 `terms`。单元必须有 `id, text, section, kind`，可带 `term_ids`、可读性所需的 `context`、`structure`、`required_literals`（如确证的罗马数字前缀）、`table_shape: [行, 列]` 与 `table_number_map`（只用于有底本依据的个别单元格等值数值约定，键为从 0 开始的 `行,列`）。表格使用制表符分列、换行分行。源注、编校注及已经研究核准的译者注正文分别作为稳定 ID 单元登记。涉及新译者注的局部提示注明已核准的 `verified_annotations`（含 `marker` 及证据）。保持源文单元和当前位置记录可追溯。
- 术语来自既有术语库和本书出版物核定。输入使用 `id, term, chinese, scope`，可选 `sections`、`forms` 和 `status`。用 `term_ids` 指明屈折、歧义或不能靠字符串可靠定位的条目。给模型发送按书卷与章节已经核定的完整适用快照，合并完全相同的行。当前按字符串进一步压缩的方案在翻译试跑中未达标，`--experimental-focused-terms` 仅用于试验。字符和 token 估算服务于分包，以用量账本为实际结果。
- `translate.py` 调用各自独立的初译、全批校对和修订会话。已验收单元由版本哈希绑定，`progress.json` 逐包更新，`accepted-units.json` 只含独立通过的译稿。遇源文或翻译争议，应在项目保留当前文字、问题和证据，由独立代理解决；标明未放行范围。复核结果与裁决措辞需要不同会话。
- `concordance.json` 提供确定性结构检查和术语候选冲突。整卷独立审校仍须读合稿，尤其是接缝、脚注连续性和跨章异译。校对候选处置后再生成阅读版。成品链接扫描应配合 EPUBCheck、PDF 实际样张及读者链接测试。
- 已有项目继续用自己的源证、旧回执和交付路径。把旧 actor 回执导入账本即可比较。需要使用新执行器时，将核准的新范围导出到新状态目录。旧范围保留原始验收及版次绑定，避免把旧项目稿重新送译。

## OCR 分区与恢复

```bash
python3 scripts/visual.py ocr-resume ocr-jobs.json path/to/state
python3 scripts/visual.py plan positioned-witnesses.json path/to/state
python3 scripts/runtime.py queue path/to/state path/to/state/visual-jobs.json
python3 scripts/visual.py follow-up positioned-witnesses.json path/to/state
python3 scripts/runtime.py queue path/to/state path/to/state/visual-follow-up.json
```

Pillow 用于校验几何和无缩放裁图。OCR 任务清单含 `jobs`，每项写 `physical_pages, status, job_id, verified_pages, archive_checked`。多份独立证据用 `lane` 区分。命令按同一证据线去重，只计算待查询、待核归档和应补交的页；提交使用已有授权路线。

定位清单含 `edition_sha256, pages, joins`。每页有 1 起始的 `page`、明确的 `page_type`、原图绝对路径 `image` 与 `image_sha256`、`ocr_versions` 和两份 `primary, secondary` 块数组。版面上保留接缝时应逐行提供第二份证据。每块有 `role, text, bbox`；`bbox` 用原栅格左上角为原点的像素坐标，`context_bboxes` 可包括脚注标记、图例或表格单位。页眉、页脚、纸页码和借阅戳单独标明；遇布局不清，应把该区域列入人工确认。接缝 `joins` 明确列出各端的页、图和坐标，以及要确认的读法。缺少可靠的另一条证据时会生成整页需求。

复核保留所有必须检查的差异、脚注和版面，并按页型抽核 5% 的吻合普通文字。发现同错时扩扫相同页型。每次收件再执行 `follow-up`，按原图、OCR、区域与任务证明复用结果；全页仍未解决的范围保持待查。整理底本时保存原有锚点、合并前后物理页及人工取舍证据。仅有机器吻合与区域状态汇总时，仍须通过底本覆盖和连续性审查。

默认附上目标所在的整页。使用 `--crop-page-type 页型` 仅对已经通过试跑的页型附局部原图，`plan` 和 `follow-up` 使用同一组参数。跨页接缝只有在关联区域均完整入镜且该页型已放行时才用裁图。


## 试跑与启用

```bash
python3 scripts/benchmark.py translation translation-fixture.json pilot-translation --workers 2
python3 scripts/benchmark.py visual vision-fixture.json pilot-visual --workers 2
```

冻结已验收书页的副本，每种试验各 60 个不同 ID。译校候选与对照用同一批原文，视觉用同一区域请求，分别发送裁图和整页。使用独立 GPT‑6 Luna high 盲审，提交完整判断和对照回执。对照尽量复现现有方式；例如术语负载的对照计量只覆盖该变量，两个读图流程的比较只覆盖测试页型。启用被测改法要求无新增实质错误、盲审质量持平、折算消耗至少下降 15%、同并发完成至多慢 15%。中断后复用结果，墙钟比较另取完整测量。缩小术语负载或裁图的结果没有达标时，正式任务沿用原路线。可先采用与模型输入无关且经本地回放验证的账本、缓存去重和确定性检查。

视觉试验的每个 `regions` 项必须引用原版整页栅格和该坐标系的目标框。只有确实要复核整页时才把目标框设为全页，并显式注明原因。译校和视觉的盲审成本单列，同一次试验两边使用等量并发且保持相同工作范围。

速度优化包括源准备、首批独立通过、端到端墙钟、每小时验收数、每千单位折算消耗、重试和模型缓存命中。已归档的 OCR 回放与实际付费 OCR 分项。用原生电子书和扫描书的冻结样本测试。质量要求为无新增实质错误、盲审持平与交付文件核验通过；整套启用要求墙钟至少缩短 10%、单位用量持平或下降。相近方案的墙钟差在 5% 以内时选用量较低的。
