# 跨书术语库

在翻译项目根目录里用 `terminology/` 维护共享库。每本书的 `04-terms/` 保存实际用到的术语快照、查证记录和仍有分歧的译法。候选文件和书稿另存，不混在已经入库的分区里。

## 分区和查证

- 历史类按主题和源语分区，例如 `history/medieval-history/ru.jsonl`。登记人物、地名、事件、组织、制度和史学概念。保留同名人物的时代、地区、拼写和原文定位。
- 哲学和理论类按作者、著作或阶段分区，例如 `philosophy/author-slug/late-works.jsonl`。按著作年代与用语功能核对分期。同一拼写前后期义项不同，可以用两个 ID。二手作者在自己论证中的专用语可以另作条目。
- 收录书名、论文名、文章名和正式外语版本的题名。判断是不是同一作品时查看作者、初刊、卷次、副题、节译关系和版本。目录、正文、引文、原注、译注、书目与索引中的用例都能查回。只统一确认同指的用例，在书目、版本说明及原文引述里保留确切著录。
- 新条目和实际用法有冲突的条目由独立研究任务联网复核。优先查著者原文、正式译本、出版社、学术出版物或权威人名资料。中文没有合适通译时先查正式英译和可靠学术用例，对照原文拟译，并记录理由。已有译本的用例可以做证据，记下书内位置。术语脚本只管理记录，查证本身仍由译校人员完成。

## 对应关系

每条外语词形记录语种、书名或语境、来源和关系。原著、正式译本和学界的二手用语分别登记。

| 关系 | 何时使用 |
|---|---|
| `direct` | 有对照文本证明在该义项下直接对应 |
| `contextual` | 仅在给定句段、版次或语境下对应 |
| `distinct` | 有证据表明应保留差异 |
| `unresolved` | 已见用法，尚缺对照或身份依据 |

项目内统一译名时用原文和义项筛选，勿全局替换同形词。记录适用版本及反例，再核对实际出现在译文里的用法。每批只读取和冻结能影响该批次的条目。

## JSONL 字段

每行一个 UTF-8 JSON 对象。路径由 `partition` 加上 `.jsonl` 组成。

| 字段 | 用法 |
|---|---|
| `id`, `partition` | 稳定的义项 ID、库内分区。不同义项使用不同 ID |
| `term`, `language`, `kind` | 原文词形，ISO 语言码，类别如 `concept`、`person`、`place`、`event`、`work`、`paper-title` |
| `chinese`, `decision`, `scope` | 中译，决策类型 `conventional` / `proposed` / `project` / `variant`，适用义项和范围。只有待核的作品名等允许 `chinese: null` |
| `status` | `web-verified` 有联网证据且可供快照推荐。 `project-attested` 是本书译法记录。 `pending` 还待核定 |
| `sources`, `uses` | 出处至少有 `title`、`url`、`supports`。项目用例至少有 `project`、`locator` |
| `forms` | 每项有 `term`、`language`、`role`、`relation`、`work` 及出处。角色可用 `original`、`published-translation`、`scholarship` |
| `notes` | 可选，记异名、理由、版次或查证日期等 |

## 命令

脚本在 Unix 系统的 Python 3 上运行，合并写入时持有本地文件锁。 `merge` 只合并本次提交涉及的分区。格式不合的旧分区会保留在原位置并提示。需要使用该分区时，先依字段说明在备份上核对格式。

```sh
python3 scripts/terminology.py merge <库目录> <候选记录.jsonl>
python3 scripts/terminology.py snapshot <库目录> <原文单元.json或.jsonl> <快照.md> <分区前缀>
```

原文单元使用对象数组或 JSONL，每个对象有 `text`。快照会生成 Markdown 和同名 JSONL，只列命中原词或直接对应词形的 `web-verified` 条目。输出是检索候选，语境是否符合仍要对照原文。中文名已有用例但缺乏适用的公开出处，可以留在库里供手工查看。
