#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书任务跟踪 MCP 服务器（被 claude 作为 stdio MCP 子进程拉起，所有权限模式挂载）。

给飞书会话的 agent 三个结构化工具，长任务过程跟踪用（11-24 用户批准的场景 1）：
  create_task   开工时建任务（自动挂「Claude 任务」清单、指派用户、标题带会话标签）
  update_task   阶段性进展追加到任务描述（时间线）；不传 guid 默认本会话最近未完成任务
  complete_task 收尾置完成 + 结论写进描述

设计要点（见 bot.py 的 _spawn_claude 注释与本文件工具描述）：
- 独立 server 不绑权限钩子——bypassPermissions 模式同样可用（perm_mcp 只在
  非 bypass 模式挂载，任务工具不能跟着它走）
- 直接调飞书 Task API（tenant token，.env 凭据），不经 bot 进程——bot 重启不影响
- 登记表 data/agent_tasks/<chat_id>.json：本会话任务清单（guid/标题/链接/状态），
  按 chat 分文件避免多会话并发写冲突；原子写（tmp+replace）
- 聊天区只在「创建」「完成」两个低频节点发轻提示，进展更新不刷屏——总览靠
  飞书任务中心的「Claude 任务」清单，聊天区保持任务无关

环境变量（bot.py 拉起 claude 时注入）：
  FEISHU_CHAT_ID    发起任务的飞书聊天（登记表 key + 提示消息路由）
  FEISHU_CHAT_LABEL 聊天显示名（任务标题前缀，如 [msagent·8095050d]）
