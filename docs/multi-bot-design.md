# 单进程多 Bot 设计方案

（feature/multi-bot 分支，12-08；用户定调：一份代码控制、两个 bot 互通）

## 0. 需求复述

- 单进程跑**两个飞书 bot 应用**（各自的 APP_ID/APP_SECRET）；
- 一份代码、一份状态，两 bot **互通**（roster、调度、跨会话转投、任务体系）；
- 各自的群各自收发（A 群拉 A bot、B 群拉 B bot）。

## 1. 技术风险实证（两个实验，已跑）

| 实验 | 结论 |
|---|---|
| 双线程双 `ws.Client` | **不可行**：SDK 模块级全局 loop（`ws/client.py:35`），第二个实例报 `This event loop is already running` |
| 单 loop 多 client（自组装 `_connect`+`_ping_loop`+`_select`） | **可行**：真凭据 client 与失败 client 并存互不干扰；次生发现：裸 `_reconnect` task 遇 `ClientException` 会死（需自包容错循环） |

方案 B 落定：main 用 `_multi_start(clients)` 在**同一个 loop** 上跑全部 bot 的 WS（SDK 私有方法封装成一层，升级只改一处）。

## 2. 架构

### 2.1 配置（.env，名字式，向后兼容单 bot）

```
FEISHU_BOTS=main,aux              # bot 名清单（逗号分隔）
FEISHU_BOT_MAIN_APP_ID=...
FEISHU_BOT_MAIN_APP_SECRET=...
FEISHU_BOT_AUX_APP_ID=...
FEISHU_BOT_AUX_APP_SECRET=...
```

无 `FEISHU_BOTS` 时回退现有 `FEISHU_APP_ID` 单 bot 模式——**零迁移成本，现有部署不受影响**。

### 2.2 实例与路由（核心）

- `_BOTS: {name: {"api": lark.Client, "ws": ws.Client}}`（每 bot 一个 api 客户端）
- **chat → bot 路由表** `_chat_bots`（chat_id → name）：`on_message` 首次见到聊天时登记（该消息来自哪个 bot 的 WS，聊天就归谁）+ 落盘 `data/chat_bots.json`（重启保持）；
- **发送统一走 `_api_for(chat_id)`**：20 处 `api.` 调用点全部机械替换（发送/卡片/pin/文件下载/群信息——全部有 chat 上下文）；未登记的聊天回退默认 bot（单 bot 模式行为不变）。

### 2.3 互通（单进程共享 dict，免费拿到）

| 能力 | 互通方式 |
|---|---|
| 会话/任务/运行态 | `_sessions`/`_running`/调度表/roster/qa 全局共享 ✓ |
| 跨 bot 转投 | `/msg B 群` → run_task 注入 B 群 → 发送自动按路由表用 B bot 身份 ✓ |
| relay/perm 通道 | 单进程单端口 ✓（分身连回的是进程，发送身份由路由表决定） |
| roster 在线状态 | 两个 bot 的分身同在 `_running` ✓ |

### 2.4 已知边界与次生改造

1. **同一群只拉一个 bot**（双拉会双回复）——文档写明；
2. `task_mcp.py`（独立进程，直调 API 发任务提示消息）：需读 `chat_bots.json` + 多凭据按聊天选身份（**P2**——不做则 B bot 群的任务提示消息静默失败，容错已有）；
3. `notify.py` 同理（P2，桌面通知按目标聊天所属 bot 走）；
4. **WS 看门狗升级**：现有判据（443 出站连接+`_ws_ev` 推送时刻）只感知"至少一条 WS 活着"——**一条死一条活检测不到死的那条**。用 SDK 现成的 `on_reconnecting`/`on_reconnected` 钩子做 per-bot 活性追踪，看门狗按"任一 bot 卡死超阈值"判死（P2，一期先沿用全局判据——半开风险与现状相同）；
5. `_chat_name` 缓存/任务登记表按 chat_id 分键——chat 全局唯一，无需分 bot ✓。

## 3. 改动量与分期

- **P1（核心可用，~250 行）**：配置解析 + `_BOTS` 实例化 + `_api_for` 路由（20 处替换）+ `_chat_bots` 登记（内存+落盘）+ `_multi_start`（SDK 封装+重连容错）+ on_message 带归属
- **P2（~120 行）**：task_mcp/notify 身份路由、看门狗 per-bot 活性、`/backend` 式的 bot 管理命令（查两 bot 状态）
- 测试面：单 bot 回退回归（全量 selfcheck）+ 双 bot 打桩端到端（假凭据第二实例走重连容错路径+chat 路由正确选身份）

## 4. 风险（如实）

1. **SDK 私有方法依赖**（`_connect`/`_ping_loop`/`_select`/`_reconnect`）：封装在单一函数里，SDK 升级只改一处；已实测当前版本可行；
2. 重连容错要自包（实验 2 实证 ClientException 杀死裸 task）；
3. 一期看门狗盲区（2.4.4）：双 bot 一活一死的窗口期与现状单 bot 半开风险同级，P2 收口。
