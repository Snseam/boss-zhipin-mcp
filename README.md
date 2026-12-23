# BOSS 直聘 MCP Server 与招聘者 Skill

**boss-zhipin-mcp** 是面向 BOSS 直聘招聘者的非官方本地工具。你可以在 Claude Code 或 Codex 里问「上次之后新增了谁？」「哪些候选人还没查看？」，再按编号核对一人，或起草一条**尚未发送**的跟进消息。

[无账号演示](#无账号演示) · [客户端配置](docs/mcp-clients.md) · [招聘者 Skill](#招聘者-skill) · [工具清单](#工具清单) · [升级说明](#从-v2-升级到-v3) · [常见问题](#常见问题) · [MIT](LICENSE)

![BOSS 直聘 MCP 本地演示：3 位虚构候选人，演示甲进入入围名单，演示丙为新增](docs/demo.png)

**只看演示？** 不用登录、不打开浏览器，也不需要模型密钥。**接入正式数据？** 请先确认平台使用许可和个人信息处理权限。数据文件保存在本机，但工具返回内容可能进入客户端所用模型的上下文。

## 无账号演示

在已安装 Git 和 Python 的电脑上打开终端。已有仓库时只需在根目录运行第三行：

```bash
git clone https://github.com/Snseam/boss-zhipin-mcp.git
cd boss-zhipin-mcp
python3 install.py --demo --client claude-code
```

- **Codex**：最后一行换成 `python3 install.py --demo --client codex`。Windows 用 `py -3` 替代 `python3`。
- **只有 uv**：用 `uv run --no-project --python 3.12 install.py --demo --client codex`。安装器优先用 uv 准备 Python 3.12；没有 uv 则需要 Python 3.12+ 和 venv/pip。首次可能联网下载 Python 和依赖，环境位于本项目 `.venv`。
- **只用终端**：看到 3 位虚构候选人、2 位待查看、1 次更新和 1 位新增就完成了。下次运行 `.venv/bin/python demo.py` 即可重现上图。Windows 对应 `.venv\Scripts\python.exe demo.py`。

### 在 Claude Code 或 Codex 中试用

1. 把安装器打印的配置**合并**到客户端。Claude Code 使用项目 `.mcp.json`，Codex 使用 `~/.codex/config.toml`。不要覆盖已有设置。脚本不会替你写入配置或授予权限。
2. 在受信任的项目中重启客户端，核对服务名 `boss-recruiter-demo` 和启动路径。演示服务只提供 `boss_pipeline_status` 和 `boss_query_db`，不能登录、发消息、修改或删除记录。
3. 试试下面的对话。演示服务使用独立临时库，退出后重置；不读取正式岗位配置、候选人库或检查点。

| 你可以这样问                       | 可以核对的结果                                                            |
| ---------------------------------- | ------------------------------------------------------------------------- |
| 只查演示服务的招聘进度。           | `demo=true`，共 3 人，2 人待查看，1 人入围。                              |
| 哪些人还没查看？只列名字。         | 演示乙、演示丙。                                                          |
| 从演示基准开始，哪些人发生了变化？ | 演示甲更新为入围，演示丙新增。使用 `demo_baseline`，不是当前的 `cursor`。 |
| 给演示甲写一句面谈邀请，不要发送。 | 客户端起草一条消息，未联系任何人。                                        |

## 接入正式服务

```bash
python3 install.py --client claude-code
# Codex 用户改用 python3 install.py --client codex
```

去掉 `--demo` 后，安装器会复用 `.venv`，运行 `server.py --check`，检查正式环境并在通过后输出配置。先停用演示连接，再合并 `boss-recruiter` 的配置。发现旧版 `seen_candidates.json` 时，**正式启动前先备份**，服务可能自动迁移旧记录。

重启后先问「只看本地招聘进度，不打开浏览器，不修改记录」。`boss_pipeline_status` 返回今日新增和本地状态分布；新库为零是正常结果。查询本地记录不会同步平台上的新消息，也不会启动 Chrome。

**其他客户端**：安装器还可为 Claude Desktop、Cursor、WorkBuddy 和 VS Code 生成配置。默认通过 [Model Context Protocol](https://modelcontextprotocol.io) 的 stdio 传输；正式服务也支持本机 Streamable HTTP。各客户端的配置路径、协议和超时设置见[多客户端指南](docs/mcp-clients.md)。

## 招聘者 Skill

MCP 提供可调用的工具，[boss-recruiter Skill](.claude/skills/boss-recruiter/SKILL.md) 指导 Agent 选择工具、减少读取和等待人工确认。支持 MCP 的客户端不一定支持 Skill；安装服务不会全局安装技能。

- **Claude Code**：在本仓库检查 `/boss-recruiter`。**Codex**：检查 `$boss-recruiter`。两者通过 `.agents/skills/boss-recruiter` 目录链接共用一份指引。检出后找不到 Skill 时参见[配置指南](docs/mcp-clients.md)。
- **日常查询**：「只列前 5 位待查看的人」「只核对指定编号的当前状态」。只要摘要就不读取完整记录。
- **跨会话**：「从现在开始记住本地进度」，下次问「上次以后发生了什么变化？」。两个客户端[分别保存游标](#让-claude-code-和-codex-分别记住进度)。
- **跟进**：默认起草，不代表已发送。Skill 是操作指引，不能替代客户端的工具权限和人工审批。

## 从 v2 升级到 v3

**v3.0.0-rc.1 是候选版，建议先在独立目录验收 Demo。** 使用源码包时，解压后进入项目根目录即可运行安装命令，无需再次克隆。正式服务与演示服务的 MCP 初始化响应中，`serverInfo.version` 应为 `3.0.0-rc.1`。

升级前停止旧服务，备份正式数据库和岗位配置，重新运行安装器，核对以下不兼容变化后再恢复脚本。

| v2 使用方式                      | v3 需要调整                                                                                                       |
| -------------------------------- | ----------------------------------------------------------------------------------------------------------------- |
| 沿用旧虚拟环境                   | 要求 Python 3.12+ 和 `fastmcp>=4.2.11,<5`。更新依赖并重新自检。                                                   |
| 默认读取全部候选人字段           | 查询、单关键词搜索、多关键词搜索和规则评分默认返回摘要。确有需要才显式传 `detail="full"`。                        |
| 直接调用 `boss_clear_dedup` 删除 | 无参数不再清库。必须单条件预览、等待用户确认、再传一次性令牌。旧服务禁止用空参数探测。                            |
| 只传列表序号联系                 | `boss_greet_by_index` 必须同时传 `index` 和用户事先确认的 `expect_id`。列表重排或编号不唯一时停止，重新确认目标。 |
| 将点击成功视为已沟通             | 结果为 `unknown` 时不能重发或标记已沟通。人工核实后按要求更新状态。                                               |
| 依赖内置搜索词或年龄上限         | 明确提供关键词；不默认按年龄淘汰。已有 YAML 中显式指定的筛选条件仍适用。                                          |

已有候选人 JSON 在下次正常写入时才增加同步索引。不要让新旧服务同时写库。回退时先停服，保留当前数据副本，核对升级后新增的记录，再决定是否恢复升级前备份。

## 本地查询与增量同步

### 如何减少 Agent 读取的数据？

**调用变更**：`boss_query_db`、`boss_search_candidates`、`boss_multi_search` 和 `boss_filter_and_score` 默认 `detail="compact"`，保留原有列表结构和统计。候选人只返回已有的 `expectId`、姓名、状态、职位、经验、期望城市和评分；评分结果另含排名。摘要仍有个人信息。旧脚本需要原工具字段时显式传 `detail="full"`，评分的完整模式仍只包含正文片段。

下面是客户端调用示意，不是独立 Python 脚本。

```python
boss_pipeline_status()                                 # 只查进度，无需登录
boss_query_db(status="new", limit=5)                    # 第一页摘要
boss_query_db(status="new", limit=5, offset=5)          # 同一筛选条件的下一页
boss_query_db(expect_id="示例编号", detail="full")     # 获准后按编号直查单人本地记录
```

`offset` 从零开始，按入库顺序先筛选再分页；`date_from` 含当天。数据有增删时重新核对页边界。无匹配返回空列表。`limit`、`count`、`count_per_keyword` 和 `top_n` 必须是正整数。参数错误先修正，不能当作空结果。

精简只改变返回内容，不改变写库或页面行为。搜索目前仅应用关键词，`unapplied_filters` 列出的城市、经验或薪资条件**未生效**。多关键词搜索若不需要查看简历，请显式传 `auto_view=false`；遇到 `_partial` 先检查中止原因，不要自动重试。

### 只看上次以来的变化

首次调用 `boss_pipeline_status()`，由客户端保存返回的 `cursor`。下次传入**上次保存的值**，无需浏览器：

```python
boss_query_db(since="<上次的 cursor>", limit=10)
```

- 增量模式只搭配 `limit`，不混用普通筛选、`offset` 或 `detail="full"`。首项 `_delta` 含本页 `count`、`has_more` 和 `next_cursor`，其余是 `change="added"` 或 `"updated"` 的当前摘要。没有变化时只返回首项。
- 处理完一页再保存 `next_cursor`；若 `has_more=true`，将它作为下一次的 `since`。游标必须完整传回，不能截取或自行拼接。每轮以首次查询的版本为界，新增按创建序号、已有记录按最后更新序号合并排序。分页期间的后续修改由下一轮补查，可能再次看到同一人的最新状态。`has_more=true` 时即使本页无记录也要保留下一游标。这不是完整操作日志。没有旧游标时无法回溯历史变化。
- 新库首次写入时生成独立随机标识；建库前的零版本基准仍能读取首批新增。同路径重建不会继承原库的非零进度。恢复备份后若旧游标失效，请先重新核对，再用 `--previous` 传旧值保存新基准。有效检查点仍禁止回退。旧格式库只读时不改写。首次正常写入时同步保存版本索引。游标可跨服务重启使用，确认删除时重置索引，**不在索引中保留已删除编号**。旧游标返回 `CURSOR_EXPIRED`，不可当作没有变化；先取新基准，重新分页核对获准读取的本地名单，再补查期间的变化。不要让旧版服务同时写入同一数据库。

### 让 Claude Code 和 Codex 分别记住进度

仅在正式环境、当前仓库内使用。对 Agent 说“从现在开始记住本地进度”，下次说“继续看上次以来的变化”。需要本地命令权限。普通查询不会自动推进检查点。两个客户端的进度独立，同一客户端的多个窗口共用一份。

```bash
.venv/bin/python checkpoint.py codex
.venv/bin/python checkpoint.py codex --save "<首次取得的 cursor>"
.venv/bin/python checkpoint.py codex --save "<处理完的 next_cursor>" --previous "<本页使用的旧游标>"
```

Claude Code 用 `claude-code` 替换 `codex`。Windows 用 `.venv\Scripts\python.exe`。只读命令返回 `{"cursor":null}` 表示尚未保存。脚本将游标原子写入本项目的 `.boss-checkpoints/`，不存姓名、候选人编号、正文和删除令牌。保存时只读校验本项目正式库；并发冲突时重新读取，不要强行覆盖。过期时完成重新同步再用原游标作为 `--previous` 更新。演示不使用检查点。

### Agent 如何判断错误？

优先检查 MCP 的错误标志，再检查字典或列表首项中的 `error_code`、`message`、`retryable` 和 `requires_user_action`。框架拒绝的参数仍走协议错误通道；工具自身抛出的受控异常可在错误文本中携带 JSON。正常空列表不代表执行失败。

- `LOGIN_REQUIRED`、`VERIFICATION_REQUIRED`、`RATE_LIMITED`：停止并等待人工处理。`_partial=true` 时保留已完成部分，不自动重跑。
- `CONTACT_UNCONFIRMED`：只说明结果未知，先人工核实实际会话，禁止补发。
- `DATA_CONFLICT`、`PREVIEW_INVALID`：重新读取，涉及删除时重新预览并确认。`READ_BUSY` 可稍后重试一次只读查询。

## 工具清单

正式服务提供 17 个 MCP 工具。演示服务只开放其中两个本地只读工具。搜索、查看、评分和沟通均不属于只读进度查询。

### 搜索与查看

| Tool                     | 说明                                                             |
| ------------------------ | ---------------------------------------------------------------- |
| `boss_login`             | 登录 BOSS 直聘（检查 Cookie，失效则等待手动登录）                |
| `boss_search_candidates` | 单关键词搜索候选人（支持滚动加载、自动去重、自动存入数据库）     |
| `boss_multi_search`      | 多关键词搜索并入库，默认 `auto_view=true`，会尝试查看            |
| `boss_view_by_index`     | 按当前列表查看并保存截图，核对编号后更新已有记录，链接不保证取得 |
| `boss_view_by_expect_id` | 通过 expectId 在当前页面查找并查看候选人                         |
| `boss_view_candidate`    | 通过个人页面 URL 查看文本（旧入口，SPA 页面可能无结果）          |
| `boss_greet_by_index`    | 核对索引与已确认的 `expect_id` 后才尝试联系，结果需人工核实      |
| `boss_send_greeting`     | 通过 URL 尝试联系，结果不明时禁止自动重试                        |

### 数据库与筛选

| Tool                    | 说明                                                              |
| ----------------------- | ----------------------------------------------------------------- |
| `boss_query_db`         | 查询候选人数据库（按状态/链接/关键词/日期筛选，无需浏览器）       |
| `boss_update_candidate` | 更新候选人状态/评分/备注                                          |
| `boss_filter_and_score` | **自动筛选+评分**（按 YAML 条件过滤，多维度评分，Top N 标记入库） |
| `boss_export_report`    | 导出累计入围名单（含历史及人工入围），不是本轮评分结果            |
| `boss_pipeline_status`  | 查看招聘流水线进度（统计 + 恢复建议）                             |
| `boss_clear_dedup`      | 按 ID、状态或日期预览，再确认删除完整记录（不支持无条件清库）     |

### 评估与维护

| Tool                      | 说明                                             |
| ------------------------- | ------------------------------------------------ |
| `boss_evaluate_candidate` | 固定关键词评估，不能替代按岗位要求人工复核       |
| `boss_reload`             | 重载部分模块与数据库；入口或工具签名变更需重启   |
| `boss_debug_page`         | 只读页面结构，不返回正文、HTML、表单值或链接参数 |

## 候选人数据库

搜索结果保存在本机 `candidates_db.json`，文件未加密。若其他服务已改写文件，当前服务会拒绝覆盖，请重载后核对。数据库使用 `expectId` 区分候选人，不能用同名或旧列表序号代替编号。

**报告范围**：`boss_export_report` 按已保存的分数汇总本地仍为 `shortlisted` 的记录，不区分岗位或入围批次。重评不会自动撤销人工或历史入围。本轮 Top N 以当次 `boss_filter_and_score` 的返回值为准，不要为查看报告擅自重评。

**状态保护**：核对成功的查看只把 `new` 改为 `viewed`；规则评分只处理 `new`、`viewed` 和 `shortlisted`。已沟通及已拒绝的状态不会因查看或重评被覆盖。人工核实后可用 `boss_update_candidate` 更新状态。

### 如何删除本地记录？

**旧脚本需要调整**：`boss_clear_dedup` 删除的是整条记录，包括评分、备注、链接，不只是去重标记。仅接受一个条件：非空 `expect_ids`、精确 `status` 或 `before_date`（首次发现日期早于 YYYY-MM-DD，不含当天）。

1. 预览：`boss_clear_dedup(status="legacy")`。收到 `status="preview"` 时只读取 `matched` 影响数量，不写库。零匹配不发令牌。
2. 向用户说明条件、数量及不可恢复性，**等待明确确认**。不要自动串联两次调用。令牌用于绑定预览，不代表用户授权；客户端仍需控制删除工具的调用权限。
3. 确认后在同一服务传回相同条件和预览令牌：`boss_clear_dedup(status="legacy", confirmation_token="<本次令牌>")`。仅最新预览有效，5 分钟后失效。写库、重载或成功使用后需重新预览。
4. 以 `status="success"`、`cleared` 和 `remaining` 核对结果。该操作不删除本地截图、备份或已导出的报告。

**中断后**：先核对本地进度和实际操作结果。不要盲目重放删除或联络请求。

## 搜索配置与数据保护

只在已获得相应许可且需要访问平台时准备浏览器。正式服务通过 Playwright 和 Chrome DevTools Protocol（CDP）连接本机浏览器，默认检查 `127.0.0.1:9222`，未配置端点时也可尝试启动独立浏览器。其他本机端口需显式设置 `BOSS_CDP_URL`，不连接远程地址。请使用独立浏览器环境，勿向外部开放调试端口。需要 Chromium 后备环境时再运行 `.venv/bin/python -m playwright install chromium`。登录和验证由本人在本机完成。遇到登录失效、安全验证或限流时停止操作。

首次配置岗位时，将 [search_profile.example.yaml](search_profile.example.yaml) 复制为 `search_profile.yaml`，不要覆盖已有配置。`keywords` 定义搜索词，`filter` 和 `scoring` 影响本地规则评分，不代表把所有条件提交给平台。多关键词搜索须传入有效关键词或先配置 `keywords`。

- **本机文件**：候选人 JSON 和登录 Cookie 均未加密。Cookie 读写限制在适用于 `www.zhipin.com` 的域名范围，旧文件不会自动清理。建议使用独立浏览器配置，限制文件访问权限。
- **客户端和模型**：即使使用摘要，仍可能包含姓名和编号。Markdown 报告、截图和调试输出也可能包含个人信息。不要将它们贴进公开 Issue 或未经授权的模型会话。
- **招聘决策**：规则评分会更新本地入围状态和分数。请人工核对依据，不要把关键词得分作为唯一录用或拒绝理由。

## 常见问题

### 这是 BOSS 直聘官方 API 吗？能用于求职投递吗？

不是。这个项目服务于招聘者，不是求职投递工具。平台能力依赖招聘者网页和浏览器状态，页面改版可能影响可用性。代码许可不等于平台接入许可。

### 可以不用账号、Chrome 或 API Key 吗？

可以。终端 Demo 不需要 BOSS 账号、Chrome 或模型密钥。本地查询也不要求平台登录。自然语言对话使用你选择的 AI 客户端，其账号、费用和数据策略另计。访问真实招聘页面则需要有效账号和相应许可。

### AI 会自动筛选并发送消息吗？

本地评分使用规则，不是通用的 JD 语义匹配。Skill 默认只起草消息。正式服务提供联系工具，但页面操作不等于成功送达；返回 `unknown` 时先人工检查实际会话，不要补发。

### 为什么搜索结果与城市或薪资条件不符？

只有页面明确显示没有匹配结果时才记为零并继续；超时、验证、登录失效或分享面板无法安全关闭时会停止。当前平台搜索只应用关键词。请检查 `unapplied_filters`；若有 `_partial`，结果不完整。没有匹配和查询失败不同，先检查错误码及授权状态。

### 为什么终端启动后一直等待？

默认 `stdio` 模式在等待客户端的 JSON-RPC 输入，不是网页服务。只想排障时运行 `.venv/bin/python server.py --check`。JSON 写入 stderr，退出码 `1` 表示核心检查失败，`0` 仍可能有可选项警告。自检只探测本机 HTTP 调试端点，不启动浏览器、不登录、不读取 Cookie、不迁移旧库。更多问题见[排查清单](docs/mcp-clients.md#排查清单)。

### 为什么查看后仍没有简历正文或分享链接？

部分页面使用 Canvas 渲染，截图成功不代表获得可复制文字或有效链接。截图可能留在系统临时目录。二维码解码需要 Pillow、pyzbar 和系统 zbar；缺失时不影响本地查询。不要默认将截图发给外部服务。

## 发布前检查

在干净的源码副本中运行以下命令。测试使用虚构记录和模拟浏览器，不要求平台凭据。

```bash
uv run --no-project --python 3.12 --with-requirements requirements.txt --with pytest python -B -m pytest -q -p no:cacheprovider -W error
git diff --check
git diff --cached --check
```

发布前检查 [CI](.github/workflows/ci.yml) 的基线与更新版本任务、客户端与 Skill 配置、演示输出和升级说明。逐项核对待发布文件，排除候选人库、Cookie、真实岗位配置、截图、环境变量、客户端设置和检查点。离线测试通过不代表已在真实平台完成端到端验证。

## License

[MIT License](LICENSE) 适用于本项目软件及相关文档，不授予平台访问、商标使用或个人信息处理权限。
