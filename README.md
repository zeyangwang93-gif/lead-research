# Lead Research

Lead Research 是通用外贸客户开发 Agent。潜客搜索按当前供应商的产品目录、所选国家、客户类型、目标企业数和美元预算运行。每轮的原始查询、产品与本地角色用词、市场、目标缺口和预算保存在 `campaign_waves`，恢复任务时使用已保存计划。

市场别名、当地语言、经营角色和企业登记识别规则在 `resources/search_markets.json` 中配置。目录的品类名称可用 `catalogue.category_language` 标记语言。供应商目录可通过 `catalogue.search_terms` 和 `catalogue.search_features` 按语言提供产品词和特征，例如 `{"en": ["outdoor tent"], "fr": ["tente de camping"]}`。已有类别词可复用 `resources/category_terms.json`。界面支持选择整个目录或单一型号，以及一个或多个目标国家。

为供应商按产品、市场和合作模式发现值得调查的企业。初筛输出业务标签、支撑和反向事实 ID、关键缺口及下一步动作。正式销售推荐当前为 `requires_review`。

## 批量入口

下面的第一条命令使用已有候选，最多发起两次初筛模型请求。每次成功的批量抽取使用一次请求。默认深研数和自动补证页数均为零。

```bash
python discover.py --supplier demo-led --product compact --mode brand_distribution --candidates seeds.csv --batch-size 10 --max-screen-calls 2
python discover.py --supplier demo-led --product compact --mode brand_distribution --batch-size 10 --resume-screen results/runs/demo-led/compact/RUN_ID
```

省略 `--candidates` 会生成查询并执行搜索。初筛调用上限只控制初筛。显式开启 `--max-research` 和 `--max-attempts` 后，只有策略动作 `research` 能进入深研。历史 ICP 仍通过 `--icp` 使用。旧 CSV 缺少命中 URL 时，来源字段保存为空。

## 证据、成本与恢复

- `candidates_*.csv` 的 `search_hits` 保存每次命中的查询、目标市场、原始 URL、标题、摘要和排名。每家最多取三个不同快照送模型，每个标题和摘要各截取 300 字符。单批抽取材料上限 128 KiB，单次输出上限 4,000 Token，截断后停止原样重发。查询的目标市场仅用于检索。
- `prescreen.sqlite3` 随场景运行归档。`candidates` 表用 `input_hash` 和 `candidate_id` 关联线索 CSV，`artifact` 包含原始来源、片段偏移、事实、未通过的条目和策略决策。`batches` 记录执行状态，`calls` 按批次请求记录已知用量与可估算美元费用，未知值为 NULL。共享请求只计一次。`stages` 记录搜索汇总及每个深研结果的运行 ID、错误和用量。
- 使用原档案、原批次大小及归档候选恢复。已完成批次直接读取本地结果，含技术错误的终态亦可复查。遇到发出状态不明的批次会停止，需先核对账本。恢复范围是初筛，搜索和深研的中途恢复留待后续。
- `facts.verify_claims` 分别检查来源、片段位置、主体与关系。`needs_review` 的事实保留供复查。`policy.decide` 根据场景和有效事实重算。市场未知可建议检查配送范围；仅有产品线索可暂缓。`followup.plan_page` 为指定缺口选至多一个已有同站 URL，`incorporate_page` 接受页面快照及事实，与原有事实合并，并保留撤销记录。这两个接口均可离线使用。
- 深研从支持判断的原始页面开始，按运行保存抓取快照。当前深研导出描述性主角色和逐字引文，评分、置信度及阈值预测留空。恢复正式推荐前，需将深研事实逐项绑定到评分，并在独立标注样本上检查关系方向和证据撤销效果。

完整离线回归使用项目的 unittest 入口。将下例中的项目目录换成本机绝对路径，为每次运行选择新的验收子目录。

```powershell
.\.venv\Scripts\python.exe -X utf8 tools/run_offline_tests.py --workspace C:\projects\lead-research\results\ui_acceptance\offline-001
```

该入口阻止外部网络请求，测试写入独立工作区。完整历史回放还需本地供应商目录、搜索摘要、已归档的 SQLite 工作区和批次复核资料。公开仓库仅提供相关代码和测试。新的通用市场测试可使用同一入口并加上 `--pattern test_market_search.py`，测试会自行建立样本数据。

下文记录早期单站原型和历史评估口径。

