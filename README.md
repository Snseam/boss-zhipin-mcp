<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/brand/hero-dark.svg">
  <img src="assets/brand/hero-light.svg" alt="候选人档案夹与放大镜插画" width="100%">
</picture>

<h1 align="center">BOSS 直聘双角色 MCP Server 与 Skill（招聘者 / 求职者）</h1>

<p align="center">在 Claude Code 或 Codex 里管理招聘进度与求职投递：查本地进度、核对岗位或人选、起草沟通与收件箱跟进。</p>

<p align="center">
  <a href="#无账号演示"><img src="assets/brand/try-demo.png" width="138" alt="试用 Demo"></a>&nbsp;&nbsp;
  <a href="#接入正式服务"><img src="assets/brand/connect.png" width="138" alt="接入客户端"></a>
</p>

<p align="center">
  <a href="docs/mcp-clients.md">客户端配置</a> · <a href="#招聘者-skill">招聘者 Skill</a> · <a href="docs/tools.md">招聘者 17 工具</a> · <a href="docs/seeker-tools.md">求职者 19 工具</a> · <a href="#private-deployment">私有化部署（Experimental）</a> · <a href="docs/troubleshooting.md">排障</a>
</p>

## 无账号演示

**用 3 位虚构候选人试一次。** 无需 BOSS 直聘账号、浏览器或模型密钥。演示只有两个只读工具，不读取正式库，退出后重置。

**运行环境**：安装器优先使用 uv。没有 uv 时，请先准备 Python 3.12+、venv 和 pip。首次安装可能联网下载 Python 和依赖。

在仓库根目录运行以下命令。Windows 用户将 `python3` 换成 `py -3`。

```bash
python3 install.py --demo
```

<details>
<summary>按客户端生成配置 · Windows 与 uv 安装方式</summary>

**Claude Code** · macOS / Linux

```bash
python3 install.py --demo --client claude-code
```

**Codex** · macOS / Linux

```bash
python3 install.py --demo --client codex
```

**Windows** · 以下以 Claude Code 为例，Codex 用户将 `claude-code` 换成 `codex`。

```powershell
py -3 install.py --demo --client claude-code
```

**已安装 uv，但没有 Python**

```bash
uv run --no-project --python 3.12 install.py --demo --client codex
```

</details>

<p align="center">
  <picture>
    <source media="(prefers-reduced-motion: no-preference)" srcset="assets/demos/walkthrough.gif">
    <img src="assets/demos/terminal.png" width="600" alt="终端输出节选：演示甲已入围，演示乙和演示丙待查看，其中演示丙是新增人选。">
  </picture>
  <br>
  <sub>虚构数据 · 根据 <a href="src/boss_zhipin_mcp/demo.py">Demo</a> 实际输出制作的回放 · <a href="assets/demos/terminal.png">查看静态图</a></sub>
</p>

看到 **1 人入围、2 人待查看**，说明终端演示成功。想在对话里试用？按[客户端指南](docs/mcp-clients.md)合并对应配置片段，重启客户端，在两个招聘服务中只启用 `boss-recruiter-demo`。

> **你**　和演示基准相比，谁入围了？谁是新来的？
>
> **示例回答**　演示甲已入围。新来的是演示丙，还没查看。

<details>
<summary>如何核对结果，或在终端再次演示？</summary>

`boss_pipeline_status()` 应返回 `demo=true`。查询演示变化时，把 `demo_baseline` 作为 `boss_query_db` 的 `since` 参数。`cursor` 表示当前时点，用它查询会得到零条变化。

再次运行终端演示：`.venv/bin/python demo.py`。Windows 使用 `.venv\Scripts\python.exe demo.py`。

</details>

## 接入正式服务

> [!IMPORTANT]
> 本项目是非官方的 BOSS 直聘招聘者工具。使用真实数据前，请确认平台许可和个人信息处理权限，保留客户端审批。即使数据保存在本机，工具返回的姓名、编号和简历内容仍可能进入模型上下文。

**先停用演示连接。** 安装器会安装 Patchright、Playwright、Pillow 和 pyzbar 等 Python 包并执行自检，不会安装系统浏览器或 zbar，也不会改写客户端设置或替你授权。若发现旧库，首次启动前请先备份。

如需接入**求职者（牛人）端**，给安装和启动命令加上 `--role seeker`（无账号求职演示加 `--role seeker --demo`），求职数据与浏览器配置独立保存在 `<数据目录>/seeker/`，配套 [求职者 Skill](.claude/skills/boss-seeker/SKILL.md) 与 [求职者工具参考](docs/seeker-tools.md)。未启动本机外部 Chrome CDP 时，托管启动默认使用 **Patchright**。

自检通过后仍需留意警告：访问平台前检查 Chrome 或 Edge；需要解码二维码时检查系统 zbar。缺少这些组件不影响本地查询。

选择下方的客户端。**Windows 用户请将所有命令中的 `python3` 换成 `py -3`。**

<details>
<summary><strong>Claude Code</strong>　项目级配置</summary>

```bash
python3 install.py --client claude-code
```

将 `boss-recruiter` 条目合并到项目 `.mcp.json`，保留原有服务。重启后分别检查 MCP 工具列表与 `/boss-recruiter`。

