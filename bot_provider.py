#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Provider 供应商切换（拆分自 bot.py，cc-switch 库）。

额度耗尽时飞书直接换 key：/provider 切全局（整块换 settings.json env +
同步 cc-switch 两处状态）；/provider local 绑定本聊天（绑定态本身是共享
状态，留在 bot.py：_chat_providers/_chat_provider/save_chat_providers——
_spawn_claude 注入子进程 env 时直接读）。模型清单/链路/网关降级查询、
空闲分身回收都在这里。

共享态（send_text/log/_running/kill_task/_chat_provider/_chat_providers/
_providers_guard/save_chat_providers/_chat_models/_models_lock/save_models）
在 bot.py，经 bot.X 延迟访问（打桩语义双向兼容）。
"""
import json
import sqlite3
import urllib.request
from pathlib import Path

import bot

# ---------------- Provider 供应商切换（cc-switch 库：额度耗尽时飞书直接换 key） ----------------
CCSWITCH_DIR = Path.home() / ".cc-switch"
CCSWITCH_DB = CCSWITCH_DIR / "cc-switch.db"
CCSWITCH_SETTINGS = CCSWITCH_DIR / "settings.json"
CLAUDE_SETTINGS = Path.home() / ".claude" / "settings.json"


def _ccswitch_running() -> bool:
    """cc-switch 桌面应用是否在跑（切换提示用：它启动后的内存状态不知道
    bot 改过的 is_current/settings.json，在它里面继续操作会基于旧状态错乱）。"""
    try:
        import psutil
        for p in psutil.process_iter(["name"]):
            if "cc-switch" in str(p.info.get("name") or "").lower():
                return True
    except Exception:
        pass
    return False


def _providers() -> list:
    """cc-switch 库里的 Claude 供应商 [{"id","name","base","key_tail","is_current","env"}]。
    env 为空 dict 表示官方 OAuth 等非 env 形态（bot 切不了，得走 cc-switch 界面）。"""
    try:
        db = sqlite3.connect(f"file:{CCSWITCH_DB.as_posix()}?mode=ro", uri=True)
        rows = db.execute(
            "select id,name,settings_config,is_current,sort_index from providers "
            "where app_type='claude' order by sort_index").fetchall()
        db.close()
    except Exception:
        return []
    out = []
    for pid, name, cfg, cur, _si in rows:
        try:
            d = json.loads(cfg)
        except Exception:
            d = {}
        if not isinstance(d, dict):
            d = {}
        env = d.get("env") or {}
        # 存档体检：cc-switch 本地代理（Live 接管）会把接管时刻的 settings.json
        # 现场整个回写进当前供应商存档——顶层混入 hooks/permissions 等 Claude
        # Code 运行配置，env 还被改写成 AUTH_TOKEN 形态、丢模型映射键
        # （11-04 实测 GLM 存档中招）。供应商存档管的是"连哪家 API"，这俩键
        # 绝不该出现，出现即判污染
        dirty = ("hooks" in d) or ("permissions" in d)
        key = str(env.get("ANTHROPIC_API_KEY") or env.get("ANTHROPIC_AUTH_TOKEN") or "")
        out.append({"id": pid, "name": (name or "?").strip(), "env": env,
                    "base": env.get("ANTHROPIC_BASE_URL") or "?",
                    "key_tail": key[-4:] if len(key) >= 8 else "?",
                    "is_current": bool(cur), "dirty": dirty})
    return out


def _provider_now() -> str:
    """settings.json 当前生效的供应商一行描述（key 只显尾号；db 里对不上时如实标注）。"""
    try:
        env = json.loads(CLAUDE_SETTINGS.read_text("utf-8")).get("env") or {}
    except Exception:
        return "未知（读不到 ~/.claude/settings.json）"
    key = str(env.get("ANTHROPIC_API_KEY") or "")
    base = str(env.get("ANTHROPIC_BASE_URL") or "?")
    tail = key[-4:] if len(key) >= 8 else "?"
    hit = next((p for p in _providers()
                if p["key_tail"] == tail and p["base"] == base), None)
    name = hit["name"] if hit else "(不在 cc-switch 库中)"
    return f"{name} · {base} · 模型 {env.get('ANTHROPIC_MODEL') or '?'} · key …{tail}"


def _session_model(sf: Path) -> str:
    """转录里最近一次实际使用的模型（尾部 assistant 条目的 model 字段）。"""
    try:
        with sf.open("rb") as fh:
            fh.seek(max(0, sf.stat().st_size - 262144))
            for line in reversed(fh.read().decode("utf-8", "replace").splitlines()):
                if '"model"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                m = (d.get("message") or {}).get("model")
                if m:
                    return m
    except OSError:
        pass
    return "?"


def _gateway_models(base: str, key: str) -> list:
    """网关 /v1/models 模型清单（5 秒超时；失败返回空，调用方降级提示）。"""
    if not base:
        return []
    req = urllib.request.Request(base.rstrip("/") + "/v1/models",
                                 headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        return [m.get("id") for m in (data.get("data") or []) if m.get("id")]
    except Exception:
        return []


def _current_endpoint(provider: dict | None = None) -> tuple:
    """生效中的 (base_url, key)——网关模型查询用。默认读 settings.json（全局当前
    供应商）；传入 provider（_providers() 里的一条）读它的存档 env（/provider
    local 绑定后网关降级查询要打本聊天生效的网关，不是全局的）。"""
    if provider is not None:
        env = provider.get("env") or {}
        return env.get("ANTHROPIC_BASE_URL") or "", str(env.get("ANTHROPIC_AUTH_TOKEN")
                                                         or env.get("ANTHROPIC_API_KEY") or "")
    try:
        env = json.loads(CLAUDE_SETTINGS.read_text("utf-8")).get("env") or {}
        return env.get("ANTHROPIC_BASE_URL") or "", str(env.get("ANTHROPIC_API_KEY") or "")
    except Exception:
        return "", ""


def _model_chain(provider: dict | None = None) -> list:
    """模型决定链：顶层 model（别名展开）→ env 默认，一层一条。默认读
    settings.json；传入 provider 读它的存档 env（本聊天绑定供应商时 /model reset
    的"全局链路"回执要显示实际生效的那家的链路）。"""
    if provider is not None:
        s = {"env": provider.get("env") or {}}
        env = s["env"]
    else:
        try:
            s = json.loads(CLAUDE_SETTINGS.read_text("utf-8"))
        except Exception:
            return []
        env = s.get("env") or {}
    out = []
    m = s.get("model")
    if m:
        if str(m).lower() in ("opus", "sonnet", "haiku"):
            real = env.get(f"ANTHROPIC_DEFAULT_{str(m).upper()}_MODEL") or "?"
            out.append(f'model="{m}" → 别名映射 {real}')
        else:
            out.append(f'model="{m}"（直接指定）')
    if env.get("ANTHROPIC_MODEL"):
        out.append(f"env 默认 {env['ANTHROPIC_MODEL']}")
    return out


def _configured_models(provider: dict | None = None) -> list:
    """已配置模型清单：默认读 settings.json env（= 全局当前供应商的模型配置）；
    传入 provider（_providers() 里的一条）则读它的存档 env——/provider local
    绑定后 /model 要列**本聊天生效供应商**的模型，而不是全局的（11-28 用户实测
    报障：绑了新供应商 /model 显示的还是旧 provider 的模型）。
    11-07 用户反馈：/model 拉网关 /v1/models 全量清单太长，只想看自己在
    cc-switch 里配的那几个。收集 env 的 ANTHROPIC_MODEL +
    ANTHROPIC_DEFAULT_{OPUS,SONNET,HAIKU,FABLE}_MODEL，去重保留顺序。
    返回 [{"name","tags"}]，tags=哪些位置引用它（默认/opus/sonnet/haiku/fable）。
    官方 OAuth 等无 env 模型键的形态返回空，调用方降级网关清单。"""
    if provider is not None:
        env = provider.get("env") or {}
    else:
        try:
            env = json.loads(CLAUDE_SETTINGS.read_text("utf-8")).get("env") or {}
        except Exception:
            return []
    order = [("默认", "ANTHROPIC_MODEL"),
             ("opus", "ANTHROPIC_DEFAULT_OPUS_MODEL"),
             ("sonnet", "ANTHROPIC_DEFAULT_SONNET_MODEL"),
             ("haiku", "ANTHROPIC_DEFAULT_HAIKU_MODEL"),
             ("fable", "ANTHROPIC_DEFAULT_FABLE_MODEL")]
    out = []
    for tag, k in order:
        v = str(env.get(k) or "").strip()
        if not v:
            continue
        for e in out:
            if e["name"] == v:
                e["tags"].append(tag)
                break
        else:
            out.append({"name": v, "tags": [tag]})
    return out


def _recycle_idle_children() -> tuple:
    """回收所有空闲分身（换 provider/模型后，新配置只对起新进程生效；
    空闲分身内存里揣着旧配置）。返回 (已回收数, 忙碌保留数)。"""
    idle = []
    busy = 0
    with bot._running_lock:
        for v in list(bot._running.values()):
            if v.get("in_turn"):
                busy += 1
            else:
                idle.append(v)
    for v in idle:
        v["reason"] = "recycle"
        if v.get("proc"):
            bot.kill_task(v["proc"])
    return len(idle), busy


def _switch_provider(chat_id: str, arg: str) -> None:
    """切换供应商：整块换 settings.json 的 env（其余配置不动）+ 同步 cc-switch 两处
    状态保持 GUI 一致；回收空闲分身（内存里揣着旧 key；绑定保留，下条消息自动
    --resume 起新进程用新 key）。正在跑回合的分身不硬杀，回执说明。"""
    provs = _providers()
    if not provs:
        bot.send_text(chat_id, "❌ 读不到 cc-switch 供应商库（~/.cc-switch/cc-switch.db）。")
        return
    a = arg.strip().lower()
    target = provs[int(a) - 1] if a.isdigit() and 1 <= int(a) <= len(provs) else None
    if target is None:
        cands = [p for p in provs if a and a in p["name"].lower()]
        if len(cands) == 1:
            target = cands[0]
    if target is None:
        bot.send_text(chat_id, "用法：/provider <序号|名称关键字>（不带参数列出全部供应商）。")
        return
    if not target["env"]:
        bot.send_text(chat_id, f"❌ {target['name']} 是官方 OAuth 等非 env 形态配置，"
                           "bot 切不了，请在 cc-switch 界面切换。")
        return
    # 存档污染拒切：切换是"整块拷存档 env 进 settings.json"，脏存档会把
    # AUTH_TOKEN 形态、缺模型映射键的 env 直接灌进运行环境
    if target.get("dirty"):
        bot.send_text(chat_id, f"❌ {target['name']} 的存档疑似被污染（顶层混入 hooks/permissions——"
                           "cc-switch 本地代理 Live 接管时会把 settings.json 现场整个回写进存档），"
                           "拒切以防弄坏 settings.json。请先在 cc-switch 界面清理该供应商配置"
                           "（只留 env），或让桌面助手从 ~/.cc-switch/backups 的每日备份恢复存档。")
        return
    try:
        settings = json.loads(CLAUDE_SETTINGS.read_text("utf-8"))
    except Exception:
        bot.send_text(chat_id, "❌ 读不到 ~/.claude/settings.json，未做任何改动。")
        return
    old_env = settings.get("env") or {}
    if target["base"] == old_env.get("ANTHROPIC_BASE_URL") and \
            target["key_tail"] == str(old_env.get("ANTHROPIC_API_KEY") or "")[-4:]:
        bot.send_text(chat_id, f"✅ {target['name']} 已经是当前供应商，无需切换。")
        return
    # 1) ~/.claude/settings.json：整块换 env（hooks/permissions 等其余配置不动）
    bot.log(f"[Provider 切换] {old_env.get('ANTHROPIC_BASE_URL')} → {target['base']}")
    settings["env"] = dict(target["env"])
    CLAUDE_SETTINGS.write_text(json.dumps(settings, ensure_ascii=False, indent=2), "utf-8")
    # 2) cc-switch 两处状态（GUI 显示一致；SQLite 短事务，与界面并发安全）
    try:
        db = sqlite3.connect(f"file:{CCSWITCH_DB.as_posix()}", uri=True)
        db.execute("update providers set is_current=0 where app_type='claude'")
        db.execute("update providers set is_current=1 where id=?", (target["id"],))
        db.commit()
        db.close()
        cs = json.loads(CCSWITCH_SETTINGS.read_text("utf-8"))
        cs["currentProviderClaude"] = target["id"]
        CCSWITCH_SETTINGS.write_text(json.dumps(cs, ensure_ascii=False, indent=2), "utf-8")
    except Exception as e:
        bot.log(f"[Provider 状态同步失败，settings.json 已切换] {e!r}")
    # 3) 清聊天级模型（模型名跨网关不通用）+ 回收空闲分身（揣着旧 key）
    with bot._models_lock:
        cleared = len(bot._chat_models)
        bot._chat_models.clear()
    bot.save_models()
    idle, busy = _recycle_idle_children()
    tips = [f"🔄 供应商已切换：{target['name']}（{target['base']}）",
            "· 新起进程立即用新 key；终端里的活会话需重启 resume 才换"]
    if cleared:
        tips.append(f"· 已清除 {cleared} 个聊天的模型设置（模型名跨网关不通用，/model 重选）")
    if idle:
        tips.append(f"· 已回收空闲分身 {idle} 个（绑定保留，发消息自动续接）")
    if busy:
        tips.append(f"· ⚠️ {busy} 个分身正在跑回合，这轮跑完仍是旧 key")
    if _ccswitch_running():
        tips.append("· ⚠️ cc-switch 正在运行：它不知道这次切换（内存里还是旧状态），"
                    "先别在里面做切换/开本地代理（Live 接管会把现场回写进存档），要动先重启它")
    bot.send_text(chat_id, "\n".join(tips))


def _resolve_provider_arg(arg: str, provs: list) -> tuple:
    """供应商定位（序号 1-based / 名称唯一关键字）：返回 (target, 错误文案)。"""
    a = arg.strip().lower()
    if a.isdigit() and 1 <= int(a) <= len(provs):
        return provs[int(a) - 1], ""
    if a:
        cands = [p for p in provs if a in p["name"].lower()]
        if len(cands) == 1:
            return cands[0], ""
    return None, ("定位不到供应商：" + arg +
                  "（用序号或完整名称关键字；/provider 看列表）")


def _local_provider_cmd(chat_id: str, arg: str, provs: list) -> None:
    """会话级供应商绑定（/provider local …）：只影响本聊天的分身。

    绑定存名字（cc-switch 库里实时解析——你在 cc-switch 改了该供应商的
    key/base，绑定自动跟着走）；spawn 时 env 盖进子进程环境变量，全局
    settings.json 和 cc-switch 状态完全不动，其他聊天不受影响。
    """
    a = arg.strip()
    if not a:
        # 查看：本聊天绑定状态 + 已绑定聊天的全局清单
        cp = bot._chat_provider(chat_id)
        bound = bot._chat_providers.get(chat_id)
        lines = ["🔑 本聊天的供应商绑定"]
        if cp.get("env") and not cp.get("dirty"):
            lines.append(f"· 已绑定：{cp['name']} · {cp['base']} · key …{cp['key_tail']}")
        elif bound:
            lines.append(f"· ⚠️ 绑定的「{bound}」已失效（cc-switch 里删了或存档被污染），"
                         "当前回退跟随全局。可重新绑定或 reset 清掉死绑定。")
        else:
            lines.append("· 未绑定，跟随全局")
        if cp.get("dirty"):
            lines.append(f"· ⚠️ 当前绑定「{bound}」的存档被污染（hooks/permissions 混入），"
                         "分身实际回退全局。先在 cc-switch 清理该供应商再绑定。")
        if provs:
            lines.append("")
            lines.append("可选供应商：")
            for i, p in enumerate(provs, 1):
                mark = " ← 本聊天" if bound == p["name"] else ""
                warn = " ⚠️污染" if p.get("dirty") else ""
                noenv = "（OAuth 形态不可绑）" if not p["env"] else ""
                lines.append(f"{i}. {p['name']} · {p['base']} · key …{p['key_tail']}{warn}{noenv}{mark}")
        lines += ["", "绑定：/provider local <序号|名称>  ·  解绑：/provider local reset"]
        bot.send_text(chat_id, "\n".join(lines))
        return
    if a.lower() in ("reset", "off", "clear"):
        with bot._providers_guard:
            old = bot._chat_providers.pop(chat_id, None)
        bot.save_chat_providers()
        if not old:
            bot.send_text(chat_id, "本聊天没有供应商绑定（本来就在跟随全局）。")
            return
        idle, busy = _recycle_idle_children()
        tips = [f"↩️ 本聊天供应商已解绑：{old} → 跟随全局（{_provider_now()}）"]
        if idle:
            tips.append(f"· 已回收空闲分身 {idle} 个（绑定保留，发消息自动续接）")
        if busy:
            tips.append(f"· ⚠️ {busy} 个分身正在跑回合，这轮跑完仍是旧供应商")
        bot.send_text(chat_id, "\n".join(tips))
        return
    target, err = _resolve_provider_arg(a, provs)
    if err:
        bot.send_text(chat_id, "❌ " + err)
        return
    if not target["env"]:
        bot.send_text(chat_id, f"❌ {target['name']} 是官方 OAuth 等非 env 形态，"
                           "bot 掌握不了它的凭据，绑不了（请在 cc-switch 界面处理）。")
        return
    if target.get("dirty"):
        bot.send_text(chat_id, f"❌ {target['name']} 的存档疑似被污染（顶层混入 hooks/permissions），"
                           "拒绑以防弄坏分身环境。请先在 cc-switch 界面清理该供应商配置（只留 env）。")
        return
    with bot._providers_guard:
        old = bot._chat_providers.get(chat_id)
        bot._chat_providers[chat_id] = target["name"]
    bot.save_chat_providers()
    idle, busy = _recycle_idle_children()
    tips = [f"✅ 本聊天已绑定供应商：{target['name']}（{target['base']} · key …{target['key_tail']}）",
            "· 只影响本聊天的分身（env 注入子进程，全局不动）；新起进程生效"]
    if old and old != target["name"]:
        tips.append(f"· 已替换原绑定 {old}")
    if idle:
        tips.append(f"· 已回收空闲分身 {idle} 个（发消息自动续接，即用新供应商）")
    if busy:
        tips.append(f"· ⚠️ {busy} 个分身正在跑回合，这轮跑完仍是旧供应商")
    bot.send_text(chat_id, "\n".join(tips))
