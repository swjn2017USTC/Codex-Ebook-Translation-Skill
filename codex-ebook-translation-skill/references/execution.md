# 本地批处理和复核

各命令中的 `scripts/` 相对本 skill。项目状态目录位于书籍工作目录内。调度代理提交队列后读阶段摘要，等待完成或具体阻塞。源图、输入、回执以及用量账本留在本地。可诊断的低风险异常由执行器恢复；未决的读法、认证和套餐额度交由主对话处理。

## 桌面原生委派

在 Codex 桌面中使用原生子智能体时，主对话初始化一次书级队列。三个工作位由源文、译稿和独立审校任务按实际就绪情况使用。把 `claim`、本地回执路径和下一项认领交给工作者。模型仍按原微批取阅，独立复审优先发放。主对话以检查点、约八分钟进度汇报或阻塞通知为更新点，读取 `compact` 的游标增量。队列脚本只管本地状态，不会启动模型。

```bash
python3 scripts/desktop.py init path/to/state book-manifest.json --native-root UUID --policy POLICY_VERSION
python3 scripts/desktop.py native-thread root-chat-uuid /root/worker
python3 scripts/desktop.py claim path/to/state translator worker-name --thread native-thread-id
python3 scripts/desktop.py submit path/to/state receipt.json
python3 scripts/desktop.py compact path/to/state --after 0
python3 scripts/desktop.py accepted path/to/state
```

书级清单与下文 CLI 共用。需等待源文核准的章先固定 `unit_ids`，由 `source` 工作位提交或用 `approve STATE CHAPTER APPROVAL` 写入核准。`positioned_witnesses` 引用的视觉回执已验收才准入。`claim` 返回本项的 `job, lease, worker, thread, input_sha256` 和已固定的输入。完整回执原样带回这五项，填 `outcome: complete`、`artifact: {path, sha256}`、领取时给出的 `source_sha256`，独审另带 `candidate_sha256`。译稿产物用 `units: [{id, zh}]`，独审用 `passed_ids` 与 `issues`，问题项锚定当前正本或候选原句。同一单元两轮提出实质问题后，由新的 `adjudicator` 和另一个独立审校会话处置。整卷由 `volume_reviewer` 复核合稿，核准回执包含已验收单元清单的 `accepted_sha256`、全部 `passed_ids` 和空的 `issues`，主稿仍需绑定整卷审校回执。工作者保存回执后可直接认领下一项。

需要本机证据时提交 `outcome: blocked` 和简短 `reason`。`renew STATE JOB LEASE` 可延长未完成任务，`recover STATE` 释放过期任务，已接收的回执可幂等重放。先解决记录中的阻塞，再用 `requeue STATE JOB` 重开。用户暂停后停止工作者，从 `runtime.py pause STATE` 写入的 `PAUSED` 恢复时再检查未确认的执行记录。不要重派已完成的精确范围。

## 按章流水线

```bash
python3 scripts/pipeline.py book-manifest.json path/to/book-state --workers 3
python3 scripts/runtime.py status path/to/book-state
python3 scripts/runtime.py account-status path/to/book-state
```

书级清单有 `edition: {path, sha256}` 及依原书顺序列出的 `chapters`。每章用稳定 `id`，带既有 `units, terms, witnesses, source_holds` 及 `approval: {source, notes, terminology}`。三项核准后进入译校。等待局部源文或脚注证据时只暂停相关章。需要独立准备的章可固定 `unit_ids`，用 `approval_file` 指向原子写入的核准清单。其它章节运行期间，执行器能接纳已更新的核准文件。尚无就绪任务时保存断点，下一项核准后续跑。所有章通过后进度标为 `ready_for_volume_review`，由不同会话完成整卷审校。

如需同时做视觉源证，把 `positioned_witnesses` 指向该章定位清单。原页坐标全部保留。待审区域由默认整页任务进入同一账户队列；证实读法后，由源文审校员在核准文件中记录每个区域的 `approved_visual_receipts`。复用已核实的 OCR 文件和作业号。来源有实质差异时先解决读法再准入该章。

