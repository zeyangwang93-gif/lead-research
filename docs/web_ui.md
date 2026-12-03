# 中文外贸工作台

## 代码盘点与界面映射

| 操作 | 已有接口、输入与返回 | 本地适配 |
|---|---|---|
| 供应商与型号 | profiles.read_mail_profile(db, supplier) 返回版本和 MailProfile；catalogue.models 存储系列、型号及带原文、页码的参数。save_mail_profile 使用 expected_version | 展示真实档案；发件资料通过版本比较保存 |
| 搜索条件 | discover.run_search(context, ts, out_dir, scope, strategy="baseline", query_plan=..., search_fn=...) 返回 rows、search_calls、query_usage | 从目录、目标市场及渠道方向构造查询，Tavily Basic 在 SQLite 锁内预留 |
| 初筛及入池 | discover.prescreen(context, cands, batch_size, workers, batch_dir, store) 原地写回识别结果；ScreenStore 记录模型请求。prospects.export_runs([dir]) 返回 schema_version=1 的快照；contacts.import_snapshot 导入 | 单独运行目录、候选上限、保留失败，沿用分层规则 |
| 潜客筛选与详情 | contacts.scenario_row / list_scenarios 返回 scope、observations、tier；scenario_channels 返回已定位的渠道及 URL。企业国家可为空 | 名称、已知国家、分层、渠道、邮件状态；搜索方向来自查询，没有独立的“进口意向”数据库筛选 |
| 联系渠道与跟进 | contacts.collect_for_scenario(db, lead, scene, pages=..., requests=...) 返回渠道或已缓存结果；set_state 管理限制，state_events 记录操作 | 显式点击，持久化跟进，展示可投递性及外联限制 |
| 邮件与 QA | mail_drafts.generate 返回版本 ID 与执行状态；current_draft 读取业务有效稿，quality_history 读取具体版本的规则、独立 QA、事件及用量；mail_quality.located_sources 定位证据 | 显式收费任务，分别展示三项质量检查，保存时调用 revise 并传入 expected_revision |
| 导出 | export_outreach.export(path, output, cohort, supplier) 在只读事务内生成三表 xlsx | 供应商、国家和选中的潜客场景决定 cohort |
| 任务与运行恢复 | 原有搜索/筛选和邮件分别有运行级账本，没有跨页面任务入口 | 新增工作区、任务锁、任务查询及后台执行；刷新仅查询记录 |

项目的命令行入口仍分别由 discover、prospects、profiles、contacts、mail_drafts 和 export_outreach 提供。供应商搜索配置与带证据的邮件档案是两种模型。界面使用有据可查的目录生成搜索上下文。历史数据库缺少统一的企业创建时间，首页单独解释可追溯的新增日期。当前没有发送、营销许可验证、登录或多人协作功能。

## 启动与关闭

双击项目根目录的 **start_web_ui.bat**。默认浏览器打开后，在左侧选择供应商和业务页面。也可以直接访问 http://127.0.0.1:8501 。启动窗口保留运行日志。在该窗口按 Ctrl+C 可关闭服务。端口占用时，启动器会显示提示。已经打开本工作台时，可以直接使用现有地址。

首次安装需要项目虚拟环境及 requirements.txt 中的依赖。本机已安装 Streamlit。浏览、修改、人工审核和导出只需要本地数据。搜索需要 TAVILY_API_KEY 和 DEEPSEEK_API_KEY，生成邮件只需要 DEEPSEEK_API_KEY。在 Windows「编辑帐户的环境变量」中补齐页面提示的变量，保存后刷新页面即可创建新任务。更换已有密钥后应重新启动工作台。密钥由本机服务端读取并用于对应的 API 请求，浏览器只显示缺少的变量名。界面没有凭据输入框，也没有读取或编辑 .env 的入口。

## 从资料到开发名单

