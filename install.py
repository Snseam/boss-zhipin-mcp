import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CLIENTS = (
    "claude-code",
    "claude-desktop",
    "cursor",
    "workbuddy",
    "vscode",
    "vscode-local",
    "codex",
)


def log(message):
    print(message, file=sys.stderr, flush=True)


def python_path(folder):
    return folder / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def run(command, *, capture=False):
    return subprocess.run(
        command,
        env={**os.environ, "UV_PROJECT_ENVIRONMENT": str(ROOT / ".venv")},
        cwd=ROOT,
        check=True,
        stdout=subprocess.PIPE if capture else sys.stderr,
        encoding="utf-8",
    ).stdout


def find_python():
    if sys.version_info >= (3, 12):
        return [sys.executable]
    for name in (
        "python3.12",
        "python3.13",
        "python3.14",
        "python3.15",
        "python3",
        "python",
    ):
        path = shutil.which(name)
        if not path:
            continue
        try:
            run([path, "-I", "-c", "import sys; sys.exit(sys.version_info < (3, 12))"])
        except (OSError, subprocess.CalledProcessError):
            continue
        return [path]
    raise RuntimeError("未找到 Python 3.12+。请安装 uv 或用 Python 3.12+ 运行本脚本。")


def prepare(*, demo=False):
    folder = ROOT / ".venv"
    python = python_path(folder)
    uv = shutil.which("uv")
    log(
        f"{platform.system()} · {platform.machine()} · 安装工具 {'uv' if uv else 'venv + pip'}"
    )
    if folder.is_symlink():
        raise RuntimeError(".venv 指向其他目录，请先核对路径，未安装依赖。")
    if not folder.exists():
        if uv:
            run([uv, "venv", "--python", "3.12", str(folder)])
        else:
            run([*find_python(), "-I", "-m", "venv", str(folder)])
    if not (python.is_file() and (folder / "pyvenv.cfg").is_file()):
        raise RuntimeError(".venv 不是完整的虚拟环境，请先备份并移走该目录再试。")
    probe = "import sys, json; print(json.dumps([sys.prefix, sys.base_prefix, *sys.version_info[:2]]))"
    prefix, base, major, minor = json.loads(
        run([str(python), "-I", "-c", probe], capture=True)
    )
    if prefix == base or Path(prefix).resolve() != folder or (major, minor) < (3, 12):
        raise RuntimeError(
            ".venv 需要独立的 Python 3.12+ 环境，请备份并移走旧环境再试。"
        )
    log(f"Python {major}.{minor} · 正在检查项目依赖")
    if uv:
        cmd = [
            uv,
            "sync",
            "--locked",
            "--no-dev",
            "--inexact",
            "--python",
            str(python),
            "--quiet",
        ]
        if not demo:
            cmd.extend(["--extra", "browser", "--extra", "qr"])
        run(cmd)
    else:
        run(
            [
                str(python),
                "-I",
                "-m",
                "pip",
                "install",
                "--quiet",
                "." if demo else ".[browser,qr]",
            ]
        )
    install_storage_driver(python, uv, demo=demo)
    return python


def install_storage_driver(python, uv, *, demo):
    if demo or os.getenv("BOSS_STORAGE_BACKEND") not in {"postgres", "supabase"}:
        return
    package = ROOT / "deploy/postgres/requirements.txt"
    command = (
        [uv, "pip", "install", "--python", str(python)]
        if uv
        else [str(python), "-I", "-m", "pip", "install"]
    )
    run([*command, "--quiet", "-r", str(package)])


