#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""会话世界的只读视图层（拆分自 bot.py）。

① 会话定位与快照：_session_cwd/_session_preview/_recent_sessions/
   _find_session_file/_resolve_want（~/.claude/projects 转录检索）、
   _session_state/_session_tail/_peek_lines（/peek 式进度渲染）；
② 摘要：_session_digest/_generate_summary/_maybe_summarize（后台小模型）；
③ 实时观察：_observers 状态 + _start/_observe_loop/_stop_observer
   （盯转录文件、节流整卡刷新快照）；
④ roster 花名册与 /qa 问答档案的查询渲染。

共享态（_sessions/_names/_summaries/api/log/发送原语/_pending_perm_line/
_tool_summary/CLAUDE_PATH/SUMMARY_FILE/GIT_BASH/BASE_DIR）在 bot.py，
经 bot.X 延迟访问（打桩语义双向兼容）。观察/摘要/qa 的私有状态与锁
在本模块，bot.py re-export 同一对象。
"""
import json
import os
import subprocess
import threading
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

from lark_oapi.api.im.v1 import (
    PatchMessageRequest,
    PatchMessageRequestBody,
)

from bot_paths import STATE_DIR
import bot

# ---------------- 会话接管（电脑 → 飞书） ----------------
def _session_cwd(session_file: Path):
    """从会话转录文件开头提取该会话的工作目录（cwd 字段）。"""
    try:
        with session_file.open("r", encoding="utf-8", errors="replace") as fh:
            for _ in range(20):
                line = fh.readline()
                if not line:
                    break
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if d.get("cwd"):
                    return d["cwd"]
    except OSError:
        pass
    return None


def _session_preview(session_file: Path) -> str:
    """会话最近一条真实用户输入（比首条消息更贴近当前话题）。

    注意转录里 tool_result 记录的 type 也是 "user"，需按内容形态排除；
    isMeta 的是系统注入消息，同样跳过。

    11-06 修两处捞空/捞错：
    ① 捞空——固定 64KB 尾部窗口对长回合会话不够：一条 thinking/工具
    结果就几十 KB，真人消息被挤出去后返回空串，/sessions 里整条会话只剩
    光秃秃的 ID 认不出（实测 18MB 活跃会话尾部 512KB 仍无 user 行）。
    改递增窗口 1MB→6MB 步进重扫，页缓存下毫秒级；小文件扫到头即停。
    ② 捞错——压缩摘要行（isCompactSummary 的 type=user 常驻尾部）、
    synthetic/系统注入（"<" 开头）、slash 命令文本（"/" 开头）显示出来
    同样认不出，一并排除。
    """
    try:
        size = session_file.stat().st_size
        for window in range(1 << 20, 7 << 20, 1 << 20):   # 1MB…6MB 递增重扫
            with session_file.open("rb") as fh:
                fh.seek(max(0, size - window))
                data = fh.read().decode("utf-8", "replace")
            for line in reversed(data.splitlines()):
                if '"user"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if d.get("type") != "user" or d.get("isMeta") or d.get("isCompactSummary") \
                        or d.get("isApiErrorMessage") or d.get("isStub"):
                    continue
                c = (d.get("message") or {}).get("content")
                text = ""
                if isinstance(c, str):
                    text = c.strip()
                elif isinstance(c, list):
                    for b in c:
                        if isinstance(b, dict) and b.get("type") == "text" and (b.get("text") or "").strip():
                            text = b["text"].strip()
                            break
                if not text or text.startswith(("<", "/")):
                    continue
                return text.replace("\n", " ")[:60]
            if size <= window:
                break   # 已扫到文件头，没找到就是真没有
    except OSError:
        pass
    return ""


def _rel_time(ts: float) -> str:
    d = time.time() - ts
    if d < 60:
        return f"{int(d)}秒前"
    if d < 3600:
        return f"{int(d / 60)}分钟前"
    if d < 86400:
        return f"{int(d / 3600)}小时前"
    return f"{int(d / 86400)}天前"


def _recent_sessions(limit: int = 8, include_managed: bool = False):
    """最近的会话，按活跃时间倒序。

    include_managed=False（默认）：排除机器人管理的会话（/takeover latest 用，
    语义是"找桌面上的会话"）；include_managed=True：全部列出并标注归属
    （/sessions 列表用——用户需要看到包括当前绑定在内的全部会话）。
    """
    root = Path.home() / ".claude" / "projects"
    if not root.is_dir():
        return []
    with bot._sessions_lock:
        managed = {v.get("session_id"): chat for chat, v in bot._sessions.items()
                   if isinstance(v, dict) and v.get("session_id")}
    items = []
    for f in root.glob("*/*.jsonl"):
        if f.stem in managed and not include_managed:
            continue
        try:
            items.append((f.stat().st_mtime, f))
        except OSError:
            continue
    items.sort(reverse=True)
    return [{"session_id": f.stem, "cwd": _session_cwd(f),
             "mtime": m, "preview": _session_preview(f),
             "managed_chat": managed.get(f.stem)}
            for m, f in items[:limit]]


def _find_session_file(sid: str):
    """在 ~/.claude/projects/*/ 下查找 <sid>.jsonl，返回 (文件, cwd) 或 (None, None)。"""
    root = Path.home() / ".claude" / "projects"
    if not root.is_dir():
        return None, None
    for f in root.glob(f"*/{sid}.jsonl"):
        return f, _session_cwd(f)
    return None, None


