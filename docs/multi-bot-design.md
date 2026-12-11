# 单进程多 Bot 设计方案（12-11 更新版）

（feature/multi-bot 分支；12-08 首版设计经实证，12-11 用户拍板两个分叉点后定稿）

## 0. 需求复述

- 单进程跑**多个飞书 bot 应用**（各自 APP_ID/APP_SECRET、各自 WS 长连接）；
- 一份代码、一份状态，多 bot 互通（roster、调度、跨会话转投、任务体系）；
- **两个独立飞书应用**（用户 12-11 确认），不是同一应用的两个群；
- **同群双拉防护：按 @ 提及路由**——一个群被拉了两个 bot 时，消息 @ 了谁谁响应（用户 12-11 拍板）。

## 1. 技术风险实证（全部已跑，12-08+12-11 复核）

| 实验 | 结论 |
|---|---|
| 双线程双 `ws.Client` | **不可行**：SDK 模块级全局 loop（`ws/client.py:35`，v1.7.5 复核仍在），第二个实例报 `This event loop is already running` |
| 单 loop 多 client 自组装（`_connect` + `_ping_loop` + `_select`） | **可行**：真凭据 client 与失败 client 并存互不干扰 |
| 裸 `_reconnect` task 容错 | 遇 `ClientException` 会死——需自包容错循环 |
| SDK 观察钩子 | v1.7.5 `ws.Client` 自带 `on_reconnecting`/`on_reconnected` 观察钩子（12-11 实读源码确认），per-bot 活性追踪直接可用，不用自己打点 |
| `bot/v3/info` | 实测可用（12-11 真跑：tenant_access_token → app_name/open_id 全拿到）——per-bot open_id（@ 路由用）启动时拉一次 |

## 2. 架构

### 2.1 配置（.env，名字式，向后兼容单 bot）

```
FEISHU_BOTS=main,aux               # bot 名清单（逗号分隔，空=回退单 bot 零迁移）
FEISHU_BOT_MAIN_APP_ID=...
FEISHU_BOT_MAIN_APP_SECRET=...
FEISHU_BOT_AUX_APP_ID=...
FEISHU_BOT_AUX_APP_SECRET=...
```

- 无 `FEISHU_BOTS`：现有 `FEISHU_APP_ID/FEISHU_APP_SECRET` 单 bot，**行为与今天完全一致**；
- `FEISHU_BOTS=main`（单名）：等价单 bot，凭据从带名键读，回退无名键；
- 兼容映射：单 bot 模式下无名键依旧生效；多 bot 模式里 `FEISHU_BOT_<NAME>_*` 缺失的 bot 启动报错（列明缺哪个键）但不拖垮其他 bot。

### 2.2 实例与路由（核心）

```
_BOTS: {name: {"api": lark.Client, "ws": ws.Client, "open_id": str}}
```

- 每 bot 一个 API 客户端（发送身份）+ 一个 WS 客户端（收事件）+ 启动时 `bot/v3/info` 拉的 open_id（@ 路由与自我识别）；
- **chat → bot 路由表** `_chat_bots`（chat_id → name）：
  - 登记：`on_message` 首见聊天时（该消息来自哪个 bot 的 WS，聊天归谁）+ 落盘 `data/chat_bots.json`（重启保持）；
  - **升级（12-11）**：`@ 提及改归属`——群里 @ 的 open_id 属于另一个 bot 时，本条消息转给那个 bot 处理并**更新路由表**（用户意图明确：换 @ 对象=换管家）。
- **发送统一 `_api_for(chat_id)`**：19 处 `api.` 调用点机械替换（全部有 chat 上下文，逐一核对过：`_post_message`/`send_file`/`_chat_name`/`_maybe_auto_listen`/`_chat_announcement_text`/`_delete_message`/`_freeze_choice_card`/`_patch_progress`/`_observe_loop`/`_hud_rebuild`/`_hud_patch`/`_ingest_file_worker`/`handle_command`/`_fetch_quoted_text`）；3 处签名需补 chat_id 参数（`_freeze_choice_card`/`_patch_progress`/`_fetch_quoted_text`，调用方都有 chat_id 在手）；
- 未登记的聊天回退默认 bot（名单第一个；单 bot 模式行为不变）。

### 2.3 同群双拉防护（12-11 新增，用户拍板）

