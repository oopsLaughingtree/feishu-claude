#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书消息层（拆分自 bot.py）：

① 发送原语——send_text / send_markdown / _send_card / _post_message /
   send_file / _LiveReply 流式卡 / patch 全局节流闸；
② 消息文本抽取——_card_text / _parent_text_from_message / _merge_forward_to_prompt
   （引用回复、转发卡片、合并转发的正文提取）。

共享态（api 客户端、log）在 bot.py，本模块经 bot.X 延迟访问（见 bot.py
re-export 区注释：打桩语义双向兼容）。常量与节流状态是本模块私有。
"""
import json
import re
import time
import threading
from datetime import datetime
from pathlib import Path

import requests
from lark_oapi.api.im.v1 import (
    CreateMessageRequest,
    CreateMessageRequestBody,
    CreateFileRequest,
    CreateFileRequestBody,
    GetMessageRequest,
    PatchMessageRequest,
    PatchMessageRequestBody,
    DeleteMessageRequest,
)

import bot

MAX_CHUNK = 3500      # 单条飞书消息最大字符数，超长自动分段
SEND_INTERVAL = 0.5   # 发消息最小间隔（秒），避免触发飞书频控
LIVE_PATCH_INTERVAL = 1.2  # 流式卡片刷新间隔（秒）：更实时但太频繁会触发卡片更新频控


# ---------------- 发送消息 ----------------
_send_lock = threading.Lock()
_last_send = 0.0

# 全局卡片 patch 节流（11-27 排障定谳）：飞书 230429 是 **app 级** patch 频控——
# 不是单卡（单消息维度是 230020）。quiet 状态卡 0.5s/帧、流式卡 1.2s、观察卡
# 15s、HUD 回合级，多个聊天同时活跃时叠加打满 app QPS（bot.log 实证 258 次
# 230429，11-12 17:10 一分钟内 12 轮失败-恢复循环；16:38 流式卡失败 8 秒后 HUD
# 也失败=跨卡连坐）。所有 patch 统一过这道 gate：任意两次 patch ≥0.55s，
# 多卡并发自动排队而非互相撞墙。
_PATCH_MIN_INTERVAL = 0.55
_patch_gate_lock = threading.Lock()
_patch_gate_last = 0.0


def _patch_gate() -> None:
    """全局 patch 最小间隔控制（阻塞到本线程可发为止）。"""
    global _patch_gate_last
    with _patch_gate_lock:
        wait = _PATCH_MIN_INTERVAL - (time.time() - _patch_gate_last)
        if wait > 0:
            time.sleep(wait)
        _patch_gate_last = time.time()


def _split_chunks(text: str, cap: int = MAX_CHUNK) -> list:
    """长文本分段：按行贪心装段；表格块（连续含 | 行）作为原子整体不拆——
    拆开的半张表在卡片里都渲染不出来。内容不丢；段间空行当分隔吃掉属正常折损。
    """
    lines = (text or "").split("\n")
    out: list = []
    cur: list = []
    cur_len = 0
    i, n = 0, len(lines)
    while i < n:
        # 连续含 | 的行归并为一个原子块（宽松判定：误判只是切割点偏移，无害）
        if "|" in lines[i]:
            j = i
            while j < n and "|" in lines[j]:
                j += 1
            block = lines[i:j]
        else:
            j = i + 1
            block = [lines[i]]
        blen = sum(len(x) + 1 for x in block)
        if cur and cur_len + blen > cap:   # 装不下先封当前段
            out.append("\n".join(cur).rstrip("\n"))
            cur, cur_len = [], 0
        if blen > cap and len(block) > 1:
            # 超长表格：认命按行装（极罕见，不丢内容优先）
            for ln in block:
                if cur and cur_len + len(ln) + 1 > cap:
                    out.append("\n".join(cur).rstrip("\n"))
                    cur, cur_len = [], 0
                cur.append(ln)
                cur_len += len(ln) + 1
        elif blen > cap:
            seg = block[0]                  # 单行超限：硬切
            while len(seg) > cap:
                out.append(seg[:cap])
                seg = seg[cap:]
            cur.append(seg)
            cur_len += len(seg) + 1
        else:
            cur.extend(block)
            cur_len += blen
        i = j
    if cur:
        out.append("\n".join(cur).rstrip("\n"))
    return out


def _is_table_sep(line: str) -> bool:
    """GFM 表格的分隔行（|---|:---:| 形态）。"""
    s = set((line or "").strip())
    return "|" in s and s <= {"|", "-", ":", " "}


def _md_tables_need_blank(text: str) -> str:
    """表格前必须空行，紧贴段落会导致整表不渲染（Claude 输出常见形态）。

    分隔行的上一行是表头行；表头行若紧贴非空段落（out[-2] 非空），
    在表头行**之前**补空行（插到表头和分隔行之间会把表格拆散）。
    幂等：已补过（表头上是空行）不重复补。
    代码块（``` 围栏）内的 | --- | 是内容不是表格，跳过判定（否则会在
    围栏内凭空插一行空行，展示的代码示例变形）。
    """
    lines = (text or "").split("\n")
    out: list = []
    in_fence = False
    for i, ln in enumerate(lines):
        if ln.lstrip().startswith("```"):
            in_fence = not in_fence
        elif not in_fence and i >= 2 and _is_table_sep(ln) \
                and out[-1].strip() and out[-2].strip():
            out.insert(len(out) - 1, "")   # 表头前补空行
        out.append(ln)
    return "\n".join(out)


