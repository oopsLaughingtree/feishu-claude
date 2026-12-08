#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""项目自检：语法、目录布局约定、核心纯函数行为。零副作用——
不 import bot/notify（它们的模块级代码会连 lark、搬状态文件），
只对源码做 ast 解析，并提取纯函数在受控命名空间里跑用例。

用法：  python tests/selfcheck.py   （在项目任意位置均可，路径自定位）
退出码：0=全部通过；1=有失败（输出里标 FAIL）。
"""
import ast
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCES = ["bot.py", "notify.py", "perm_mcp.py", "perm_gate.py", "task_mcp.py", "relay_mcp.py"]

failures: list = []


def check(name: str, ok: bool, detail: str = "") -> None:
    tag = "PASS" if ok else "FAIL"
    print(f"[{tag}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        failures.append(name)


# ---------------- 1. 语法 ----------------
sources = {}
for fname in SOURCES:
    try:
        src = (ROOT / fname).read_text(encoding="utf-8")
        ast.parse(src)
        sources[fname] = src
        check(f"语法 {fname}", True)
    except (OSError, SyntaxError) as e:
        check(f"语法 {fname}", False, repr(e))

bot_src = sources.get("bot.py", "")
notify_src = sources.get("notify.py", "")
gate_src = sources.get("perm_gate.py", "")

# ---------------- 2. 目录布局约定（静态断言） ----------------
# bot.py：状态文件一律走 STATE_DIR、日志走 LOGS_DIR；BASE_DIR 只许引用
# .env / 代码与脚本文件（MCP server / restart.ps1）/ 目录定义 / 迁移循环变量
bad = [ln.strip() for ln in bot_src.splitlines()
       if 'BASE_DIR / "' in ln and not any(
           k in ln for k in ('".env"', '"perm_mcp.py"', '"task_mcp.py"', '"relay_mcp.py"',
                             '"restart.ps1"', '"data"', '"logs"', 'BASE_DIR / name'))]
check("bot.py 无根目录状态文件残留", not bad, "; ".join(bad[:3]))

# bot.py：所有 STATE_DIR 落点必须登记进 _MIGRATE_FILES（新增状态文件别忘迁移）
tree = ast.parse(bot_src)
state_files, migrate_list = set(), set()
for node in ast.walk(tree):
    # STATE_DIR / "xxx.json"
    if (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div)
            and isinstance(node.left, ast.Name) and node.left.id == "STATE_DIR"
            and isinstance(node.right, ast.Constant) and isinstance(node.right.value, str)):
        state_files.add(node.right.value)
migrate_node = next((n for n in tree.body if isinstance(n, ast.Assign)
                     and any(getattr(t, "id", "") == "_MIGRATE_FILES" for t in n.targets)), None)
if migrate_node is not None:
    migrate_list = {e.value for e in migrate_node.value.elts
                    if isinstance(e, ast.Constant) and isinstance(e.value, str)}
missing = state_files - migrate_list
check(f"STATE_DIR 文件全部登记迁移（{len(state_files)} 个落点）", not missing, f"漏登记: {sorted(missing)}")

# notify.py / perm_gate.py：状态指向 data/、日志指向 logs/
check("notify.py 状态/日志指向 data/、logs/",
      'STATE = BASE / "data"' in notify_src and 'BASE / "logs" / "notify.log"' in notify_src)
check("perm_gate.py 状态/日志指向 data/、logs/",
      '"data" / "mute.flag"' in gate_src and '"logs" / "notify.log"' in gate_src)

# .gitignore 覆盖新旧布局
gi = (ROOT / ".gitignore").read_text(encoding="utf-8")
check(".gitignore 覆盖 data/ 与 logs/", "data/" in gi and "logs/" in gi)

# ---------------- 3. 纯函数行为（ast 提取，exec 到受控命名空间） ----------------
WANTED_FUNCS = {"_is_table_sep", "_md_tables_need_blank", "_split_chunks",
                "_api_err_cn", "_trail_render", "_card_text",
                "_parent_text_from_message", "_match_relay_target", "_parse_msg_arg",
                "_vol_base", "_vol_title", "_clip_progress", "_recovery_rows_to_resume"}
WANTED_ASSIGNS = {"MAX_CHUNK", "_API_ERR_CN", "PROGRESS_TRAIL_KEEP",
                  "PROGRESS_MAX", "DESC_SOFT_LIMIT"}
ns = {"os": os, "sys": sys, "time": __import__("time"),
      "json": __import__("json"), "re": __import__("re")}
got = set()
for _fname, _src in sources.items():
    for node in ast.parse(_src).body:
        if isinstance(node, ast.FunctionDef) and node.name in WANTED_FUNCS:
            exec(compile(ast.Module(body=[node], type_ignores=[]), "<extract>", "exec"), ns)
            got.add(node.name)
        elif isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id in WANTED_ASSIGNS for t in node.targets):
            exec(compile(ast.Module(body=[node], type_ignores=[]), "<extract>", "exec"), ns)
check(f"纯函数提取成功（{sorted(got)}）", got == WANTED_FUNCS)

if got == WANTED_FUNCS:
    f_sep, f_tbl, f_chunk = ns["_is_table_sep"], ns["_md_tables_need_blank"], ns["_split_chunks"]

    # _is_table_sep：分隔行判定（字符集只含 | - : 空格）
    for line, want in [("| --- |", True), ("|:--:|", True), ("|---|", True),
                       ("| a | b |", False), ("---", False), ("", False),
                       ("| --- | x", False)]:
        check(f"_is_table_sep({line!r})=={want}", f_sep(line) == want)

    # _md_tables_need_blank：表头前补空行；已合规不动（幂等）
    check("表头紧贴段落 → 补空行",
          f_tbl("前文\n| a | b |\n| --- | --- |\n| 1 | 2 |")
          == "前文\n\n| a | b |\n| --- | --- |\n| 1 | 2 |")
    check("已有空行 → 原样（幂等）",
          f_tbl("前文\n\n| a |\n| --- |\n| 1 |") == "前文\n\n| a |\n| --- |\n| 1 |")
    check("开头就是表格 → 不动",
          f_tbl("| a |\n| --- |\n| 1 |") == "| a |\n| --- |\n| 1 |")

    # _split_chunks：表格原子块 + 内容不丢
    table = "\n".join(["| 阶段 | 事项 | 结果 |", "| --- | --- | --- |"]
                      + [f"| 段{i} | 事项{i} | 结果{i} |" for i in range(6)])
    text = f"先说明：\n\n{table}\n\n收尾一句话。"
    whole = f_chunk(text, cap=len(text) + 10)
    check("小表整段不拆（cap 富余）", len(whole) == 1 and whole[0] == text.strip("\n"))
    tight = f_chunk(text, cap=80)
    check("cap 80 内容不丢（行集合包含）",
          all(any(ln in seg for seg in tight) for ln in text.splitlines() if ln.strip()))
    atomic = f_chunk(table, cap=400)
    check("表头与分隔行不被切开", any("| 阶段 |" in seg and "| --- |" in seg for seg in atomic))

    # _api_err_cn：stdout api_retry 错误类别 → 中文（命中/保原词/空值兜底）
    f_err = ns["_api_err_cn"]
    check("_api_err_cn 命中映射", f_err("server_error") == "服务器错误"
          and f_err("rate_limit_error") == "限流")
    check("_api_err_cn 未命中保原词", f_err("weird_x") == "weird_x")
    check("_api_err_cn 空值兜底", f_err("") == "未知错误")

    # _md_tables_need_blank：代码块（``` 围栏）内的分隔行不误判（11-27 修复）
    check("代码块内分隔行不补空行",
          f_tbl("```\n| a |\n| --- |\n```\n后文")
          == "```\n| a |\n| --- |\n```\n后文")
    check("围栏外表格照常补",
          f_tbl("段落\n| a |\n| --- |") == "段落\n\n| a |\n| --- |")
    check("围栏开合正确（闭合后恢复判定）",
          f_tbl("```\nx\n```\n段落\n| a |\n| --- |") == "```\nx\n```\n段落\n\n| a |\n| --- |")

    # _trail_render：轨迹带时刻+结算耗时（11-27 功能）
    f_tr = ns["_trail_render"]
    f_PT = ns.get("PROGRESS_TRAIL_KEEP")
    check("PROGRESS_TRAIL_KEEP 常量仍在", f_PT == 6)
    slot_tr = {"p_trail": [
        {"t": 1000000.0, "s": "🔧 Bash ▸ ls", "done": 1000003.2, "ok": True, "id": 0},
        {"t": 1000004.0, "s": "💬 回复摘要", "done": None, "ok": None, "id": 1},
        {"t": 1000010.0, "s": "🔧 Bash ▸ sleep 30", "done": None, "ok": None, "id": 2},
        {"t": 1000012.0, "s": "🔧 Bash ▸ fail-cmd", "done": 1000013.0, "ok": False, "id": 3},
    ]}
    lines = f_tr(slot_tr, 1000014.0)   # now=14: 进行中工具已跑 4s（纯函数模式无锁）
    check("轨迹行数", len(lines) == 4, str(lines))
    check("已结算成功带耗时✓", "✓3.2s" in lines[0], lines[0])
    check("💬 行不带运行标记", "⏱" not in lines[1], lines[1])
    check("进行中工具实时秒数", "⏱4s" in lines[2], lines[2])
    check("失败结算✗", "✗1.0s" in lines[3], lines[3])
    check("行首 HH:MM 时刻", len(lines[0]) >= 5 and lines[0][:2].isdigit()
          and lines[0][2] == ":", lines[0])   # 本地时区 HH:MM 开头（具体钟点随时区）

    # _parent_text_from_message：转发卡片抽取（11-28 功能，结构按 11-23/11-28 日志实样）
    f_pt = ns["_parent_text_from_message"]
    # 2.0 卡转发形态：user_dsl 是完整卡片 JSON，elements 只是占位
    dsl = json.dumps({"body": {"elements": [{"tag": "markdown",
                                            "content": "**标题**\n\n| a | b |\n| --- | --- |\n| 1 | 2 |"}]},
                      "schema": "2.0"}, ensure_ascii=False)
    fwd = json.dumps({"title": None,
                      "elements": [[{"tag": "text",
                                     "text": "请升级至最新版本客户端，以查看内容"}]],
                      "user_dsl": dsl}, ensure_ascii=False)
    got_fwd = f_pt("interactive", fwd)
    check("转发卡抽 user_dsl 正文", "**标题**" in got_fwd and "| 1 | 2 |" in got_fwd, got_fwd[:60])
    check("转发卡占位文案被滤", "请升级至最新版本客户端" not in got_fwd)
    # 1.0 卡/无 user_dsl：title+elements 兜底
    v1 = json.dumps({"title": "分享卡片",
                     "elements": [[{"tag": "div",
                                    "text": {"tag": "lark_md", "content": "正文内容"}}]]},
                    ensure_ascii=False)
    got_v1 = f_pt("interactive", v1)
    check("1.0 卡 title+elements 兜底", "分享卡片" in got_v1 and "正文内容" in got_v1)
    # 纯占位（无任何可抽取内容）：给占位说明不空转
    blank = f_pt("interactive", json.dumps({"title": None, "elements": [],
                                            "user_dsl": ""}))
    check("纯占位卡给说明", "一张卡片" in blank, blank)
    # todo 待办卡：summary.content 段落数组
    got_todo = f_pt("todo", '{"task_id":"x","summary":{"title":"待办","content":'
                    '[[{"tag":"text","text":"买东西","style":[]}]]},"due_time":"0000"}')
    check("todo 卡抽标题+正文", "待办" in got_todo and "买东西" in got_todo, got_todo)
    # 名片占位
    check("名片占位", "名片" in f_pt("share_chat", '{"chat_id":"oc_x"}'))

    # _match_relay_target / _parse_msg_arg：跨会话转投的群名寻址（12-06 功能）
    f_rt, f_pa = ns["_match_relay_target"], ns["_parse_msg_arg"]
    # 测试目标表：三个聊天（群名/agent名/会话名各异；模拟两群同前缀的歧义面）
    AG = [("oc_a1", "Dev Bot", "feishu-aa1111", "调试台"),
          ("oc_b2", "News Bot", "feishu-bb2222", ""),
          ("oc_c3", "", "feishu-cc3333", ""),        # 单聊：无群名，仅 agent 名可达
          ("oc_d4", "News Feed", "feishu-dd4444", "资讯流")]
    # 精确匹配三优先级
    check("群名精确", f_rt("Dev Bot", AG)[0] == "oc_a1")
    check("agent 名精确", f_rt("feishu-bb2222", AG)[0] == "oc_b2")
    check("会话名精确", f_rt("调试台", AG)[0] == "oc_a1")
    check("大小写不敏感", f_rt("dev bot", AG)[0] == "oc_a1")
    # 前缀唯一命中 / 歧义给候选
    check("前缀唯一命中", f_rt("Dev", AG)[0] == "oc_a1")
    amb_chat, amb_disp, amb_cands = f_rt("News", AG)
    check("歧义返回候选", amb_chat is None and sorted(amb_cands) == ["News Bot", "News Feed"],
          str(amb_cands))
    check("全 miss 空候选", f_rt("不存在", AG) == (None, None, []))
    check("空目标不炸", f_rt("", AG) == (None, None, []))
    # /msg 切分：冒号显式 / 贪心最长前缀 / 歧义不切
    check("冒号显式切分", f_pa("Dev Bot: 把结论同步一下", AG)
          == ("oc_a1", "Dev Bot", "把结论同步一下"))
    check("中文冒号同认", f_pa("Dev Bot：查一下", AG) == ("oc_a1", "Dev Bot", "查一下"))
    check("贪心命中多词群名", f_pa("Dev Bot 帮我查", AG)
          == ("oc_a1", "Dev Bot", "帮我查"))
    check("贪心最长优先（News Bot 全名群）", f_pa("News Bot 日报", AG)
          == ("oc_b2", "News Bot", "日报"))
    check("agent 名贪心", f_pa("feishu-cc3333 你好", AG)
          == ("oc_c3", "feishu-cc3333", "你好"))
    check("无内容只剩目标", f_pa("Dev Bot", AG) == ("oc_a1", "Dev Bot", ""))
    check("目标不中返回 None", f_pa("不认识的人 内容", AG) == (None, None, None))
    check("歧义目标不切分", f_pa("News 看看", AG) == (None, None, None))
    check("内容含冒号不误切", f_pa("Dev Bot: 查 http://x:8080", AG)
          == ("oc_a1", "Dev Bot", "查 http://x:8080"))

    # _clip_progress / _vol_base / _vol_title：任务进展防超限（12-07 定调：分卷续接不清退）
    f_cp, f_vt, f_vb = ns["_clip_progress"], ns["_vol_title"], ns["_vol_base"]
    check("短进展原样", f_cp("完成基线测量，吞吐提升 12%") == "完成基线测量，吞吐提升 12%")
    long_p = f_cp("字" * 500)
    check("长进展截断到 200+标注", len(long_p) < 250 and long_p.startswith("字" * 200)
          and "已截断" in long_p)
    check("软上限配置在硬限内", ns["DESC_SOFT_LIMIT"] == 2400)
    check("第 1 卷不带后缀", f_vt("调优任务", 1) == "调优任务")
    check("续卷带后缀", f_vt("调优任务", 2) == "调优任务（续 2）" and f_vt("调优任务", 10) == "调优任务（续 10）")
    check("base 解析：无后缀", f_vb("调优任务") == ("调优任务", 1))
    check("base 解析：续卷剥出", f_vb("调优任务（续 3）") == ("调优任务", 3))
    check("base 解析：非卷后缀不动", f_vb("调优任务（重要）") == ("调优任务（重要）", 1))
    check("base 解析：只有后缀不算", f_vb("（续 3）") == ("（续 3）", 1))

    # _recovery_rows_to_resume：三档恢复判定（12-08 回归修正：in_turn=强恢复，
    # 空闲+有任务卡=软恢复（回合闭合≠任务完成），空闲无任务=跳过）
    f_rr = ns["_recovery_rows_to_resume"]
    demo = [{"chat_id": "oc_a", "sid": "s1", "in_turn": True},
            {"chat_id": "oc_b", "sid": "s2", "in_turn": False},   # 有任务 → 软
            {"chat_id": "oc_c", "sid": "s3", "in_turn": False},   # 无任务 → 跳
            {"chat_id": "oc_d", "sid": "s4"},                      # 旧快照无字段 → 跳
            {"chat_id": "", "sid": "s5", "in_turn": True},         # 残行不算
            "垃圾行"]
    strong, soft, skipped = f_rr(demo, {"oc_b"})
    check("强恢复=只看 in_turn", [r["chat_id"] for r in strong] == ["oc_a"])
    check("软恢复=空闲但有任务卡", [r["chat_id"] for r in soft] == ["oc_b"])
    check("跳过=空闲无任务（含无字段旧行）", skipped == 2)
    check("空清单安全", f_rr([], set()) == ([], [], 0))
    check("全空闲无任务全跳", f_rr([{"chat_id": "c", "sid": "s", "in_turn": False}], set())
          == ([], [], 1))

# ---------------- 汇总 ----------------
print(f"\n{'=' * 46}\n{'全部通过' if not failures else '失败 ' + str(len(failures)) + ' 项: ' + '; '.join(failures)}")
sys.exit(1 if failures else 0)