所有使用本执行器的项目共享账户执行位。独立复审优先；等待较久的底本与初译任务按等待时间获得执行位。429 会降档、冷却并腾出执行位，套餐用量耗尽时保留回执并暂停新派发。恢复账户前核实额度，使用 `resume-account` 的账户命令和独立的书籍续跑。默认保守档为 3。用 `tune_account.py jobs.json pilot-state` 在无其它任务占用时检查 3、4、5、6 的同载荷吞吐。每档达到至少两次满载，吞吐增长至少 10%、折算用量持平且无额度异常才继续。试验结束恢复基准档；只有端到端验收通过才采用更高档。帐户之外的 Codex 任务仍可能影响实际限流。

完整核定术语是标准输入。`--reuse-reviewed-units` 单独启用精确单元证据复用，核对版次、原文、邻接上下文、全量适用术语、候选哈希和不同会话的独立回执。试验用 `--experimental-payloads` 才改用术语前缀及同章小范围返工归并。新分包或输入先盲审至少 60 个代表单元。视觉的 `--share-pages` 与流水线的 `--experimental-share-pages` 只供整页分组试验。

## 调度、用量和续跑

**批量后台每次启动模型工作进程时都要加 `--disable plugins`。** 自带执行器自动添加。自写 shell、Python 或其他调度程序时，显式使用 `codex exec --disable plugins`，把选项放在 `--` 之前。翻译、审校、返修和视觉复核走同一个批处理规则。从 Codex 页面直接委派的原生子智能体沿用页面的设置。

```bash
python3 scripts/runtime.py queue path/to/state path/to/jobs.json --workers 3
python3 scripts/runtime.py status path/to/state
python3 scripts/runtime.py report path/to/state
python3 scripts/runtime.py import path/to/state path/to/legacy-receipts.json
python3 scripts/runtime.py pause path/to/state
python3 scripts/runtime.py resume path/to/state
```

任务是 JSON 数组。每项含 `phase`、`scope`、`prompt` 和 `schema`，可另带 `images`（绝对路径）、`regions`（物理页与范围）和 `evidence`（输入版本或证明）。默认使用 ChatGPT 登录的独立 Codex 会话、GPT‑6 Luna high。模型改为对照时明确指定 `model` 和 `effort`。一次启动多个独立任务，同一状态目录使用一把队列锁。瞬时 429 和连接错误有界退避。遇套餐额度耗尽，暂停继续派发；当前调用若已返回完整回执，仍可复用。用户暂停时写入 `PAUSED`，待明确恢复后清除此标记并运行原命令。

CLI 记每次尝试，原生记录以线程与响应 ID 去重。同一线程可能有多个工作阶段。`runtime.py collect-native STATE usage-scope.json` 可导入原生记录，清单指定 `root_session_id`、带时区的 `from, until` 和 `threads` 映射。每个线程写 `phase, scope`，可按 `turns` 覆盖。只接收经核对的范围和线程，保留最新完整的实际用量，不复制会话消息、原文或工具输出。旧回执用于恢复中断账本。推理 token 已含在输出中。标准费率折算用来比较流程，实际账户额度以单独快照为准。

旧回执和外部事件导入清单每项含 `path`、`phase`、`scope`、`transport`。可另带 `model`、`outcome`、`attempt_id`、`response_id`、`provider_job_id`、`billed_pages`。分别登记本机与云端 OCR、图像生成和译校用量。账户快照另用 `record_type: account_snapshot`。未提供的 token 保留为未知。比较每千验收单元或每万源字符的用量、脚注和表格密度及阶段墙钟。禁止写入凭据。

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

桌面视觉工作者直接读取 `plan` 输出的整页任务，并用 `python3 scripts/visual.py submit-native claim.json STATE` 固定回执。`claim.json` 提供 `plan: {path, sha256}`、任务的 `scope`、原生工作者 `thread` UUID、`model: gpt-6-luna`、`effort: high`、实际附件顺序的 `images_sha256`，以及内联 `result` 或 `result_file: {path, sha256}`。结果逐 ID 返回 `reading, status, note`。可用 `phase` 区分同名任务。审批清单用返回的 `receipt_key` 对应各目标。用量从 `collect-native` 另取。遇缺证、目标遗漏或附件变化，队列保留待查。

