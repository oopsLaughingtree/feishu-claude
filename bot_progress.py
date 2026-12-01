#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""quiet 静默模式的回合状态卡（拆分自 bot.py，豆包式"思考中…"，11-07）。

飞书没有原生 typing 指示，用「发一张状态卡 + 后台线程周期整卡 patch」模拟：
quiet 聊天收到消息时起卡，每 PROGRESS_INTERVAL 秒刷一帧（spinner 轮转 + 已耗时
+ 当前阶段 + 活动轨迹），阶段由 bot._session_reader 从 stream 事件维护进 slot，
result 事件时 _finish_turn 把卡定格成"✅ 完成"终态。

共享态（api 客户端、log、发送原语）在 bot.py，经 bot.X 延迟访问（见 bot.py
re-export 区注释：打桩语义双向兼容）。PROGRESS 常量/锁/轨迹登记簿是本模块私有。
"""
import json
import time
import threading

from lark_oapi.api.im.v1 import (
    PatchMessageRequest,
    PatchMessageRequestBody,
)

import bot

# ---------------- quiet 静默模式的回合状态卡（豆包式"思考中…"，11-07） ----------------
# 飞书没有原生 typing 指示，用「发一张状态卡 + 后台线程周期整卡 patch」模拟：
# quiet 聊天收到消息时起卡，每 PROGRESS_INTERVAL 秒刷一帧（spinner 轮转 + 已耗时 +
# 当前阶段），阶段由 _session_reader 从 stream 事件维护进 slot（thinking → 工具 →
# 生成回复），result 事件时 _finish_turn 把卡定格成"✅ 完成"终态。安静不刷屏，
# 又随时能看到 AI 在干活；最终结果照旧以新消息推送。
PROGRESS_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"   # 盲文 spinner 10 帧，视觉上顺时针转圈
PROGRESS_INTERVAL = 0.5                    # 刷帧间隔（秒）：0.5s/帧≈5秒一圈（5s 一刷太
                                           # 迟钝，11-07 用户实测要求更流畅；流式卡 1.2s 长期
                                           # 稳，0.5s 配失败容忍防 429 抖动杀卡）
PROGRESS_BACKOFF = 4.0                     # 失败帧退避（秒）：ReadTimeout/频控时拉开帧距重试，
                                           # 通道恢复自动回正常节拍（11-10 判死改退避）
PROGRESS_TRAIL_KEEP = 6                    # 状态卡活动轨迹保留步数（11-25 quiet 想看 agent
                                           # 干活但不被刷屏：滚动展示最近 6 步，旧的挤掉）
_progress_lock = threading.Lock()          # p_trail 写者=reader/perm 线程，读者=刷帧线程
PROGRESS_TRAIL_RUN = "⏱"                   # 进行中工具的耗时标记（刷帧线程每帧现算）

def _trail_push(slot: dict, text: str, tool_use_id: str = "",
                done: float = None, ok: bool = None) -> None:
    """往状态卡轨迹追加一条（带时刻；tool_result 结算时更新对应条目的耗时）。

    条目形态：{"t": 时刻, "s": 文本, "done": 结算时刻 or None, "ok": 成败 or None}。
    done=None 的最后一条 🔧 = 进行中（刷帧线程每帧现算已运行秒数）；
    user 事件的 tool_result 到达时按 tool_use_id 回填 done/ok（11-27）。
    """
    with _progress_lock:
        trail = slot.setdefault("p_trail", [])
        trail.append({"t": time.time(), "s": text,
                      "done": done, "ok": ok, "id": _trail_push.n})
        if tool_use_id:
            _trail_settle.ids[tool_use_id] = _trail_push.n
        _trail_push.n += 1
        del trail[:-PROGRESS_TRAIL_KEEP]

_trail_push.n = 0


def _trail_settle(slot: dict, tool_use_id: str, ok: bool) -> None:
    """tool_result 到达：给对应 tool_use 的轨迹条目结算耗时与成败。

    逆序找（最近调用最先返回）；没找到（轨迹已被挤出/非工具结果）静默跳过。"""
    with _progress_lock:
        for item in reversed(slot.get("p_trail") or []):
            if item.get("id") == _trail_settle.ids.get(tool_use_id):
                item["done"] = time.time()
                item["ok"] = ok
                break

_trail_settle.ids = {}   # tool_use_id -> 轨迹条目号（append 时登记；进程级即可——


def _trail_render(slot: dict, now: float, lock=None, run_mark: str = "⏱") -> list:
    """刷帧线程用：把轨迹渲染成卡片行。lock=None 时由调用方保证线程安全
    （selfcheck 纯函数提取注入 threading.Lock()）；run_mark 同理可注入。"""
    if lock:
        lock.acquire()
    try:
        items = list(slot.get("p_trail") or [])
        lines = []
        for it in items:
            hm = time.strftime("%H:%M", time.localtime(it["t"]))
            if it.get("done") is not None:
                dur = it["done"] - it["t"]
                mark = "✓" if it.get("ok") else "✗"
                lines.append(f"{hm} {it['s']} {mark}{dur:.1f}s")
            elif it["s"].startswith(("🔧", "⏸")):
                lines.append(f"{hm} {it['s']} {run_mark}{now - it['t']:.0f}s")
            else:
                lines.append(f"{hm} {it['s']}")
        return lines
    finally:
        if lock:
            lock.release()


_API_ERR_CN = {   # stdout api_retry 行的 error 字段 → 展示文案（实测 mock 500 值为 server_error）
    "server_error": "服务器错误",
    "rate_limit_error": "限流",
    "overloaded_error": "过载",
    "invalid_request_error": "请求异常",
    "authentication_error": "认证失败",
    "permission_error": "无权限",
    "timeout_error": "超时",
    "api_connection_error": "网络连接失败",
    "api_error": "接口错误",
}


def _api_err_cn(err: str) -> str:
    return _API_ERR_CN.get((err or "").strip(), err or "未知错误")


def _progress_card(title: str, md: str) -> dict:
    """状态卡外壳（2.0 + markdown）：patch 的 content 是整卡 JSON，标题随阶段换。"""
    return {"schema": "2.0",
            "header": {"title": {"tag": "plain_text", "content": title},
                       "template": "blue"},
            "body": {"elements": [{"tag": "markdown", "content": md}]}}


def _patch_progress(slot: dict, title: str, md: str) -> bool:
    """状态卡整卡更新一次（只由 _progress_loop 单线程串行调用）。

    11-10 改版：不再判死。旧版 ReadTimeout 一次判死 + 业务失败三连判死，
    在 open.feishu.cn 偶发 5s 慢响应的网络上一天杀掉十几次动画（bot.log 实证
    单发 ReadTimeout 高频零星分布），卡片定格成"永远思考中"。判死才是永久冻结；
    新语义=本函数只报告成败，失败帧由 _progress_loop 退避后重试——断网期帧距
    自动拉开（冻结但线程活着），恢复后自动续转。日志只在状态翻转时打（首次
    失败打详情、恢复打一条），断网期不刷屏。
    """
    ok = False
    bot._patch_gate()   # 全局节流（230429 是 app 级频控，见 _patch_gate 注释）
    try:
        req = PatchMessageRequest.builder() \
            .message_id(slot["p_msg_id"]) \
            .request_body(PatchMessageRequestBody.builder()
                          .content(json.dumps(_progress_card(title, md), ensure_ascii=False))
                          .build()) \
            .build()
        resp = bot.api.im.v1.message.patch(req)
        if resp.success():
            ok = True
        elif not slot.get("p_err"):
            bot.log(f"[状态卡更新失败] code={resp.code} msg={resp.msg}")
    except Exception as e:
        if not slot.get("p_err"):
            bot.log(f"[状态卡更新异常] {e!r}")
    if ok:
        if slot.get("p_err"):
            slot["p_err"] = False
            bot.log("[状态卡更新恢复] 失败后已自动续上")
        return True
    slot["p_err"] = True
    return False


def _start_progress(chat_id: str, slot: dict, note: str = "") -> None:
    """quiet 聊天收到消息：起一张「思考中」状态卡（已有活动卡则不重复起）。

    同一回合适用中追加的消息不另起新卡（一张卡代表"这个聊天有任务在跑"，
    result 到点统一定格）。发卡失败就静默放弃——quiet 的结果推送不受影响。
    note 随首帧展示（新起进程时放"续接 xxx · 模式"等一次性信息，省一条回执）。
    """
    cur = slot.get("p_thread")
    if cur is not None and cur.is_alive():
        return
    slot["p_stage"] = "🧠 思考中"
    slot["p_tool_n"] = 0
    slot["p_retry_n"] = 0
    slot["p_trail"] = []   # 活动轨迹随新卡清空（上一回合的轨迹不留到这张卡）
    md = f"{PROGRESS_FRAMES[0]} 🧠 思考中 · 0秒"
    if note:
        md += f"\n\n{note}"
    msg_id = bot._send_card(chat_id, _progress_card("🧠 思考中…", md))
    if msg_id is None:
        return
    slot["p_msg_id"] = msg_id
    slot["p_t0"] = time.time()
    slot["p_err"] = False
    slot["p_final"] = None
    slot["p_final_ok"] = False
    slot["p_stop"] = threading.Event()
    slot["p_thread"] = threading.Thread(target=_progress_loop, args=(chat_id, slot),
                                        daemon=True)
    slot["p_thread"].start()


def _progress_loop(chat_id: str, slot: dict) -> None:
    """状态卡刷帧线程——所有 patch 的唯一写者（含终帧定格）。

    固定 PROGRESS_INTERVAL 节拍（patch 往返时长不改变帧率——11-07 用户实测
    "wait 0.5s + 网络 RTT"导致帧距 0.8~1s 且快慢交替的顿挫感）；_stop_progress
    只置终态并唤醒，终帧由本线程定格：单写者天然无覆盖竞态，patch 挂起
    （5s 超时兜底）也只冻结本线程，绝不拖完成定格和结果推送。
    """
    next_t = time.time() + PROGRESS_INTERVAL
    i = 0
    while True:
        if slot["p_stop"].wait(max(0.01, next_t - time.time())):
            # 终态唤醒：单写者定格（此前帧 patch 已串行完成，顺序天然正确）
            final = slot.get("p_final")
            if final:
                ok = _patch_progress(slot, final[0], final[1])
                slot["p_final_ok"] = ok
                if not ok and final[2]:
                    bot.send_text(chat_id, final[2])   # 定格失败且带了兜底文案：文本补一句
            slot["p_thread"] = None
            return
        next_t += PROGRESS_INTERVAL
        proc = slot.get("proc")
        if proc is not None and proc.poll() is not None:
            slot["p_thread"] = None   # 进程退出：读泵收尾消息即到，不抢戏
            return
        i += 1
        stage = slot.get("p_stage") or "🧠 思考中"
        secs = int(time.time() - slot["p_t0"])
        md = f"{PROGRESS_FRAMES[i % len(PROGRESS_FRAMES)]} {stage} · {secs // 60}分{secs % 60:02d}秒"
        if slot.get("p_tool_n"):
            md += f"\n\n本轮已调用工具 {slot['p_tool_n']} 次"
        # 活动轨迹（11-25）：滚动展示最近几步工具调用/回复，agent 在干什么一目
        # 了然；只进状态卡不进聊天区，refresh 由 0.5s 刷帧节拍兜着（自带节流）
        # 11-27：条目带时刻（HH:MM）；已完成的工具结算耗时（✓3.2s/✗），进行中的
        # 工具每帧现算已运行秒数（⏱12s）——长命令一眼看出"还在跑"
        trail = _trail_render(slot, time.time(), lock=_progress_lock,
                              run_mark=PROGRESS_TRAIL_RUN)
        if trail:
            md += "\n\n" + "\n".join(t[:80] for t in trail)
        rn = slot.get("p_retry_n") or 0
        title = stage
        if rn:
            # API 重试中（11-14）：title 换重试态最醒目，正文补错误类别；恢复后自动回退
            title = f"⚠️ API 重试×{rn}"
            md += f"\n\n⚠️ 上游 API 报错（{_api_err_cn(slot.get('p_retry_err'))}），自动重试中 第 {rn} 次"
        # 卡片 header title 有长度限制（超长整卡被拒）：阶段标题独立截断
        if not _patch_progress(slot, (title[:23] + "…") if len(title) > 24 else title, md):
            # 失败退避（11-10：判死改退避）：断网/频控期拉开帧距、线程保持活着，
            # 通道恢复自动回到正常节拍继续转——卡片不再定格成"永远思考中"
            # 11-27 改指数：固定 4s 在持续失败期太激进（每 4s 撞一次），恢复瞬间
            # 又回 0.5s 高频立刻再撞——指数退避 min(4×2^n, 16) 拉开重试距离
            slot["p_fail_n"] = slot.get("p_fail_n", 0) + 1
            next_t += PROGRESS_BACKOFF * (2 ** min(slot["p_fail_n"] - 1, 2))
        else:
            slot["p_fail_n"] = 0


def _stop_progress(chat_id: str, slot: dict, title: str, md: str,
                   fallback: str = "") -> bool:
    """把状态卡定格成终态（✅ 完成 / ⚠️ 异常 / ⛔ 会话结束）。幂等。

    只置终态并唤醒刷帧线程，终帧由它单线程定格（见 _progress_loop）。
    返回 False = 无活动状态卡，调用方据此立即回退文本回执；返回 True 后
    定格若仍失败且给了 fallback，刷帧线程会文本补一句，信息不丢。
    """
    if not slot.get("p_stop"):
        return False
    if slot.get("p_thread") is None:
        return bool(slot.get("p_final_ok", False))   # 幂等：刷帧线程已退出
    slot["p_final"] = (title, md, fallback)
    alive = slot.get("p_thread") is not None
    slot["p_stop"].set()
    return alive
