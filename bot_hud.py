#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""会话监控 HUD（拆分自 bot.py，置顶常驻卡，11-12 用户批准）。

动机（用户原话）：模仿 Claude HUD 监控当前会话指标（context 占用/吞吐等），
显著劣化时提醒压缩上下文。展示位=聊天置顶 pin。指标全取自 stream-json 的
result 事件（reader 泵零改动）；阈值校准自存量会话 usage 分布（11-12）。

共享态（api/log/_chat_label/_lookup_session/发送与节流原语）在 bot.py，
经 bot.X 延迟访问（打桩语义双向兼容）。_hud/_hud_fail/_hud_hist 与锁、
HUD 落盘文件是本模块私有，bot.py re-export 同一对象（/hud on|off 命令、
_finish_turn 记账直接操作）。
"""
import json
import threading
import time
from datetime import datetime

from lark_oapi.api.im.v1 import (
    CreatePinRequest,
    CreatePinRequestBody,
    PatchMessageRequest,
    PatchMessageRequestBody,
)

from bot_paths import STATE_DIR
import bot

# ---------------- 会话监控 HUD（置顶常驻卡，11-12 用户批准） ----------------
# 动机（用户原话）：模仿 Claude HUD 监控当前会话指标（context 占用/吞吐等），
# 显著劣化时提醒压缩上下文。展示位=聊天置顶 pin（用户钦点：只放关键信息、
# 不遮盖文本、兼顾移动端）——pin 横条是折叠摘要，点开才见整卡，天然克制。
# 技术前提 11-12 实测全通：pin.create 现有 scope 直接可用、卡片 pin 后横条
# 正常渲染（卡片/纯文本都支持）、message.patch 持续刷新、delete_pin 的
# path=message_id 全链路统一。
# 指标全取自 stream-json 的 result 事件（一把拿，reader 泵零改动；11-12 实测
# 字段）：首响=ttft_stream_ms（API 口径首 token，不含进程冷启动）、吞吐=
# output_tokens/duration_api_ms、context=输入+缓存读+缓存写+输出（上限从
# modelUsage.contextWindow 现拿不硬编码）、缓存命中=cache_read/总输入。
# 注意 usage.speed 不是速度——实测值是服务档位字符串 'standard'，勿用。
# 阈值校准自存量 64 会话 usage 分布（11-12 扫描：命中 p50=99%、ctx p95=160k）。
# 判定双保险：相对基线（本会话非冷启动回合中位数，ttft>1.5× 或吞吐<0.6×
# 转 黄）抓劣化 + 绝对底线（ttft>8s / 吞吐<10 / ctx>0.8 window 红）防
# "开局就慢基线也慢"；新起进程首回合冷启动巨慢（实测 haiku 首回合 ttft 20s）
# 不进基线。更新节奏=回合级（_finish_turn 一次），不碰 230020 频控红线。
HUD_FILE = STATE_DIR / "hud.json"
HUD_HIST_FILE = STATE_DIR / "hud_hist.json"   # 指标历史（跨重启——持续记录+展示层模型，11-13 用户定调）
_hud_lock = threading.Lock()
_hud: dict = {}          # chat_id -> 卡片 message_id（/hud on 的生命周期，重启后接上原卡继续 patch）
_hud_fail: dict = {}     # chat_id -> 连续刷新失败计数（≥2 判卡被删，自动重建恢复置顶）
_hud_hist: dict = {}     # sid -> [回合指标 dict]（最新在后，每回合写盘跨重启接基线）
_HUD_HIST_KEEP = 24      # 每会话保留回合数（基线最多前 20 + 当前 + 裕量）
_HUD_BASE_MIN = 5        # 基线最少非冷启动样本（不足显示"采集中"，只做绝对判定）
if HUD_FILE.exists():
    try:
        _hud = json.loads(HUD_FILE.read_text("utf-8"))
    except Exception:
        _hud = {}
if HUD_HIST_FILE.exists():
    try:
        loaded = json.loads(HUD_HIST_FILE.read_text("utf-8"))
        if isinstance(loaded, dict):
            _hud_hist = {k: v[-_HUD_HIST_KEEP:] for k, v in loaded.items()
                         if isinstance(v, list)}
    except Exception:
        _hud_hist = {}


def _hud_hist_save() -> None:
    """指标历史落盘（回合级频率+几 KB 体量，锁内直写可忽略）。"""
    try:
        HUD_HIST_FILE.write_text(json.dumps(_hud_hist, ensure_ascii=False), "utf-8")
    except OSError:
        pass


def _hud_save() -> None:
    try:
        HUD_FILE.write_text(json.dumps(_hud, ensure_ascii=False), "utf-8")
    except OSError:
        pass


def _hud_metrics_from_result(result: dict, slot: dict) -> dict:
    """从 result 事件抽本回合指标（字段缺失容错为 None，展示端打 '—'）。"""
    # 上下文取数源（11-23 定谳）：result.usage 是整回合所有 API 调用的**累计值**
    # ——长回合 100+ 次调用 × 每次 ~80 万 cache_read，HUD 曾记出 7991%/7900 万的
    # 荒谬值（2e0557f8 11-23 18:58 实证；同日最后一条 assistant usage 同回合只有
    # in=410+cr=803,072 的健康值=真实上下文）。回合末上下文的正确数据源是
    # reader 记录的最后一个 assistant 响应 usage（slot["last_usage"]，写入新消息
    # 时清零）；没有时才退回 result.usage（单调用回合两者相同，多调用回合退回值
    # 会偏大——聊胜于无）。
    u = (slot.get("last_usage") if isinstance(slot.get("last_usage"), dict) else None) \
        or result.get("usage") or {}
    inp = u.get("input_tokens") or 0
    cr = u.get("cache_read_input_tokens") or 0
    cc = u.get("cache_creation_input_tokens") or 0
    ot = u.get("output_tokens") or 0
    # 网关 usage 双计防御（11-19 实测）：自定义网关（GLM）在缓存激活的回合会把
    # 同一批 token 同时塞进 input_tokens 和 cache_read_input_tokens（两个几乎等量
    # 并存，官方口径二者互斥——命中记 cache_read、未命中记 input）。实测 8d25974e
    # 会话 11-16 08:43:17 单条 in=525,219 + cr=522,496，ctx 直接虚到 105 万（真实
    # ~52.5 万），HUD 显示 Context 450% 就是这个造成的。检测特征：两字段都 >0 且
    # 较小值/较大值 > 0.6（正常回合一个为 0 或只占零头）。命中时总量取 max 而非求和。
    total_in = inp + cr + cc
    if inp and cr and min(inp, cr) / max(inp, cr) > 0.6:
        total_in = max(inp, cr) + cc
        cr = min(inp, cr)   # 命中率分子仍用较小值口径（真实命中部分）
    d_api = (result.get("duration_api_ms") or 0) / 1000
    ttft = (result.get("ttft_stream_ms") or 0) / 1000
    win = 0
    for v in (result.get("modelUsage") or {}).values():
        try:
            win = max(win, int(v.get("contextWindow") or 0))
        except (TypeError, ValueError):
            pass
    win = win or 200000
    # 物理上限钳制（兜底）：真实上下文不可能超过窗口（输入超窗直接被 API 拒绝）。
    # 双计/累计两种污染形态修掉后仍超窗（网关对 last_usage 也撒谎的极端情况），
    # 钳到窗口值——显示 100% 满窗，至少不再出现 7991% 这种荒谬读数。
    if total_in > win:
        total_in = win
    return {"ts": time.time(), "cold": not slot.get("hud_seen"),
            "ttft": ttft or None,
            "tok": (ot / d_api) if (ot and d_api) else None,
            "ctx": total_in + ot, "win": win,
            "hit": (cr / total_in) if total_in else None}


def _hud_base(hist: list) -> dict:
    """基线=剔除最近 3 回合后的非冷启动样本中位数（抗单回合抖动；最多前 20）。
    样本不足返回 {}（相对判定自动关闭，只剩绝对底线）。"""
    samples = [h for h in hist[:-3] if not h.get("cold")][-20:]
    if len(samples) < _HUD_BASE_MIN:
        return {}

    def _med(key: str):
        vals = sorted(h[key] for h in samples if h.get(key) is not None)
        return vals[len(vals) // 2] if vals else None

    return {"ttft": _med("ttft"), "tok": _med("tok")}


def _hud_level(cur: dict, base: dict):
    """健康色（header 模板色）+ 告警行文案。返回 (level, [行])。"""
    warns: list = []
    red = yellow = False
    ratio = (cur.get("ctx") or 0) / (cur.get("win") or 200000)
    if ratio >= 0.8:
        warns.append("上下文接近上限 → 建议 /compact 或 /new")
        red = True
    elif ratio >= 0.6:
        warns.append("上下文偏大 → 建议 /compact")
        yellow = True
    ttft, tok = cur.get("ttft"), cur.get("tok")
    if ttft and ttft > 8:
        warns.append(f"首响应过慢（{ttft:.0f}s）")
        red = True
    if tok is not None and tok < 10:
        warns.append(f"生成速度过低（{tok:.0f} tok/s）")
        red = True
    if base:
        # 相对劣化：区分类型（首响慢+吞吐正常=上下文冷读特征→compact 有用；
        # 吞吐也掉=网络/负载→压缩无用，别乱建议）
        if ttft and base.get("ttft") and ttft > base["ttft"] * 1.5:
            warns.append(f"首响比基线慢（{ttft:.1f}s vs {base['ttft']:.1f}s）→ "
                         "上下文过大特征，建议 /compact")
            yellow = True
        if tok and base.get("tok") and tok < base["tok"] * 0.6:
            warns.append(f"吞吐比基线低（{tok:.0f} vs {base['tok']:.0f} tok/s）→ "
                         "网络/负载问题，压缩无帮助")
            yellow = True
    return ("red" if red else "yellow" if yellow else "green"), warns


def _hud_card(chat_id: str, sid: str) -> dict:
    """HUD 卡构造：单列 markdown 四行内（移动端窄屏友好——多列组件窄屏会
    堆叠变长，刻意全单列）。空会话给空态卡，开了 HUD 就有形。"""
    label = bot._chat_label(chat_id) or (sid[:8] if sid else "未绑定")
    with _hud_lock:
        hist = list(_hud_hist.get(sid) or [])
    if not hist:
        md = ("*本会话还没有回合数据（从未跑过任务）。指标在后台持续记录，"
              "下个回合起生效。*\n"
              "*前 5 个正常回合后启用劣化判定 · /hud off 关闭*")
        return {"schema": "2.0",
                "header": {"title": {"tag": "plain_text",
                                     "content": f"🩺 会话监控 · {label}"},
                           "template": "blue"},
                "body": {"elements": [{"tag": "markdown", "content": md}]}}
    cur = hist[-1]
    base = _hud_base(hist)
    level, warns = _hud_level(cur, base)
    lines = [f"**Context {cur['ctx'] / cur['win']:.0%}** · "
             f"{cur['ctx'] / 1000:.0f}k / {cur['win'] // 1000}k"]
    if cur.get("hit") is not None:
        lines[0] += f" · 缓存 {cur['hit']:.0%}"

    def _v(cur_v, base_v, fmt):
        s = fmt(cur_v) if cur_v is not None else "—"
        return s + (f"（基线 {fmt(base_v)}）" if base_v else "")

    lines.append(f"首响 {_v(cur.get('ttft'), base.get('ttft'), lambda x: f'{x:.1f}s')}"
                 f" · 吞吐 {_v(cur.get('tok'), base.get('tok'), lambda x: f'{x:.0f} tok/s')}")
    if not base:
        lines.append("基线采集中（前 5 个正常回合后启用劣化判定）")
    for w in warns:
        lines.append(f"⚠️ {w}")
    ts = datetime.fromtimestamp(cur["ts"]).strftime("%m-%d %H:%M")
    lines.append(f"*{ts} 更新 · /hud off 关闭*")
    return {"schema": "2.0",
            "header": {"title": {"tag": "plain_text",
                                 "content": f"🩺 会话监控 · {label}"},
                       "template": level},
            "body": {"elements": [{"tag": "markdown", "content": "\n".join(lines)}]}}


def _hud_rebuild(chat_id: str) -> None:
    """/hud on 与自动重建共用：发卡 → pin → 记 message_id 持久化。全链路静默。"""
    try:
        sid = bot._lookup_session(chat_id) or ""
        mid = bot._send_card(chat_id, _hud_card(chat_id, sid))
        if not mid:
            return
        try:
            bot.api.im.v1.pin.create(
                CreatePinRequest.builder().request_body(
                    CreatePinRequestBody.builder().message_id(mid).build()).build())
        except Exception as e:
            bot.log(f"[HUD置顶失败] {e!r}（卡片仍发在聊天区）")
        with _hud_lock:
            _hud[chat_id] = mid
            _hud_fail[chat_id] = 0
            _hud_save()
    except Exception as e:
        bot.log(f"[HUD重建异常] {e!r}")


def _hud_patch(chat_id: str) -> None:
    """刷新 HUD 卡（每回合一次的频率，远离频控红线）。失败状态翻转制 log：
    连续 2 次失败判卡被删，自动重建恢复置顶。
    230429（app 级频控，11-27 定谳）不计入：卡还在，计数清零等下回合重试——
    重建的新卡照样撞频控还丢置顶。"""
    with _hud_lock:
        mid = _hud.get(chat_id)
    if not mid:
        return
    bot._patch_gate()
    try:
        sid = bot._lookup_session(chat_id) or ""
        req = PatchMessageRequest.builder() \
            .message_id(mid) \
            .request_body(PatchMessageRequestBody.builder()
                           .content(json.dumps(_hud_card(chat_id, sid),
                                              ensure_ascii=False))
                           .build()) \
            .build()
        resp = bot.api.im.v1.message.patch(req)
        if resp.success():
            if _hud_fail.get(chat_id):
                bot.log("[HUD] 已自动续上（刷新恢复）")
            _hud_fail[chat_id] = 0
        elif resp.code == 230429:
            _hud_fail[chat_id] = 0   # 频控：卡健在，不积累失败计数
        else:
            n = _hud_fail.get(chat_id, 0) + 1
            _hud_fail[chat_id] = n
            bot.log(f"[HUD刷新失败] 第 {n} 次 code={resp.code} msg={resp.msg}")
            if n >= 2:
                _hud_rebuild(chat_id)
    except Exception as e:
        bot.log(f"[HUD刷新异常] {e!r}")


def _hud_record(chat_id: str, slot: dict, result: dict) -> None:
    """回合收尾记录指标并触发 HUD 刷新（异步 patch 不阻塞回执）。
    首个 result 后置 hud_seen：此后回合为"热"样本进基线。"""
    try:
        m = _hud_metrics_from_result(result, slot)
        slot["hud_seen"] = True
        sid = slot.get("sid") or chat_id
        with _hud_lock:
            hist = _hud_hist.setdefault(sid, [])
            hist.append(m)
            del hist[:-_HUD_HIST_KEEP]
            _hud_hist_save()   # 跨重启接基线（11-13 用户定调：持续记录+展示层）
        if chat_id in _hud:
            threading.Thread(target=_hud_patch, args=(chat_id,),
                             daemon=True).start()
    except Exception as e:
        bot.log(f"[HUD记录异常] {e!r}")