def configuration(client, python, demo, *, role="recruiter"):
    prefix = "boss-seeker" if role == "seeker" else "boss-recruiter"
    name = f"{prefix}-demo" if demo else prefix
    if demo:
        args = (
            [str(ROOT / "demo.py"), "--role", "seeker", "--stdio"]
            if role == "seeker"
            else [str(ROOT / "demo.py"), "--stdio"]
        )
    else:
        args = (
            [str(ROOT / "server.py"), "--role", "seeker"]
            if role == "seeker"
            else [str(ROOT / "server.py")]
        )
    command = str(python)
    env = {"NO_PROXY": "localhost,127.0.0.1"}
    if not demo:
        keys = (
            ("BOSS_DATA_DIR", "BOSS_SEEKER_CDP_URL")
            if role == "seeker"
            else (
                "BOSS_DATA_DIR",
                "BOSS_STORAGE_BACKEND",
                "BOSS_STORE_ID",
                "BOSS_DATABASE_URL_FILE",
                "BOSS_DATABASE_CA_FILE",
            )
        )
        for key in keys:
            if key in os.environ:
                env[key] = os.environ[key]
    if client == "codex":
        return "\n".join(
            [
                f"[mcp_servers.{name}]",
                f"command = {json.dumps(command, ensure_ascii=False)}",
                f"args = {json.dumps(args, ensure_ascii=False)}",
                "tool_timeout_sec = 300",
                f"[mcp_servers.{name}.env]",
                *(
                    f"{key} = {json.dumps(value,ensure_ascii=False)}"
                    for key, value in env.items()
                ),
            ]
        )
    entry = {"command": command, "args": args, "env": env}
    if client == "workbuddy":
        entry["timeout"] = 300000
    if client in ("vscode", "vscode-local"):
        entry["type"] = "stdio"
    root = "servers" if client == "vscode-local" else "mcpServers"
    return json.dumps({root: {name: entry}}, ensure_ascii=False, indent=2)


def check_install(python, demo, *, role="recruiter"):
    skill_name = "boss-seeker" if role == "seeker" else "boss-recruiter"
    for name in (".claude", ".agents"):
        skill = ROOT / name / "skills" / skill_name
        if not (skill / "SKILL.md").is_file():
            log(
                f"未发现 {name} 的项目 Skill（{skill_name}），请参照 README 检查检出方式。"
            )
    if demo:
        log("正在用临时虚构库验证 MCP。跳过正式配置、数据库和浏览器检查。")
        cmd = [str(python), "-IB", "-X", "utf8", "demo.py"]
        if role == "seeker":
            cmd.extend(["--role", "seeker"])
        run(cmd)
        return
    cmd = [str(python), "-IB", "-X", "utf8", "server.py", "--check"]
    if role == "seeker":
        cmd.extend(["--role", "seeker"])
    check = subprocess.run(
        cmd,
        cwd=ROOT,
        capture_output=True,
        check=False,
    )
    report = json.loads(check.stderr)
    for name, item in report["checks"].items():
        log(f"[{item['status']}] {name} · {item['message']}")
    if check.returncode or report["status"] != "ok":
        raise RuntimeError("正式环境自检未通过，请按上述提示修复或使用 --demo。")


def main():
    parser = argparse.ArgumentParser(
        description="准备本地 MCP 环境并打印配置，不改写客户端设置。"
    )
    parser.add_argument(
        "--role",
        default="recruiter",
        choices=("recruiter", "seeker"),
        help="选择服务角色：recruiter（招聘者）或 seeker（求职者）",
    )
    parser.add_argument(
        "--demo", action="store_true", help="只使用临时虚构数据和只读演示服务"
    )
    parser.add_argument("--client", choices=CLIENTS, help="仅输出指定客户端的配置片段")
    args = parser.parse_args()
    try:
        python = prepare(demo=args.demo)
        check_install(python, args.demo, role=args.role)
    except subprocess.CalledProcessError:
        log("环境准备或演示失败，请检查上方错误、网络和 Python 3.12+ 环境后重试。")
        return 1
    except (OSError, ValueError):
        log("无法准备环境或解析自检结果，请核对 .venv、目录权限和依赖。")
        return 1
    except RuntimeError as exc:
        log(str(exc))
        return 1
    status_tool = (
        "boss_seeker_status" if args.role == "seeker" else "boss_pipeline_status"
    )
    log(f"验证通过。仅合并所用客户端的配置片段，重启后调用 {status_tool}。")
    if args.client:
        print(configuration(args.client, python, args.demo, role=args.role))
    else:
        for client, label in [
            ("claude-code", "Claude Code / Claude Desktop / Cursor"),
            ("codex", "Codex"),
            ("workbuddy", "WorkBuddy"),
            ("vscode", "VS Code Copilot"),
            ("vscode-local", "VS Code Local"),
        ]:
            print(
                f"\n{label}\n{configuration(client, python, args.demo, role=args.role)}"
            )
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
