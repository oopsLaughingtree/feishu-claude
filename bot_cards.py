#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""待决策卡片 + 权限确认通道 + 桌面路由（拆分自 bot.py）。

① 待决策卡：_ask_choice 发选择卡阻塞等用户响应（按钮/文字自定义回复），
   _resolve_choice 按钮回调写回，_freeze_choice_card 答复后定格卡片；
② 权限通道：_perm_server/_perm_conn 本地 TCP 服务——perm_mcp.py（分身权限
   回调）与 perm_gate.py/ask_gate.py（桌面 hook）把确认转过来，路由到聊天
   发卡等答复，决定写回连接；
③ 桌面路由：_desktop_route/_save_desktop_route 会话→聊天映射（notify.py
   推送依据）+ pending_perm 等桌面权限的等待标记（/peek /observe 显示）。

共享态（api/log/发送原语/_sessions/_running/_task_key/_trail_push 及
PERM_* 配置）在 bot.py，经 bot.X 延迟访问（打桩语义双向兼容）；
_choices/_pending_perm 与锁是本模块私有，bot.py re-export 同一对象。
"""
import json
import socket
import time
import threading
from pathlib import Path

from lark_oapi.api.im.v1 import (
    PatchMessageRequest,
    PatchMessageRequestBody,
)

from bot_paths import STATE_DIR
import bot

# ---------------- 待决策卡片（权限确认 / 接管选择等，支持按钮+文字自定义回复） ----------------
_choices_lock = threading.Lock()
_choices: dict = {}   # chat_id -> {"id","event","answer","tag","labels"}


def _freeze_choice_card(msg_id, card: dict, answer) -> None:
    """用户已答复（点按钮/回文字/超时/取消）：把卡片更新成定格状态。

    在选项上直接体现：选中项变主色并标（已选择），其余按钮置灰不可点；
    文字/超时/取消则在卡片尾部附一行说明。patch 失败重试兜底（共 3 次，
    间隔 1 秒，覆盖瞬态失败/频控），全部失败只打日志不影响流程。
    """
    if not msg_id:
        return
    new_card = json.loads(json.dumps(card))
    chosen = answer[1] if answer and answer[0] == "choice" else None
    status = None
    if answer is None or answer[0] == "timeout":
        status = "⏰ 超时未选择（已按默认规则处理）"
    elif answer[0] == "text":
        status = f"💬 自定义回复：{(answer[1] or '')[:80]}"
    elif answer[0] == "cancel":
        status = "↩️ 已取消（任务结束）"
    for el in new_card.get("elements", []):
        if el.get("tag") != "action":
            continue
        for btn in el.get("actions", []):
            btn["disabled"] = True
            if chosen is not None and (btn.get("value") or {}).get("v") == chosen:
                btn["type"] = "primary"
                label = (btn.get("text") or {}).get("content", "?")
                btn["text"] = {"tag": "plain_text", "content": f"{label}（已选择）"}
    if status:
        new_card.setdefault("elements", []).append(
            {"tag": "div", "text": {"tag": "lark_md", "content": status}})
    bot._patch_gate()
    req = PatchMessageRequest.builder() \
        .message_id(msg_id) \
        .request_body(PatchMessageRequestBody.builder()
                      .content(json.dumps(new_card, ensure_ascii=False))
                      .build()) \
        .build()
    for attempt in range(3):
        try:
            resp = bot.api.im.v1.message.patch(req)
            if resp.success():
                return
            bot.log(f"[卡片定格失败] 第{attempt + 1}/3次 msg_id={msg_id} "
                f"code={resp.code} msg={resp.msg}")
        except Exception as e:
            bot.log(f"[卡片定格异常] 第{attempt + 1}/3次 msg_id={msg_id} {e!r}")
        if attempt < 2:
            time.sleep(1)


def _ask_choice(chat_id: str, title: str, body_md: str, options: list,
                timeout: float, note: str = "", template: str = "orange",
                tag: str = "") -> tuple:
    """发一张选择卡片并阻塞等用户响应（点按钮，或直接回文字=自定义输入）。

    必须在工作线程里调用（会阻塞到用户响应或超时，不能占用 WS 事件循环）。
    options: [{"label": 按钮文字, "value": 选项值, "style": "primary"/"danger"/"default"}]
    返回 ("choice", value) / ("text", 用户原文) / ("timeout", None) / ("cancel", None)。
    同一聊天同时只挂一个待决策：新的会顶掉旧的（旧的按超时返回）。
    答复后卡片会更新成定格状态（选中项标注、按钮禁用）。
    卡片发送失败时自动降级为文字提问，文字回复路径不依赖卡片回传订阅。
    """
    req_id = f"c{time.time_ns()}"
    entry = {"id": req_id, "event": threading.Event(), "answer": None,
             "tag": tag, "title": title,
             "labels": {o.get("value"): o.get("label", "?") for o in options}}
    with _choices_lock:
        old = _choices.get(chat_id)
        if old is not None:
            old["answer"] = ("timeout", None)
            old["event"].set()
        _choices[chat_id] = entry
    btns = [{"tag": "button", "text": {"tag": "plain_text", "content": o.get("label", "?")},
             "type": o.get("style", "default"), "value": {"ask": req_id, "v": o.get("value")}}
            for o in options]
    elements = []
    if body_md:
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": body_md}})
    elements.append({"tag": "action", "actions": btns})
    if note:
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": note}})
    card = {"config": {"wide_screen_mode": True},
            "header": {"template": template,
                       "title": {"tag": "plain_text", "content": title}},
            "elements": elements}
    msg_id = bot._send_card(chat_id, card)
    if not msg_id:
        labels = " / ".join(o.get("label", "?") for o in options)
        bot.send_text(chat_id, f"💬 {title}\n{body_md}\n请回复选择：{labels}"
                           + (f"\n{note}" if note else ""))
    # timeout<=0 或 None = 无限等待（权限确认与桌面终端一致，不会自动放弃；
    # claude 进程退出时由 _cancel_perm_choice 兜底返回 cancel）
    entry["event"].wait(timeout if timeout and timeout > 0 else None)
    with _choices_lock:
        if _choices.get(chat_id) is entry:
            _choices.pop(chat_id, None)
    answer = entry["answer"] if entry["answer"] is not None else ("timeout", None)
    bot.log(f"[决策] ask={req_id[-8:]} kind={answer[0]} val={str(answer[1])[:40]} "
        f"→ 定格卡片 msg_id={msg_id}")
    _freeze_choice_card(msg_id, card, answer)
    return answer


def _resolve_choice(chat_id: str, req_id: str, val):
    """卡片按钮回调：把选项写回等待线程。返回按钮文字（给 toast），已答/过期返回 None。"""
    with _choices_lock:
        entry = _choices.get(chat_id)
        if entry is None or entry.get("id") != req_id or entry["answer"] is not None:
            return None
        entry["answer"] = ("choice", val)
        entry["event"].set()
        return entry["labels"].get(val, str(val))


def _cancel_perm_choice(chat_id: str) -> None:
    """claude 进程已退出（跑完/被 /stop）：权限确认等不下去了，标记取消。"""
    with _choices_lock:
        entry = _choices.get(chat_id)
        if entry is not None and entry.get("tag") == "perm" and entry["answer"] is None:
            entry["answer"] = ("cancel", None)
            entry["event"].set()


# 权限确认的自定义文字 → 决定（其余文字按"拒绝并带说明"处理，说明会转给 Claude）
PERM_ALLOW_WORDS = {"y", "yes", "ok", "1", "允许", "同意", "好", "可以", "准许", "allow", "approve"}
PERM_DENY_WORDS = {"n", "no", "2", "拒绝", "不行", "不可以", "不准", "deny", "reject", "取消"}


def _safe_md(s: str) -> str:
    """Strip lone surrogates (text corrupted by some hosts' broken encoding)."""
    return s.encode("utf-8", errors="replace").decode("utf-8")


def _perm_input_display(tool: str, inp) -> str:
    """权限确认卡片上展示的操作内容：命令/路径优先，其余压缩成 JSON。"""
    if isinstance(inp, dict):
        for key in ("command", "file_path", "path", "url", "pattern", "query"):
            if inp.get(key):
                return _safe_md(str(inp[key]))[:600]
    return _safe_md(json.dumps(inp, ensure_ascii=False))[:600]


# ---------------- 桌面权限等待标记（perm_gate.py 转来的确认，/peek 与 /observe 显示） ----------------
PENDING_PERM_FILE = STATE_DIR / "pending_perm.json"
_pending_perm_lock = threading.Lock()
_pending_perm: dict = {}    # sid -> {"ts": float, "tool": str}
if PENDING_PERM_FILE.exists():
    try:
        _pending_perm = json.loads(PENDING_PERM_FILE.read_text("utf-8"))
    except Exception:
        _pending_perm = {}


def _save_pending_perm() -> None:
    with _pending_perm_lock:
        data = dict(_pending_perm)
    try:
        PENDING_PERM_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
    except OSError:
        pass


def _note_pending_perm(sid: str, tool: str) -> None:
    if not sid:
        return
    with _pending_perm_lock:
        _pending_perm[sid] = {"ts": time.time(), "tool": tool}
    _save_pending_perm()


def _clear_pending_perm(sid: str) -> None:
    if not sid:
        return
    with _pending_perm_lock:
        existed = _pending_perm.pop(sid, None) is not None
    if existed:
        _save_pending_perm()


def _pending_perm_line(sid: str, sf: Path) -> str:
    """该会话是否卡在桌面权限确认（perm_gate 发起了转发且转录尚未恢复写入）。
    转录恢复写入（权限已解决、工具开始跑）或超过 30 分钟即自动清理。
    返回展示行；无等待/已过期返回空串。"""
    with _pending_perm_lock:
        pp = _pending_perm.get(sid)
    if not pp:
        return ""
    if time.time() - pp.get("ts", 0) > 1800:
        _clear_pending_perm(sid)
        return ""
    try:
        if sf.stat().st_mtime > pp.get("ts", 0) + 2:   # 标记后转录又动过 = 卡已解除
            _clear_pending_perm(sid)
            return ""
    except OSError:
        pass
    mins = int(time.time() - pp.get("ts", 0)) // 60
    wait = f"已等 {mins} 分钟" if mins >= 1 else "刚刚"
    return f"⏸ 桌面端在等你确认权限（{pp.get('tool', '?')}，{wait}）——确认卡已推到飞书，点 ✅ 放行 / ❌ 拒绝"


DESKTOP_ROUTE_FILE = STATE_DIR / "desktop_route.json"   # sid -> chat_id（供 notify.py 查）


def _desktop_route(sid: str) -> str:
    """按会话反查关联聊天：当前绑定优先，其次让位记录（last）。命中返回 chat_id。

    桌面事件（权限卡/通知）自带 session_id，路由按"哪个聊天接管过/让出过
    这个会话"走，而不是"用户最后在哪说话"。
    """
    if not sid:
        return ""
    with bot._sessions_lock:
        for chat, info in bot._sessions.items():
            if (info or {}).get("session_id") == sid:
                return chat
    with bot._last_lock:
        for chat, item in bot._last_sessions.items():
            if (item or {}).get("sid") == sid:
                return chat
    return ""


def _save_desktop_route() -> None:
    """把会话→聊天路由落盘，notify.py（桌面通知 hook，独立进程）据此推送。

    来源：当前绑定（_sessions，优先）+ 让位记录（_last_sessions 补缺）。
    幂等全量重建，绑定关系每次变化后调用。
    """
    route = {}
    with bot._sessions_lock:
        for chat, info in bot._sessions.items():
            sid = (info or {}).get("session_id")
            if sid:
                route[sid] = chat
    with bot._last_lock:
        for chat, item in bot._last_sessions.items():
            sid = (item or {}).get("sid")
            if sid and sid not in route:
                route[sid] = chat
    try:
        DESKTOP_ROUTE_FILE.write_text(json.dumps(route, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _desktop_perm_target(sid: str = "") -> str:
    """桌面事件的推送目标聊天：优先按会话路由（接管过/让出过它的聊天），
    未命中退回 notify_target.json（最后活跃聊天，与 notify.py 兜底一致）。"""
    chat = _desktop_route(sid)
    if chat:
        return chat
    try:
        return json.loads((STATE_DIR / "notify_target.json").read_text("utf-8")).get("chat_id") or ""
    except Exception:
        return ""


def _perm_server() -> None:
    """本地 TCP 通道：perm_mcp.py（claude 的权限回调 MCP 服务器）把请求转过来。"""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind(("127.0.0.1", bot.PERM_PORT))
    except OSError as e:
        bot.log(f"[权限通道] 端口 {bot.PERM_PORT} 绑定失败：{e!r}（权限确认将自动拒绝，其余功能不受影响）")
        return
    srv.listen(8)
    bot.log(f"[权限通道] 127.0.0.1:{bot.PERM_PORT} 已监听")
    while True:
        try:
            conn, _ = srv.accept()
        except OSError:
            break
        threading.Thread(target=_perm_conn, args=(conn,), daemon=True).start()


def _perm_conn(conn) -> None:
    """一次连接 = 一次权限确认：读请求 → 发卡片等用户 → 把决定写回连接。"""
    try:
        conn.settimeout(30)
        line = conn.makefile("rb").readline()
        payload = json.loads(line) if line.strip() else None
    except Exception:
        payload = None
    result = {"behavior": "deny", "message": "权限确认请求无效"}
    try:
        if payload and payload.get("type") == "perm" and payload.get("chat_id"):
            chat_id = payload["chat_id"]
            tool = str(payload.get("tool_name") or "?")
            disp = _perm_input_display(tool, payload.get("tool_input"))
            # quiet 状态卡同步阶段：等答复期间标成"等权限"——不标的话计时
            # 还在走，看着像在干活，实际是在等点卡。应答放行后的下一个
            # stream 事件（工具/思考/回复）会自然覆盖回正常阶段。
            try:
                pslot = bot._running.get(bot._task_key(chat_id))
                if pslot is not None:
                    pslot["p_stage"] = "⏸ 等待权限确认（见上方 🔐 卡片）"
                    bot._trail_push(pslot, "⏸ 等待权限确认")
            except Exception:
                pass
            kind, val = _ask_choice(
                chat_id, "🔐 需要权限确认", f"**工具**：`{tool}`\n**内容**：\n{disp}",
                [{"label": "✅ 允许", "value": "allow", "style": "primary"},
                 {"label": "❌ 拒绝", "value": "deny", "style": "danger"}],
                timeout=bot.PERM_TIMEOUT, template="orange", tag="perm",
                note="也可以直接回复文字：`允许` / `拒绝`，或任意说明（将作为拒绝原因转给 Claude）")
            if kind == "choice":
                if val == "allow":
                    result = {"behavior": "allow"}
                else:
                    result = {"behavior": "deny", "message": "用户在飞书上拒绝了本次操作"}
            elif kind == "text":
                t = (val or "").strip().lower()
                if t in PERM_ALLOW_WORDS:
                    result = {"behavior": "allow"}
                elif t in PERM_DENY_WORDS:
                    result = {"behavior": "deny", "message": "用户在飞书上拒绝了本次操作"}
                else:
                    result = {"behavior": "deny", "message": f"用户回复：{val}"}
            else:
                if kind == "cancel":
                    result = {"behavior": "deny", "message": "任务已结束，权限确认已取消"}
                else:
                    result = {"behavior": "deny", "message": "⏰ 等待确认超时，已按拒绝处理"}
                    bot.send_text(chat_id, f"⏰ 权限确认超时（{tool}），已按拒绝处理，"
                                       f"可用 /mode 调整权限模式后重发。")
        elif payload and payload.get("type") == "perm":
            result = {"behavior": "deny", "message": "权限确认缺少聊天上下文"}
        elif payload and payload.get("type") == "desktop_perm":
            # 桌面终端会话的权限确认（perm_gate.py hook 转来）：按 sid 路由到
            # 接管过/让出过该会话的聊天，未命中退回最后活跃聊天。
            # away（perm_gate 实测人不在电脑前/接管态置位）：没人看的终端框是
            # 死通道，飞书卡不限时等答复（与 desktop_ask 同款）；非 away 仍按
            # PERM_GATE_WAIT 超时回退（人可能回流电脑，终端框有人能接住）
            sid = str(payload.get("sid") or "")
            chat_id = _desktop_perm_target(sid)
            tool = str(payload.get("tool_name") or "?")
            away = bool(payload.get("away"))
            if not chat_id:
                result = None   # bot 还没收过消息（无通知目标）：不答复，hook 让路终端
            else:
                disp = _perm_input_display(tool, payload.get("tool_input"))
                _note_pending_perm(sid, tool)
                note = ("桌面终端上跑的会话在等这个确认。也可以回复文字：`允许` / `拒绝` /"
                        " 任意说明（说明会作为拒绝原因转给桌面 Claude）。\n")
                if away:
                    note += "你当前不在电脑前，本卡不限时，可随时答复。"
                else:
                    note += "超时未应答则回退到桌面终端弹框（人回电脑上点）。"
                kind, val = _ask_choice(
                    chat_id, "🖥️ 桌面会话请求权限",
                    f"**工具**：`{tool}`\n**内容**：\n{disp}",
                    [{"label": "✅ 允许", "value": "allow", "style": "primary"},
                     {"label": "❌ 拒绝", "value": "deny", "style": "danger"}],
                    timeout=(None if away else bot.PERM_GATE_WAIT),
                    template="orange", tag="desktop_perm", note=note)
                _clear_pending_perm(sid)
                if kind == "choice":
                    result = ({"behavior": "allow"} if val == "allow" else
                              {"behavior": "deny", "message": "用户在飞书上拒绝了本次操作"})
                elif kind == "text":
                    t = (val or "").strip().lower()
                    if t in PERM_ALLOW_WORDS:
                        result = {"behavior": "allow"}
                    elif t in PERM_DENY_WORDS:
                        result = {"behavior": "deny", "message": "用户在飞书上拒绝了本次操作"}
                    else:
                        result = {"behavior": "deny", "message": f"用户回复：{val}"}
                else:
                    result = None   # 超时/被顶替：不答复，桌面终端弹框接手
                    bot.send_text(chat_id, f"⏳ 桌面权限确认（{tool}）超时未应答，已回退桌面终端弹框。")
        elif payload and payload.get("type") == "desktop_ask":
            # 桌面终端会话的选择题（ask_gate.py PreToolUse 拦 AskUserQuestion 转来）：
            # 逐问推选择卡（复用 _ask_choice），答复组装成 block reason 回给 hook——
            # Claude 以工具反馈形式收到答案、按答案继续，终端原生选择 UI 不弹。
            # 超时/被顶替：不答复，hook 让路，终端原生 UI 接手。
            sid = str(payload.get("sid") or "")
            chat_id = _desktop_perm_target(sid)
            qs = payload.get("questions")
            # away（ask_gate 实测人不在电脑前/接管态置位——11-04 起接管态也
            # away，c8923a8 的"接管态保守超时"实测撤销：接管态终端框没人看）：
            # 飞书卡不限时等答复（与分身权限卡 wait=None 同款）；
            # 检测失败仍走 PERM_GATE_WAIT 超时回退
            away = bool(payload.get("away"))
            if not chat_id or not isinstance(qs, list) or not qs:
                result = None   # 无路由（bot 未收过消息）/无问题：让路终端原生 UI
            else:
                answers = []
                ok = True
                for i, q in enumerate(qs):
                    if not isinstance(q, dict):
                        continue
                    head = str(q.get("header") or f"问题 {i + 1}")[:12]
                    opts = []
                    descs = []
                    for o in (q.get("options") or []):
                        if not isinstance(o, dict):
                            continue
                        lab = str(o.get("label") or "?")
                        opts.append({"label": lab, "value": lab})
                        d = str(o.get("description") or "").strip()
                        if d:
                            descs.append(f"·「{lab}」{d}")
                    # 选项说明（AskUserQuestion 的 description）按钮放不下，
                    # 随问题正文一起推——纯文本不赌 1.0 卡片的 md 渲染
                    body = str(q.get("question") or "")
                    if descs:
                        body += "\n\n" + "\n".join(descs)
                    note = "桌面终端上的会话在等这个选择；也可直接回复文字作答。"
                    if q.get("multiSelect"):
                        note += "本问是多选：请回复文字列出所选（如：选项A、选项C）。"
                    if away:
                        note += "你当前不在电脑前，本卡不限时，可随时答复。"
                    kind, val = _ask_choice(
                        chat_id, f"❓ {head}", body,
                        opts, timeout=(None if away else bot.PERM_GATE_WAIT),
                        template="blue", tag="desktop_ask", note=note)
                    if kind == "choice":
                        answers.append(f"{head}＝用户选择了「{val}」")
                    elif kind == "text":
                        answers.append(f"{head}＝用户答复「{val}」")
                    else:
                        ok = False
                        bot.send_text(chat_id, f"⏳ 选择「{head}」超时未应答，已回退桌面终端选择框。")
                        break
                result = ({"behavior": "block",
                           "reason": "用户已在飞书侧答复了提问：" + "；".join(answers) +
                                     "。请严格按此答复继续工作，不要再用 AskUserQuestion 重复提问。"}
                          if ok and answers else None)
    except Exception as e:
        bot.log(f"[权限确认处理出错] {e!r}")
        result = {"behavior": "deny", "message": "权限确认处理内部错误"}
    finally:
        if result is not None:   # None = 不答复（超时/无目标）：hook 读到 EOF 让路终端
            try:
                conn.sendall((json.dumps(result, ensure_ascii=False) + "\n").encode("utf-8"))
            except OSError:
                pass
        try:
            conn.close()
        except OSError:
            pass
