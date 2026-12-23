<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/brand/hero-dark.svg">
  <img src="assets/brand/hero-light.svg" alt="上次之后，谁有了新进展？虚构数据示例：演示甲已入围，演示丙为新增。" width="100%">
</picture>

# BOSS 直聘 MCP Server 与招聘者 Skill

在 Claude Code、Codex 等 AI 客户端里查询本地招聘进度，核对候选人变化，起草跟进消息。**非官方项目，仅面向招聘者。**

**[体验无账号 Demo](#无账号演示)** · **[接入正式服务](#接入正式服务)** · [客户端配置](docs/mcp-clients.md) · [17 个工具](docs/tools.md)

v3.1.0.dev0 开发版 · Python 3.12+ · [跨平台 CI](.github/workflows/ci.yml) · [MIT](LICENSE)

## 无账号演示

先检出当前分支或解压完整仓库，进入含 `install.py` 的根目录。没有 uv 时需本机提供 Python 3.12+、venv 和 pip。终端 Demo 无需 BOSS 账号、浏览器或模型密钥，首次安装可能联网下载 Python 和依赖。

```bash
python3 install.py --demo --client claude-code
```

Codex 用户将 `claude-code` 换成 `codex`。Windows 用 `py -3` 替代 `python3`。有 uv 但没有 Python 时，运行 `uv run --no-project --python 3.12 install.py --demo --client codex`。

**看到 3 位虚构候选人、其中 2 位待查看，就说明演示可用。** 若想从客户端提问，把输出片段合并到对应设置，保留原有配置。只启用 `boss-recruiter-demo`，重启客户端后试试：

> **你**　上次演示基准之后，谁的状态变了？谁是新来的？
>
> **示例回答**　演示甲进入入围名单。演示丙是新增候选人，尚未查看。没有打开浏览器，也没有发送消息。

演示只提供进度和查询两个只读工具。数据在临时目录中，重启后重置。上方为虚构对话示意，下方为终端运行结果。

<details>
<summary>查看终端演示和可核对的输出</summary>

![终端演示：3 位候选人、1 位新增、1 次更新](assets/demos/terminal.png)

安装后可再次运行 `.venv/bin/python demo.py`，Windows 使用 `.venv\Scripts\python.exe demo.py`。

| 你可以这样问                       | 可以核对的结果                                                            |
| ---------------------------------- | ------------------------------------------------------------------------- |
| 只查演示服务的招聘进度。           | `demo=true`，共 3 人，2 人待查看，1 人入围。                              |
| 哪些人还没查看？只列名字。         | 演示乙、演示丙。                                                          |
| 从演示基准开始，哪些人发生了变化？ | 演示甲更新为入围，演示丙新增。使用 `demo_baseline`，不是当前的 `cursor`。 |
| 给演示甲写一句面谈邀请，不要发送。 | 客户端起草一条消息，未联系任何人。                                        |

</details>

## 接入正式服务

> [!IMPORTANT]
> 正式服务使用本地真实数据，不会因为本地部署就获得平台许可。访问平台前请确认使用许可和个人信息处理权限。工具结果可能进入客户端所用模型的上下文。建议先停用演示连接，避免选错库。

安装器只打印配置，**不会替你改写客户端设置或授权**。按客户端选择一项：

<details>
<summary><strong>Claude Code</strong> · 项目配置和 Skill</summary>

```bash
python3 install.py --client claude-code
```

将生成的 `boss-recruiter` 条目合并到项目 `.mcp.json`。重启后检查 `/boss-recruiter` 和 MCP 工具列表。

</details>

<details>
<summary><strong>Codex</strong> · CLI 和桌面端</summary>

```bash
python3 install.py --client codex
```

将生成的 TOML 合并到 `~/.codex/config.toml`。在信任的仓库中重启，检查 `$boss-recruiter` 和 MCP 工具列表。

</details>

<details>
<summary><strong>Claude Desktop、Cursor、WorkBuddy、VS Code</strong> · 其他客户端</summary>

```bash
python3 install.py
```

按[客户端指南](docs/mcp-clients.md)选取所需片段。支持 MCP 不代表支持项目 Skill。

</details>

正式安装使用浏览器和二维码依赖，配置生成前先自检。首次启动前如发现旧库请先备份。原有源码用户的数据位置不变；独立安装和 `BOSS_DATA_DIR` 参见[配置与升级](docs/configuration.md)。

## 招聘者 Skill

MCP 提供工具，[Skill](.claude/skills/boss-recruiter/SKILL.md) 帮助 Agent 选择最小必要操作。Claude Code 和 Codex 共用同一份指引。请在客户端保留工具审批。

| 你想做什么           | Agent 应该怎么做                                           |
| -------------------- | ---------------------------------------------------------- |
| 今天处理到哪了？     | 只读本地统计，无需登录，也不会同步平台消息。               |
| 上次之后有哪些变化？ | 用当前客户端的旧游标查询。每页处理成功后再记住进度。       |
| 只核对这一个人       | 按确认的编号查摘要，不自动读取简历正文。                   |
| 帮我写一条面谈邀请   | 默认只起草，不发送。结果不明时先人工核对，禁止补发。       |
| 清理部分旧记录       | 预览数量，等待二次确认。删除的是完整记录，不只是去重标记。 |

入围报告是**累计名单**，不代表本轮评分。涉及真实页面的操作遇到登录、验证、限流或身份不一致时应停止。

## 文档与开发

- [工具、错误码和增量查询](docs/tools.md) · [安装与排障](docs/troubleshooting.md)
- [数据保护与升级说明](docs/configuration.md) · [岗位示例](examples/search_profile.example.yaml)
- [源码架构、开发和验证](docs/architecture.md) · [客户端配置](docs/mcp-clients.md)

[MIT 许可](LICENSE) 适用于项目代码和文档，不授予平台接入、商标或个人信息处理权限。