1. **工作台**按当前供应商统计企业、公开渠道、当前邮件和审核状态。本月新增统计有工作区首次入池记录的企业。历史运行缺少统一的创建时间。最近搜索可以追溯到归档账本，新任务可查看持久化结果和错误。
2. **供应商档案**可查企业资料、原始证据、目录版本、系列、型号、参数、PDF 页码和待核实事项。发件人修改需要确认依据，保存时校验档案版本。查看 TD-PC501 时保留品牌关系待核实提示。
3. **潜客搜索**选择供应商的整个目录或单一型号、目标国家、客户类型、目标邮件开发企业数和费用上限。可添加其他目标国家。搜索按国家交错执行，扩搜按各条查询的语言、经营角色、产品特征和当前缺口生成。达到目标或预算后停止。每轮计划和生成依据保存在 `campaign_waves`。
4. **潜客管理**支持名称或域名、已记录的企业国家、A/B/C/D 分层、渠道状态和邮件审核筛选。选择企业可查看客户事实、官网证据、搜索线索、产品匹配和疑问。符合后端查找条件的企业可主动查找公开渠道，每次最多 3 页、3 个官网请求。公开邮箱保留投递性标记。跟进、禁联及退订需要填写原因。
5. **邮件审核**可为符合条件的企业生成德、英或法语邮件。每个新任务最多 4 次 DeepSeek 请求。每个邮件版本显示自己的正文、客户和供应商证据、硬规则、语义 QA、编辑检查和人工状态。编辑检查目前覆盖有三段式 Brief 的德语邮件。缺失检查显示“未执行”。只有三项都通过，才计入模型稿自动质量通过。人工稿另存修订记录，修改已批准稿会使批准失效。批准时重新核对当前资料、限制、待审修订号和硬规则。语义 QA 失败或未知时无法批准。被生成流程拦截的版本可在历史中查看。
6. **Excel 导出**可按供应商、企业国家和所选潜客场景导出。保存后点击下载。工作簿有“开发名单”“邮件草稿”“渠道与证据”三张表，含人工状态、有效版本和来源。生成的文件另存于工作区 exports 子目录。

## 正式数据与工作区

相对路径均从项目根目录计算。首次创建或升级正式工作区时，关闭工作台，在项目目录显式运行 `start_web_ui.bat --upgrade-workspace`。平时双击启动只检查现有版本。升级已有数据库会先用 SQLite 在线备份保全已提交数据，再在同一写事务中应用版本变更。可在工作区的 `schema-backups/<迁移编号>/migration.jsonl` 查看开始、成功或回滚事件，成功记录也保存在 `workspace_migration_log`。已经达到当前版本时，升级命令直接返回。

离线回归从项目目录运行以下命令。目录名可替换为本次验收专用的简短名称，Windows 的深层归档路径需要预留文件名长度。运行器验证绝对路径，设置测试工作区和临时目录，并在加载测试前限制 SQLite 写入和外部网络。

```powershell
.\.venv\Scripts\python.exe tools/run_offline_tests.py --workspace "$PWD\results\ui_acceptance\v3a"
```

首次创建工作区时扫描 profiles、data、results 下的 SQLite 文件，排除 UI 和验收工作区。本机快照清单列出每个源文件、表清单及 journal_mode，见 [inventory.json](../data/web_ui_workspace/inventory.json)。

| 数据 | 原始位置 | 工作区用途 |
|---|---|---|
| 当前潜客、联系渠道、邮件、审核和已用供应商档案 | results/tidenvo-de-final-qa/review.sqlite3 | 整库备份到 data/web_ui_workspace/workspace.sqlite3，各表与版本 ID 原样保留 |
| TIDENVO 供应商版本库与产品目录 | profiles/tidenvo/supplier.sqlite3 及 profiles/tidenvo/catalogue.json | 数据库备份至 archives/profiles，产品及其他档案 JSON 复制至工作区 profiles |
| 搜索及旧验收 | results/tidenvo-de-20261130-01/ledger.sqlite3、该目录 outreach.sqlite3、历次 review/quality/validation 库及各次 prescreen.sqlite3 | 完整快照保存在 archives 下对应的相对路径；同一邮件的历次快照各自保留 |
| UI 新搜索、账本与 Excel | data/web_ui_workspace/runs、workspace.sqlite3、exports | 使用任务编号及独立文件名 |
| 写入验收 | results/ui_acceptance/本次验收目录/test_ui_acceptance.db | 从 UI 工作区创建的独立副本；本目录下的导出和模拟调用只用于测试 |