def _resolve_want(want: str):
    """用户输入的会话定位（/takeover /peek /observe 共用）：完整 ID 精确匹配；
    未中且 ≥4 位 → ID 前缀匹配——/sessions 列表显示的 ID 前 8 位直接抄来就能用
    （列表按活跃度排序，序号会漂，接错会话的根源就是依赖动态序号；前缀匹配
    返回唯一命中 (sid, cwd, None)；歧义 (None, None, 候选列表)；未中 (None, None, [])。"""
    w = (want or "").strip().lower()
    if not w:
        return None, None, []
    sf, cwd = _find_session_file(w)
    if sf:
        return sf.stem, cwd, None
    if len(w) < 4:
        return None, None, []
    root = Path.home() / ".claude" / "projects"
    hits = []
    for f in root.glob("*/*.jsonl"):
        if f.stem.lower().startswith(w):
            try:
                hits.append((f, _session_cwd(f), f.stat().st_mtime))
            except OSError:
                continue
    if len(hits) == 1:
        return hits[0][0].stem, hits[0][1], None
    hits.sort(key=lambda h: h[2], reverse=True)   # 歧义候选按新→旧排，方便挑
    return None, None, hits


# ---------------- 会话摘要（后台小模型生成，/sessions 列表展示） ----------------
SUMMARY_MODEL = os.environ.get("SUMMARY_MODEL", "haiku").strip()   # 摘要用的模型
_summarizing: set = set()            # 生成中的 session_id，防并发重复
_summarize_lock = threading.Lock()


def _session_digest(session_file: Path, max_items: int = 40, max_chars: int = 100) -> str:
    """从转录提取对话时间线（用户消息 + 助手正文，逐条截断），喂给摘要模型。

    工具调用/工具结果/思考块都不取——摘要只要"人说了什么、Claude 答了什么"。"""
    out: list = []
    try:
        with session_file.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if len(out) >= max_items:
                    break
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if d.get("isMeta") or d.get("isSidechain"):
                    continue
                m = d.get("message") or {}
                who = {"user": "用户", "assistant": "助手"}.get(m.get("role"))
                if not who:
                    continue
                content = m.get("content")
                texts = [content] if isinstance(content, str) else (
                    [b.get("text", "") for b in content
                     if isinstance(b, dict) and b.get("type") == "text"]
                    if isinstance(content, list) else [])
                t = " ".join(x.strip() for x in texts if x and x.strip())
                if t:
                    entry = f"{who}: {t[:max_chars]}"
                    if not out or out[-1] != entry:   # 转录双写会产生相邻重复行，去重省 token
                        out.append(entry)
    except OSError:
        pass
    return "\n".join(out)


