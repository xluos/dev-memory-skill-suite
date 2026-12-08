---
name: dev-memory-board
description: 读写当前仓库+分支的实时协同白板（board.md / board-state.json）。多会话并行开发（如 Paseo、Botmux、Codex、Claude Code、飞书代回 Bot）需要实时同步“谁在改什么、刚定的临时结论、当前阻塞、已对外同步的口径”或即时查看其他会话最新进展时使用。
---

# Dev Memory Board（实时协同白板）

`dev-memory-board` 管理当前 repo+branch（或已初始化的工作区 `workspaces/<workspace_key>/`）的**热层实时白板**，供多个并行会话共享现场状态。

- **单仓库场景**：作用域在当前 repo+branch。
- **多仓库全栈工作区场景（featspace 等）**：在工作区根目录运行一次 `dev-memory-cli workspace init`（或 `dev-memory-cli init`）后，无论会话开在工作区根目录、子仓库 symlink 逻辑路径还是 worktree 物理路径，所有 `board` 读写与 `UserPromptSubmit` 增量同步都会自动归口到同一块工作区白板（子仓内 `claim` 未传 `--scope` 时自动带上子仓名）。

它与长期记忆分工明确：
- **白板（热层，`board.md`）**：实时可读写、带单调版本号 `revision`，运行中通过 `UserPromptSubmit` hook 自动按增量同步给其他活跃会话；后续由定时 `session-scan`、`daily tidy` 与 `dev-memory-maintain` 统一提炼转正或清理。
- **长期记忆（冷层，`decisions.md` / `risks.md` / `glossary.md` / `overview.md`）**：保持干净克制，不在普通开发对话中直接写脏。

## 何时使用

1. **准备动手改关键文件/模块前**：先看一眼白板有没有其他会话已经占坑，再认领自己的范围。
2. **产出实时关键信息时**：定下临时口径、踩到阻塞坑、做完阶段改动，或刚通过飞书/群聊对外同步了进展。
3. **需要了解其他会话最新现状时**（例如群里有人问进度，或刚切入协作目录）：先读白板再结合 `git status` / `git diff` 回答。
4. **阶段任务或阻塞结束时**：及时 `resolve` 对应 claim 或 blocker，保持白板清爽。

## Hard Rules

- **一律通过 `dev-memory-cli board` 读写**，禁止直接手改 `board.md` 或 `board-state.json`（CLI 负责文件锁、版本号递增和 Markdown 渲染）。
- **只写其他会话现在需要知道的事实**，每条 1～2 句话；禁止贴大段代码、长日志或聊天流水账。
- 严格遵循当前目标边界：单仓库作用域在当前 repo+branch；已初始化的一等工作区作用域在整个工作区（工作区根目录与已登记子仓共享同一块白板）。

## 常用操作

### 1. 查看实时白板（只读）

```bash
dev-memory-cli board show
# 仅看某个 revision 之后的增量变化
dev-memory-cli board show --since-rev 3
# 机器可读 JSON（含 revision、claims、items）
dev-memory-cli board show --json
```

### 2. 认领当前工作（防多端写冲突）

```bash
dev-memory-cli board claim \
  --actor paseo \
  --scope "飞书桥接模块" \
  --summary "排查 bridge 重连游标错位" \
  --files "larkx/orca_bridge.py,tests/test_bridge.py"
```

### 3. 发布实时便签

`--kind` 可选：
- `note`：阶段进展、刚定位到的现象
- `decision-draft`：刚敲定的临时决策/口径（后续会由后台总结提炼进 `decisions.md`）
- `blocker`：阻塞点、待找人确认的问题
- `comms`：已在飞书群/私聊对外同步过的进展或口径

```bash
dev-memory-cli board post \
  --kind decision-draft \
  --actor botmux \
  --text "接口超时阈值统一调到 15s，前端同步适配重试提示"

dev-memory-cli board post \
  --kind blocker \
  --actor paseo \
  --text "等待后端确认字段 user_tag 是否允许为空"

dev-memory-cli board post \
  --kind comms \
  --actor lark-bot \
  --text "已在研发群同步：今晚 20:00 切 PPE 联调"
```

### 4. 消掉已完成的认领或阻塞

```bash
dev-memory-cli board resolve --id clm_xxxxxxxx --note "已合入并验证通过"
dev-memory-cli board resolve --id brd_xxxxxxxx --note "后端已确认可为空"
```

### 5. 清理已解决 / 已沉淀 / 过期条目

```bash
dev-memory-cli board prune --dry-run
dev-memory-cli board prune
```

## 与其他 Skill 的边界

- 查长期记忆与旧决策：使用 `dev-memory-read`。
- 手动整理/提炼/归档长期记忆：用户明确点名 `dev-memory-maintain` 时再执行。
- 后台定时 `session-scan` 会自动把白板里的新增内容与会话语义一起消化沉淀进长期记忆，并标记已沉淀条目。