def _post_message(chat_id: str, msg_type: str, content: str):
    """发一条消息（text/interactive 共用的底层调用），连接类网络错误自动重试。

    open.feishu.cn 的 HTTPS 间歇抖动实测（logs/bot.log 11-03/11-04 十余次）：
    连接池里的陈旧 keep-alive 连接被服务端/中间网络掐掉（10054 连接重置）、
    DNS 解析瞬时失败——紧随其后的重发就能成功（21:56 三选卡降级文字即为
    佐证：同端点卡片失败、文字成功）。故连接类异常重试 3 次（递增退避），
    持续故障照旧返回失败由调用方降级；业务错误码（resp.success()=False）
    是服务端明确答复，不重试。返回 (ok, message_id, err_text)。
    """
    err = ""
    for attempt in range(3):
        req = CreateMessageRequest.builder() \
            .receive_id_type("chat_id") \
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(chat_id)
                .msg_type(msg_type)
                .content(content)
                .build()
            ).build()
        try:
            resp = bot.api.im.v1.message.create(req)
            if resp.success():
                return True, (resp.data.message_id if resp.data else None), ""
            return False, None, f"code={resp.code} msg={resp.msg}"
        except Exception as e:
            err = repr(e)
            if attempt < 2 and isinstance(e, (requests.exceptions.ConnectionError,
                                              requests.exceptions.Timeout)):
                time.sleep(0.8 * (attempt + 1))
                continue
            break
    return False, None, err


# 飞书文件消息两步走：先传 im/v1/files 拿 file_key（上限 30MB），再发
# msg_type=file。飞书认的 file_type 只有 opus/mp4/pdf/doc/xls/ppt/stream，
# 其余（md/txt/log/json/py…）一律走通用 stream，收发不受影响。
_FILE_TYPE_MAP = {".pdf": "pdf", ".doc": "doc", ".docx": "doc",
                  ".xls": "xls", ".xlsx": "xls", ".ppt": "ppt", ".pptx": "ppt",
                  ".mp4": "mp4", ".opus": "opus", ".mp3": "opus"}


def send_file(chat_id: str, path: Path) -> bool:
    """把本地文件作为文件消息发进指定聊天（/file 命令与后续自动发共用）。"""
    try:
        size = path.stat().st_size
    except OSError as e:
        send_text(chat_id, f"❌ 读不到文件：{e!r}")
        return False
    if size > 30 * 1024 * 1024:
        send_text(chat_id, f"❌ 文件超限：{path.name} {size / 1048576:.1f}MB"
                           "（飞书文件消息上限 30MB）")
        return False
    ftype = _FILE_TYPE_MAP.get(path.suffix.lower(), "stream")
    try:
        with path.open("rb") as f:
            req = CreateFileRequest.builder().request_body(
                CreateFileRequestBody.builder()
                .file_type(ftype).file_name(path.name).file(f)
                .build()).build()
            resp = bot.api.im.v1.file.create(req)
    except Exception as e:
        # 上传走独立端点（不走 _post_message 的重试），连接类抖动让用户重发即可
        send_text(chat_id, f"❌ 文件上传失败：{e!r}")
        return False
    if not resp.success() or not (resp.data and resp.data.file_key):
        send_text(chat_id, f"❌ 文件上传失败：code={resp.code} msg={resp.msg}")
        return False
    ok, _, err = _post_message(chat_id, "file",
                               json.dumps({"file_key": resp.data.file_key}))
    if not ok:
        send_text(chat_id, f"❌ 文件消息发送失败：{err}")
        return False
    return True