def _generate_summary(sid: str, session_file: Path) -> None:
    """起小模型把会话压成一行摘要。--max-turns 1：纯文本应答，不给它动工具的机会。"""
    digest = _session_digest(session_file)
    if len(digest) < 80:    # 没有实质对话，不值得生成
        return
    prompt = ("下面是一段 Claude Code 会话的对话时间线摘录。用一句中文总结这个会话"
              "主要做了什么（不超过 50 个字，说清对象与结果，不要客套），"
              "直接输出这一句：\n\n" + digest)
    env = {**os.environ, "FEISHU_BOT_CHILD": "1"}   # 别触发桌面通知 hook
    if bot.GIT_BASH:
        env["CLAUDE_CODE_GIT_BASH_PATH"] = bot.GIT_BASH
    try:
        r = subprocess.run(
            [bot.CLAUDE_PATH, "-p", "--model", SUMMARY_MODEL, "--max-turns", "1"],
            input=prompt, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=120, env=env, cwd=str(bot.BASE_DIR))
    except (OSError, subprocess.TimeoutExpired) as e:
        bot.log(f"[摘要] 生成失败 sid={sid[:8]}… {e!r}")
        return
    first = (r.stdout or "").strip().strip('"').splitlines()
    text = first[0].strip() if first else ""
    if r.returncode != 0 or not text:
        bot.log(f"[摘要] 生成失败 sid={sid[:8]}… rc={r.returncode} {(r.stderr or '')[:200]}")
        return
    bot._summaries[sid] = text[:120]
    bot.save_summaries()
    bot.log(f"[摘要] 已生成 sid={sid[:8]}… {text[:60]}")


def _maybe_summarize(sid) -> None:
    """驻留进程收尾时调用：该会话还没有摘要就后台补一份（每个会话只做一次）。"""
    if not sid or sid in bot._summaries:
        return
    with _summarize_lock:
        if sid in _summarizing:
            return
        _summarizing.add(sid)
    session_file, _cwd = _find_session_file(sid)

    def _run() -> None:
        try:
            if session_file is not None:
                _generate_summary(sid, session_file)
        finally:
            with _summarize_lock:
                _summarizing.discard(sid)

    threading.Thread(target=_run, daemon=True).start()


def _latest_desktop_session():
    """最近活跃、且不归机器人管的会话（即最近的『桌面』会话）。"""
    items = _recent_sessions(1)
    if not items:
        return None, None
    return items[0]["session_id"], items[0]["cwd"]