正式库连接使用 mode=ro、query_only=ON 和 30 秒 timeout。初始化逐个使用 SQLite Connection.backup()，在临时目录完成后整体更名。各原始库独立保留，关联沿用原有主键、场景 ID、运行编号和源路径。工作区已存在时继续使用；初始化发现不完整目录会提示检查。业务写入显式指定工作库，外键启用，写入或预算预留使用短事务。网络请求在提交预留后进行。连接的 busy_timeout 为 30000 ms。本次盘点的 34 个源库均为 delete 日志模式，保持原有设置。导出启用只读事务。

**备份与恢复**：确认任务已结束，再在启动窗口按 Ctrl+C，关闭服务后复制整个 data/web_ui_workspace 文件夹到备份位置。完整备份包括 archives、profiles、runs、exports、inventory.json 和主库。如需恢复，先关闭服务，用新名称保留当前工作目录，再把完整备份放回原位置。不要在收费任务进行中恢复旧快照。

## 任务、预算和故障

Windows 工作区在目标工作区的同级目录创建快照，再整体更名，沿用项目数据目录的访问权限。若启动时提示账户无法访问某个文件，请核对启动工作台的 Windows 账户是否对 `data/web_ui_workspace` 及其内容具有“修改”权限。若提示缺少文件，按上面的备份恢复步骤核对提示中的具体路径。

Streamlit 会话保存当前任务意图和编号。SQLite 的 ui_tasks 主键保证同一编号只执行一次；活动任务另有供应商和操作类型唯一约束。后台线程持有 Windows 文件锁，执行后释放。每次明确创建新任务才使用新编号。页面重跑、重新打开和切换页面读取现有记录。需要重新搜索时，选择“创建新的潜客搜索任务”，再点击“开始搜索”。

Tavily 在 ui_search_calls 中先预留后结算；初筛走每次搜索 run 下的 ScreenStore；邮件复用 mail_attempts、mail_quality_calls 及原有整家预算预留。Tavily Basic 按调用/credit 统计；DeepSeek 显示已返回的输入、输出 Token 和按配置单价估算的成本。连接超时而没有回执时，费用可能未知。失去进程锁的未完成任务进入 unknown，恢复流程检查已归档的响应和账本。应用不会因刷新、重启或 unknown 状态重发。可在任务面板查看 HTTP 状态、错误类型和预算记录，并核对服务商后台记录。

目前只开放已经连接真实后端的操作。界面隐藏发送、批量群发、邮箱投递验证、任意采购意向筛选、产品目录任意改写及多人账户功能。企业关联到一个型号需要现有目录选择器和客户证据共同支持；证据不足时显示“待核实”。编辑和审核数据只存在于所选工作区。

## 本机验收记录

2026-12-01，在 Windows 项目虚拟环境中执行 start_web_ui.bat，服务监听 127.0.0.1:8501，主页与 /_stcore/health 均返回 HTTP 200。第二次启动检测到占用并退出，原服务保持可用。六个页面另用 Streamlit AppTest 加载和交互验证。测试覆盖任务重复提交、切换页面、进程锁恢复、预算账本、资料版本并发保护、人工改稿及批准失效、禁联与退订、三表 Excel 只读导出。

当前基线为 1 个 TIDENVO 档案、6 个系列、14 款型号、5 家潜客、4 家已有邮件。历史邮件 #21、#35、#31 通过三项自动检查；#37 的独立语义检查仍需复核。四封均待人工审核。命名验收库及其导出用于测试，正式库和 UI 工作主库的 SHA-256 在写入验收前后相同。

本轮真实 Tavily、DeepSeek、企业官网请求均为 0；新增真实 Token 和 API 费用均为 0。搜索、官网抓取及模型生成使用替身检验调用边界；初筛、分层、入池、资料读取、匹配、预算结算、审核与 Excel 使用项目的实际代码。执行 123 项离线测试（原有 115 项，新增 8 项），全部通过。原始回归输出、数据库哈希和验收文件路径保存在 [回归日志](../results/ui_acceptance/full-regression.log) 和 [验收记录](../results/ui_acceptance/acceptance.json)。
