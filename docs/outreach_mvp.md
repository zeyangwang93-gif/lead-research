# 从已有潜客生成待审核开发名单

在项目根目录运行下列 PowerShell 命令。首次使用需安装 requirements.txt 中的依赖。邮件生成使用 DeepSeek 官方兼容接口、deepseek-flash。model API key 由现有配置加载。仅查找联系方式或导出 Excel 时无需模型请求。

## 准备客户及渠道

使用日常维护的联系人 SQLite，保留已有禁联、退订、人工审核和跟进历史。首次升级可先用 SQLite backup 备份。验收数据位于 results/validation/mvp_outreach_20261130 的独立副本；其中的供应商是示例档案。

```powershell
$py = '.\.venv\Scripts\python.exe'
$db = 'results\contact_preparation\contacts.sqlite3'
& $py prospects.py <已完成的发现运行目录> --output snapshot.json
& $py contacts.py --db $db import snapshot.json
& $py contacts.py --db $db cohort --supplier demo-tents --product compact --mode oem --output cohort.json
```

已存在的名单文件不会被覆盖。cohort 按分层和域名排列，最多选 5 条；可以重复传入 --domain 指定企业。每行是潜客 ID、场景 ID。老库若缺少档案快照，重新导入对应潜客文件即可。不要因更换供应商而把企业历史限制或旧来源复制进新场景。

```powershell
& $py contacts.py --db $db find <潜客ID> <场景ID> --pages 3 --requests 5
& $py contacts.py --db $db history <潜客ID>
```

find 优先复用该场景的官网邮箱和表单，保留最初获取时间。--refresh 显式复查。只有属于目标域名、带官网来源和时间的渠道可复用。角色邮箱线索独立列示；不测试邮箱投递性。运行预算以实际 requests 数组计数，含 robots 和跳转。设置 REQUEST_TIMEOUT=10 可限制单次请求超时。

## 供应商邮件档案

在同一个联系人库中按供应商 ID 保存。真实工厂应使用自己调研场景的 ID。下例的 demo-tents 和 mail-test.example.json 是测试数据。

```powershell
& $py profiles.py --db $db demo-tents --save profiles/mail-test.example.json --version 0
& $py profiles.py --db $db demo-tents
```

查看命令输出 version 和 profile。复制其中的 profile 对象到 UTF-8 JSON 后编辑，再用 --save 和刚读取的 --version 保存。初次也可以用 --from-legacy profiles/demo-tents.json 代替 --save，把旧调研产品和能力导成待核实项。已有调研命令继续使用原 JSON。只有邮件档案时，可先保存空 facts；生成还需要同一供应商名下的既有潜客场景。

facts 的每项包含 field 和 value。可填 company、country、website、sender、signature、product、series、specification、advantage、oem_odm、process、customization、sample、moq、lead_time、certification。可用 product_id 限定适用产品。省略的项目表示未提供，pending 表示待核实。改为 confirmed 时填写 basis，例如由哪位负责人依据哪份资料确认。认证另填 expires（YYYY-MM-DD）。test_profile 标记整份档案是否用于测试。

wording 可以保存 de、en、fr 中的一种或多种经确认的对外完整单句。中文 value 可用于选择匹配点；要在外语正文中直接宣传某项能力，请核准相应语言的单句。签名可以直接使用已确认的 value。请让每条表述只涵盖该项依据支持的内容。

## 邮件、审核与导出

```powershell
& $py mail_drafts.py --db $db generate --cohort cohort.json --batch de-oem-01 --language de
& $py export_outreach.py --db $db --cohort cohort.json --output 客户开发名单.xlsx
```

同一批次重跑应使用同一个 --batch。默认复用现有草稿；--new-version 创建另一条初稿，人工版本优先展示。预算先持久化预留，失败但无 Token 回执的请求按预留值占用预算。每批最多 5 次、30,000 Token、模型费用估算上限 0.10 美元。崩溃遗留 reserved 项需先核实供应商账单，避免重复调用。

打开“邮件草稿”，对照“渠道与证据”逐家核实客户身份、产品原文、供应商承诺及外联合规条件。模型自评不能代替人工审核。人工编辑可用 UTF-8 JSON 文件保存：

```json
{"subject":"经核实的主题","body":"经人工编辑的完整正文","review":"edited","expected_revision":0}
```

```powershell
& $py mail_drafts.py --db $db show <草稿ID>
& $py mail_drafts.py --db $db review <生成命令返回的草稿ID> --file edit.json
& $py contacts.py --db $db state <潜客ID> <场景ID> --note "需核对负责品类的部门" --followup reviewing --reason "业务员复核"
& $py contacts.py --db $db state <潜客ID> <场景ID> --invalidate-channel <已明确失效的渠道值> --reason "记录人工核实依据"
```

初稿状态为 pending_review；人工保存用 edited，批准用 approved，拒绝用 rejected。expected_revision 首次为 0，此后取 show 返回的最新 revisions 项的 id。修改已批准文本后须再次批准。show 可查看 brief、generated、revisions 和 final。混合供应商的数据库可在导出命令指定 --supplier。每次人工保存写入新版本，保留原稿。跟进状态和备注写入 state_events。禁联和退订优先。Excel 是只读导出，对表格的直接修改不会写回数据库。当前版本没有发送入口。

## 代码阅读练习

从 mail_drafts.py 的 generate 阅读 reserve → commit → call_structured → settle 的顺序。先找出网络调用前已经落库的字段，再思考：程序在收到模型响应后、写入响应前中断，为什么同一家不能立即重试？练习在 test_mail_drafts.py 中模拟一次未结算调用，断言重复运行不会进入模型客户端。该练习不需要网络或 API key。