现单 bot 的判定 `if not (msg.mentions or listen)` 只看"有人 @ 任何 bot"——同群双拉时两个 bot 都会响应。

**规则（text 消息）**：
1. 路由表已有归属 → 只有归属 bot 的 `on_message` 继续，另一个 bot 的事件直接 return（不看 mentions）；
2. 无归属（首条消息）→ **@ 提及判定**：`mentions` 里谁的 `id == 自己 open_id` 谁接；两个都被 @（或都没被 @）时名单靠前的接并登记；
3. `listen` 群（免 @）只认路由表归属——开启 listen 的群必须先有归属（@ 过一次）。

**非 text 消息（file/image/merge_forward/卡片转发）**：无 @ 机制，只认路由表归属 bot。文档写明：文件类消息跟着群管家走。

**`@ 提及改归属`**：已归属 A 的群里 @ B——B 接这条消息，且群管家换成 B（落盘）。A 的事件 return。防手滑：只认 mentions 里明确 @ 的，不认文本里出现 bot 名。

### 2.4 互通（单进程共享 dict，免费拿到）

| 能力 | 互通方式 |
|---|---|
| 会话/任务/运行态 | `_sessions`/`_running`/调度表/roster/qa 全局共享 ✓ |
| 跨 bot 转投 | `/msg B 群` → run_task 注入 B 群 → 发送自动按路由表用 B bot 身份 ✓ |
| relay/perm 通道 | 单进程单端口 ✓（分身连回进程，发送身份由路由表决定） |
| roster 在线状态 | 两个 bot 的分身同在 `_running` ✓ |
| 任务登记表/HUD/观察 | chat_id 全局唯一，无需分 bot ✓ |

### 2.5 已知边界

1. **task_mcp.py**（独立进程直调 API，任务创建提示消息）：读 `chat_bots.json` + 多凭据按聊天选身份（一期做——不做则 B bot 群的任务提示静默失败，代码已有容错，但体验残缺；改动 ~20 行）；
2. **notify.py**（桌面 hook 通知）：同理按 `desktop_route/notify_target` 的 chat_id 选身份（一期做，~15 行）；
3. **WS 看门狗 per-bot 活性**（P2）：一期沿用全局判据（一条死一条活的盲区与现状半开风险同级）；`on_reconnecting`/`on_reconnected` 钩子已在 12-11 实读确认存在，P2 挂钩子即可；
4. boot 通知目标（`boot_notice_target.json`）若属于第二 bot：`_api_for` 未登记回退默认 bot → 发送失败。一期加一行：boot 通知前按目标 chat 查路由表选身份。

## 3. 改动量与分期

- **一期（本次，~400 行）**：
  1. 配置解析（`FEISHU_BOTS` 名单 + per-bot 凭据 + 单 bot 回退）
  2. `_BOTS` 实例化（api/ws/open_id）+ `_api_for(chat_id)` 路由（19 处替换 + 3 个签名补参）
  3. `_chat_bots` 路由表（首见登记 + @ 提及改归属 + 落盘）
  4. on_message 多 bot 封装（闭包捕获 bot 名 + 同群双拉防护）
  5. `_multi_start`：单 loop 跑全部 WS（SDK 私有方法封装一处 + 自包容错）
  6. main() 启动序列（双 bot 横幅 / boot notice 分 bot / orphan 清理不变）
  7. task_mcp/notify 身份路由（按 chat_id 选凭据）
- **P2**：看门狗 per-bot 活性钩子、`/bots` 管理命令（查多 bot 连接状态）
- **测试面**：单 bot 回退回归（全量既有单测 37 套 + 仿真）+ 双 bot 新单测（配置解析/路由表/双拉防护纯逻辑 + `_multi_start` 打桩）+ 双 bot 打桩端到端（假凭据第二实例走重连容错路径）

## 4. 风险（如实）

1. **SDK 私有方法依赖**（`_connect`/`_ping_loop`/`_select`/`_reconnect`）：封装在 `_multi_start` 单一函数，SDK 升级只改一处；v1.7.5 实测可行；
2. 重连容错必须自包（12-08 实验实证裸 task 会死）；
3. 同群双拉的 file/image 类消息无 @ 机制，靠路由表归属（首条消息必须是文本 @——真实场景中拉群后总会说话，边界可接受）；
4. 一期看门狗盲区：双 bot 一活一死检测不到死的那条，与现状单 bot 半开风险同级，P2 收口。
