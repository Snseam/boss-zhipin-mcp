# 多平台 MCP 客户端配置指南

[BOSS 直聘双角色 MCP Server 与 Skill](../README.md) 同时面向招聘者（`boss-recruiter`）与求职者（`boss-seeker`）。正式服务默认使用本机 `stdio`，也支持本机 `streamable-http`；只读演示 `boss-recruiter-demo` / `boss-seeker-demo` 使用 `stdio`。下文列出配置示例，不代表已验证所有客户端版本。运行环境为 Python 3.12+ 和 `fastmcp>=4.2.11,<5`。

## 生成本机配置

在仓库根目录执行 `python3 install.py --demo --client codex`（求职者端加 `--role seeker`，Windows 用 `py -3`）。去掉 `--demo` 则执行正式环境自检并生成正式配置。安装过程和诊断写入 stderr，指定 `--client` 后 stdout 仅含一份 JSON 或 TOML。按下方对应章节合并，不要重定向覆盖现有配置。

`--client` 可取 `claude-code`、`claude-desktop`、`cursor`、`workbuddy`、`vscode`（Copilot）、`vscode-local`（旧格式）、`codex`。移动仓库后需重新生成路径。招聘者演示使用 `boss-recruiter-demo`（2 工具），正式使用 `boss-recruiter`（17 工具）；求职者演示使用 `boss-seeker-demo`（3 工具），正式使用 `boss-seeker`（19 工具，详见[求职者工具参考](seeker-tools.md)）。先检查服务名，演示不要连接到正式库。

**Skill 与 MCP 分开验证**：重启客户端，在信任的本项目中检查 Claude Code 的 `/boss-recruiter` 或 Codex 的 `$boss-recruiter`，再确认 MCP 工具列表。Skill 入口按需加载同目录的 `references/`。若 Codex 找不到技能，检查 `.agents/skills/boss-recruiter` 是否为可用目录链接。Windows 等环境若检出成文本文件，可在支持符号链接的环境重新检出，或先备份占位文件，再将 `.claude/skills/boss-recruiter` 整个目录复制到该位置；手动副本需自行同步更新。安装器不会修改全局技能目录。

