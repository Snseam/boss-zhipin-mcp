import argparse
import asyncio
import json
import re
import secrets
import socket
import sys
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from fastmcp.exceptions import ToolError

SOCKET = Path("/tmp/boss-approval/operator.sock")
TTL = 180
_REQ_ID_RE = re.compile(r"[0-9a-f]{24}")


@dataclass(repr=False)
class Request:
    request_id: str
    client: str
    binding: tuple
    summary: str
    deadline: float
    timer: asyncio.TimerHandle
    approved: bool = False


class Approvals:
    def __init__(self):
        self.pending = {}
        self._by_id = {}

    def _expire(self, client, request_id):
        current = self.pending.get(client)
        if current and current.request_id == request_id:
            current.timer.cancel()
            del self.pending[client]
            self._by_id.pop(request_id, None)

    def require(self, identity, name, arguments, *, matched=None, login_epoch=None):
        client = identity[0]
        binding = (
            identity,
            name,
            json.dumps(arguments, sort_keys=True),
            matched,
            login_epoch,
        )
        current = self.pending.get(client)
        if not current or current.binding != binding or monotonic() >= current.deadline:
            details = {k: v for k, v in arguments.items() if k != "confirmation_token"}
            summary = json.dumps(
                {
                    "client": client,
                    "tool": name,
                    "arguments": details,
                    "matched": matched,
                },
                ensure_ascii=False,
            )
            if len(summary.encode()) > 16000:
                raise ToolError("审批内容过长，请缩小操作范围。")
            if current:
                current.timer.cancel()
                self._by_id.pop(current.request_id, None)
            key = secrets.token_hex(12)
            timer = asyncio.get_running_loop().call_later(
                TTL, self._expire, client, key
            )
            current = Request(key, client, binding, summary, monotonic() + TTL, timer)
            self.pending[client] = current
            self._by_id[key] = current
        if not current.approved:
            raise ToolError(
                f"需管理员在容器终端核对并批准请求 {current.request_id}；未执行，请勿自动重试。"
            )
        self._expire(client, current.request_id)

    def find(self, request_id):
        request = self._by_id.get(request_id)
        if request is not None and monotonic() < request.deadline:
            return request
        return None

    async def operator(self, reader, writer):
        try:
            async with asyncio.timeout(TTL):
                key = (await reader.readline()).strip().decode("ascii")
                request = self.find(key)
                if not request or request.approved:
                    return
                writer.write(request.summary.encode() + b"\n")
                await writer.drain()
                decision = await reader.readline()
                if self.find(key) is not request or request.approved:
                    return
                if decision == b"approve\n":
                    request.approved = True
                    writer.write(b"approved\n")
                    await writer.drain()
                else:
                    self._expire(request.client, key)
        except (OSError, ValueError):
            return
        finally:
            writer.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("request_id")
    args = parser.parse_args()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        sys.exit("请使用私有交互终端审批，不要重定向输入或输出。")
    if not _REQ_ID_RE.fullmatch(args.request_id):
        sys.exit("审批编号无效，请核对待审批请求。")
    try:
        with socket.socket(socket.AF_UNIX) as client, client.makefile("rb") as stream:
            client.settimeout(TTL)
            client.connect(str(SOCKET))
            client.sendall(args.request_id.encode() + b"\n")
            summary = stream.readline().decode()
            if not summary:
                sys.exit("请求已失效或已批准，请核对状态。")
            print(
                "".join(ch if ch.isprintable() else ascii(ch) for ch in summary.strip())
            )
            print("请核对客户端、对象、内容和数量。联系会产生外部操作，删除不可恢复。")
            if input("输入 approve 批准一次，其他输入拒绝：") != "approve":
                sys.exit("未批准。")
            client.sendall(b"approve\n")
            if stream.readline() != b"approved\n":
                sys.exit("未能确认审批，请人工核对请求状态。")
    except (OSError, EOFError, KeyboardInterrupt):
        sys.exit("审批中断，请核对容器状态及请求是否过期。")
    print("已批准一次，未自动执行。由原客户端在有效期内提交相同请求。")


if __name__ == "__main__":
    main()