def send_text(chat_id: str, text: str) -> None:
    """发送文本到指定会话：超长自动分段（换行处断开，不丢内容），带简单限速。"""
    global _last_send
    text = (text or "").strip()
    if not text:
        return
    for chunk in _split_chunks(text):
        with _send_lock:
            gap = _last_send + SEND_INTERVAL - time.time()
            if gap > 0:
                time.sleep(gap)
            _last_send = time.time()
            ok, _, err = _post_message(chat_id, "text",
                                       json.dumps({"text": chunk}, ensure_ascii=False))
            if not ok:
                bot.log(f"[发消息失败] {err}")


def _send_card(chat_id: str, card: dict):
    """发送交互卡片，成功返回 message_id（卡片定格更新用），失败返回 None。"""
    ok, msg_id, err = _post_message(chat_id, "interactive",
                                    json.dumps(card, ensure_ascii=False))
    if not ok:
        bot.log(f"[发卡片失败] {err}")
        return None
    return msg_id


def send_markdown(chat_id: str, text: str) -> None:
    """发 markdown 卡片：2.0 + markdown 组件渲染（飞书 text 消息不渲染 markdown，
    静默模式的结果此前走 send_text 原样显示 #/**/` 等标记——11-07 实测用户报障）。

    超长自动分段续卡（与 _LiveReply 定格形态一致：无 header 纯正文卡）；
    发卡失败该段回退纯文本，内容不丢。
    """
    text = (text or "").strip()
    if not text:
        return
    chunks = _split_chunks(text)
    for i, chunk in enumerate(chunks):
        card = {"schema": "2.0",
                "body": {"elements": [{"tag": "markdown",
                                       "content": _md_tables_need_blank(chunk)}]}}
        if _send_card(chat_id, card) is None:
            send_text(chat_id, chunk)   # 卡片通道挂了：纯文本兜底，内容不丢
        if i < len(chunks) - 1:
            time.sleep(SEND_INTERVAL)  # 多卡连发节流（与 send_text 同款频控）


def _info_card(title: str, md: str, template: str = "blue") -> dict:
    """信息类卡片（/help /status 等）的统一外壳。

    卡片 2.0 + markdown 组件：1.0 JSON 的 lark_md/markdown 元素实测都不
    渲染（列表/标题/代码块原样显示），2.0 才是完整语法渲染（已实验验证）。
    """
    return {"schema": "2.0",
            "header": {"title": {"tag": "plain_text", "content": title},
                       "template": template},
            "body": {"elements": [{"tag": "markdown", "content": _md_tables_need_blank(md)}]}}


def _delete_message(msg_id: str) -> None:
    """删一条机器人消息（监控静默回合的流式卡收尾用）。失败静默——
    删不掉的卡片内容只是"[NO-CHANGE]"占位，留着无害。"""
    if not msg_id:
        return
    try:
        bot.api.im.v1.message.delete(
            DeleteMessageRequest.builder().message_id(msg_id).build())
    except Exception:
        pass


