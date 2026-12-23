# 招聘者 MCP 工具参考

[返回首页](../README.md) · [配置和数据保护](configuration.md) · [连接客户端](mcp-clients.md)

仅需要统计时使用 `boss_pipeline_status`；只需本地名单时使用 `boss_query_db`。这两项不要求登录，且是演示服务的全部工具。下列调用是 MCP 参数示意，不是在终端直接运行的命令。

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

仅在同一正式数据目录使用。独立安装可用 `boss-recruiter-checkpoint` 替代 `.venv/bin/python checkpoint.py`。设置了 `BOSS_DATA_DIR` 时，脚本进程必须使用与正式 MCP 相同的绝对路径。对 Agent 说“从现在开始记住本地进度”，下次说“继续看上次以来的变化”。需要本地命令权限。普通查询不会自动推进检查点。两个客户端的进度独立，同一客户端的多个窗口共用一份。

```bash
.venv/bin/python checkpoint.py codex
.venv/bin/python checkpoint.py codex --save "<首次取得的 cursor>"
.venv/bin/python checkpoint.py codex --save "<处理完的 next_cursor>" --previous "<本页使用的旧游标>"
```

Claude Code 用 `claude-code` 替换 `codex`。Windows 用 `.venv\Scripts\python.exe`。只读命令返回 `{"cursor":null}` 表示尚未保存。脚本将游标原子写入正式数据目录下的 `.boss-checkpoints/`，不存姓名、候选人编号、正文和删除令牌。保存时只读校验本项目正式库；并发冲突时重新读取，不要强行覆盖。过期时完成重新同步再用原游标作为 `--previous` 更新。演示不使用检查点。

### Agent 如何判断错误？

优先检查 MCP 的错误标志，再检查字典或列表首项中的 `error_code`、`message`、`retryable` 和 `requires_user_action`。框架拒绝的参数仍走协议错误通道；工具自身抛出的受控异常可在错误文本中携带 JSON。正常空列表不代表执行失败。

- `LOGIN_REQUIRED`、`VERIFICATION_REQUIRED`、`RATE_LIMITED`：停止并等待人工处理。`_partial=true` 时保留已完成部分，不自动重跑。
- `CONTACT_UNCONFIRMED`：只说明结果未知，先人工核实实际会话，禁止补发。
- `DATA_CONFLICT`、`PREVIEW_INVALID`：重新读取，涉及删除时重新预览并确认。`READ_BUSY` 可稍后重试一次只读查询。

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
