# 求职者（应聘者）MCP 工具参考

[返回首页](../README.md) · [招聘者工具](tools.md) · [配置和数据保护](configuration.md) · [连接客户端](mcp-clients.md)

仅需要统计与配额余量时使用 `boss_seeker_status`；只需本地岗位或收件箱摘要时使用 `boss_seeker_query_jobs` 与 `boss_seeker_query_chats`。这三项不要求登录，也是只读演示服务 `boss-seeker-demo` 的全部工具。

## 工具清单

正式求职服务 `boss-seeker` 提供 19 个 MCP 工具，数据与浏览器 Profile 独立保存在 `<数据目录>/seeker/`，与招聘者端物理隔离。本地未启动外部 Chrome CDP 时，托管启动默认使用 **Patchright**。

### 本地只读与报告

| Tool | 说明 |
| --- | --- |
| `boss_seeker_status` | 查看求职流水线统计、状态分布、待人工接管会话数、当日搜索/打招呼配额与 `cursor` |
| `boss_seeker_query_jobs` | 本地筛选查询岗位（状态/最低薪资/城市/来源/关键词/风险标记/编号），支持 `compact`/`full` 与 `since` 增量同步 |
| `boss_seeker_query_chats` | 本地查询已同步的 HR 会话摘要（按人工接管标记/类别/未读/岗位编号筛选） |
| `boss_seeker_export_report` | 导出累计 `shortlisted` 拟投递清单，支持 `markdown` 或离线单文件交互式 `html` 看板 |

### 本地排雷、草稿与维护

| Tool | 说明 |
| --- | --- |
| `boss_seeker_filter_and_score` | 按 `seeker_profile.yaml` 与 `resume.md` 执行硬筛排雷（黑名单/外包词/薪资底线/HR活跃度/福利 AND）与评分入围 |
| `boss_seeker_draft_greeting` | 为指定岗位生成或保存个性化招呼语草稿（本地落盘，尚未发送） |
| `boss_seeker_draft_reply` | 为已同步 HR 会话生成或保存回复草稿，附带消息分类与人工接管提示（尚未发送） |
| `boss_seeker_update_job` | 更新岗位状态、匹配分、备注或招呼语草稿 |
| `boss_seeker_clear_jobs` | 单条件预览并凭 5 分钟单次 `confirmation_token` 永久删除岗位记录 |
| `boss_seeker_reload` | 重载求职端模块、偏好配置、简历文本和本地岗位库 |

### 平台采集与收件箱只读

| Tool | 说明 |
| --- | --- |
| `boss_seeker_login` | 检查或等待牛人（求职者）登录，若检测到招聘者身份返回 `ROLE_MISMATCH` |
| `boss_seeker_search_jobs` | 单/多关键词搜岗（应用城市/经验/学历/薪资代码），拦截 `/wapi/zpgeek/search/joblist.json` 明文入库 |
| `boss_seeker_recommend_jobs` | 拉取 BOSS 个性化推荐职位流，拦截 `/wapi/zpgeek/pc/recommend/job/list.json` 明文入库 |
| `boss_seeker_view_job` | 按 `encrypt_job_id` 打开详情页补齐完整 JD、真实福利、HR 活跃度及是否已下线 |
| `boss_seeker_sync_chats` | 只读同步 `/web/geek/chat` 收件箱会话到本地库，分类 HR 消息并标注待人工接管会话 |
| `boss_seeker_read_chat` | 只读打开单条 HR 会话拉取最近消息与人工接管评估 |
| `boss_seeker_debug_page` | 只读脱敏页面结构，不返回正文、HTML、表单值或链接参数 |

### 平台沟通（强确认与人工接管闸门）

| Tool | 说明 |
| --- | --- |
| `boss_seeker_greet_job` | 核对 `encrypt_job_id`、职位名与公司后发起沟通；受独立日上限与冷却保护，结果不明返回 `CONTACT_UNCONFIRMED` 不得重试 |
| `boss_seeker_reply_chat` | 向已确认 HR 会话发送常规回复；涉及约面试、谈薪、换微信/电话/邮箱、发简历或隐私信息时强制返回 `HUMAN_TAKEOVER_REQUIRED` 阻断 |

## 身份隔离与人工接管闸门

- **账号身份校验（`ROLE_MISMATCH`）**：BOSS 网页端不能一键切换招聘者与牛人身份。若浏览器当前为招聘者（BOSS）会话，求职端工具会立即阻断并提示用户在手机 App「我的 → 设置 → 切换身份」切换为牛人后再操作。
- **人工接管闸门（`HUMAN_TAKEOVER_REQUIRED`）**：`boss_seeker_sync_chats`、`boss_seeker_read_chat` 和 `boss_seeker_draft_reply` 会自动识别约面试、谈期望薪资、交换微信/手机/邮箱、索要附件简历、确认外包/单休等高敏感场景；`boss_seeker_reply_chat` 在打开浏览器前和发送前会做双重校验，一旦命中即阻断发送并交还人工处理。
- **独立安全配额**：打招呼默认每日上限 25 次、间隔 10–15 秒（可通过 `seeker_profile.yaml` 的 `greeting` 或环境变量 `BOSS_SEEKER_MAX_GREETS_PER_DAY` / `BOSS_SEEKER_GREET_MIN_INTERVAL` / `BOSS_SEEKER_GREET_JITTER_MAX` 调整）。

## 求职检查点与增量同步

求职端检查点保存在 `<数据目录>/seeker/.boss-checkpoints/`，与招聘者端完全独立：

```bash
.venv/bin/python checkpoint.py --role seeker codex
.venv/bin/python checkpoint.py --role seeker codex --save "<首次取得的 cursor>"
.venv/bin/python checkpoint.py --role seeker codex --save "<处理完的 next_cursor>" --previous "<旧游标>"
```

独立安装包可使用 `boss-seeker-checkpoint` 替代 `.venv/bin/python checkpoint.py --role seeker`。
