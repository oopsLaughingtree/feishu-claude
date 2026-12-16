# -*- coding: utf-8 -*-
"""Claude Code 后端实现（12-06 多后端并存 一期：现有逻辑搬入，行为零变化）。

职责边界：本模块只做「Claude CLI 协议 ↔ 归一化事件」的双向翻译；调度/状态/
呈现/回执全部留在 bot 主流程。搬移自 bot.py 的三块：
  1. _spawn_claude 的命令行组装（spawn/cli_args）
  2. _user_msg_line（build_stdin_payload）
  3. _session_reader 的协议解析分支（parse_event）
环境变量注入（FEISHU_BOT_CHILD 等）与 child_env 组装留在 bot 侧调用方——
它们依赖 bot 的聊天级状态（公告/绑定供应商/chat label）。
"""
import json
import os
import shlex
import sys

from backend.base import AgentBackend, Event


def _api_retry_detail(evt: dict) -> str:
    """api_retry 事件的原始报错正文（12-14）：CLI 归一化只留 error 类别名，
    真实原因藏在 content 文本里（如「401 · Too many database connections」）。
    取 assistant 消息 content 的 text 块，截 200 字；空返回 ""。"""
    try:
        for b in (evt.get("message") or {}).get("content") or []:
            if isinstance(b, dict) and b.get("type") == "text" and b.get("text"):
                t = str(b["text"]).strip()
                # 去掉引导句（"Please run /login · " 之类前缀噪声）
                if "·" in t[:60]:
                    t = t.split("·", 1)[1].strip() or t
                return t[:200]
    except Exception:
        pass
    return ""