单独安装 wheel 时可把 `command` 设为虚拟环境里 `boss-zhipin-mcp` 的绝对路径，`args` 为空；演示改用 `boss-recruiter-demo` 并传 `--stdio`。源码脚本仍可直接使用。自定义正式数据目录时，在客户端环境与检查点命令中统一配置绝对路径 `BOSS_DATA_DIR`。不要公开含本机路径的配置片段。详见[正式数据位置](configuration.md#正式数据位置)。

## 通用前置条件与注意事项

以下 6 点针对正式服务。演示和本地只读查询无需启动浏览器：

1. **仅限本机桌面端运行**：本服务依赖本机 Python 与 Patchright / Playwright 浏览器环境，优先连接本机 Chrome CDP 调试端口（招聘者默认 `localhost:9222`，求职者默认 `localhost:9223`），未启动外部调试端口时由 Patchright 托管启动，无法作为纯云端无本地环境的远程 MCP 使用。
2. **使用虚拟环境 Python 的绝对路径**：大多数桌面客户端启动 `stdio` 子进程时不会加载 shell 环境变量（`PATH`），`command` 请填写绝对路径：
   - macOS / Linux：`/path/to/boss-zhipin-mcp/.venv/bin/python`
   - Windows：`C:\\path\\to\\boss-zhipin-mcp\\.venv\\Scripts\\python.exe`（JSON 中反斜杠需双写）
3. **系统代理绕过 `localhost`**：如果本机开启了 Clash 等代理工具，请在 `env` 中配置 `"NO_PROXY": "localhost,127.0.0.1"`，避免连接 Chrome CDP 时出现 `Unexpected status 400`。
4. **先做启动自检**：配置客户端前，建议在仓库目录先执行一次自检，确认返回 `"status": "ok"`：
   ```bash
   .venv/bin/python server.py --check
   ```
   诊断 JSON 写入 stderr，stdout 留给 MCP。退出码 `1` 表示核心检查失败，请按 `checks` 中的错误提示修复。退出码 `0` 时仍需查看可选项：例如 CDP 未就绪不影响本地查询，二维码解码缺失不影响 MCP 连接。自检不会打开浏览器或验证登录。
5. **长耗时工具的超时处理**：
   - `boss_multi_search`（多关键词批量搜索 + `auto_view`）与 `boss_login` 可能耗时超过 30 秒。
   - 如果你使用的客户端默认工具调用超时较短（例如 30 秒）且无法调大，建议改用单关键词 `boss_search_candidates`，或先运行 `boss_multi_search(auto_view=False)` 分批处理——结果会实时写入 `candidates_db.json`，支持断点续跑。
6. **Canvas 简历截图说明**：`boss_view_by_index` / `boss_view_by_expect_id` 返回本地 PNG 截图路径；若当前客户端或模型不支持直接读取本地图片，可结合返回的文本字段与 `share_url` 进行筛选与跟进。

## 客户端配置速查

| 客户端                                      | 配置文件位置                                            | 顶层字段                       | 传输方式                            |
| ------------------------------------------- | ------------------------------------------------------- | ------------------------------ | ----------------------------------- |
| **WorkBuddy（桌面端）**                     | `~/.workbuddy/mcp.json` 或 `<项目>/.workbuddy/mcp.json` | `mcpServers`                   | `stdio`（推荐） / `streamable-http` |
| **Claude Code**                             | `<项目>/.mcp.json`（或 `claude mcp add`）               | `mcpServers`                   | `stdio`                             |
| **Claude Desktop**                          | `claude_desktop_config.json`                            | `mcpServers`                   | `stdio`                             |
| **Cursor**                                  | `~/.cursor/mcp.json` 或 `<项目>/.cursor/mcp.json`       | `mcpServers`                   | `stdio`                             |
| **VS Code（Copilot harness）**              | `~/.copilot/mcp-config.json` 或工作区根目录 `.mcp.json` | `mcpServers`                   | `stdio` / `http`                    |
| **VS Code（旧 Local harness）**             | `<项目>/.vscode/mcp.json`                               | `servers`                      | `stdio` / `http`（旧格式）          |
| **Codex CLI / Desktop**                     | `~/.codex/config.toml`                                  | `[mcp_servers.<name>]`         | `stdio`                             |
| **Cherry Studio / Trae / Windsurf / Cline** | 客户端内「MCP 服务器」设置                              | 通常为 `mcpServers` 或表单录入 | `stdio` / `streamable-http`         |

---

## 1. WorkBuddy（桌面端）

WorkBuddy 原生支持自定义本地 `stdio` MCP Server。

### 配置文件路径

- **全局生效**：
  - macOS / Linux：`~/.workbuddy/mcp.json`
  - Windows：`%USERPROFILE%\.workbuddy\mcp.json`
- **仅当前项目生效**：`<项目目录>/.workbuddy/mcp.json`
- **界面入口**：侧边栏「插件 → MCP 服务器 → 配置 MCP」（或「连接器 → 自定义连接器 → 配置 MCP」）。

> 注意文件名是 `mcp.json`，与 Claude Code 的 `.mcp.json` 不同。

### 配置示例（macOS / Linux）

```json
{
  "mcpServers": {
    "boss-recruiter": {
      "command": "/path/to/boss-zhipin-mcp/.venv/bin/python",
      "args": ["/path/to/boss-zhipin-mcp/server.py"],
      "env": {
        "NO_PROXY": "localhost,127.0.0.1"
      },
      "timeout": 300000
    }
  }
}
```

### 配置示例（Windows）

```json
{
  "mcpServers": {
    "boss-recruiter": {
      "command": "C:\\path\\to\\boss-zhipin-mcp\\.venv\\Scripts\\python.exe",
      "args": ["C:\\path\\to\\boss-zhipin-mcp\\server.py"],
      "env": {
        "NO_PROXY": "localhost,127.0.0.1"
      },
      "timeout": 300000
    }
  }
}
```

### WorkBuddy 使用提示

- 保存配置后，在 MCP / 连接器面板确认目标服务可用。首次加载如弹出信任提示，请先核对服务名、代码来源、解释器和启动参数，再决定是否批准。
- WorkBuddy 默认工具调用超时为 **30 秒（30000 ms）**，不同版本对用户级 `mcp.json` 中自定义 `timeout` 字段的支持可能存在差异。若运行 `boss_multi_search` 或 `boss_login` 触发超时，可先在本地 Chrome 手动完成 BOSS 直聘登录，并改用 `boss_search_candidates` 单关键词分批调用。

---

## 2. Claude Code

### 方式 A：项目级 `.mcp.json`

在项目根目录创建 `.mcp.json`：

```json
{
  "mcpServers": {
    "boss-recruiter": {
      "command": "/path/to/boss-zhipin-mcp/.venv/bin/python",
      "args": ["/path/to/boss-zhipin-mcp/server.py"],
      "env": {
        "NO_PROXY": "localhost,127.0.0.1"
      }
    }
  }
}
```

### 方式 B：命令行添加

```bash
claude mcp add boss-recruiter \
  -e NO_PROXY=localhost,127.0.0.1 \
  -- /path/to/boss-zhipin-mcp/.venv/bin/python /path/to/boss-zhipin-mcp/server.py
```

---

## 3. Claude Desktop

编辑 Claude Desktop 配置文件：

- macOS：`~/Library/Application Support/Claude/claude_desktop_config.json`
- Windows：`%APPDATA%\Claude\claude_desktop_config.json`

```json
{
  "mcpServers": {
    "boss-recruiter": {
      "command": "/path/to/boss-zhipin-mcp/.venv/bin/python",
      "args": ["/path/to/boss-zhipin-mcp/server.py"],
      "env": {
        "NO_PROXY": "localhost,127.0.0.1"
      }
    }
  }
}
```

修改保存后，完全退出并重启 Claude Desktop 生效。

---

## 4. Cursor

编辑 Cursor MCP 配置文件：

- 全局：`~/.cursor/mcp.json`
- 项目级：`<项目目录>/.cursor/mcp.json`

```json
{
  "mcpServers": {
    "boss-recruiter": {
      "command": "/path/to/boss-zhipin-mcp/.venv/bin/python",
      "args": ["/path/to/boss-zhipin-mcp/server.py"],
      "env": {
        "NO_PROXY": "localhost,127.0.0.1"
      }
    }
  }
}
```

保存后可在 Cursor `Settings → Tools & MCP` 中刷新并确认工具列表已加载。

---

## 5. VS Code（GitHub Copilot）

新建的 Copilot harness 使用标准 `mcpServers` 格式。可在 VS Code 中打开 **Chat: Open Customizations → MCP Servers → Add Server**，选择 Command (stdio)，也可手动编辑：

- 用户级：`~/.copilot/mcp-config.json`（若设置了 `COPILOT_HOME`，使用 `$COPILOT_HOME/mcp-config.json`）
- 工作区级：仓库根目录 `.mcp.json`

```json
{
  "mcpServers": {
    "boss-recruiter": {
      "type": "stdio",
      "command": "/path/to/boss-zhipin-mcp/.venv/bin/python",
      "args": ["/path/to/boss-zhipin-mcp/server.py"],
      "env": {
        "NO_PROXY": "localhost,127.0.0.1"
      }
    }
  }
}
```

旧版 **Local harness** 使用 `.vscode/mcp.json` 与 `servers` 字段，属于已弃用的编辑器管理格式：

```json
{
  "servers": {
    "boss-recruiter": {
      "type": "stdio",
      "command": "/path/to/boss-zhipin-mcp/.venv/bin/python",
      "args": ["/path/to/boss-zhipin-mcp/server.py"],
      "env": {
        "NO_PROXY": "localhost,127.0.0.1"
      }
    }
  }
}
```

新配置请优先使用 Copilot harness 格式；如需继续维护旧 Local harness 配置，按该模式现有配置运行。

---

## 6. Codex CLI / Codex Desktop

在 `~/.codex/config.toml` 中添加：

```toml
[mcp_servers.boss-recruiter]
command = "/path/to/boss-zhipin-mcp/.venv/bin/python"
args = ["/path/to/boss-zhipin-mcp/server.py"]
tool_timeout_sec = 300

[mcp_servers.boss-recruiter.env]
NO_PROXY = "localhost,127.0.0.1"
```

---

## 7. 其他 MCP 客户端（Cherry Studio / Trae / Windsurf / Cline 等）

### 方式 A：`stdio` 本地启动（推荐）

如果客户端提供图形化表单，按以下字段填写：

- **名称**：`boss-recruiter`
- **类型 / 传输协议**：`stdio`
- **命令（Command）**：`/path/to/boss-zhipin-mcp/.venv/bin/python`
- **参数（Args）**：`/path/to/boss-zhipin-mcp/server.py`
- **环境变量（Env）**：`NO_PROXY=localhost,127.0.0.1`

如果客户端支持粘贴 JSON，直接使用与 Claude Desktop / Cursor 相同的 `mcpServers` 结构即可。

### 方式 B：本地 `Streamable HTTP` 模式

如果某些客户端更适合通过本地 HTTP URL 连接（例如需要复用同一个常驻 MCP 进程），可先在终端手动启动 HTTP 服务：

```bash
NO_PROXY=localhost,127.0.0.1 /path/to/boss-zhipin-mcp/.venv/bin/python /path/to/boss-zhipin-mcp/server.py --transport streamable-http --port 8090
```

然后在客户端中选择 `Streamable HTTP` 类型，填入本地端点地址：

```text
http://127.0.0.1:8090/mcp
```

---

## 排查清单

- **客户端里看不到工具 / 状态灯为红**：先运行 `.venv/bin/python server.py --check`，确认虚拟环境、依赖与配置无误，再检查 JSON/TOML 语法是否有效。
- **找不到 `python` 或模块**：确认 `command` 是 `.venv` 内 Python 的绝对路径，而非裸命令 `python` / `python3`。
- **连接 Chrome 报错 `Unexpected status 400`**：在对应客户端的 `env` 中补充 `NO_PROXY=localhost,127.0.0.1`。
- **单次调用超时**：优先在本地 Chrome 提前登录 BOSS 直聘，减少 `boss_login` 等待；搜索时改用 `boss_search_candidates` 或 `boss_multi_search(auto_view=False)` 分批执行。