class _LiveReply:
    """Claude 流式回复的实时卡片：文本增量节流刷新，块末定格；超长自动续新卡片。

    卡片发送/更新失败自动降级为普通文本消息（整块补发），内容不丢。
    由会话读泵线程独占使用（同一聊天的输出天然串行，无需加锁）。
    """

    def __init__(self, chat_id: str):
        self.chat_id = chat_id
        self.msg_id = None      # 当前卡片消息 id
        self.buf = ""           # 本文本块已积累的内容
        self.sealed = None      # 已定格进卡片的前段（buf 超过单卡上限时）
        self.ok = True          # 卡片通道可用（失败后停止流式，块末走文本降级）
        self._last_patch = 0.0

    def _card(self, content: str, streaming: bool) -> dict:
        # 卡片 2.0 + markdown 组件：Claude 回复本身就是 markdown，1.0 的
        # lark_md/markdown 元素实测不渲染（原样显示），2.0 才是完整语法。
        # 生成中提示并入内容尾部（2.0 少挂组件，零结构风险）。
        c = _md_tables_need_blank(content or "…")
        if streaming:
            c += "\n\n*(✍️ 正在生成…)*"
        return {"schema": "2.0", "body": {"elements": [{"tag": "markdown", "content": c}]}}

    def _patch(self, content: str, streaming: bool) -> None:
        """把当前卡片整卡更新为指定内容；失败置 ok=False（后续走文本降级）。"""
        _patch_gate()
        try:
            req = PatchMessageRequest.builder() \
                .message_id(self.msg_id) \
                .request_body(PatchMessageRequestBody.builder()
                              .content(json.dumps(self._card(content, streaming),
                                                  ensure_ascii=False))
                              .build()) \
                .build()
            resp = bot.api.im.v1.message.patch(req)
            if not resp.success():
                bot.log(f"[流式卡片更新失败] code={resp.code} msg={resp.msg}")
                self.ok = False
        except Exception as e:
            bot.log(f"[流式卡片更新异常] {e!r}")
            self.ok = False
        self._last_patch = time.time()

    def feed(self, chunk: str) -> None:
        """流进一个文本增量：首帧建卡，之后节流整卡刷新；超限先定格满段。"""
        self.buf += chunk
        if self.msg_id is None:
            # 首帧就超限时只放前段，避免卡片内容超限被整卡拒绝
            preview = self.buf if len(self.buf) < MAX_CHUNK else _split_chunks(self.buf)[0]
            self.msg_id = _send_card(self.chat_id, self._card(preview, True))
            self._last_patch = time.time()
            if self.msg_id is None:
                self.ok = False
                return
        if not self.ok:
            return
        if len(self.buf) - len(self.sealed or "") >= MAX_CHUNK:
            # 滚动续卡（11-27 改版，修"超长回复生成期卡片静止数分钟"）：
            # 旧版满段定格后尾部一直攒到块末，几千字生成期间当前卡零刷新——
            # 用户看第一张卡定住、第二张卡迟迟不来，像挂了。新版满段定格后
            # 立即给尾段开新卡继续流式，每张卡都实时；sealed 累计已定格前缀，
            # close 时据此扣掉已发部分。
            full = _split_chunks(self.buf[len(self.sealed or ""):] if self.sealed
                                 else self.buf)[0]
            self.sealed = (self.sealed or "") + full
            self._patch(full, streaming=False)
            if not self.ok:
                return   # 定格失败：等 close 按已发口径降级补发剩余
            self.msg_id = _send_card(self.chat_id,
                                     self._card(self.buf[len(self.sealed):] or "…", True))
            self._last_patch = time.time()
            if self.msg_id is None:
                # 新卡没建成：ok 不置 False（前段已发出去了），后续增量继续攒
                # 在 buf 里，下帧重建；close 时按已发口径补尾
                self.msg_id = None
            return
        if self.msg_id is None:
            # 上帧滚动新卡失败：重试建卡（首帧同款逻辑）
            self.msg_id = _send_card(self.chat_id, self._card(self.buf[len(self.sealed or ""):], True))
            self._last_patch = time.time()
            if self.msg_id is None:
                return
        if time.time() - self._last_patch >= LIVE_PATCH_INTERVAL:
            self._patch(self.buf[len(self.sealed or ""):], streaming=True)

    def close(self, final=None) -> bool:
        """文本块结束：整块定格（去"生成中"角标；超长部分续新卡片）。

        返回 False = 卡片完全没能承载（调用方用普通文本补发整块，内容不丢）。
        11-27：降级口径改"已发部分不重发"——旧版 close 失败调用方整块补发
        markdown，前段已定格进卡的内容会重复出现两遍。
        """
        text = self.buf if final is None else final
        if self.msg_id is None and self.sealed:
            # 前段卡已发出、当前卡没建成：补发剩余部分即可（不重发已定格内容）
            rest = text[len(self.sealed):]
            if rest.strip():
                send_markdown(self.chat_id, rest)
            return True
        if self.msg_id is None or not self.ok:
            return False
        if self.sealed is not None:
            if not text.startswith(self.sealed):
                return False   # 极端情况（增量与成块文本不一致）：整块走文本降级
            rest = text[len(self.sealed):]
            # 滚动续卡场景：当前卡正流式显示着尾段——用权威成块文本 patch 定格
            # 当前卡（去角标），不再另发新卡（B11：旧实现留着"生成中"角标不定格）。
            # rest 与当前卡显示内容有出入也覆盖（成块文本为权威）。
            if self.msg_id:
                self._patch(rest, streaming=False)
                if self.ok:
                    return True
                return False   # 定格失败：调用方 markdown 补（rest 未发出过，不重复）
        else:
            chunks = _split_chunks(text)
            self._patch(chunks[0], streaming=False)
            if not self.ok:
                return False
            rest = "".join(chunks[1:])
        if rest.strip():
            mid = _send_card(self.chat_id, self._card(rest, False)) \
                if len(rest) < MAX_CHUNK else None
            if mid is None and len(rest) >= MAX_CHUNK:
                # 剩余部分超限：逐段续卡（段间节流，11-27 旧版连发撞 create 频控）
                for i, c in enumerate(_split_chunks(rest)):
                    if i:
                        time.sleep(SEND_INTERVAL)
                    mid = _send_card(self.chat_id, self._card(c, False))
                    if mid is None:
                        send_text(self.chat_id, c)   # 续卡失败：该段走文本，不丢内容
                    else:
                        self.msg_id = mid
            elif mid is not None:
                self.msg_id = mid
            else:
                send_text(self.chat_id, rest)   # 单段发卡失败：走文本，不丢内容
        return True


