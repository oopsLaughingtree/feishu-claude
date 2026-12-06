# -*- coding: utf-8 -*-
"""AgentBackend 归一化接口（12-06 多后端并存 一期）。

多后端并存架构的核心契约：bot 主流程（run_task/_session_reader/互斥/回收/
看门狗/恢复转发）只认本模块定义的归一化事件与接口方法，不直接接触任何
具体 agent 后端的协议细节。新增后端 = 实现本接口 + parse_event 协议翻译，
转发层（流式卡/milestone/轨迹/回执/HUD）零改动。

事件归一化集（9 种，覆盖转发层全部消费面）：
  thinking        思考开始（状态卡阶段 🧠）
  text_delta(t)   流式文本增量（非 quiet 打字机）
  text_block(t)   成块文本（milestone 暂挂/最终回复/轨迹 💬）
  tool_use(name, input, tid)  工具调用（轨迹 🔧/计数）
  tool_result(tid, ok)        工具结算（耗时 ✓/✗）
  api_retry(err)  API 重试（状态卡 ⚠️）
  init(sid)       会话绑定（首次起进程后回填 sid）
  result(meta)    回合结束（✅ 回执/HUD 记账/退役检查）
                  meta 至少含：duration_ms, total_cost_usd, num_turns,
                  is_error, permission_denials, usage(result 口径)
  proc_exit       进程退出（读泵收尾路径由 bot 侧 proc.poll 触发，不依赖此事件）

实现约束（与 bot 模块同样的打桩语义）：
- 子模块不得 `from bot import X`——需要访问 bot 共享态时 `import bot` + `bot.X`
  延迟访问（运行时查 bot.__dict__，单测打桩 bot.X 对两侧同时生效）
- parse_event 返回 None 表示该原始行不是事件（跳过）
"""
import json


class Event:
    """归一化事件（简单 struct，type 字段分派，kwargs 携带载荷）。"""
    __slots__ = ("type", "data")

    def __init__(self, type_: str, **data):
        self.type = type_
        self.data = data

    def __repr__(self):
        return f"Event({self.type}, {self.data})"


class AgentBackend:
    """后端接口基类。bot 主流程只通过这里定义的方法与 agent 交互。"""

    name = "base"            # 后端标识（/backend 命令、slot 记账、恢复快照用）
    display = "Base"         # 展示名（回执/状态卡）
    supports_mcp = False     # 是否支持 MCP 工具面（任务跟踪/权限确认）
    supports_stream = False  # 是否支持流式增量（text_delta；没有则非 quiet 也整块返回）
    supports_resume = False  # 是否支持会话续接（没有则恢复转发降级为重发任务）

    # ---- 生命周期 ----
    def spawn(self, chat_id: str, session_id):
        """起长驻进程。session_id 可为 None（新会话）。返回 proc（bot 侧只
        要求它有 poll()/pid；stdin 形态由 write 自定义）。"""
        raise NotImplementedError

    def resume(self, chat_id: str, session_id):
        """续接已有会话（supports_resume=False 的后端 = spawn 的别名）。"""
        return self.spawn(chat_id, session_id)

    def write(self, proc, text: str) -> bool:
        """注入一条用户消息（协议封装在本方法内）。False=管道失效，上层重建。"""
        raise NotImplementedError

    # ---- 会话管理 ----
    def list_sessions(self, limit: int = 8) -> list:
        """本地最近会话 [(sid, cwd, mtime, preview)]，/sessions 接管列表用。
        无此概念的后端返回 []。"""
        return []

    def session_state(self, ref) -> tuple:
        """会话忙闲判定 → (state, age)，state ∈ running/idle/None。
        ref 形态由后端自定义（Claude=转录文件 Path）。"""
        return None, None

    def find_session_file(self, sid: str):
        """会话引用定位（Claude=转录文件 Path；其他后端可返回任意 ref 或 None）。"""
        return None

    # ---- 协议 ----
    def build_stdin_payload(self, text: str) -> str:
        """一条用户消息的协议封装（Claude=stream-json user 行）。
        write() 默认实现用它；自定义 write 的后端可不用。"""
        raise NotImplementedError

    def parse_event(self, raw_line: str) -> "Event | None":
        """原始输出行 → 归一化事件。None=非事件行（跳过）。"""
        raise NotImplementedError

    def cli_args(self, chat_id: str, session_id, extra: dict) -> list:
        """spawn 命令行组装（后端各自的参数面）。extra 携带 model/mode 等
        聊天级设置。"""
        raise NotImplementedError

    # ---- 能力降级说明（/backend 查看时展示）----
    def capability_notes(self) -> list:
        """本后端相对 Claude 的功能差异说明（回执展示用）。"""
        return []
