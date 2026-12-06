#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨会话转投 MCP 服务器（被 claude 作为 stdio MCP 子进程拉起，所有权限模式挂载）。

配合 bot.py 的转投通道（RELAY_PORT）：分身要联系另一个飞书会话的分身时，调用
send_to_chat 工具 → 本地 TCP 转给 bot → bot 按群名定位目标聊天并 run_task 注入
（目标分身不在也会被 --resume 拉起）→ 消息必达。

为什么需要它（12-06 定谳，roster 144 sid 实测）：SendMessage 是"当前进程"注册表
寻址——目标分身闲置回收（1 小时常态）就报 "No agent named … is reachable"，
分身拿 roster 里的 session_id 当收件人更是维度错配（sid 是档案号不是运行时
地址）。bot 是唯一握有"唤醒通道"的一方；群名（每群唯一、人话）做寻址主键。

环境变量（由 bot.py 在拉起 claude 时注入，claude 会传给自己的 MCP 子进程）：
  FEISHU_CHAT_ID    发起转投的飞书聊天（来源标识）
  FEISHU_RELAY_PORT bot 监听的转投端口（默认 37922）
"""
import json
import os
import socket
import sys

TOOL_NAME = "send_to_chat"
DEFAULT_PORT = "37922"


def _send(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def relay_to_bot(args: dict) -> dict:
    """把跨会话消息转发给 bot 进程，阻塞等投递结果（run_task 起进程约数秒）。"""
    chat_id = os.environ.get("FEISHU_CHAT_ID", "")
    port = int(os.environ.get("FEISHU_RELAY_PORT") or DEFAULT_PORT)
    payload = {"type": "relay", "from_chat": chat_id,
               "target": str(args.get("target") or "").strip(),
               "message": str(args.get("message") or "").strip()}
    if not (payload["target"] and payload["message"]):
        return {"ok": False, "error": "target 和 message 都不能为空"}
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=15) as s:
            # errors=replace：部分宿主传来的中文带残缺代理字符，严格编码会直接抛异常
            s.sendall((json.dumps(payload, ensure_ascii=False) + "\n")
                      .encode("utf-8", errors="replace"))
            s.settimeout(60)   # bot 侧含 spawn，放宽到 60s；再久视为通道异常
            data = b""
            while not data.endswith(b"\n"):
                chunk = s.recv(4096)
                if not chunk:
                    break
                data += chunk
        if not data.strip():
            return {"ok": False, "error": "转投无响应（bot 可能已重启，稍后重试）"}
        result = json.loads(data.decode("utf-8"))
        return result if isinstance(result, dict) else {"ok": False, "error": f"返回异常：{result!r}"}
    except Exception as e:
        return {"ok": False, "error": f"转投通道不可用：{e!r}（bot 进程可能不在；"
                                      "可请用户重启机器人，或用 /msg 命令人工转投）"}


TOOLS = [{
    "name": TOOL_NAME,
    "description": "向另一个飞书会话的 Claude 分身发送消息（跨会话协作，按群名寻址，"
                   "消息必达：目标分身此刻不在线也会被自动拉起后收到）。**当你需要联系"
                   "其他飞书会话的分身时优先用本工具，不要用 SendMessage**——SendMessage "
                   "要求对方进程此刻在线，睡眠中的分身收不到（会报 No agent … reachable）。"
                   "target 支持群名（如 \"Dev Bot\"）、feishu-xxx 协作名或会话名；"
                   "拿不准目标名时按用户原话照抄，或请用户发 /roster 查看花名册。",
    "inputSchema": {"type": "object", "properties": {
        "target": {"type": "string", "description": "目标：群名（推荐）/ feishu-xxx 协作名 / 会话名"},
        "message": {"type": "string", "description": "要转达的内容（对方会作为用户级输入收到）"}},
        "required": ["target", "message"]}}]


def main() -> None:
    """极简 stdio MCP：newline 分隔的 JSON-RPC，只实现 initialize/tools/list/tools/call。"""
    # MCP stdio 是 UTF-8，Windows 管道下 Python 默认按 cp936 解码会乱码（perm_mcp 同款教训）
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        method = req.get("method", "")
        rid = req.get("id")
        if method == "initialize":
            _send({"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "feishu-relay", "version": "1.0"}}})
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            args = (req.get("params") or {}).get("arguments") or {}
            out = relay_to_bot(args)
            _send({"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}]}})
        elif method.startswith("notifications/"):
            pass  # 通知类消息无需应答
        elif rid is not None:
            _send({"jsonrpc": "2.0", "id": rid,
                   "error": {"code": -32601, "message": f"unknown method {method}"}})


if __name__ == "__main__":
    main()
