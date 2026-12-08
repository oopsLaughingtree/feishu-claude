# Token 预算管理 — 设计方案

（feature/token-budget 分支，12-08；需求来自用户原话，编排器 = bot.py）

## 0. 需求复述（对齐口径）

- 用户**输入消息时**可声明**本轮（round/回合）的 token 预算**；
- 编排器**实时监控**本轮消耗，并在**前端（飞书）展示**；
- 预算超标后让 Agent **优雅退出**（不是硬杀——要能收尾总结）；
- 退出后用户可以**改预算再续跑**。

## 1. 机制取证（现成部件盘点，全部已实证存在于 bot.py）

| 部件 | 现状 | 与预算功能的关系 |
|---|---|---|
| usage 事件流 | `_session_reader` 已逐事件解析 assistant 的 usage（`slot["last_usage"]`，HUD 在用）；result 事件是整回合累计值 | **实时累加点 = reader 的事件循环**，零新增采集成本 |
| stdin 注入通道 | 工具间隙可注入（`_task_remind`/`_task_nag`/`_maybe_auto_listen` 提示全走这条路） | **优雅退出的指令通道**：注入收尾指令，分身在工具间隙读到 |
| 强杀兜底 | `kill_task` + `slot["reason"]` 语义分支（stop/timeout/idle…各有收尾文案） | 预算超限强杀 = 新增一个 reason 值，复用整套收尾文案机制 |
| 前端实时位 | quiet 状态卡 `_progress_loop`（0.5s 刷帧，实时性最好）；HUD 卡（回合级刷新，已渲染 usage 数据） | 预算进度的两个展示位，渲染代码成熟 |
| 续跑 | `run_task` 天然双路：活进程 stdin 续 / 回收后 `--resume` 拉起（收尾总结已在转录里） | **改预算续跑 = 更新预算 + 正常发消息**，续跑链路零改动 |
| usage 防污染 | HUD 的双计防御（网关 input/cr 并存比例>0.6 取 max，11-19 实证） | 预算累加用同款防御 |

## 2. 设计

### 2.1 预算语法与存储

- **消息内联声明**（round 级，第一期）：正则 `预算[:：\s]*([0-9.]+)\s*([kmKM]?)`，
  例：`跑一下全量回归 预算 50k`、`对比基线（预算:1.5m）`。
- 解析后从 prompt 中**不剥离**（保留语义，仅提取数值）。
- slot 新增三键（回合生命周期，result 时清零）：
  - `budget_tokens`：本轮预算（None = 无预算，保持现状语义）
  - `budget_used`：已消耗（reader 逐 usage 事件累加）
  - `budget_stop`：优雅退出已触发的幂等标志

### 2.2 消耗口径

- 每事件累计 `input_tokens + cache_read + cache_write + output_tokens`（全口径 tokens，第一期按 token 不按金额）。
- 网关双计防御与 HUD 同款（in/cr 并存且 min/max>0.6 时总量取 max）。

### 2.3 实时展示

- **quiet 状态卡**：正文追加行 `💰 32.1k / 50k（64%）`；≥80% 行前加 ⚠️（状态卡已有
  模板色/标题机制，劣化变黄红同理可挂）。
- **HUD 卡**：追加预算行（回合级刷新，HUD 的 `_hud_record` 已拿全 usage）。
- 非 quiet：第一期不占流式卡（改动重）；/status 面板显示当前预算与消耗兜底。

### 2.4 超标优雅退出（核心状态机）

```
reader 每收到 usage 事件:
    used += usage(防双计)
    if budget and used >= budget and not slot["budget_stop"]:
        slot["budget_stop"] = True                # 幂等
        注入收尾指令（stdin 工具间隙）:
          "[预算控制] 本轮 token 预算已用尽（用了 X / 预算 B）。停止开始新的
           工作，立即就地收尾：①当前进展与结论 ②还剩什么没做 ③一句话即可。
           不要再发起新的工具调用。此指令由外部预算控制器触发，不用回复用户。"
        起 Timer(BUDGET_KILL_GRACE=60s，可配):
            if 分身仍未退出（in_turn）:
                kill_task(reason="budget")         # 兜底强杀
                send_text("⚠️ 预算超限已强制中断（收尾指令 60s 未完成）——
                          已完成的部分和分身的收尾总结都在上下文里；
                          改预算后发消息即可续跑。")
优雅路径: 分身读到注入 → 收尾 → result 正常闭合 → reason 不变（正常回执）
```

- 竞态注意：收尾指令注入后分身仍会跑一段（收尾本身耗 token）——**超软限**：达标即触发但
  允许收尾的额外消耗（预期 < 预算 5%），不强拦收尾输出。
- 与"每消息一张新卡"（12-02）的代数机制兼容：budget_stop 挂 slot，跨卡不丢。

### 2.5 改预算续跑

- 用户新消息**带新预算**（如 `预算 100k 继续`）→ 解析更新 `slot.budget_tokens`、
  清 `budget_stop` → 消息照常注入（活进程直接续；被中断/回收的走 run_task 拉起，
  转录里的收尾总结天然成为续跑上下文）。
- 不带预算的消息 = 本轮无预算（回到现状语义）。

## 3. 实现落点

| 文件/函数 | 改动 |
|---|---|
| bot.py `_parse_budget` | 新纯函数（正则提取），进 selfcheck 单测 |
| bot.py `run_task` | 建 slot 时解析消息预算写入 |
| bot.py `_session_reader` | usage 事件累加 + 超标检测（含防双计） |
| bot.py `_progress_loop` / `_hud_card` | 渲染预算行 |
| bot.py reader 收尾 | `reason=="budget"` 的文案分支 |
| 常量 | `BUDGET_KILL_GRACE=60`（.env 可配） |

估工作量：核心 ~150 行 + 单测 10 项 + 打桩端到端（reader 累加/优雅注入/兜底强杀/改预算续跑）。

## 4. 风险与边界（如实）

1. **粒度是事件级不是请求前**：检查发生在 usage 事件到达后——单个大请求（超长 context）
   可能一次性超出预算一段才被拦。请求前预判需要 PreToolUse 估 token（CLI 无便宜的
   精确口），第一期接受此粒度（超出的量 ≤ 一个请求的量）。
2. **收尾本身消耗**：优雅路径的收尾 token 计入本轮（超软限），报告里如实展示
   used 可 > budget——语义是"预算触发点"而非"硬顶"。
3. **口径是 tokens 不是计费金额**：cache 读写的计价权重不同，`$` 口径留二期。
4. **quiet 展示实时（0.5s 帧）**：非 quiet 聊天的实时位第一期只有 /status（快照）。

## 5. 分期

- **P1（本方案）**：round 级预算 + quiet/HUD 展示 + 优雅退出（注入+兜底强杀）+ 改预算续跑
- **P2（可选）**：聊天级默认预算（/budget 命令）、金额口径（$ 与 token 双显）、
  预警线变黄（80%）、PreToolUse 请求前预估