def _session_state(session_file: Path):
    """看转录尾部判断会话当前状态，返回 (state, age)。

    state：'running'=回合进行中（不可安全接管）；'idle'=回合已闭合（可安全接管）；
    读不到返回 (None, None)。age 是文件距上次写入的秒数。
    判定依据——最后一条实质对话记录：
      · assistant 且含 text 块（正文回复）→ 回合已闭合 = idle
      · 悬空 user，或只含 tool_use 的 assistant（工具执行中），或空 content 的
        assistant（流式开始标记）→ 回合进行中 = running
      · 悬空但文件太久没动（user 5 分钟 / tool_use 15 分钟）→ 大概率已异常结束，按 idle
    （注意转录里 tool_result 记录的 type 也是 "user"，需按内容形态排除。）
    """
    try:
        st = session_file.stat()
        age = time.time() - st.st_mtime
        with session_file.open("rb") as fh:
            fh.seek(max(0, st.st_size - 262144))  # 只看尾部 256KB
            data = fh.read().decode("utf-8", "replace")
        last = ""
        for line in data.splitlines():
            if '"type"' not in line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            t = d.get("type")
            if t not in ("user", "assistant"):
                continue
            c = (d.get("message") or {}).get("content")
            if t == "user":
                if d.get("isMeta"):
                    continue
                if isinstance(c, list) and any(
                        isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
                    continue  # 工具结果记录，不是对话输入
                has_text = (isinstance(c, str) and c.strip()) or (
                    isinstance(c, list) and any(
                        isinstance(b, dict) and b.get("type") == "text" and (b.get("text") or "").strip()
                        for b in c))
                if has_text:
                    last = "user"
            elif isinstance(c, list):
                if any(isinstance(b, dict) and b.get("type") == "text"
                       and (b.get("text") or "").strip() for b in c):
                    last = "assistant"            # 有正文 = 回合闭合
                elif any(isinstance(b, dict) and b.get("type") == "tool_use" for b in c):
                    last = "assistant_tool"       # 只有工具调用 = 工具还在执行
        if last == "assistant":
            return "idle", age
        if last == "user":
            return ("running", age) if age <= 300 else ("idle", age)
        if last == "assistant_tool":
            return ("running", age) if age <= 900 else ("idle", age)
        return None, age
    except OSError:
        return None, None


def _session_tail(session_file: Path, n: int = 14, since: int = -1):
    """转录尾部最近的对话动态 [(时间, 角色, 摘要)]，用于 /peek 旁观。

    工具结果（📤）也展示——桌面会话的大量活动是命令输出，不展示等于丢内容。
    🤖 文字回复全显不截（观察挂监控就是看它说话）；工具类保持简略：
    输出截 600 字、用户文本截 1000 字，帧内条目多时工具类自适应收紧防超卡。
    /peek 看进度，要全文就 /takeover 接过去。
    since >= 0 为增量模式：只收集该字节偏移之后新增的条目（观察帧防丢——
    高速回合里固定 14 条窗口会把中间条目挤出视野，增量保证每条都出现），
    新增不足 n 条时退回尾部快照保持上下文感。"""
    out = []
    try:
        st = session_file.stat()
        with session_file.open("rb") as fh:
            if since >= 0:
                # 回退少许再跳过第一行：偏移点可能落在某行中间，首行可能是
                # 截半的（解析自然失败）；即便是完整行也属上帧已见范围
                fh.seek(max(0, since - 64))
                data = fh.read().decode("utf-8", "replace")
                nl = data.find("\n")
                data = data[nl + 1:] if nl >= 0 else ""
            else:
                fh.seek(max(0, st.st_size - 262144))
                data = fh.read().decode("utf-8", "replace")
        for line in data.splitlines():
            if '"type"' not in line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            t = d.get("type")
            if t not in ("user", "assistant"):
                continue
            ts_raw = d.get("timestamp") or ""
            ts = ts_raw[11:19]
            if ts_raw.endswith("Z"):   # 转录时间戳是 UTC：转成北京时间（UTC+8）再展示
                try:
                    ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00")) \
                        .astimezone(timezone(timedelta(hours=8))).strftime("%H:%M:%S")
                except ValueError:
                    pass
            c = (d.get("message") or {}).get("content")
            if t == "user":
                if d.get("isMeta"):
                    continue
                if isinstance(c, str):
                    if c.strip():
                        out.append((ts, "👤", c.strip().replace("\n", " ")[:1000]))
                elif isinstance(c, list):
                    if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
                        for b in c:   # 工具结果：桌面会话的主要"输出"
                            if isinstance(b, dict) and b.get("type") == "tool_result":
                                rc = b.get("content")
                                texts = [rc] if isinstance(rc, str) else (
                                    [x.get("text", "") for x in rc
                                     if isinstance(x, dict) and x.get("type") == "text"]
                                    if isinstance(rc, list) else [])
                                txt = " ".join(x.strip() for x in texts if x and x.strip())
                                if txt:
                                    mark = "📤❌" if b.get("is_error") else "📤"
                                    out.append((ts, mark, txt.replace("\n", " ")[:600]))
                    else:
                        txts = [b["text"].strip() for b in c
                                if isinstance(b, dict) and b.get("type") == "text"
                                and (b.get("text") or "").strip()]
                        if txts:
                            out.append((ts, "👤", " ".join(txts).replace("\n", " ")[:1000]))
            elif isinstance(c, list):
                for b in c:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "text" and (b.get("text") or "").strip():
                        # 文字回复全显不截，且保留换行——压平会把 markdown 表格的
                        # 行结构摧毁（一行竖线串渲染不出表格），观察卡就看不到表了
                        out.append((ts, "🤖", b["text"].strip()))
                    elif b.get("type") == "tool_use":
                        out.append((ts, "🔧", bot._tool_summary(b.get("name", ""), b.get("input"))))
        if since >= 0 and len(out) < n:
            return _session_tail(session_file, n)   # 新增不足一屏：退回快照
        if since >= 0:
            # 增量帧可能攒了很多条：工具类条目越多截越紧防卡片超限，🤖 文字回复全显不收
            per = 600 if len(out) <= 30 else 300
            out = [(t, w, txt[:per] + "…" if w != "🤖" and len(txt) > per else txt)
                   for t, w, txt in out]
            return out
        return out[-n:]
    except OSError:
        return []


def _peek_lines(chat_id: str, sid: str, sf: Path, cwd, eye: str = "👀",
                since: int = -1) -> list:
    """/peek 与 /observe 共用的进度渲染：状态头 + 最近动态 + 归属提示。
    since >= 0 时动态区改增量渲染（上帧水位之后的新条目全显，防丢帧）。"""
    state, age = _session_state(sf)
    proj = Path(cwd).name if cwd else "?"
    name = bot._names.get(sid)
    if state == "running":
        head = f"{eye} [{proj}] {sid[:8]}… ⚡回合进行中（{int(age)} 秒前仍在写入）"
    elif state == "idle":
        head = f"{eye} [{proj}] {sid[:8]}… 💤空闲（最后活动 {_rel_time(sf.stat().st_mtime)}）"
    else:
        head = f"{eye} [{proj}] {sid[:8]}…（状态未知）"
    if name:
        head += f" 📛{name}"
    lines = [head, "最近动态："]
    for t, who, txt in _session_tail(sf, since=since):
        if "\n" in txt:
            # 多行内容（含表格）：给每行压 "时间 角色" 前缀会污染行首，表格就渲染
            # 不出来了——元信息独立成行，原文整块另起（前后空行兼顾表格的上下文）
            lines += [f"  {t} {who} ⬇", "", txt, ""]
        else:
            lines.append(f"  {t} {who} {txt}")
    pp_line = bot._pending_perm_line(sid, sf)
    if pp_line:
        lines.insert(1, pp_line)
    # 尾部提示按会话归属区分：自己的会话别喊"接管"，别人的要注明会挤掉对方
    with bot._sessions_lock:
        owner = next((c for c, v in bot._sessions.items()
                      if isinstance(v, dict) and v.get("session_id") == sid), None)
    if owner == chat_id:
        lines.append("\nℹ️ 这是本聊天当前绑定的会话——直接发消息即可继续（旁观不打扰）。")
    elif owner:
        lines.append(f"\n/takeover {sid} ← 接管（注意：该会话正绑定在另一个飞书聊天，"
                     "接管会转移所有权，对方会收到通知）")
    else:
        lines.append(f"\n/takeover {sid} ← 接管（正在跑的会话会自动排队，跑完接续）")
    return lines


# ---------------- 实时观察（/observe：盯转录文件，新动静时节流刷新快照卡片） ----------------
OBSERVE_FILE = STATE_DIR / "observe.json"
OBSERVE_REFRESH = int(os.environ.get("OBSERVE_REFRESH_SECONDS", "15"))      # 快照刷新最小间隔（秒）
_observers_lock = threading.Lock()
_observers: dict = {}    # chat_id -> {"sid": str, "stop": threading.Event}
_observe_saved: dict = {}
if OBSERVE_FILE.exists():
    try:
        _observe_saved = json.loads(OBSERVE_FILE.read_text("utf-8"))
    except Exception:
        _observe_saved = {}


def _save_observers() -> None:
    with _observers_lock:
        data = {c: v["sid"] for c, v in _observers.items() if isinstance(v, dict)}
    try:
        OBSERVE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
    except OSError:
        pass


def _stop_observer(chat_id: str, note: str = "", sid: str = None) -> bool:
    """停止本聊天的观察（幂等）。sid 非空时只停对该会话的观察（换绑别的会话不动它）。
    note 非空则给聊天回执一条。返回 True=确实在观察且已停。"""
    with _observers_lock:
        obs = _observers.get(chat_id)
        if obs is None or (sid is not None and obs.get("sid") != sid):
            return False
        del _observers[chat_id]
        obs["stop"].set()
    _save_observers()
    if note:
        bot.send_text(chat_id, note)
    return True


def _observe_loop(chat_id: str, sid: str, stop: threading.Event) -> None:
    """观察线程：盯会话转录文件，有新动静且距上帧够久 → 整卡刷新快照卡片。

    卡片内容 = /peek 的完整渲染，一张卡反复 patch（patch 失败重建新卡，再失败
    退回文本消息，内容不丢）。转录文件消失也结束；闲置不自动停（挂监控场景
    可以长期盯）。观察是纯只读旁观——不占用会话，多个聊天可以各自观察
    同一个会话，与排队接管、驻留进程的流式卡片互不干扰。"""
    sf, cwd = _find_session_file(sid)
    if sf is None:
        bot.send_text(chat_id, f"📡 找不到会话 {sid[:8]}… 的转录文件，观察未开始。")
        with _observers_lock:
            _observers.pop(chat_id, None)
        _save_observers()
        return
    msg_id = None
    last_size = -1
    last_push = 0.0

    def _cleanup() -> None:
        with _observers_lock:
            _observers.pop(chat_id, None)
        _save_observers()

    def _frame(note: str) -> None:
        """推一帧快照：记下文件水位，渲染 /peek 式内容并整卡更新。
        动态区增量渲染（since=上帧水位）：高速回合 15 秒节流窗内写出的
        全部条目都会进这一帧，不再被 14 条快照窗口挤丢。"""
        nonlocal msg_id, last_size, last_push
        prev = last_size
        try:
            last_size = sf.stat().st_size
        except OSError:
            pass
        last_push = time.time()
        content = "\n".join(_peek_lines(chat_id, sid, sf, cwd, eye="📡", since=prev))
        # 卡片 2.0 + markdown 组件（1.0 的元素实测不渲染）；状态行并入内容尾部斜体
        card = {"schema": "2.0",
                "body": {"elements": [{"tag": "markdown",
                                       "content": bot._md_tables_need_blank(content or "…") + f"\n\n*({note})*"}]}}
        if msg_id:   # 常规路径：整卡刷新；失败降级为重建新卡
            bot._patch_gate()
            try:
                req = PatchMessageRequest.builder() \
                    .message_id(msg_id) \
                    .request_body(PatchMessageRequestBody.builder()
                                  .content(json.dumps(card, ensure_ascii=False))
                                  .build()).build()
                resp = bot.api.im.v1.message.patch(req)
                if resp.success():
                    return
                bot.log(f"[观察卡片更新失败] code={resp.code} msg={resp.msg}")
                if resp.code == 230429:
                    return   # app 级频控（11-27）：卡还在，保留 msg_id 下帧重试
                             # patch，不重建——重建的新卡一样撞频控，旧卡还残留在聊天区
            except Exception as e:
                bot.log(f"[观察卡片更新异常] {e!r}")
            msg_id = None
        msg_id = bot._send_card(chat_id, card)
        if msg_id is None:
            bot.send_markdown(chat_id, content)   # 卡片通道不可用：markdown 卡兜底，再降纯文本，内容不丢

    _frame(f"📡 实时观察中 · 有动静约每 {OBSERVE_REFRESH} 秒刷新一帧 · /unobserve 停止")
    while not stop.is_set():
        stop.wait(3)
        if stop.is_set():
            return   # /unobserve、换目标或接管自动停：回执由发起方发
        try:
            st = sf.stat()
        except OSError:
            bot.send_text(chat_id, f"📡 会话 {sid[:8]}… 的转录文件已消失，观察结束。")
            _cleanup()
            return
        if st.st_size != last_size:
            if time.time() - last_push >= OBSERVE_REFRESH:
                _frame("📡 实时观察中 · /unobserve 停止")


def _start_observer(chat_id: str, sid: str) -> None:
    """开始/切换观察目标：停旧的，落盘 observe.json，起观察线程（首帧立即推）。"""
    with _observers_lock:
        old = _observers.pop(chat_id, None)
        if old:
            old["stop"].set()
        stop = threading.Event()
        _observers[chat_id] = {"sid": sid, "stop": stop}
    _save_observers()
    threading.Thread(target=_observe_loop, args=(chat_id, sid, stop), daemon=True).start()
    bot.log(f"[实时观察] chat={chat_id[-6:]} → 会话 {sid[:8]}…")


# ---------------- 花名册（/roster：多 agent 协作的身份辨认） ----------------
# data/roster.jsonl 由 SessionStart hook（roster_register.py）登记：任何 Claude
# 窗口/飞书分身上线自动写一行。协作身份锚 = session_id（永不变、--resume 可复活）；
# 窗口换代 ref 会失效——账本与花名册只认 ID，ref 当次消歧用完即弃（11-07 用户痛点：
# 转录工单里的 "29 [ec831d]" 隔天成死引用，找不到对端是哪一个）。
def _roster_items(limit: int = 20, flt: str = "") -> tuple:
    """花名册数据：([条目], 空态文案)。条目 = dict(seq, sid, name, tag, act, proj, pv)，
    按 session_id 去重取最新登记、转录动静倒序；flt 非空按项目目录名/路径过滤。
    空态文案非 None 表示无内容（空册 / 读失败 / 无匹配）。"""
    f = STATE_DIR / "roster.jsonl"
    if not f.exists():
        return [], ("📋 花名册还是空的。SessionStart hook 已在登记，"
                    "新开 / 重启（含 --resume 复线）的窗口和分身会自动上册。")
    rows: dict = {}
    try:
        for ln in f.read_text("utf-8").splitlines():
            try:
                r = json.loads(ln)
                sid = str(r.get("sid") or "")
                if sid:
                    rows[sid] = r     # 后行覆盖前行 = 取最新登记
            except Exception:
                pass
    except OSError:
        return [], "❌ 花名册读取失败（data/roster.jsonl）。"
    queue = []
    for sid, r in rows.items():
        try:
            mt = Path(r.get("tp") or "?").stat().st_mtime
        except OSError:
            mt = None
        born = float(r.get("ts") or 0)
        queue.append((mt if mt is not None else born - 1e9, sid, r, mt))
    queue.sort(key=lambda x: -x[0])
    items, shown = [], 0
    for _t, sid, r, mt in queue:
        proj = Path(r.get("cwd") or "?").name or "?"
        if flt and flt.lower() not in f"{r.get('cwd') or ''} {proj}".lower():
            continue
        if shown >= limit:
            break
        shown += 1
        items.append({"seq": shown, "sid": sid,
                      "name": bot._names.get(sid) or "",
                      "tag": "📱飞书分身" if r.get("bot_child") else "🖥桌面窗口",
                      "act": f"{_rel_time(mt)}有动静" if mt else "转录缺失（未留档）",
                      "proj": proj,
                      # 最近一条真人消息预览（11-07 用户要：光看 ID 认不出是谁）；
                      # 反引号会拆坏代码样式标记，清洗掉
                      "pv": (_session_preview(Path(r.get("tp") or "?")).replace("`", "'")
                             if mt else "")})
    if not items:
        return [], (f"（没有匹配「{flt}」的登记记录）" if flt else
                    "📋 花名册还是空的。SessionStart hook 已在登记，"
                    "新开 / 重启（含 --resume 复线）的窗口和分身会自动上册。")
    return items, None


def _roster_lines(limit: int = 20, flt: str = "") -> list:
    """花名册文本渲染（发卡失败降级用）。"""
    items, empty = _roster_items(limit, flt)
    if empty is not None:
        return [empty]
    lines = ["📋 Claude 花名册（ID 永不变=身份锚；窗口换代 ref 会变，别拿 ref 认人）"]
    for it in items:
        head = f"📓{it['name']} · " if it["name"] else ""
        lines.append(f"{it['seq']}. {head}{it['tag']} · {it['act']} · [{it['proj']}]")
        lines.append(f"   {it['sid']}")
        if it["pv"]:
            lines.append(f"   「{it['pv']}」")
    lines += ["", "· 盯动态 /observe <完整ID> · 看快照 /peek <完整ID>",
              "· 死档复活：--resume <完整ID>（ref 换新，身份不变）"]
    return lines


def _roster_card(limit: int = 20, flt: str = "") -> dict:
    """花名册卡片（2.0，实证唯一完整渲染路径）：每条一个独立 markdown 组件——
    加粗头行 + 代码样式 ID + 引用块预览，组件间天然分行。11-07 用户反馈：整段
    markdown 拼列表时单换行被折叠成一行，头行/ID/预览全挤一起，丑且认不清。"""
    items, empty = _roster_items(limit, flt)
    card = {"schema": "2.0",
            "header": {"title": {"tag": "plain_text", "content": "📋 Claude 花名册"},
                       "template": "blue"},
            "body": {"elements": []}}
    if empty is not None:
        card["body"]["elements"].append({"tag": "markdown", "content": empty})
        return card
    for it in items:
        head = f"📓{it['name']} · " if it["name"] else ""
        md = (f"**{it['seq']}. {head}{it['tag']} · {it['act']} · [{it['proj']}]**\n\n"
              f"`{it['sid']}`")
        if it["pv"]:
            md += f"\n\n> 「{it['pv']}」"
        card["body"]["elements"].append({"tag": "markdown", "content": md})
    card["body"]["elements"].append(
        {"tag": "markdown",
         "content": "*盯动态 /observe <完整ID> · 看快照 /peek <完整ID> · "
                    "死档复活 --resume <完整ID>（ref 换新，身份不变）*"})
    return card


# ---------------- 问答档案 /qa（记录层=全局 Stop hook qa_register.py + 回填 backfill_qa.py，
# 数据按会话分文件 data/qa/<sid>.jsonl；查询只对当前聊天绑定的会话生效——11-08 用户需求：
# 终端会话问过的问题没法记录/定位/重读。/qa 列表与过滤，/qa <序号> 现抽转录重读完整回答） ----------------
QA_STORE = STATE_DIR / "qa"
_qa_lock = threading.Lock()
_qa_cache: dict = {}        # chat_id -> {"items": [条目], "ts": 时间}（上次列表，序号寻址用）


def _qa_ts_hm(ts: str) -> str:
    """转录 ISO 时间戳（UTC）→ 本地时区「11-08 18:23」短形态；残缺给 ?。
    11-08 实测转录原生时间差 8 小时，用户看会错位——存储保持 UTC，显示端转换。"""
    t = (ts or "").strip()
    if len(t) >= 16 and t[10] == "T":
        try:
            dt = datetime.fromisoformat(t.replace("Z", "+00:00"))
            return dt.astimezone().strftime("%m-%d %H:%M")
        except ValueError:
            return t[5:10] + " " + t[11:16]
    return t[:16] or "?"


def _qa_entries(sid: str, flt: str = "", limit: int = 15) -> tuple:
    """绑定会话的问答档案尾部条目（倒序=最新在前）。返回 ([条目], 空态文案 or None)。
    条目 = {no, ts_hm, q, pv, tp, q_uuid}；只读文件尾部 256KB（长会话也不全扫）。"""
    f = QA_STORE / f"{sid}.jsonl"
    if not f.exists():
        return (), ("（这个会话还没有问答档案——新会话从下一回合开始记录；"
                    "老会话先跑 backfill_qa.py 回填历史）")
    try:
        with f.open("rb") as fh:
            size = f.stat().st_size
            fh.seek(max(0, size - 262144))
            if fh.tell():
                fh.readline()          # 尾部窗口先跳半行
            rows = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return (), "（问答档案读不到，稍后再试。）"
    flt = flt.strip().lower()
    items, shown, last_q = [], 0, ""
    for ln in reversed(rows):
        try:
            r = json.loads(ln)
        except Exception:
            continue
        q = str(r.get("q") or "")[:120]
        # 相邻同问合并（11-08 用户反馈：中断后重发同一问题会连出两条重影，
        # 实证 aea99029：18:25 那次认证挂了回答只有报错，重发后 18:27 才拿到真回答
        # → 保留较新一条）。只合并紧挨着的同文本回合（隔天重问不受影响）；
        # last_q 只记实际展示的行——被关键字过滤掉的行不占去重名额，
        # 免得新条目不匹配关键字时把旧条目（pv 匹配）也一并吞掉。
        if q and q == last_q:
            continue
        if flt and flt not in (q + str(r.get("pv") or "")).lower():
            continue
        last_q = q
        shown += 1
        items.append({"no": shown, "ts_hm": _qa_ts_hm(str(r.get("ts") or "")),
                      "q": q,
                      "pv": str(r.get("pv") or "")[:150],
                      "tp": str(r.get("tp") or ""), "q_uuid": str(r.get("q_uuid") or "")})
        if shown >= limit:
            break
    if not items:
        return (), (f"（没有匹配「{flt}」的问答记录。" if flt else "（这个会话还没有问答记录。）")
    return items, None


def _qa_card(items: list, flt: str = "") -> dict:
    """问答列表卡片（2.0，roster 同款形态）：每条独立 markdown 组件，
    加粗头行=序号·时间·问题，引用块=回答预览。"""
    card = {"schema": "2.0",
            "header": {"title": {"tag": "plain_text",
                                 "content": f"🔍 问答档案{(' · 「' + flt + '」') if flt else ''}"},
                       "template": "blue"},
            "body": {"elements": []}}
    for it in items:
        md = f"**{it['no']}. {it['ts_hm']} · {it['q']}**"
        if it["pv"]:
            md += f"\n\n> {it['pv']}"
        card["body"]["elements"].append({"tag": "markdown", "content": md})
    card["body"]["elements"].append(
        {"tag": "markdown",
         "content": "*重读完整回答 /qa <序号> · 过滤 /qa <关键字> · 只看当前绑定会话*"})
    return card


def _qa_lines(items: list, flt: str = "") -> list:
    """文本降级渲染（发卡失败内容不丢）。"""
    out = [f"🔍 问答档案{(' · 「' + flt + '」') if flt else ''}"]
    for it in items:
        out.append(f"{it['no']}. {it['ts_hm']} {it['q']}")
        if it["pv"]:
            out.append(f"   > {it['pv']}")
    out.append("重读完整回答 /qa <序号> · 过滤 /qa <关键字>")
    return out


def _qa_answer(tp: str, q_uuid: str) -> str:
    """转录里按 q_uuid 定位回合，现抽该回合全部回答文本（排除 thinking，
    复用 qa_register 的扫描/过滤口径）。找不到给空串。"""
    if not tp or not q_uuid:
        return ""
    f = Path(tp)
    if not f.exists():
        return ""
    try:
        from qa_register import scan_turns
        with f.open("r", encoding="utf-8", errors="replace") as fh:
            turns = scan_turns(fh)
    except Exception:
        return ""
    for t in turns:
        if t.get("q_uuid") == q_uuid:
            return t.get("a") or ""
    return ""