# ---------------- Claude 执行 ----------------
def _tool_summary(name: str, tool_input) -> str:
    """把工具调用入参压缩成一行摘要。"""
    if not isinstance(tool_input, dict):
        return name
    for key in ("command", "cmd", "script", "file_path", "path", "pattern", "url", "query", "description"):
        v = tool_input.get(key)
        if v:
            s = str(v).replace("\n", " ").strip()
            return f"{name} ▸ {s[:120]}"
    return name


# ---------------- 引用回复（飞书回复消息带上被回复的原消息进 Claude） ----------------
# 11-08 需求：用户在飞书里引用回复某条消息说"这个改成蓝色"，Claude 原来只能收到
# 回复文本本身（on_message 只取 msg.content.text，parent_id 完全没碰），"这个"指向
# 什么全靠猜。现在按 parent_id 拉原消息拼进 prompt——原消息可能是机器人的卡片，也
# 可能是用户自己发的消息，按 message_id GET 不挑发送者。设计边界：
# - 只影响 Claude 任务路径：命令/!shell/权限卡文字答复/排队接管都在前面提前 return，
#   文本保持原样不被引用块污染（回复 "/roster" 照样当命令跑）；
# - 全链路容错：拉不到（权限/已删除/超时）→ 静默降级为普通消息，绝不阻塞发消息。

def _card_text(node, out: list) -> None:
    """递归抽卡片 JSON 里的文本（按文档序）：2.0 markdown 组件、1.0 div/按钮/标题。
    采集到内容即返回，防止 values 递归把同一段重复收集。"""
    if isinstance(node, list):
        for v in node:
            _card_text(v, out)
        return
    if not isinstance(node, dict):
        return
    tag = node.get("tag")
    if tag == "markdown":
        c = node.get("content")
        if isinstance(c, str) and c.strip():
            out.append(c)
        return
    if tag == "div":
        t = node.get("text") or {}
        if isinstance(t, dict) and isinstance(t.get("content"), str) and t["content"].strip():
            out.append(t["content"])
        return
    if tag in ("plain_text", "lark_md"):
        c = node.get("content")
        if isinstance(c, str) and c.strip():
            out.append(c)
        return
    for v in node.values():
        _card_text(v, out)


