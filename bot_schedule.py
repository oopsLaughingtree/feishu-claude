#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""定时探索任务（拆分自 bot.py，11-20 用户批准）。

场景：每日例行探索（如 AI 前沿日报）——专用群绑定专用会话，调度到点把注册时
存好的固定 prompt 注入该会话。会话不需保活：run_task 按需 --resume 拉起。
_NO_CHANGE 静默协议（变了才汇报）由 bot._session_reader/_finish_turn 在
转发层抑制——协议常量定义在本模块（调度器是协议所有者），bot.py re-export。

共享态（run_task/_quiet/_chat_label/send_text/log）在 bot.py，经 bot.X
延迟访问（打桩语义双向兼容）。调度表与锁是本模块私有。
"""
import json
import threading
import time
from datetime import datetime

from bot_paths import STATE_DIR
import bot

# ---------------- 定时探索任务（11-20 用户批准：探索会话定时注入指令） ----------------
# 场景：每日例行探索（如 AI 前沿日报）——专用群绑定专用会话，调度到点把注册时
# 存好的固定 prompt 注入该会话。会话不需保活：run_task 按需 --resume 拉起，
# 跑完闲置回收自动收，下次到点再拉。任务定义（prompt）存调度表稳定层，
# 追踪状态（昨天报过什么）由会话记忆承担 → prompt 写成可重复执行的模板
# （"对比你记忆中此前的报告，只报新增"），增量日报据此成立。
SCHEDULE_FILE = STATE_DIR / "schedules.json"
_SCHEDULE_LOCK = threading.Lock()
# kind="daily"：{"id","chat_id","hhmm","prompt","enabled","last_run","created"}
#   每天到点一次，last_run 记日期字符串，错过的在补跑窗口内补一次
# kind="every"：+{"interval_min"}，last_run_ts 记上次触发时间戳。间隔监控形态：
#   到期即触发（错过的不积欠——bot 恢复后第一拍跑一次，然后按节拍继续）。
#   注入时带 [NO-CHANGE] 静默协议（变了才汇报，见 _schedule_tick）。
_schedules: list = []
_SCHEDULE_CATCHUP = 12 * 3600   # 错过触发后的补跑窗口（秒）：bot 挂了半天内重启仍补跑一次
_NO_CHANGE = "[NO-CHANGE]"      # 监控回合无变化的静默标记（模型按协议回复，bot 抑制转发）


def _schedule_load() -> None:
    global _schedules
    try:
        d = json.loads(SCHEDULE_FILE.read_text("utf-8"))
        _schedules = d if isinstance(d, list) else []
    except (OSError, json.JSONDecodeError):
        _schedules = []


def _schedule_save() -> None:
    try:
        SCHEDULE_FILE.write_text(json.dumps(_schedules, ensure_ascii=False), "utf-8")
    except OSError:
        pass


def _schedule_due(row: dict, now: datetime) -> bool:
    """daily：今天到点未跑（补跑窗口内）；every：距上次触发已满间隔。"""
    if not row.get("enabled", True):
        return False
    if row.get("kind") == "every":
        interval = (row.get("interval_min") or 0) * 60
        if interval <= 0:
            return False
        last_ts = float(row.get("last_run_ts") or 0)
        return time.time() - last_ts >= interval   # 从未跑过（0）→ 立即触发首拍
    # daily（无 kind 字段的旧条目同样落到这里）
    try:
        h, m = (int(x) for x in str(row.get("hhmm") or "").split(":"))
        if not (0 <= h < 24 and 0 <= m < 60):
            return False
    except ValueError:
        return False
    fire = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if fire > now:
        return False
    if row.get("last_run") == now.strftime("%Y-%m-%d"):
        return False
    if (now - fire).total_seconds() > _SCHEDULE_CATCHUP:
        return False   # 错过太久（bot 挂了一整天），今天不补，等明天
    return True


def _schedule_tick() -> None:
    """单轮调度检查（线程循环逐次调用；先记运行时间后执行防异常重入）。"""
    now = datetime.now()
    with _SCHEDULE_LOCK:
        due = []
        for row in _schedules:
            if _schedule_due(row, now):
                if row.get("kind") == "every":
                    row["last_run_ts"] = time.time()
                else:
                    row["last_run"] = now.strftime("%Y-%m-%d")
                due.append(dict(row))
        if due:
            _schedule_save()
    for row in due:
        label = bot._chat_label(row["chat_id"]) or (row["chat_id"] or "?")[-6:]
        if row.get("kind") == "every":
            period = f"每 {row['interval_min']} 分钟"
            bot.log(f"[定时触发] {label} {period}「{row['prompt'][:40]}…」")
            # 静默协议（变了才汇报）：无变化时模型只回 [NO-CHANGE]，bot 在转发层
            # 抑制（不发流式卡收尾/不发文本），聊天区零痕迹。协议是结构化出口
            # 而非自然语言期望——模型对「不用说话」的理解天然不稳，对「回这个
            # 固定标记」的遵循度接近 100%（实测任务卡片场景同类协议）。
            head = (f"[定时监控例行触发（{period}）——本指令由飞书机器人的外部调度器"
                    f"按间隔自动注入，你不需要也不应该使用 CronCreate/ScheduleWakeup "
                    f"等工具给自己创建任何定时任务。检查完毕后：**如果状态与你上次"
                    f"检查时相比没有变化，请只回复一行 {_NO_CHANGE}（不要有任何其他"
                    f"文字）**，系统会静默处理不打扰用户；有变化则正常详细汇报。]\n\n")
        else:
            period = row["hhmm"]
            bot.log(f"[定时触发] {label} {period}「{row['prompt'][:40]}…」")
            # 上下文包裹（11-23 实证教训：prompt 里的「每天」会被模型理解成自己
            # 该建定时器——探索会话实测模型自调 CronCreate 建了每日 00:07 的
            # durable 任务，与 bot 调度重复且会污染同项目其他会话）。明说外部
            # 调度器的存在。
            head = (f"[定时任务例行触发（{period}）——本指令由飞书机器人的外部调度器"
                    f"每天自动注入，你不需要也不应该使用 CronCreate/ScheduleWakeup "
                    f"等工具给自己创建任何定时任务，明天到点外部调度器会再次注入本"
                    f"指令。直接执行即可。]\n\n")
        if row["chat_id"] not in bot._quiet:
            bot.send_text(row["chat_id"], f"⏰ 定时任务触发（{period}），开始执行…")
        bot.run_task(row["chat_id"], head + row["prompt"])


def _schedule_loop() -> None:
    while True:
        try:
            _schedule_tick()
        except Exception as e:
            bot.log(f"[调度线程异常] {e!r}")
        time.sleep(30)


def _schedule_cmd(chat_id: str, arg: str) -> None:
    """/schedule 命令入口（独立函数便于单测打桩）。
    注册：daily 08:30 <prompt> / every 30m <prompt>；管理：list / del <id> / off|on <id>。"""
    parts2 = arg.split(None, 2)
    sub = parts2[0].lower() if parts2 else ""
    if sub == "every":
        # 间隔监控（11-24 用户定调「盯状态变化，变了才汇报」）：注入带静默协议，
        # 无变化回合模型只回 [NO-CHANGE]，bot 抑制转发。建议配专用群 + /quiet。
        if len(parts2) < 3:
            bot.send_text(chat_id, "用法：/schedule every 30m <监控指令>\n\n"
                               "每 N 分钟注入一次（支持如 10m/30m/1h）。注入时自带"
                               "静默协议：状态无变化时模型只回 [NO-CHANGE]，bot "
                               "静默处理不发消息——聊天区只在有变化时出现汇报。\n"
                               "建议：专用群承载 + /quiet 开静默（状态卡转圈定格"
                               "就是「轮询还活着」的心跳信号）。\n"
                               "注意：任务一轮没跑完下一拍会排队（模型在工具间隙"
                               "读到），间隔别设得比任务耗时短太多。")
            return
        unit_str, prompt = parts2[1].lower(), parts2[2].strip()
        try:
            if unit_str.endswith("h"):
                interval_min = int(unit_str[:-1]) * 60
            elif unit_str.endswith("m"):
                interval_min = int(unit_str[:-1])
            else:
                raise ValueError
            if not (1 <= interval_min <= 24 * 60):
                raise ValueError
        except ValueError:
            bot.send_text(chat_id, f"❌ 间隔格式不对：{parts2[1]}（应为 Nm 或 Nh，如 30m、2h）")
            return
        if not prompt:
            bot.send_text(chat_id, "❌ 缺少监控指令（prompt 不能为空）。")
            return
        with _SCHEDULE_LOCK:
            sid = max((int(r.get("id") or 0) for r in _schedules), default=0) + 1
            row = {"id": sid, "chat_id": chat_id, "kind": "every",
                   "interval_min": interval_min, "prompt": prompt,
                   "enabled": True, "last_run_ts": 0, "created": time.time()}
            _schedules.append(row)
            _schedule_save()
        disp = f"{interval_min} 分钟" if interval_min < 60 else f"{interval_min // 60} 小时"
        bot.send_text(chat_id, f"⏰ 监控任务 #{sid} 已注册：每 {disp}\n"
                           f"「{prompt[:60]}{'…' if len(prompt) > 60 else ''}」\n"
                           "· 无变化 → 模型只回 [NO-CHANGE]，bot 静默处理不发消息\n"
                           "· 有变化 → 正常详细汇报\n"
                           "· 建议本群 /quiet（状态卡定格✅=轮询存活心跳）\n"
                           "· /schedule list 查看 · /schedule off " + str(sid) + " 暂停 · /schedule del " + str(sid) + " 删除")
    elif sub in ("daily", "add"):
        if len(parts2) < 3 or ":" not in parts2[1]:
            bot.send_text(chat_id, "用法：/schedule daily 08:30 <探索指令>\n\n"
                               "到点后每天把这段指令注入本聊天绑定的会话（--resume 跨次"
                               "续接，会话记得此前跑过什么）。建议把指令写成可重复执行"
                               "的模板，如「搜索过去24小时 AI 领域前沿动态，整理成不超过"
                               "10 条的日报，对比你记忆中此前的报告只报新增」。")
            return
        hhmm, prompt = parts2[1], parts2[2].strip()
        try:
            h, m = (int(x) for x in hhmm.split(":"))
            if not (0 <= h < 24 and 0 <= m < 60):
                raise ValueError
        except ValueError:
            bot.send_text(chat_id, f"❌ 时间格式不对：{hhmm}（应为 HH:MM，如 08:30）")
            return
        if not prompt:
            bot.send_text(chat_id, "❌ 缺少探索指令（prompt 不能为空）。")
            return
        with _SCHEDULE_LOCK:
            sid = max((int(r.get("id") or 0) for r in _schedules), default=0) + 1
            row = {"id": sid, "chat_id": chat_id, "hhmm": f"{h:02d}:{m:02d}",
                   "prompt": prompt, "enabled": True, "last_run": "",
                   "created": time.time()}
            _schedules.append(row)
            _schedule_save()
        bot.send_text(chat_id, f"⏰ 定时任务 #{sid} 已注册：每天 {hhmm}\n"
                           f"「{prompt[:60]}{'…' if len(prompt) > 60 else ''}」\n"
                           "· 注入本聊天绑定的会话（到点自动 --resume 拉起，跑完自动回收）\n"
                           "· /schedule list 查看 · /schedule off " + str(sid) + " 暂停 · /schedule del " + str(sid) + " 删除")
    elif sub in ("list", ""):
        with _SCHEDULE_LOCK:
            rows = list(_schedules)
        if not rows:
            bot.send_text(chat_id, "还没有定时任务。注册：/schedule daily 08:30 <探索指令>"
                               " 或 /schedule every 30m <监控指令>（变了才汇报）")
            return
        lines = []
        for r in rows:
            mark = "✅" if r.get("enabled", True) else "⏸"
            here = "（本聊天）" if r["chat_id"] == chat_id else ""
            label = (bot._chat_label(r["chat_id"]) or (r["chat_id"] or "?")[-6:]) + here
            pv = r["prompt"][:36] + ("…" if len(r["prompt"]) > 36 else "")
            if r.get("kind") == "every":
                iv = r.get("interval_min") or 0
                period = f"{iv} 分钟" if iv < 60 else f"{iv // 60} 小时"
                ts = float(r.get("last_run_ts") or 0)
                last = ("从未" if ts <= 0 else
                        datetime.fromtimestamp(ts).strftime("%m-%d %H:%M"))
                lines.append(f"{mark} #{r['id']} 每 {period} → {label}｜上次 {last}\n"
                             f"    {pv}")
            else:
                last = r.get("last_run") or "从未"
                lines.append(f"{mark} #{r['id']} 每天 {r['hhmm']} → {label}｜上次 {last}\n"
                             f"    {pv}")
        bot.send_text(chat_id, "⏰ 定时任务（共 %d 条）\n\n%s\n\n"
                           "管理：/schedule off|on|del <序号>" % (len(rows), "\n".join(lines)))
    elif sub in ("del", "rm"):
        try:
            tid = int(parts2[1])
        except (IndexError, ValueError):
            bot.send_text(chat_id, "用法：/schedule del <序号>")
            return
        with _SCHEDULE_LOCK:
            hit = next((r for r in _schedules if r.get("id") == tid), None)
            if hit:
                _schedules.remove(hit)
                _schedule_save()
        if hit:
            bot.send_text(chat_id, f"🗑 定时任务 #{tid} 已删除。")
        else:
            bot.send_text(chat_id, f"❌ 没有找到 #{tid}（/schedule list 查看序号）。")
    elif sub in ("off", "on"):
        try:
            tid = int(parts2[1])
        except (IndexError, ValueError):
            bot.send_text(chat_id, f"用法：/schedule {sub} <序号>")
            return
        with _SCHEDULE_LOCK:
            hit = next((r for r in _schedules if r.get("id") == tid), None)
            if hit:
                hit["enabled"] = (sub == "on")
                _schedule_save()
        if hit:
            if hit.get("kind") == "every":
                when = f"每 {hit['interval_min']} 分钟"
            else:
                when = f"每天 {hit['hhmm']}"
            bot.send_text(chat_id, f"{'▶️ 已恢复' if sub == 'on' else '⏸ 已暂停'} 定时任务 #{tid}"
                               f"（{when}）。")
        else:
            bot.send_text(chat_id, f"❌ 没有找到 #{tid}（/schedule list 查看序号）。")
    else:
        bot.send_text(chat_id, "用法：/schedule daily 08:30 <探索指令>  注册\n"
                           "　　　/schedule list  列表　/schedule off|on <序号>  暂停/恢复\n"
                           "　　　/schedule del <序号>  删除")