</details>

<details>
<summary><strong>Codex</strong>　CLI 与桌面端</summary>

```bash
python3 install.py --client codex
```

将生成的 TOML 合并到 `~/.codex/config.toml`。在受信任的仓库中重启客户端，检查 MCP 工具列表与 `$boss-recruiter`。

</details>

<details>
<summary><strong>Claude Desktop、Cursor、WorkBuddy、VS Code</strong>　其他配置格式</summary>

```bash
python3 install.py
```

从输出中选择对应的配置片段。具体配置文件位置、超时和传输方式见[多客户端指南](docs/mcp-clients.md)。支持 MCP 不一定支持项目 Skill。

</details>

连接 `boss-recruiter` 后，先试 **「只查本地进度，不打开浏览器，不修改记录。」** 新库返回零人是正常结果，本地查询不会同步平台消息。若旧记录没有出现，请先核对[数据目录与升级说明](docs/configuration.md)。

## 招聘者 Skill

MCP 提供工具，[Skill](.claude/skills/boss-recruiter/SKILL.md) 帮助 Agent 判断该读什么、何时停下。Claude Code 和 Codex 共用一份指引，但各自保存进度。

**第一次使用增量查询**，请在正式服务中明确说「从现在开始记住本地招聘进度」。允许客户端执行本地检查点命令并确认保存成功后，下次再问「上次之后有哪些变化？」。普通查询不会自动保存进度，没有旧基准就无法还原此前的变化。

| 直接这样问                           | 应得到的结果                                                 |
| :----------------------------------- | :----------------------------------------------------------- |
| 上次之后有哪些变化？                 | 从当前客户端保存的基准查询新增和更新，不覆盖未读进度。       |
| 只核对这位候选人。                   | 按确认的编号读取摘要，不自动展开整份简历。                   |
| 列出入围人选的姓名。                 | 先看小页名单。需要报告时再导出，累计入围不等于本轮排名。     |
| 写一条面谈邀请，先不发。             | 只给草稿。发送结果不明时先人工核查，不自动补发。             |
| 只预览删除状态为 `rejected` 的记录。 | 说明筛选条件、匹配数量和删除不可撤销的后果。只预览，不删除。 |

**删除记录**：只提供一个明确条件（编号列表、状态或截止日期）。条件不清时先追问，零匹配时直接结束。预览后必须等待用户再次明确确认，才能永久删除完整记录。删除不会清理截图、备份或已导出的报告。详见[删除流程](docs/tools.md)。

**联系候选人**：先确认平台授权、联系人和最终消息，再按入口核对目标：

- 按列表位置联系（`boss_greet_by_index`）：当前 `index` 必须与用户事先确认的 `expect_id` 匹配。
- 按个人页面联系（`boss_send_greeting`）：核对 `profile_url` 是否指向已确认的候选人，无需列表序号。

遇到登录、验证、限流或身份不一致时，停止操作并交还招聘者处理。

<a name="private-deployment"></a>

## ☁️ 一键私有化部署（Experimental）

> [!WARNING]
> 私有化部署目前处于实验阶段，建议使用独立测试环境和非生产数据进行体验。

所有服务均由用户自行构建、部署和管理，项目方不提供任何托管服务。原有本地使用方式不变，无需安装 Docker 或配置云服务。

**本机试用**：在仓库根目录运行以下命令，从源码构建并启动 [Docker Compose](compose.yaml) 服务：

```bash
docker compose up -d --build --wait
```

默认仅在本机 `http://127.0.0.1:8090/mcp` 提供 4 个只读工具，数据保存在 Docker 卷中。可按需启用[云端浏览器与扫码登录](compose.browser.yaml)、[远程认证与审批](compose.remote.yaml)，或选择 PostgreSQL、Supabase 和本机存储连接器。使用连接器时，候选人数据仍会传到你自己的云端服务处理。

**云端部署**：按平台选用下方配置，在自己的云账号中部署。云资源可能产生费用。

- 云服务器：[阿里云 ROS](deploy/aliyun/ros.yaml) · [腾讯云 Terraform](deploy/tencent/main.tf.json)
- 从源码构建：[Railway](railway.toml) · [Render](render.yaml)
- 使用自建镜像：[Sealos](deploy/sealos/template.yaml) · [Zeabur](deploy/zeabur/template.yaml)

## 文档与开发

**使用**　[客户端配置](docs/mcp-clients.md) · [招聘者工具](docs/tools.md) · [求职者工具](docs/seeker-tools.md) · [常见问题](docs/troubleshooting.md)

**配置**　[招聘岗位示例](examples/search_profile.example.yaml) · [求职偏好示例](examples/seeker_profile.example.yaml) · [简历示例](examples/resume.example.md) · [数据保护与升级](docs/configuration.md)

**开发**　[架构与测试](docs/architecture.md) · [跨平台 CI](.github/workflows/ci.yml) · [依赖与构建](pyproject.toml)

---

<p align="center"><sub>v3.1.0.dev0 开发版 · Python 3.12+ · <a href="LICENSE">MIT License</a> · <a href="#无账号演示">回到演示 ↑</a></sub></p>