## 快速开始

```bash
pip install -r requirements.txt
cp .env.example .env              # 填 API key 和模型
cp icp.example.json icp.json      # 改成你的产品和目标客户
python research.py https://某公司官网
```

## 流程

```
官网 URL → fetcher（首页 + 关于/产品/贸易/联系 各选一页，遵守 robots.txt）
        → extractor（LLM 强制 tool calling，按 JSON Schema 输出）
        → verify（删除引用未抓取页面的证据，统计找不到原文的引文）
        → ResearchResult（含 tokens、成本、耗时）
```

## 文件说明

| 文件 | 作用 |
| --- | --- |
| `fetcher.py` | 抓取网页、挑选子页面、正则提取邮箱 |
| `llm.py` | 统一的结构化输出调用，支持 Anthropic 和 OpenAI 兼容接口 |
| `extractor.py` | Prompt、调用模型、事后核验 |
| `schemas.py` | 输入输出的数据结构 |
| `research.py` | 单个公司调研的命令行入口 |
| `eval.py` | 在标注集上批量评估 |

## 设计决策（面试可讲）

- **结构化输出用强制 tool calling**：比让模型"返回 JSON"更稳定，再用 pydantic 校验。
- **邮箱不让模型生成**：由正则从网页提取，从根源上避免编造联系方式。
- **证据可核验**：要求模型逐字摘录原文并给出 URL，程序检查 URL 是否真实抓取过、引文是否出现在原文中。
- **防提示注入**：网页是不可信数据，system prompt 明确不执行网页中的指令。
- **模型可替换**：改 `.env` 即可切换到 DeepSeek、Kimi、通义千问等，方便对比效果和成本。
- **子页面按类别挑选**：每类选路径最短的链接，避免名额被产品详情页占满。

## 本周任务

1. 配好 `.env`，用 3–5 个网址跑通 `research.py`，看输出是否合理。
2. 选一个真实产品写 `icp.json`，越具体越好。
3. 建标注集 `data/eval_set.csv`（格式见 `data/eval_set.example.csv`），30–50 家：
   - 正例：展会参展商名单、搜索 "产品 + importer + 国家" 找到并人工确认的买家。
   - 负例要包含难例：同行制造商、中国贸易公司、B2B 平台、相关但品类不同的公司。
4. 跑基线：`python eval.py --tag v1`，记录准确率、精确率、召回率、引用可核验率、平均成本。
5. 打开结果 CSV 看 `correct=0` 的行，分析原因，改 prompt 后用新 tag 重跑对比。
6. 每个问题和解决方法记到 `docs/notes.md`，这是面试"踩过的坑"的素材。

## 已知局限

- JavaScript 渲染的网站只能拿到很少文本（后续可接 Playwright）。
- 有 Cloudflare 等反爬保护的网站会抓取失败。
- 只抓同域名页面，每页截断到 4000 字符，信息可能不全。
- 引文核验是精确子串匹配，模型稍作改写就会计为"找不到"，所以该指标偏保守。
- 部分 OpenAI 兼容服务不支持强制指定工具（`tool_choice`），切换时需要测试。

### 评估中仍未解决的 3 个错判

在 46 家标注集上（temperature=0，连续两次评估结果相同），以下 3 家始终判错。详细过程见 `docs/notes.md`。

- **Vaude（误判为潜在买家，62 分）**：标注为 0（有自己的工厂）。模型读到的页面只有"Manufactured in Germany"的主题，没有明说帐篷是自产，于是按规则 2a 把品牌商视为可能委托生产的采购方。官网上看不到自有工厂的证据时，这条规则会把"自产自销的品牌"误判成买家。
- **Blackdeer（误判为潜在买家，62 分）**：标注为 0（中国户外品牌，按亚洲出口商排除）。官网没有写国别和工厂，模型在风险里写了"无法确认是否为亚洲出口商"，但仍然给了 62 分。该公司的国别信息要靠外部知识，而 prompt 要求只依据网页判断，这类公司靠官网本身很难判对。
- **Regatta（漏判，35 分）**：标注为 1。只抓到 1 页，内容只有导航和页脚，模型看不到帐篷品类，置信度 low。属于抓取内容不足，同类问题还出现在 Tiso、Tatonka 等站点。

另外，CampuS 因对方网站返回 HTTP 503 抓取失败，不计入以上错判。
