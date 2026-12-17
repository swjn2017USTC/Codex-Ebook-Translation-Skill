# Codex Ebook Translation Skill

这是一个给 Codex 用的书籍翻译技能。它适合从手头的电子书或扫描本做中文译本，尤其是带脚注、索引和大量专名的政治、历史、哲学书。交付可以是中文 Markdown，也可以加做 EPUB 和 XeLaTeX PDF。

做一本长书时，最容易出问题的是交接。扫描页提取出来的字看着没问题，合起来可能漏句。两个分段各译得通，接起来却可能重复。正文标题少了章号，原书目录又是齐的。这个技能把这些检查放回具体文件和页码，方便发现问题后只重做相关部分。

仓库里有技能说明、术语库脚本，以及按章处理、独立审校、续跑和出书的本地工具。安装以后，把底本和要求交给 Codex。书稿、OCR 结果、回执和成品保存在你选的项目目录里。

12 月 17 日更新了长书续跑。换了底本、改了术语或重新分包时，Codex 可以核对上次的译稿和独立审校记录，列出哪些段落可以沿用、哪些需要重审。详见[更新日志](CHANGELOG.md)。

## 安装

### 给自己安装一份

在 Codex 里用 `$skill-installer`，让它从本仓库的 `codex-ebook-translation-skill` 目录安装。可以直接发这一句。

> $skill-installer 请从 https://github.com/swjn2017USTC/Codex-Ebook-Translation-Skill 安装 `codex-ebook-translation-skill` 目录里的技能。

也可以手动装。下面这段适用于 macOS、Linux 或 WSL 的终端。它会先克隆仓库，再把一个完整的技能目录放到用户级技能位置。已有同名技能时，先比较版本，留存旧版再更新。

```sh
git clone https://github.com/swjn2017USTC/Codex-Ebook-Translation-Skill.git
cd Codex-Ebook-Translation-Skill
mkdir -p "$HOME/.agents/skills"
if [ -e "$HOME/.agents/skills/codex-ebook-translation-skill" ] ||
   [ -L "$HOME/.agents/skills/codex-ebook-translation-skill" ]; then
  printf '%s\n' '已有同名技能，请先保留旧版再更新。'
else
  cp -R codex-ebook-translation-skill "$HOME/.agents/skills/"
fi
```