def _parent_text_from_message(msg_type: str, content: str) -> str:
    """从消息体提取可读文本：text 直取；post 拼段落；interactive 卡片抽组件；
    其余类型（图片/文件等）给占位说明。空/异常一律返回空串（调用方降级）。"""
    try:
        d = json.loads(content) if (content or "").strip() else {}
    except Exception:
        return ""
    if not isinstance(d, (dict, list)):
        return ""
    if msg_type == "text":
        t = str(d.get("text") or "")
    elif msg_type == "post":
        # 富文本：content 是段落数组（每段是一串 segment），段内不加分隔符
        # 直接拼接（segment 的 text 字段自带必要的空格/标点邻接），段落间
        # 用换行——11-14 实测长文档粘贴成 post 后若不分段会整篇拍成一行，
        # 表格/列表结构全丢，Claude 读不出层次
        lines = []
        for para in d.get("content") or []:
            if not isinstance(para, list):
                continue
            seg_texts = [seg.get("text") for seg in para
                        if isinstance(seg, dict) and isinstance(seg.get("text"), str) and seg.get("text")]
            line = "".join(seg_texts).strip()
            if line:
                lines.append(line)
        t = "\n".join(lines)
        if not t:
            # content 形态不是预期的段落数组（旧 bug 兜底）：退回扁平抽取，
            # 好歹不丢文本
            out = []

            def _walk(n):
                if isinstance(n, dict):
                    if isinstance(n.get("text"), str) and n["text"].strip():
                        out.append(n["text"])
                    for v in n.values():
                        _walk(v)
                elif isinstance(n, list):
                    for v in n:
                        _walk(v)

            _walk(d)
            t = " ".join(out)
    elif msg_type == "interactive":
        # 转发卡片（11-28 实测定谳）：2.0 卡片被转发时 content = {"title",
        # "elements", "user_dsl"}——user_dsl 是**完整卡片 JSON 字符串**（真实内容），
        # elements 只是旧客户端兼容层（实测 text 全是"请升级至最新版本客户端"
        # 占位，不能用）。1.0 卡片/异常形态可能没有 user_dsl：降级抽 title+
        # elements。user_dsl 解析出的卡片复用 _card_text 抽 markdown/div 文本。
        out = []
        dsl = d.get("user_dsl")
        if isinstance(dsl, str) and dsl.strip():
            try:
                inner = json.loads(dsl)
                if isinstance(inner, dict):
                    header = (inner.get("header") or {}).get("title") or {}
                    htc = header.get("content")
                    if isinstance(htc, str) and htc.strip():
                        out.append(f"【{htc}】")
                    _card_text(inner.get("body") or inner, out)
            except json.JSONDecodeError:
                pass
        if not out:
            title = d.get("title")
            if isinstance(title, str) and title.strip():
                out.append(f"【{title}】")
            _card_text(d.get("elements") or d, out)
        # 占位卡过滤：elements 兜底抽到的"请升级至最新版本客户端"不是内容
        t = "\n".join(x for x in out if x.strip()
                      and x.strip() != "请升级至最新版本客户端，以查看内容")
        if not t:
            t = "[一张卡片（无可抽取文本，可能是纯图片/交互组件）]"
    elif msg_type == "todo":
        # 任务卡（飞书待办，11-19 实样）：content = {"task_id","summary","due_time"}，
        # summary.content 是 post 同款段落数组——复用段落抽取
        sm = d.get("summary") or {}
        lines = []
        tt = (sm.get("title") or "").strip() if isinstance(sm.get("title"), str) else ""
        if tt:
            lines.append(f"待办：{tt}")
        for para in sm.get("content") or []:
            if not isinstance(para, list):
                continue
            line = "".join(seg.get("text") for seg in para
                           if isinstance(seg, dict) and isinstance(seg.get("text"), str)).strip()
            if line:
                lines.append(line)
        t = "\n".join(lines)
    elif msg_type in ("share_chat", "share_group"):
        # 群/频道名片：content 只有 chat_id 之类标识，拿不到群名——占位说明
        t = "[分享了一张群/频道名片（bot 拿不到名片内容）]"
    else:
        t = f"[{msg_type or '未知'} 类型消息，无法摘录原文]"
    t = re.sub(r"@_user_\d+", "", t).strip()
    return t


