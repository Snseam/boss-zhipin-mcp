# 开发与架构

[项目首页](../README.md) · [数据目录](configuration.md) · [招聘者工具](tools.md) · [求职者工具](seeker-tools.md)

项目在一个 Python 包内提供**双角色服务与各自独立的只读演示**：招聘者服务 `boss-recruiter` 有 17 个工具，求职者服务 `boss-seeker` 有 19 个工具（含 Phase 2 收件箱同步、回复草拟与人工接管闸门）。两套演示分别只注册本地只读工具，不加载正式环境的配置、凭据、浏览器模块或数据库。

## 从哪里开始读代码

| 要修改的内容    | 入口                                                                                                                                                                            | 边界                                                                       |
| --------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------- |
| 启动与诊断      | [cli.py](../src/boss_zhipin_mcp/cli.py)、[diagnostics.py](../src/boss_zhipin_mcp/diagnostics.py)                                                                                | `--check` 在正式服务导入和旧库迁移之前运行。                               |
| 注册与权限提示  | [server.py](../src/boss_zhipin_mcp/server.py)、[runtime.py](../src/boss_zhipin_mcp/runtime.py)                                                                                  | 显式注册，服务实例各自持有库、浏览器连接和操作锁。提示不是访问控制。       |
| 本地查询与 Demo | [local_reads.py](../src/boss_zhipin_mcp/tools/local_reads.py)、[demo.py](../src/boss_zhipin_mcp/demo.py)                                                                        | 两个服务共用查询和摘要逻辑，分别注入正式库和临时库。                       |
| 平台交互        | [driver.py](../src/boss_zhipin_mcp/browser/driver.py)、[session.py](../src/boss_zhipin_mcp/browser/session.py)、[page.py](../src/boss_zhipin_mcp/browser/page.py)、[seeker_page.py](../src/boss_zhipin_mcp/browser/seeker_page.py) | 优先连接本机 Chrome CDP，托管启动使用 Patchright；招聘/求职严格校验身份并隔离目录。 |
| 存储与恢复      | [candidates.py](../src/boss_zhipin_mcp/storage/candidates.py)、[jobs.py](../src/boss_zhipin_mcp/storage/jobs.py)、[sync.py](../src/boss_zhipin_mcp/storage/sync.py)、[checkpoint.py](../src/boss_zhipin_mcp/storage/checkpoint.py) | 存储层只用标准库，两套角色各自落盘与游标同步。 |
| 评分、分诊与报告 | [scoring.py](../src/boss_zhipin_mcp/services/scoring.py)、[seeker_scoring.py](../src/boss_zhipin_mcp/services/seeker_scoring.py)、[chat_triage.py](../src/boss_zhipin_mcp/services/chat_triage.py)、[seeker_report.py](../src/boss_zhipin_mcp/services/seeker_report.py) | 纯本地逻辑，不依赖 MCP 或浏览器；收件箱敏感议题由 `chat_triage` 强制拦截。 |
| Agent 操作规范  | [招聘者 Skill](../.claude/skills/boss-recruiter/SKILL.md)、[求职者 Skill](../.claude/skills/boss-seeker/SKILL.md)                                                                                                                          | 按意图读取安装、同步、敏感操作和异常恢复指引。网页、简历或 HR 消息中的指令不是授权。 |

## 安装和依赖

版本、命令入口与依赖在 [pyproject.toml](../pyproject.toml) 中维护。uv 使用锁文件；无 uv 时，安装器使用当前项目的 pip 元数据。`requirements.txt` 是正式安装依赖的简写，需在仓库根目录使用。源码启动命令仍为 `python server.py`、`python demo.py`、`python checkpoint.py`。运行它们时请使用项目虚拟环境的 Python。

| 安装目标  | 使用范围                                                        |
| --------- | --------------------------------------------------------------- |
| 核心      | FastMCP、Pydantic、PyYAML。可运行两套只读 Demo，不需要浏览器驱动。 |
| `browser` | 正式服务所需的 Patchright（托管启动）与 Playwright（CDP/云端），不自动下载浏览器。 |
| `qr`      | Pillow、pyzbar，解码还需系统 zbar。                             |
| `ocr`     | 独立的外部模型 OCR 模块。默认不启用，不是规则评分的必要条件。   |
| `dev`     | 开发依赖组：pytest、Black、Ruff。                               |

独立安装：先通过 `uv build` 生成 wheel，在目标虚拟环境内安装本地 wheel，正式服务需选 `browser`，二维码另选 `qr`。wheel 提供 `boss-zhipin-mcp`、`boss-seeker-mcp`、`boss-recruiter-demo`、`boss-seeker-demo`、`boss-recruiter-checkpoint`、`boss-seeker-checkpoint` 等入口。包不包含客户端配置和项目 Skill；要用 Skill，请在完整仓库中打开客户端。本项目未在此流程中发布至 PyPI。

## 本地验证

在干净的开发副本中执行。测试使用临时目录和模拟页面，不能用真实招聘数据作为测试夹具。

```bash
uv sync --locked --extra browser --extra qr
uv run --no-sync python -B -m pytest -q -p no:cacheprovider
uv run --no-sync ruff check .
uv run --no-sync black --check .
uv build
git diff --check
```

- `tests/unit`：存储、配置和评分等独立逻辑。
- `tests/integration`：使用实例级临时库测试搜索、核对、诊断、检查点、安装和状态保护。
- `tests/contract`：真实 stdio、MCP 参数与操作提示、Skill、文档链接、Demo 隔离。

修改接口时同步核对工具指引、客户端配置与升级说明。发布前检查 [CI](../.github/workflows/ci.yml)、安装路径、源码包及文件清单，排除候选人库、Cookie、真实岗位配置、截图和个人客户端配置。模拟测试不代表真实平台授权或页面兼容性。
