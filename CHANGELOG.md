# 更新日志

飞书机器人桥接本地 Claude Code（bot.py 单进程多线程，WS 长连接，分身=长驻 `claude -p --input-format stream-json` 进程）。
每条提交同步 GitHub（Laughingtree652/feishu-claude）。时间倒序。

---

## 2026-12-01

### bot.py 层次化拆分（refactor/bot-split 分支，9 步提交；纯结构移动，行为不变）
- **结构**：bot.py 6060 行/296 个顶层名 → 主模块 2993 行 + 9 个功能子模块 + 1 个路径锚点模块。bot.py 保留契约三件套：**共享态**（会话/任务/排队/待决策等全部状态字典+锁+save_*）、**命令分发**（handle_command/on_message/dispatch_text）、**main**；功能块各归其位：`bot_messaging`（发送原语+消息文本抽取）、`bot_cards`（待决策卡+权限通道+桌面路由）、`bot_progress`（quiet 状态卡+轨迹）、`bot_sessions`（会话视图/摘要/观察/roster/qa）、`bot_hud`、`bot_schedule`、`bot_ingest`（文件接收）、`bot_provider`、`bot_paths`（路径常量，破循环 import 锚点）。
- **打桩语义双向兼容的机理**：子模块顶部 `import bot`、函数体 `bot.X` 延迟访问共享态；bot.py 侧把子模块公共名 re-export 回 bot 命名空间。两个方向的调用点运行时都在 `bot.__dict__` 里解析名字——外部 `bot.send_text = fake` 打桩替换条目后两边同时生效。唯一禁令：子模块绝不用 `from bot import X`（会把绑定复制进子模块局部命名空间，打桩对子模块失效）。
- **等价性证明**（每步 commit 前全跑）：① `tests/reflint.py` 新增的纯 ast 静态检查——全模块函数体裸名可解析性 + 子模块 `bot.X` 必须 ∈ bot.py 顶层名集合（漏改的跨模块引用是运行时才炸的 NameError，py_compile/import 冒烟都抓不到）；② 顶层定义守恒验证——拆分前 296 = 拆分后 10 模块并集 296，零丢失零多余；③ selfcheck 34 项全绿（提取逻辑多文件化改造后自动感知子模块）；④ py_compile + import 冒烟（关键共享对象身份断言：`bot._choices is bot_cards._choices` 等）。reflint 实战抓到 1 个真 bug：`_choices: dict = {}` 是 AnnAssign，搬移脚本漏搬且残留定义会在 re-export 后执行、用空字典覆盖共享对象（静默双字典分裂）——已修并记入脚本教训。
- **待办**：真实消息冒烟（连飞书跑一轮）随下一批功能重启验证一起做；`python bot.py` 启动命令不变，外部（restart.ps1/notify.py/perm_gate.py 等按文件名引用 bot.py 的组件）零影响。

## 2026-11-27

### 会话级供应商绑定 /provider local（5fa0b5a）
- **用法**：`/provider local <序号|名称>` 把 cc-switch 里的某个供应商绑定到本聊天（只影响本聊天的分身）；`/provider local` 查看绑定状态，`/provider local reset` 解绑回全局。绑定按名字引用，cc-switch 里改了该供应商的 key/base 自动跟着走。
- **机制**：绑定存 `data/chat_providers.json`（chat_id → 供应商名，实时从 cc-switch 库解析；供应商被删自动清死绑定回全局）。spawn 时把绑定供应商的 env 直接盖进子进程环境变量——环境变量优先级高于 settings.json（冒烟实证 `--settings` 注入不覆盖全局），全局配置、cc-switch 状态、其他聊天零影响。污染存档/OAuth 形态拒绑，沿用全局切换同一套体检。绑定/解绑均回收空闲分身，下一条消息即用新供应商。
- **技术背景**：全局 `/provider` 切换是整块换 settings.json 的 env，所有聊天共用一个 key；CLI `--settings` 参数的 env 实测不覆盖全局 settings.json，环境变量才是更高优先级。

## 2026-11-26

### 群公告角色注入（060c1df）
- **用法**：把角色设定写进群公告，即成为该群 bot 的人格/职责提示词；改公告立即生效（下一条消息切换角色），零命令零重启。
- **机制**：每次写消息前现拉公告拼在消息头部（`[本群设定——…]` + 公告文本 + 用户消息）；三层缓存（5 分钟 TTL 零 API / revision 未变只 Get 不拉块 / 变了才拉全量块）；网络异常静默退缓存旧文本，绝不阻塞消息链路；空公告零注入。
- **技术背景**：新版公告是 docx 云文档形态，旧 `im.v1` 接口报 232097 拒读；走 `docx.v1` 域（Get 拿 revision、List 拿内容块），权限 `im:chat.announcement:read`。

## 2026-11-25

### quiet 状态卡活动轨迹（c07f69e）
- quiet 模式的转圈卡正文里滚动展示最近 6 步活动（🔧 工具摘要 / 💬 回复截断 / ⏸ 等权限确认），聊天区零打扰——一眼看到 agent 在干什么，不用翻零散消息。带 `_progress_lock` 跨线程保护，新卡清空轨迹。

### 闲置回收延长至 1 小时 + /idle 调控（c5f48fe）
- 全局默认 15 分钟 → 60 分钟（`.env SESSION_IDLE_TIMEOUT=3600`）：消除 `--resume` 冷启动、SendMessage 即时响应；代价是闲置进程内存驻留。
- **`/idle [分钟]`**：聊天级设置（1~1440 / reset 恢复默认 / 查看显示来源），立即生效，`data/idle_timeouts.json` 持久化。不同群可不同策略。