"""
import json
import re
import os
import sys
import time
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
TASKLIST_GUID = "ddb3c360-fc8d-4fee-891e-17eadf62e445"   # 「Claude 任务」清单（11-20 建立实测）
REG_DIR = BASE_DIR / "data" / "agent_tasks"
# 进展防超限（12-07）：飞书任务 description 硬限 **3000 字符 / 10000 字节**
# （探针实测错误码 1470400）。用户的定调：进展时间线**完整保留不清退**——快到
# 上限时自动"收卷"：旧任务置完成并标注续接去向，新开一卷续上（双向标注）。
PROGRESS_MAX = 200   # 单条进展上限（字）：超限截断并标注，引导模型自我修正
DESC_SOFT_LIMIT = 2400   # 描述软上限（触发收卷；距硬限 3000 留一条长进展的余量）


def _clip_progress(text: str) -> str:
    """单条进展/结论截断（超限标注，提示模型下次精简）。"""
    if len(text) <= PROGRESS_MAX:
        return text
    return text[:PROGRESS_MAX].rstrip() + "…（已截断——进展请控制在一两句话，细节留在对话里）"


def _vol_base(summary: str) -> tuple:
    """纯逻辑（可单测）：卷标题 → (base, 卷号)。「xx（续 3）」→ ("xx", 3)；
    无后缀 → (原标题, 1)。续卷再续卷时只认最右一层（「xx（续 2）（续 3）」
    不会出现——_rollover_task 用本函数剥 base 后再起卷号）。"""
    m = summary.rsplit("（续 ", 1)
    if len(m) == 2 and m[0] and m[1].rstrip("）").isdigit() and m[1].rstrip("）"):
        return m[0], int(m[1].rstrip("）"))
    return summary, 1


def _vol_title(base: str, vol: int) -> str:
    """卷标题：第 1 卷不带后缀；续卷带「（续 N）」。"""
    return base if vol <= 1 else f"{base}（续 {vol}）"


def _same_volume_count(chat_id: str, base: str) -> int:
    """登记表里同 base 的历史卷数（卷号兜底用）。标题匹配剥「[群名] 」前缀与
    「（续 N）」后缀——两代标题形态（12-09 前的带前缀卷标题）都能对上。"""
    n = 0
    for r in _reg_load(chat_id):
        if r.get("volume_of") == base:
            n += 1
            continue
        s = (r.get("summary") or "")
        s = re.sub(r"^\[[^\]]+\]\s*", "", s).rstrip("（续 0123456789）")
        if s == base:
            n += 1
    return n


def _rollover_task(old_guid: str, summary: str, full_entry: str, chat_id: str = "") -> str:
    """收卷：旧任务置完成+标注续接去向 → 开新卷（描述首行标注接续来源，
    本条进展直接写进新卷）→ 登记表换代。返回新卷 guid。
    用户定调（12-07）：进展时间线完整保留不清退——写满就开新卷续接，
    原任务关掉（completed），双向标注可互跳。"""
    from lark_oapi.api.task.v2 import (CreateTaskRequest, InputTask, Member,
                                       AddTasklistTaskRequest, AddTasklistTaskRequestBody)
    chat_id = os.environ.get("FEISHU_CHAT_ID", "")
    # 卷号：当前任务的卷号与登记表同 base 卷数取大（登记表部分丢失时靠标题后缀兜底）
    base, cur_vol = _vol_base(summary)
    # base 剥群名前缀（12-10 修标题双层前缀污染：分卷由收卷触发而非 create，传入
    # 的 summary 已带「[群名]」前缀——不剥会逐卷嵌套「[群名] [群名]…」且 head 的
    # 「来源：{群名}｜{base}」拼出双层前缀+残缺括号。剥完在新标题统一加一层。）
    m = re.match(r"^\[[^\]]+\]\s*", base)
    if m:
        base = base[m.end():]
    vol = max(cur_vol, _same_volume_count(chat_id, base))
    new_title = _vol_title(base, vol + 1)
    # 1) 旧卷收尾：标注续接去向 + 置完成（用户定调：原任务关掉）。已完成的卷
    # 只补标注不再重写 completed_at（12-10：在 done 卷上反复收卷曾把登记表撑到 29 个 todo）
    old_is_done = any(r.get("guid") == old_guid
                      and (r.get("status") or "todo") == "done"
                      for r in _reg_load(chat_id))
    try:
        old_desc = (getattr(_get_task(old_guid, chat_id), "description", "") or "").strip()
        note = (f"[{_now_tag()}] ✅ 本卷已写满（飞书描述上限），"
                f"已续接 → 「{new_title}」")
        if note not in old_desc:
            fields = ["description"] + ([] if old_is_done else ["completed_at"])
            kw = {"description": (old_desc + "\n\n" + note).strip()}
            if not old_is_done:
                kw["completed_at"] = int(time.time() * 1000)
            _patch_task(old_guid, fields, chat_id=chat_id, **kw)
    except Exception:
        pass   # 收尾标注失败不阻塞开卷（登记表与提示仍会指明去向）
    # 2) 开新卷：描述首行标注接续来源 + 本条进展；挂清单，指派用户（create 同口径）
    cfg = _cfg()
    uid = (cfg.get("ALLOWED_USERS", "").split(",")[0] or "").strip()
    origin = _reg_summary_prefix(chat_id).strip().strip("[]").strip()
    head = (f"来源：{origin}｜{base}（第 {vol} 卷已写满收卷）\n\n"
            f"接续：本任务是「{base}」的第 {vol + 1} 卷，前卷的完整进展时间线"
            f"在任务中心搜索「{base}」可见。")
    body = (InputTask.builder()
            .summary((f"[{origin}] {new_title}")[:200])
            .description(head + "\n\n" + full_entry)
            .members([Member.builder().id(uid).type("user").role("assignee").build()] if uid else None)
            .build())
    req = CreateTaskRequest.builder().request_body(body).user_id_type("open_id").build()
    resp = _client_for(chat_id).task.v2.task.create(req)
    if not resp.success():
        raise RuntimeError(f"续接任务创建失败 code={resp.code} msg={resp.msg}")
    t = resp.data.task
    guid = t.guid or ""
    if guid:   # 挂「Claude 任务」清单（与其他任务同口径）
        try:
            req2 = (AddTasklistTaskRequest.builder().task_guid(guid).user_id_type("open_id")
                    .request_body(AddTasklistTaskRequestBody.builder()
                                  .tasklist_guid(TASKLIST_GUID).build()).build())
            _client_for(chat_id).task.v2.task.add_tasklist(req2)
        except Exception:
            pass
    # 3) 登记表：旧卷置 done（记续接去向），新卷 append（后续 update 默认定位它）
    rows = _reg_load(chat_id)
    for r in rows:
        if r.get("guid") == old_guid and (r.get("status") or "todo") != "done":
            r["status"] = "done"
            r["done_at"] = time.time()
            r["continued_to"] = new_title
    rows.append({"guid": guid, "summary": new_title,
                 "url": getattr(t, "url", "") or "", "status": "todo",
                 "created": time.time(), "volume_of": base})
    _reg_save(chat_id, rows)
    _send_text(chat_id, f"📕 任务「{_vol_title(base, vol)}」进展已写满，"
                        f"已续接为「{new_title}」，后续进展在新任务上继续")
    return guid


def _reg_summary_prefix(chat_id: str) -> str:
    """标题前缀（来源标识，create_task 同口径：群名 > 会话标签 > 兜底）。
    群名现查 bot 落盘的缓存 data/chat_names.json（bot 侧带 TTL 刷新，12-09
    修复：改群名后新任务标题跟上，不再用 spawn 时的环境变量快照）；文件读不到
    （bot 未写过/单聊）退环境变量快照。"""
    chat_name = ""
    try:
        d = json.loads((BASE_DIR / "data" / "chat_names.json").read_text("utf-8"))
        chat_name = str(d.get(chat_id) or "").strip()
    except (OSError, json.JSONDecodeError):
        pass
    if not chat_name:
        chat_name = os.environ.get("FEISHU_CHAT_NAME", "").strip()
    label = os.environ.get("FEISHU_CHAT_LABEL", "").strip()
    origin = chat_name or label.strip("[]") or "飞书机器人会话"
    return f"[{origin}] "

_lark = None        # 模块级缓存的 lark client（进程生命周期内复用）
_env = None


def _send(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _cfg() -> dict:
    """.env 凭据（手写解析，不引 dotenv）。"""
    global _env
    if _env is None:
        env = {}
        try:
            for ln in (BASE_DIR / ".env").read_text(encoding="utf-8").splitlines():
                ln = ln.strip()
                if "=" in ln and not ln.startswith("#"):
                    k, v = ln.split("=", 1)
                    env[k.strip()] = v.strip()
        except OSError:
            pass
        _env = env
    return _env


def _client():
    global _lark
    if _lark is None:
        import lark_oapi as lark
        cfg = _cfg()
        _lark = (lark.Client.builder()
                 .app_id(cfg.get("FEISHU_APP_ID", ""))
                 .app_secret(cfg.get("FEISHU_APP_SECRET", ""))
                 .build())
    return _lark


def _client_for(chat_id: str):
    """多 bot（12-11）：按聊天归属 bot 选 API 身份（bot 侧落盘的
    data/chat_bots.json 路由表）。未登记/读不到回退默认凭据——单 bot 部署
    行为不变。任务 API 与消息 API 同一身份：任务在谁群里提醒，就该由谁的
    凭据建（跨应用任务对用户不可见）。"""
    try:
        m = json.loads((BASE_DIR / "data" / "chat_bots.json").read_text(encoding="utf-8"))
        name = str(m.get(chat_id) or "").strip()
    except Exception:
        name = ""
    if not name:
        return _client()
    cfg = _cfg()
    key = name.upper().replace("-", "_")
    app_id = cfg.get(f"FEISHU_BOT_{key}_APP_ID", "")
    app_secret = cfg.get(f"FEISHU_BOT_{key}_APP_SECRET", "")
    if not (app_id and app_secret):
        return _client()
    import lark_oapi as lark
    return (lark.Client.builder().app_id(app_id).app_secret(app_secret).build())


def _reg_load(chat_id: str) -> list:
    try:
        d = json.loads((REG_DIR / f"{chat_id}.json").read_text(encoding="utf-8"))
        return d if isinstance(d, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def _reg_save(chat_id: str, rows: list) -> None:
    try:
        REG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = REG_DIR / f"{chat_id}.json.tmp"
        tmp.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, REG_DIR / f"{chat_id}.json")   # 原子写，防读到半截文件
    except OSError:
        pass   # 登记失败不阻塞任务本身——API 任务已建，只是 /tasks 列不到


def _send_text(chat_id: str, text: str) -> None:
    try:
        import lark_oapi as lark
        from lark_oapi.api.im.v1 import (SendMessageRequest, SendMessageRequestBody)
        req = (SendMessageRequest.builder()
               .receive_id_type("chat_id")
               .request_body(SendMessageRequestBody.builder()
                             .receive_id(chat_id).msg_type("text")
                             .content(json.dumps({"text": text}, ensure_ascii=False))
                             .build()).build())
        _client_for(chat_id).im.v1.message.send(req)
    except Exception:
        pass   # 提示消息失败静默——任务本体已成功，别让通知路径拖垮工具返回


def _resolve_guid(args: dict, chat_id: str = None) -> tuple:
    """工具入参里的 guid：显式传入优先（可操作登记表外的任务）；否则按登记表
    取本会话最近的未完成任务。返回 (guid, summary)；找不到返回 (None, 错误说明)。
    chat_id 参数化（12-07）：bot 的 /task 命令族显式传聊天；分身侧不传默认取
    环境变量（FEISHU_CHAT_ID），行为不变。"""
    guid = (args.get("task_guid") or "").strip()
    chat_id = chat_id or os.environ.get("FEISHU_CHAT_ID", "")
    if guid:
        hit = next((r for r in _reg_load(chat_id) if r.get("guid") == guid), None)
        return guid, (hit or {}).get("summary", "")
    for r in reversed(_reg_load(chat_id)):
        if (r.get("status") or "todo") == "todo":
            return r.get("guid", ""), r.get("summary", "")
    return None, "本会话没有未完成的已登记任务——先 create_task，或显式传 task_guid"


def _get_task(guid: str, chat_id: str = ""):
    from lark_oapi.api.task.v2 import GetTaskRequest
    req = GetTaskRequest.builder().task_guid(guid).user_id_type("open_id").build()
    resp = _client_for(chat_id).task.v2.task.get(req)
    if not resp.success():
        raise RuntimeError(f"任务读取失败 code={resp.code} msg={resp.msg}")
    return resp.data.task


def _patch_task(guid: str, fields: list, chat_id: str = "", **kw) -> dict:
    from lark_oapi.api.task.v2 import InputTask, PatchTaskRequest, PatchTaskRequestBody
    it = InputTask.builder()
    for k, v in kw.items():
        getattr(it, k)(v)
    req = (PatchTaskRequest.builder()
           .task_guid(guid).user_id_type("open_id")
           .request_body(PatchTaskRequestBody.builder()
                         .task(it.build()).update_fields(fields).build())
           .build())
    resp = _client_for(chat_id).task.v2.task.patch(req)
    if not resp.success():
        raise RuntimeError(f"任务更新失败 code={resp.code} msg={resp.msg}")
    return {"ok": True}


def _now_tag() -> str:
    return datetime.now().strftime("%m-%d %H:%M")


def tool_create_task(args: dict, chat_id: str = None) -> dict:
    from lark_oapi.api.task.v2 import InputTask, Member, CreateTaskRequest
    from lark_oapi.api.task.v2 import AddTasklistTaskRequest, AddTasklistTaskRequestBody
    summary = (args.get("summary") or "").strip()
    if not summary:
        return {"error": "summary 不能为空（一句话任务名）"}
    chat_id = chat_id or os.environ.get("FEISHU_CHAT_ID", "")
    # 来源标识（11-24 用户定调「来源具体到群聊」；12-09 修群名陈旧）：群名现查
    # bot 落盘缓存（chat_names.json，bot 侧带 TTL 刷新——改群名后新任务标题跟上，
    # 不再用 spawn 时的环境变量快照），读不到退环境变量快照，再退会话标签。
    # 标题带群名=任务中心列表一眼认群；描述首行带「群名｜项目·会话」双定位。
    origin_tag = _reg_summary_prefix(chat_id).strip("[]")
    label = os.environ.get("FEISHU_CHAT_LABEL", "").strip()
    full_summary = f"[{origin_tag}] {summary}"
    cfg = _cfg()
    uid = (cfg.get("ALLOWED_USERS", "").split(",")[0] or "").strip()
    # 描述首行自动带来源（11-24 定谳）：origin.refer_resources 第三方写入无效
    # （t100003 实测服务端不采纳），UI「来源」区靠不传 origin 让飞书自动标
    # 「来自 Claude Bot」应用身份；群聊级溯源=标题群名+描述首行双定位。
    desc = (args.get("description") or "").strip()
    head = f"来源：{origin_tag}" + (f"｜{label}" if label and label.strip("[]") != origin_tag else "")
    desc = f"{head}\n\n{desc}" if desc else f"{head}（任务进行中，进展见下方时间线）"
    body = (InputTask.builder()
            .summary(full_summary[:200])
            .description(desc)
            .members([Member.builder().id(uid).type("user").role("assignee").build()] if uid else None)
            .build())
    req = (CreateTaskRequest.builder()
           .request_body(body).user_id_type("open_id").build())
    resp = _client_for(chat_id).task.v2.task.create(req)
    if not resp.success():
        return {"error": f"任务创建失败 code={resp.code} msg={resp.msg}"}
    t = resp.data.task
    guid = t.guid or ""
    # 挂「Claude 任务」清单（总览入口）；清单被删等失败不阻塞——任务本体已建成
    if guid:
        try:
            req2 = (AddTasklistTaskRequest.builder()
                    .task_guid(guid)
                    .user_id_type("open_id")
                    .request_body(AddTasklistTaskRequestBody.builder()
                                  .tasklist_guid(TASKLIST_GUID).build())
                    .build())
            _client_for(chat_id).task.v2.task.add_tasklist(req2)
        except Exception:
            pass
    rows = _reg_load(chat_id)
    rows.append({"guid": guid, "summary": full_summary,
                 "url": getattr(t, "url", "") or "", "status": "todo",
                 "created": time.time()})
    _reg_save(chat_id, rows)
    _send_text(chat_id, f"📋 已创建任务跟踪：{full_summary}\n"
                        f"进展会自动更新到任务描述（任务中心「Claude 任务」清单可见）")
    return {"task_guid": guid, "summary": full_summary,
            "note": "已指派给用户并在飞书任务中心可见。汇报节奏：每 10-20 分钟或"
                    "完成关键阶段用 update_task 补一两句（没有实质进展就不更新，"
                    "不报「仍在进行」类空进展）；完成时用 complete_task 收尾。"}


def tool_update_task(args: dict, chat_id: str = None) -> dict:
    progress = (args.get("progress") or "").strip()
    if not progress:
        return {"error": "progress 不能为空（一句话阶段进展）"}
    guid, summary = _resolve_guid(args, chat_id)
    if not guid:
        return {"error": summary}
    # 已完成卷防御（12-10 修复 29 卷失控根因）：分身常显式带旧 guid 更新已
    # complete 的卷——旧卷描述已到上限，旧逻辑触发「在已完成卷上再收卷」，
    # 登记表 todo 越积越多（并行化方案群实锤 29 卷）。正确行为：已完成的卷
    # 不再写入；改定位当前活动卷（登记表最新 todo）继续；没有活动卷才报错。
    rows = _reg_load(chat_id or os.environ.get("FEISHU_CHAT_ID", ""))
    if any(r.get("guid") == guid and (r.get("status") or "todo") == "done" for r in rows):
        active = next((r for r in reversed(rows)
                       if (r.get("status") or "todo") != "done" and r.get("guid")), None)
        if active is None:
            return {"error": f"任务 {guid[:8]} 已完成，且本会话没有进行中的任务——"
                             f"新工作请 create_task 新建"}
        guid, summary = active["guid"], active["summary"]
    progress = _clip_progress(progress)
    entry = f"[{_now_tag()}] 进展：{progress}"
    try:
        t = _get_task(guid, chat_id)
        desc = (getattr(t, "description", "") or "").strip()
        if not desc:
            desc = "（任务进行中，进展见下方时间线）"
        if len(desc) + len(entry) + 2 > DESC_SOFT_LIMIT:
            # 本卷写满：收卷开新卷（本条进展写进新卷），旧卷标注去向并关掉。
            # 进展时间线完整保留（用户定调 12-07）——分卷不清退。
            new_guid = _rollover_task(guid, summary, entry, chat_id)
            return {"ok": True, "task_guid": new_guid, "summary": summary,
                    "rolled": True,
                    "note": "本卷进展已写满，已收卷并续接为新任务（原任务已置完成并"
                            "标注去向）——后续 update_task/complete_task 不带 task_guid "
                            "会自动定位新任务，直接继续即可"}
        _patch_task(guid, ["description"], description=desc + "\n\n" + entry)
    except Exception as e:
        return {"error": f"进展更新失败：{e}"}
    return {"ok": True, "task_guid": guid, "summary": summary,
            "note": "进展已记录。节奏：每 10-20 分钟或完成关键阶段更新一次，"
                    "每次一两句话（≤200 字）；**没有新进展就不要更新**——"
                    "不要为凑节奏报「仍在进行」类空进展"}


def tool_complete_task(args: dict, chat_id: str = None) -> dict:
    guid, summary = _resolve_guid(args, chat_id)
    if not guid:
        return {"error": summary}
    result = (args.get("result") or "").strip()
    result = _clip_progress(result)
    chat_id = chat_id or os.environ.get("FEISHU_CHAT_ID", "")
    # 幂等防御（12-10）：已完成的卷再次 complete 直接幂等返回——分身带旧 guid
    # 重复收尾时不再 patch（旧逻辑会在已 done 的卷上又追加完成行/重写 completed_at）
    rows = _reg_load(chat_id)
    if any(r.get("guid") == guid and (r.get("status") or "todo") == "done" for r in rows):
        return {"ok": True, "task_guid": guid, "already_done": True,
                "note": f"任务 {guid[:8]} 已是完成状态（幂等跳过）"}
    try:
        t = _get_task(guid, chat_id)
        desc = (getattr(t, "description", "") or "").strip()
        done_line = f"[{_now_tag()}] ✅ 完成" + (f"：{result}" if result else "")
        # 历史超长数据兜底（正常路径不会走到：update 在 2400 就收卷，活动卷恒 <2600）
        if len(desc) + len(done_line) + 2 > 2900:
            desc = desc[:2900 - len(done_line) - 40] + "\n…（前文截断，完整时间线见对话）"
        _patch_task(guid, ["description", "completed_at"],
                    description=desc + "\n\n" + done_line,
                    completed_at=int(time.time() * 1000))
    except Exception as e:
        return {"error": f"任务完成失败：{e}"}
    rows = _reg_load(chat_id)
    for r in rows:
        if r.get("guid") == guid:
            r["status"] = "done"
            r["done_at"] = time.time()
    _reg_save(chat_id, rows)
    _send_text(chat_id, f"✅ 任务完成：{summary}" + (f"｜{result[:80]}" if result else ""))
    return {"ok": True, "task_guid": guid}


TOOLS = [
    {"name": "create_task",
     "description": "在飞书任务中心创建任务，用于长任务过程跟踪。适用条件：本任务预计"
                    "需要多轮/多阶段的复杂工作（如调研、排查、分步开发）。创建后用户在"
                    "飞书任务中心「Claude 任务」清单总览可见，你会自动指派用户为负责人。"
                    "简单一两轮就能答完的问题不要建任务。",
     "inputSchema": {"type": "object", "properties": {
         "summary": {"type": "string", "description": "任务名，一句话（会自动加会话标签前缀）"},
         "description": {"type": "string", "description": "任务目标说明（可选）"}},
         "required": ["summary"]}},
    {"name": "update_task",
     "description": "给跟踪中的飞书任务追加一条阶段性进展（带时间戳写进任务描述，用户"
                    "点开任务看时间线）。**有实质进展才更新：每 10-20 分钟或完成一个关键"
                    "阶段时更新；没有新进展就不要更新**——不要为凑节奏报「仍在进行」类空"
                    "进展，长阻塞时报一次卡点即可。**每次一两句话（≤200 字，超长会被截断）**，"
                    "细节留在对话上下文里。任务描述写满会自动分卷续接（你无需处理，继续用"
                    "本工具即可）。不传 task_guid 默认更新本会话最近的未完成任务。",
     "inputSchema": {"type": "object", "properties": {
         "progress": {"type": "string", "description": "进展一两句话（如「完成基线测量，吞吐提升 12%」；≤200 字）"},
         "task_guid": {"type": "string", "description": "任务 guid（可选，默认本会话最近未完成任务）"}},
         "required": ["progress"]}},
    {"name": "complete_task",
     "description": "长任务全部完成时收尾：任务置完成、结论写进描述、登记表关闭。"
                    "不传 task_guid 默认收尾本会话最近的未完成任务。",
     "inputSchema": {"type": "object", "properties": {
         "result": {"type": "string", "description": "最终结论一句话（可选）"},
         "task_guid": {"type": "string", "description": "任务 guid（可选）"}},
         "required": []}},
]
_HANDLERS = {"create_task": tool_create_task,
             "update_task": tool_update_task,
             "complete_task": tool_complete_task}


def main() -> None:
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
                "serverInfo": {"name": "feishu-task", "version": "1.0"}}})
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            name = ((req.get("params") or {}).get("name") or "")
            handler = _HANDLERS.get(name)
            if handler is None:
                _send({"jsonrpc": "2.0", "id": rid, "error": {
                    "code": -32602, "message": f"unknown tool {name}"}})
                continue
            args = (req.get("params") or {}).get("arguments") or {}
            try:
                out = handler(args)
            except Exception as e:
                out = {"error": f"工具内部异常：{e!r}"}
            _send({"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text",
                             "text": json.dumps(out, ensure_ascii=False)}]}})
        elif method.startswith("notifications/"):
            pass
        elif rid is not None:
            _send({"jsonrpc": "2.0", "id": rid,
                   "error": {"code": -32601, "message": f"unknown method {method}"}})


if __name__ == "__main__":
    main()