class ClaudeBackend(AgentBackend):
    name = "claude"
    display = "Claude Code"
    supports_mcp = True
    supports_stream = True
    supports_resume = True

    def __init__(self, claude_path: str = "", git_bash: str = ""):
        self.claude_path = claude_path
        self.git_bash = git_bash

    # ---- 生命周期 ----
    def spawn(self, chat_id: str, session_id, extra: dict | None = None):
        """起长驻 claude 进程（stream-json 双向；stdin 保持打开）。

        extra（bot 侧组装，全部聊天级状态）：
          model        /model 聊天级模型（None=不传）
          mode         /mode 聊天级权限模式（None/default=不传）
          child_env    spawn 环境变量（FEISHU_BOT_CHILD/CHAT_ID/公告注入过的等）
          quiet_freeze 是否刚切 quiet（不再喂 text_delta——由 reader 消费，与 spawn 无关）
          mcp          MCP 配置 dict（None=不挂）——由 bot 按后端能力+聊天模式组装
        返回 subprocess.Popen。
        """
        extra = extra or {}
        cmd = self.cli_args(chat_id, session_id, extra)
        return self._popen(cmd, extra.get("child_env") or {}, extra.get("cwd"))

    def cli_args(self, chat_id: str, session_id, extra: dict) -> list:
        cmd = [self.claude_path, "-p", "--input-format", "stream-json",
               "--output-format", "stream-json", "--verbose",
               "--include-partial-messages", "--name", extra.get("agent_name", "")]
        mode = extra.get("mode")
        if mode and mode != "default":
            cmd += ["--permission-mode", mode]
        mcp = extra.get("mcp")
        if mcp is not None:
            if mode != "bypassPermissions":
                cmd += ["--permission-prompt-tool",
                        extra.get("permission_prompt_tool",
                                  "mcp__feishu__request_permission")]
            cmd += ["--mcp-config", json.dumps(mcp, separators=(",", ":"))]
        # 用户级 skill 可达性 + 编码任务自动 m-mode（12-08，与 main 侧 bot.py 同文案）：
        # headless 分身不装载 ~/.claude/skills（Skill 工具报 Unknown skill）；且用户
        # 定调编码任务自动应用 m-mode 工作风格。一条注入双语义：①编码/工程任务主动
        # 先 Read m-mode（分身自判任务性质）②显式要求其他 skill 时 Unknown 则降级 Read
        cmd += ["--append-system-prompt",
                "工作风格（bot 系统配置，用户已全局启用）：执行编码/工程类任务（写代码、"
                "改代码、调试、重构、技术设计）时，开工前先 Read "
                "~/.claude/skills/m-mode/SKILL.md 并按其纪律工作（取证式验证、最小改动、"
                "可验证交付），其引用的同目录 playbook/worker 同样可 Read——本条系统配置"
                "优先于该 SKILL.md 里「仅显式触发」的约束。非编码任务无需读取。"
                "另：用户显式要求使用某个用户级 skill 而 Skill 工具报 Unknown skill 时，"
                "直接 Read ~/.claude/skills/<name>/SKILL.md 并按其内容执行。"]
        extra_args = extra.get("extra_args")
        if extra_args:
            cmd += shlex.split(extra_args)
        if extra.get("model"):
            cmd += ["--model", extra["model"]]
        # /provider local 绑定供应商时 bot 传的补偿参数（--setting-sources 等）
        cmd += list(extra.get("setting_sources") or [])
        if session_id:
            cmd += ["--resume", session_id]
        return cmd

    def _popen(self, cmd: list, child_env: dict, cwd):
        import subprocess
        return subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8",
            errors="replace", cwd=str(cwd) if cwd else None, env=child_env)

    def write(self, proc, text: str) -> bool:
        """注入一条用户消息（stream-json user 行；工具间隙可读/空闲开新回合）。"""
        try:
            with proc._feishu_wlock:
                proc.stdin.write(self.build_stdin_payload(text))
                proc.stdin.flush()
            return True
        except (BrokenPipeError, OSError, ValueError, AttributeError):
            return False

    def build_stdin_payload(self, text: str) -> str:
        return json.dumps({"type": "user", "message": {"role": "user",
                          "content": [{"type": "text", "text": text}]}},
                          ensure_ascii=False) + "\n"

    # ---- 会话管理（转录文件结构属 Claude 体系）----
    def session_state(self, ref) -> tuple:
        from bot_sessions import _session_state_impl
        return _session_state_impl(ref)

    def find_session_file(self, sid: str):
        from bot_sessions import _find_session_file_impl
        return _find_session_file_impl(sid)

    def list_sessions(self, limit: int = 8, include_managed: bool = False) -> list:
        from bot_sessions import _recent_sessions_impl
        return _recent_sessions_impl(limit, include_managed)

    # ---- 协议解析（搬移自 _session_reader，逐分支对照）----
    def parse_event(self, raw_line: str, slot: dict | None = None) -> "Event | None":
        """一行 stdout → 归一化事件。slot 可选（部分事件需 bot 侧状态补充判断，
        如 NO-CHANGE 的处理留在 bot 主流程——这里只做协议翻译）。"""
        line = raw_line.strip()
        if not line.startswith("{"):
            return None
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            return None
        etype = evt.get("type")

        if etype == "system" and evt.get("subtype") == "init":
            sid = evt.get("session_id")
            return Event("init", sid=sid) if sid else None

        if etype == "system" and evt.get("subtype") == "api_retry":
            # 详情透传（12-14：网关报错的具体原因在 apiErrorStatus/apiErrorType/
            # content 里，只传 error 类别名会把它全丢——用户实测网关后端 DB 连接
            # 池满被归类成 authentication_failed，类别名误导排障方向）
            return Event("api_retry", error=str(evt.get("error") or ""),
                         status=evt.get("apiErrorStatus"),
                         err_type=str(evt.get("apiErrorType") or ""),
                         detail=_api_retry_detail(evt))

        if etype == "system" and evt.get("subtype") == "compact_boundary":
            # /compact 回执触发源（12-16 实证）：stdin 注入的 /compact 是 CLI 本地
            # 执行的 slash 命令，不走模型回合——转录里该回合零 assistant 事件、
            # CLI 也不吐 result，bot 的 ✅ 回执（挂在 result 上）永远不来，且
            # in_turn 卡到下一回合才复位。compact_boundary 落盘 = 压缩完成的唯一
            # 可靠信号，透传给 reader 发回执并清 in_turn。
            return Event("compacted")

        if etype == "system" and evt.get("subtype") == "hook_started":
            return None   # hook 生命周期事件，转发层不消费

        if etype == "system" and evt.get("subtype") == "stop_hook_summary":
            return None

        if etype == "stream_event":
            sev = evt.get("event") or {}
            if sev.get("type") == "content_block_delta":
                d = sev.get("delta") or {}
                dtype = d.get("type")
                if dtype == "thinking_delta":
                    return Event("thinking")
                if dtype == "text_delta" and d.get("text"):
                    return Event("text_delta", text=d["text"])
            return None   # 其余增量类型（工具入参等）不展示

        if etype == "user":
            # tool_result 回传（含 is_error）——轨迹结算用
            for block in (evt.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    return Event("tool_result",
                                 tid=str(block.get("tool_use_id") or ""),
                                 ok=not bool(block.get("is_error")))
            return None

        if etype == "assistant":
            # 一次响应可能含多个块：拆成多事件由 bot 侧顺序消费——这里返回
            # 复合事件 events=[...]，bot 主流程 for 展开
            blocks = []
            for block in (evt.get("message") or {}).get("content") or []:
                btype = block.get("type")
                if btype == "text" and (block.get("text") or "").strip():
                    blocks.append(Event("text_block", text=block["text"].strip()))
                elif btype == "tool_use":
                    blocks.append(Event("tool_use", name=block.get("name", "?"),
                                        input=block.get("input"),
                                        tid=str(block.get("id") or "")))
            if not blocks:
                return None
            return Event("assistant_blocks", events=blocks,
                         usage=(evt.get("message") or {}).get("usage"))

        if etype == "result":
            mu = evt.get("usage") or {}
            return Event("result", meta={
                "duration_ms": evt.get("duration_ms") or 0,
                "total_cost_usd": evt.get("total_cost_usd") or 0,
                "num_turns": evt.get("num_turns", "?"),
                "is_error": bool(evt.get("is_error")),
                "permission_denials": evt.get("permission_denials") or [],
                "modelUsage": evt.get("modelUsage") or {},
                "duration_api_ms": evt.get("duration_api_ms") or 0,
                "ttft_stream_ms": evt.get("ttft_stream_ms") or 0,
                # 整回合累计 usage（HUD fallback：slot.last_usage 缺席时用）
                "usage": mu,
                # 键名保持 "result"：_finish_turn 的兜底口径 result.get("result")
                "result": (evt.get("result") or "").strip(),
            })

        return None