### 跨会话协作稳定命名（3912233）
- **根因**：CLI 自动派生的会话显示名绑定进程实例，bot 闲置回收重建进程后名字漂移，协作方 SendMessage 报"找不到"（转录实证 agent 自述"换代现役名"）。
- **修复**：spawn 时显式传 `--name feishu-{群ID后6位}`（chat_id 做种子，换绑不变）；跨 `--resume` 重启名字稳定（实测 nameSource 变 user）。`/status` 面板新增「协作名」一行。

## 2026-11-24

### 任务来源具体到群聊（5231e52）
- agent 建的任务标题带群名：`[Feishu-claude Dev] 任务名`，描述首行「来源：群名｜[项目·会话]」双定位。
- 技术定谳：Task origin 第三方不可定制（显式传会覆盖默认应用来源标记），正确姿势=不传 origin（飞书自动标「来自 Claude Bot」）；群名走 `im.v1.chat.get` + 磁盘缓存。

### agent 飞书任务跟踪工具面（2a7dc80）
- 新增 `task_mcp.py` MCP server，agent 获得三个工具：`create_task`（建任务挂「Claude 任务」清单+指派用户+群名溯源）/ `update_task`（阶段进展带时间戳追加进任务描述）/ `complete_task`（置完成+结论）。
- 直调 Task API 不经 bot 进程，bot 重启无影响；所有权限模式挂载（bypassPermissions 也可用）；聊天区只在创建/完成发轻提示。
- **`/tasks`**：列本聊天的任务（倒序/状态/跳转链接）。总览=飞书任务中心「Claude 任务」清单。
- 场景 2（用户建任务指派、agent 领任务）待细化流程。

### 间隔监控调度 every + 静默协议（05c84cd）
- **`/schedule every 30m <指令>`**：每 N 分钟检查一次（Nm/Nh）。
- **静默协议**：注入头部带结构化约定——状态无变化模型只回 `[NO-CHANGE]`，bot 抑制转发（删流式卡+不发文本+兜底堵口），聊天区零痕迹；有变化正常详细汇报。✅ 完成回执照发（转圈卡定格=轮询存活心跳）。
- 调度表 kind 字段区分 daily/every，旧条目完全兼容。

### 启动清理孤儿 claude 子进程（167ce7e）
- **根因**：bot 自杀/重启只杀自己，spawn 出的 claude 子进程变孤儿存活；新 bot 对其一无所知，下条消息对同一会话再起一个进程 → 双进程并发写同一转录（11-24 凌晨事故实锤）。
- **修复**：启动时按 `FEISHU_BOT_CHILD=1` 环境变量标记扫描识别，按树根 taskkill 整树清理。

### HUD 上下文取数源定谳修复（f560658）
- **根因**：`result.usage` 是整回合所有 API 调用的累计值（长回合 100+ 次调用累加出 7991% 荒谬读数），不是回合末上下文。
- **修复**：reader 记录回合内最后一个 assistant 事件的 usage（=真实上下文）优先取用；写新消息清零；超窗物理钳制兜底。历史污染数据已清洗（168 剔 85，带备份）。

### 回合回复 result 字段空值兜底（ce495d0）
- **根因**：GLM 网关组合下 `result` 事件的 result 字段恒为空——quiet 聊天回复唯一出口就是这个字段，恒空 = 永远只收到「✅ 完成」没有答案。
- **修复**：reader 记录回合末 assistant 文本块，收尾时 result 字段为空则用它兜底补发；去重保护非 quiet 不双发。

## 2026-11-23

### 定时注入防模型自建调度（4488e05）
- 首条真实定时任务触发后，模型自调 CronCreate 建了重复的每日 durable 任务（"每天"被理解成自己该建的频率）。
- 修复：注入时包裹调度上下文前缀，明说外部调度器存在，禁止模型自建定时器。

## 2026-11-20

### 定时探索任务 /schedule（7213597）
- **`/schedule daily 08:30 <指令>`**：每天到点把指令注入本聊天绑定的会话（--resume 跨次记忆 → 增量日报成立）；`list / off|on / del` 管理；持久化重启不丢；错过 12h 内补跑一次。
- 进程不需保活：到点 --resume 拉起，跑完闲置回收自动收。

## 2026-11-19

### HUD 网关双计防御（7a02fd5）
- 自定义网关把同一批 token 同时塞进 input_tokens 和 cache_read_input_tokens（官方口径互斥），单回合虚高 2 倍（Context 450% 报障根因之一）。
- 检测特征：两字段都>0 且较小值/较大值>0.6 → 取 max 而非求和。

## 2026-11-15

### 命令/确认回执丢线程（557b9ad）
- dispatch_text 三处在 WS 回调线程里同步执行阻塞发送（最坏 15s+），堵住期间全部聊天消息延迟。
- 修复：全部丢 threading.Thread 异步执行。

## 更早

见 git log（`git log --oneline`）。关键历史节点：
- **2026-11-14**：API 报错重试实时提示（stdout `system/api_retry` 事件接入状态卡）；富文本 post 消息接收；合并转发聊天记录接收。
- **2026-11-12**：会话监控 HUD 置顶卡（/hud）；飞书文件接收（PDF/docx 文本层抽取）。
- **2026-11-10**：撤回消息处理（记账+三分支）；状态卡判死改退避。
- **2026-11-08**：问答档案 /qa 三件套；引用回复带原文。