def _merge_forward_to_prompt(content_str: str) -> str:
    """合并转发聊天记录（merge_forward）→ 结构化 prompt。

    官方文档站 SPA 拿不到实样，结构按社区已知形态防御式解析：content 顶层
    {"title", "list"}，list 是子消息数组（可能是 JSON 字符串形态需二次解析）；
    每条子消息 {"sender_id"(dict或str), "create_time"(ms), "message_type", "content"}。
    任何形态出入都走兜底（原文 JSON 进 prompt），且 on_message 分发时落原始
    content 日志，上线重发一条即可校准真实结构。
    """
    try:
        d = json.loads(content_str or "{}")
    except json.JSONDecodeError:
        return f"[聊天记录] 消息体解析失败，原始内容：\n{content_str}"
    if not isinstance(d, dict):
        return f"[聊天记录] 非常规消息体，原始内容：\n{content_str}"
    title = str(d.get("title") or "").strip() or "（无标题）"
    raw = d.get("list")
    if isinstance(raw, str):   # list 字段字符串化形态（社区反馈存在）
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = None
    if not isinstance(raw, list):
        return (f"[聊天记录 · {title}] 子消息列表形态不符预期（可能 bot 侧结构"
                f"需校准），原始消息体：\n{content_str[:2000]}")
    lines, members, order = [], {}, []
    total = len(raw)
    for it in raw:
        if not isinstance(it, dict):
            lines.append(f"· {it!r}")
            continue
        # 发送者聚合：同 ID 同成员序号（open_id 对 Claude 无意义，成员A/B 可读性强）
        sid = it.get("sender_id")
        if isinstance(sid, dict):
            sid = sid.get("open_id") or sid.get("union_id") or json.dumps(sid, ensure_ascii=False)
        sid = str(sid or "")
        if sid not in members:
            members[sid] = f"成员{chr(ord('A') + len(order))}"
            order.append(sid)
        who = members[sid]
        ts = it.get("create_time")
        hm = ""
        try:
            hm = datetime.fromtimestamp(int(ts) / 1000).strftime("%H:%M") + " " if int(ts) > 0 else ""
        except (TypeError, ValueError, OSError):
            pass
        sub_type = str(it.get("message_type") or "")
        sub_content = it.get("content")
        if not isinstance(sub_content, str):
            sub_content = json.dumps(sub_content, ensure_ascii=False) if sub_content is not None else ""
        body = _parent_text_from_message(sub_type, sub_content)
        if sub_type not in ("text", "post", "interactive"):
            # 占位类型补充标注（[图片] [文件: xxx]），_parent_text_from_message 的
            # 兜底文案是给引用回复的，聊天记录场景信息要更具体
            try:
                sub = json.loads(sub_content or "{}")
            except json.JSONDecodeError:
                sub = {}
            if sub_type == "image":
                body = "[图片]"
            elif sub_type == "file":
                body = f"[文件：{sub.get('file_name') or '未命名'}]"
            elif sub_type == "merge_forward":
                body = "[嵌套聊天记录]"
            elif sub_type == "audio" or sub_type == "media":
                body = f"[{sub_type} 语音/媒体]"
            else:
                body = f"[{sub_type or '未知'} 类型消息]"
        lines.append(f"{who} {hm}{body}".strip())
    if len(lines) > 300:   # 超长截断（子消息数上限；正常聊天记录到不了这个量）
        lines = lines[:300] + [f"…（共 {total} 条，已截断）"]
    return (f"[聊天记录] 用户转发了合并聊天记录「{title}」，共 {total} 条：\n"
            + "\n".join(lines)
            + "\n请阅读这段聊天记录（用户可能基于它提问或交代任务）。")


def _fetch_quoted_text(message_id: str) -> str:
    """按 message_id 拉被引用原消息的文本（本 SDK 版本响应体在 items[0].body.content）。
    全程容错：拉不到/权限不够/已删除 → 空串，调用方按普通消息发。"""
    try:
        req = GetMessageRequest.builder().message_id(message_id).build()
        resp = bot.api.im.v1.message.get(req)
        if not (resp and resp.success() and resp.data and resp.data.items):
            return ""
        m0 = resp.data.items[0]
        body = getattr(m0, "body", None)
        return _parent_text_from_message(m0.msg_type or "",
                                         (body.content if body else "") or "")
    except Exception as e:
        bot.log(f"[引用回复] 原消息拉取失败（降级为普通消息）: {e!r}")
        return ""


def _quoted_prompt(quote: str, reply: str) -> str:
    """引用回复最终 prompt：原消息正文 + 分隔线 + 用户回复。过长截断保护上下文。"""
    quote = (quote or "").strip()
    if len(quote) > 800:
        quote = quote[:800] + "……（原消息过长已截断）"
    return ("[引用回复] 用户在飞书里引用回复了一条消息（原消息可能是机器人或用户自己发的），"
            "请结合原消息理解下面的回复内容：\n"
            "————— 引用的原消息 —————\n"
            f"{quote}\n"
            "————— 用户的回复 —————\n"
            f"{reply}")


def _run_task_with_quote(chat_id: str, text: str, parent_mid: str) -> None:
    """引用回复的任务线程：拉原消息拼 prompt 后照常执行（拉不到就退回纯回复文本）。"""
    quote = _fetch_quoted_text(parent_mid)
    bot.run_task(chat_id, _quoted_prompt(quote, text) if quote else text)