复核保留所有必须检查的差异、脚注和版面，并按页型抽核 5% 的吻合普通文字。发现同错时扩扫相同页型。每次收件再执行 `follow-up`，按原图、OCR、区域与任务证明复用结果；全页仍未解决的范围保持待查。整理底本时保存原有锚点、合并前后物理页及人工取舍证据。仅有机器吻合与区域状态汇总时，仍须通过底本覆盖和连续性审查。

默认附目标所在的整页，像素相同的底图在一个任务内只附一次，每个判断仍有独立的区域坐标。脚注、接缝、表格、章首及疑难版面保留完整原页。普通正文的 `--crop-page-type 页型` 必须同时给 `--crop-pilot-report`，指定同页型通过的成对盲审回执。`plan` 与 `follow-up` 使用同一组参数。未决裁图升级为整页。相互矛盾的读法须全页送第三会话裁决，普通后续回执不能消除冲突。

本机首轮对照中，裁图节省用量，但新增了跨页、脚注和个别普通行的漏读或未决结果。单独复验数字表行时两边读法一致，裁图仍未满足实际计量的节省门槛。通用流程使用整页；采用已验证的页内定位、OCR 恢复、范围去重与复核记录。

## 试跑与启用

```bash
python3 scripts/benchmark.py translation translation-fixture.json pilot-translation --workers 2
python3 scripts/benchmark.py visual vision-fixture.json pilot-visual --workers 2
```

日文样本用 `--translation-protocol stable-terms` 比较同一份完整冻结术语放在不同位置的成本。视觉用 `--visual-protocol compact` 比较全文转录与精确候选确认，或用 `--visual-protocol crop-ordinary` 比较单一普通页型下的整页与裁图。两路同范围、新鲜启动，并用原页做独立盲审。候选未决时的整页复核计入候选臂，共用盲审成本等分，重新启动的试验不沿用前一轮墙钟。达到质量、用量和墙钟门槛后才考虑启用。

冻结已验收书页的副本，每种试验各 60 个不同 ID。译校候选与对照用同一批原文，视觉用同一区域请求，分别发送裁图和整页。使用独立 GPT‑6 Luna high 盲审，提交完整判断和对照回执。对照尽量复现现有方式；例如术语负载的对照计量只覆盖该变量，两个读图流程的比较只覆盖测试页型。启用被测改法要求无新增实质错误、盲审质量持平、折算消耗至少下降 15%、同并发完成至多慢 15%。中断后复用结果，墙钟比较另取完整测量。缩小术语负载或裁图的结果没有达标时，正式任务沿用原路线。可先采用与模型输入无关且经本地回放验证的账本、缓存去重和确定性检查。

视觉试验的每个 `regions` 项必须引用原版整页栅格和该坐标系的目标框。只有确实要复核整页时才把目标框设为全页，并显式注明原因。译校和视觉的盲审成本单列，同一次试验两边使用等量并发且保持相同工作范围。

速度优化包括源准备、首批独立通过、端到端墙钟、每小时验收数、每千单位折算消耗、重试和模型缓存命中。已归档的 OCR 回放与实际付费 OCR 分项。用原生电子书和扫描书的冻结样本测试。质量要求为无新增实质错误、盲审持平与交付文件核验通过；整页共享试验要求墙钟至少缩短 10%、折算用量至少下降 15%。相近方案的墙钟差在 5% 以内时选用量较低的。

本机第二轮试跑采用 3 路作为标准档。4 路校准提速，但实测单位折算用量上升。整页归并缩短了视觉复核墙钟，却新增了待查区域与误读。完整译校对照也未满足合并提速与用量门槛。按章就绪释放、共享执行位、精确回执与原页复用、并行打包已通过本地检查；模型输入和整页分组的试验开关保持关闭。

日本史冻结译校样本的 60 单元对照中，完整术语的稳定前缀候选在 r02 中折算用量下降约 4.0%，44 项完成裁决，16 项未决，已发现 1 处新增实质问题。精确单元复用与模型输入改动分别启用，生产采用完整适用术语的标准输入。

同书的 60 区域对照中，紧凑回执 27 次返回可核验的 OCR 候选哈希，折算用量上升约 3.8%，新增 4 处实质问题。继续使用原页及生产全文回执。把短回执省下的显式输出、模型推理及额外盲审合并衡量。