只想在一处使用时，可以把同一个技能目录放进工作仓库的 `.agents/skills/`。回到相应工作目录，输入 `$codex-ebook-translation-skill` 或在技能选择器里找 **Codex Ebook Translation Skill**。安装后还找不到，可重启 Codex 再试。自定义技能的发现规则见 [Codex 官方说明](https://learn.chatgpt.com/docs/build-skills#where-codex-loads-local-skills)。

从旧版升级时，先把 `political-book-translation` 的备份移出 Codex 的技能扫描目录，再安装新目录，避免同一流程被加载两次。已有书籍继续用原项目、术语库和回执。采用新执行器时，让 Codex 把已核实的新范围导出到自己的状态目录，并复用可验证的旧回执。

### 需要准备哪些工具

按任务装即可。先做 Markdown 可以少装很多东西。

| 要做的事 | 能用到的工具 |
|---|---|
| 处理原生 EPUB | Codex 的本地文件访问。通常用 ZIP 和 HTML 解析器检查阅读顺序、注释和插图，也可用 Pandoc 做辅助转换 |
| 查看 PDF 文字层和渲染页 | Poppler 或 PyMuPDF。先抽看正文、目录、脚注，才知道文字层是否可靠 |
| 对扫描件做 OCR | 可用的本机 OCR，或已授权的 PaddleOCR-VL 等服务。账号和服务配置由运行环境提供 |
| 分批翻译、校对和看扫描页 | 新版桌面队列要求原生 GPT-6 Luna high 子智能体。旧版 CLI 执行器需要已登录的 Codex CLI。桌面队列默认有 3 个工作位，CLI 默认按账户共享 3 个执行位。视觉任务需要模型支持图像 |
| 整理共享术语和运行脚本 | macOS、Linux 或 WSL 上的 Python 3.12。术语脚本只用标准库，按章执行器和视觉规划需要 Pillow，PDF 盘点与成品链接检查需要 PyMuPDF |
| 出 EPUB 和 PDF | Pandoc 便于转换。PDF 还需要 XeLaTeX、中文排版宏包如 `ctex`、本机中西文字体 |
| 检查成品 | EPUBCheck、可开 EPUB 的独立阅读器，以及能查 PDF 目录和注释链接的阅读器或工具 |

先让 Codex 检查实际环境。模型名称、OCR 接口和服务配额可能变动。如果你指定了模型或数据上传范围，它应按这个要求工作，遇到限制时说明影响到了哪一步。

## 第一次怎么提要求

### 手头有 EPUB

在 Codex 中选能访问原文件的工作目录，然后提供底本的实际路径。

> 用 $codex-ebook-translation-skill 把 `./inputs/示例著作.epub` 翻译成中文。先清点原书目录、章内小节和注释，再开始翻译。每批独立校对，最后全书审校。保留原注，必要的译注加「译者注」。交付中文 Markdown、EPUB 和 PDF。每次更新写已验收的翻译单元数和全书总数。

原生 EPUB 通常直接提取。页序以 spine 为准，不能靠 XHTML 文件名判断。遇到大小写的罗马数字、章首说明、未写进原目录的小节，可以在这条请求里交代希望如何呈现。

### 手头是 PDF

> 用 $codex-ebook-translation-skill 翻译 `./inputs/示例扫描本.pdf`。先检查文字层。允许使用本机 OCR。请对照差异页、脚注、目录和跨页接缝，保持原章号。无法确认的原注落点放章末并说明。先给我进度和审校后中文稿，待我决定是否加做阅读版。

需要云端 OCR 时，可以另说哪些书或页允许提交、允许用什么服务。密钥由本机环境或凭据管理器提供。检查凭据时只确认是否可用，避免打印值或把它写进提示词、日志和仓库。

### 翻到一半额度用完了

> 从 `./book-translations/示例著作/` 继续。先读保存的进度、术语快照和独立审校记录。查清上一批是否还在跑。已有审核通过的批次沿用，将没完成的分开安排。汇报验收数和总数。

长书建议保留项目目录。继续时最有用的是上一轮确切的底本、单元记录和通过校对的译稿。仅有一句「已翻至第八章」很难判断脚注、下一段开头或术语纠正是否已合进去。

## 实际会怎么做

1. **先弄清底本。** 保存原件和版本信息，列出正文、附录和索引。扫描本把文字层、OCR 和原页各自留档。跨页的正文与脚注要找齐两端。
2. **整理术语。** 从共享库读适用的分区，联网补查未解决的名字、事件、书名和概念。每批使用按卷章核定的完整术语快照。正式外语译本与二手研究里的词有据可对应时记录缘由，义项不同则分开保存。
3. **按章翻译和校对。** 一章的底本、注释与术语核准后即可开始，其他章节同时准备。先查漏段、脚注锚点和表格数字，再由独立会话对照原译。返工按问题单元安排，整卷合稿后仍要通读跨页拼接、术语和注释。
4. **从同一中文稿出书。** EPUB 和 PDF 可以同时构建。正文首行缩进两字，章首、节首都一样。正式章另起一页，章内各节顺排，照样保留各节的跳转位置。译本说明和原书已有的版权页各自成页。EPUB 注释在章末，PDF 优先放页下注，点注号可回到正文。同一条注释有多处引注时，各处都有返回链接。
5. **验证和交付。** EPUBCheck 检查格式，再打开文件试跳转。PDF 要核对目录目标、章节样张、脚注和缺字。如果要求复制到下载目录，文件用中文书名、卷号和副标题命名，并核对复制后的内容。

如果原书正文只有章名，目录给了 `II.`，先记录这两个读法。用户希望读者版按原目录编号时，正文标题、EPUB 导航和 PDF 目录要一起改。旧底本的原样仍可对查。

日文竖排本会先把两路 OCR 映射到同一原页，按从右到左的列位对齐，再比较文字。分栏不清、只有一路证据、注号在栏侧或正文和注释跨页时，都保留整页供复核。历史地图和文物图保留原图几何与字形，可按坐标加中文说明。表格逐格核对后尽量重排成可选中文字的表格。

## 进度、额度和续跑

翻译长书时，让 Codex 报告已译、独立验收和总单元数。底本尚有疑点的章节单独挂起，已经具备条件的章节照常推进。429 限流时共享队列降档和退避；额度耗尽时先保留回执。OCR 恢复会列出应查询原作业、应核验归档和应补交的页。实际上传沿用你授权的服务与范围。

用桌面原生子智能体时，`desktop.py` 管理任务认领、回执和中断恢复。主对话可只读取上次汇报以来的变更。用 CLI 批量跑时，执行器会加上 `--disable plugins`，避免每次启动工作进程都拉取插件目录。

### 从旧稿继续

> 请先核对上次的交接清单和独立审校记录。告诉我能沿用多少单元，哪些需要重审，预计还要多少折算用量。保留旧状态，另建目录继续。全书完成后再做独立终审。

例如，改了一个人名的译法，可以用术语索引查出涉及哪些段落。只有逐段核实过术语依赖，才会把复审范围缩到这些段落。依赖记录不完整时，按整份适用术语表判断。旧稿缺少独立会话证据时，仍可供核对，验收数只计入有充分证据的单元。

新版队列从本机 `~/.codex/state_5.sqlite` 只读查询会话关系和模型信息，并读取相应的本地日志。数据库结构不兼容或缺少原生会话记录时，无法完成身份核验。原生队列的清单、预算和命令见[原生队列指南](codex-ebook-translation-skill/references/native-v2.md)。

在书籍状态目录的 `meter.json` 中可设置项目折算用量上限 `cap` 或账户周用量百分比上限 `weekly_ceiling`。达到上限时暂停派发新任务，已经领走的任务可以交回，因此最终用量可能超过设定值。可手动创建 `PAUSED` 文件暂停派发。参见[计量配置](codex-ebook-translation-skill/schemas/meter.schema.json)和[底本交接格式](codex-ebook-translation-skill/schemas/handoff.schema.json)。

### 旧版 CLI 项目

以下命令适用于已准备好 CLI 清单的项目，从仓库根目录运行。详见[执行器说明](codex-ebook-translation-skill/references/execution.md)。

```sh
python3 codex-ebook-translation-skill/scripts/pipeline.py \
  ./work/book-manifest.json ./work/state
python3 codex-ebook-translation-skill/scripts/runtime.py status ./work/state
python3 codex-ebook-translation-skill/scripts/runtime.py report ./work/state
```

用量账本按桌面响应 ID 或 CLI 尝试 ID 去重，分阶段记录输入、缓存、输出、重试和耗时。折算用量用于比较流程，实际套餐额度以账户用量为准。译校默认附完整的适用术语，视觉复核默认看整页。把完整术语表移到提示词前面、用哈希确认代替完整转录等做法仍可单独试验。

## 工作目录长什么样

Codex 会优先沿用已经存在的项目。新开书时可用下面的布局。

```text
book-translations/
  terminology/       多本书共用的术语分区和索引
  example-book/
    PROGRESS.md      已处理范围、进度和下一步
    01-source/       原件和来源记录
    02-source-prep/  抽取、OCR、页码映射和差异证据
    03-source/       确认后的原文和单元清单
    04-terms/        本书术语及分批快照
    05-translation/  分批译稿与独立校对记录
    06-manuscript/   合并的中文主稿
    07-editions/     EPUB、PDF 和交付回执
    08-qa/          全书、目录、脚注和排版检查
```

通常翻完一本书再开一本。如果做多卷，每卷各有底本、译稿和全书审校，系列能共用术语库。合订另建成品，重复序言是否合并要比较原文和版本。

## 术语库怎么用

历史书按题材和语言分，如 `history/medieval-history/ru.jsonl`。哲学书按作者和著作阶段分，如 `philosophy/author-slug/late-works.jsonl`。人名、地名、事件、作品和论文题名都可入库。有实证的跨语言对应关系可以共用译名。同形异义可以分开记录。

通常让 Codex 整理和更新术语就够了。想手工入库时，在技能目录下运行以下两个命令。命令里的路径按你自己的项目改。

```sh
python3 scripts/terminology.py merge \
  ./work/terminology ./work/new-terms.jsonl

python3 scripts/terminology.py snapshot \
  ./work/terminology ./work/source-units.json \
  ./work/terms-snapshot.md philosophy/author-slug
```

`merge` 校验记录，写入本次涉及的分区和索引。同一个 ID 如果收到不一致的义项或译法，会另列为待核记录。`snapshot` 的原文输入可以是对象数组的 JSON，也可以是每行一个对象的 JSONL。对象有 `text` 字段即可。它会按分区和原文命中取有联网证据的术语，生成 Markdown 及同名 JSONL。完整字段见[术语库说明](codex-ebook-translation-skill/references/terminology-library.md)。

例如，先把只在本项目用过的译法写成一行 JSONL。下面是一条格式示例。实际条目使用你自己的书内位置。补充了可核对的公开出处后，再由 Codex 核实并更新状态。

```jsonl
{"id":"example.reproduction","partition":"philosophy/author-slug/late-works","term":"Reproduktion","language":"de","kind":"concept","chinese":"再生产","decision":"project","scope":"示例著作里的社会理论语境","status":"project-attested","uses":[{"project":"example-book","locator":"chapter-2-paragraph-4"}]}
```

## 几种常见情况

**OCR 接口卡住了。** 先用保留的任务号查状态，再看已回收结果是否覆盖全部页码。只重试失败范围。已经同意把本机 OCR 用作备用方案时，可以补跑这些页，并注明识别结果的来源。

**总数变了。** 早期可能把一则跨页脚注计成两条，或把正文切成了重叠单元。进度说明要写清总数怎么变的。译文已经通过独立审校的单元继续计入，待校的分开统计。

**章号、脚注或目录在成品里错了。** 回到底本确认读法，然后改中文主稿或生成规则。若只改一个章号，可以复用已有译校记录。两种格式从同一稿重建，再查成品里的正文、目录和跳转位置。

**只改了排版。** EPUB 和 PDF 分别记录各自使用的模板、样式、字体和图片。某一版成品的字节完全相同时，可以沿用那一版的阅读器验收。PDF 页数相同但部分页面有变化时，抽看变化页和相邻页，两种成品都重跑目录和脚注链接检查。

**EPUB 里整段变斜体。** 先找是原书局部强调、继承样式，还是转档后误套了样式。按实际原因修局部，既保留原有强调，也避免正文全段被倾斜。

**底本有看不清的字。** 可以回到原件局部、同页旁证或其他版次确认。若原注正文能读但落点无法定位，保留原注与说明。若某处始终无法核实，工作记录说明在哪里、可见的内容是什么。

## 仓库里的文件

- [SKILL.md](codex-ebook-translation-skill/SKILL.md) 是 Codex 载入的入口。
- [底本、分批译校和续跑](codex-ebook-translation-skill/references/source-and-review.md) 说明页缝、章号、注释和重试怎么处理。
- [跨书术语库](codex-ebook-translation-skill/references/terminology-library.md) 说明目录、字段、对应关系和命令。
- [合稿、排版和交付检查](codex-ebook-translation-skill/references/editions-and-qa.md) 用于阅读版生成和修订。
- [本地执行器和用量账本](codex-ebook-translation-skill/references/execution.md) 说明按章放行、视觉队列、并发校准和对照测试。
- [terminology.py](codex-ebook-translation-skill/scripts/terminology.py) 管理共享术语，不接触模型接口。

安装 Pillow 后，可从仓库根目录运行 `python3 -m unittest discover -s tests`。测试使用合成数据，无需登录 Codex 或调用 OCR。

外部工具可查 [PaddleOCR 文档](https://www.paddleocr.ai/main/en/version3.x/pipeline_usage/PaddleOCR-VL.html)、[Pandoc 手册](https://pandoc.org/MANUAL.html) 和 [EPUBCheck 文档](https://www.w3.org/publishing/epubcheck/)。
