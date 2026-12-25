# agent-review-loop

把「实现 → 审核 → 修复」做成可恢复的闭环：当前会话（审核者）用 `ponytail-review` 审核交付，把 Must fix / Should fix 发回**同一个**实现代理会话（worker），直到没有 Must fix 和 Should fix。worker 通过各自的原生 headless CLI 驱动，全程不碰 GUI、不依赖桌面窗口。

默认执行器是 **ZCode**，也可选 **Codex CLI**、**Claude Code**、**Antigravity CLI**、**MiniMax Code**、**WorkBuddy Code**（CLI 名 `codebuddy` / `cbc`）。

```
你的需求 / 计划
      │  init + prepare-send
      ▼
┌──────────────┐   headless CLI    ┌──────────────────────┐
│  当前会话     │ ───────────────▶ │  worker 会话（锁定）  │
│ 审核者/驱动者 │ ◀─────────────── │  ZCode / Codex / ... │
└──────────────┘   回复 + 改动文件 └──────────────────────┘
      │  ponytail-review 审核 → reviews/round-N.md
      │  Must/Should 未清零 → prepare-send 下一轮（同一会话）
      ▼  Must=0 且 Should=0
    passed，输出轮次表与最终验证结果
```

## 核心特性

- **fail-closed**：解析失败、会话漂移、HEAD 变化、锁冲突、限流/额度不足一律 `paused` 落盘等用户决定，绝不盲发/重发。
- **会话 ID 锁定**：首轮拿到会话 id 后写回 state 并锁死；续轮必须原样返回，不一致立即 `session_mismatch` 暂停。
- **状态可恢复**：所有阶段、pendingSend、轮次、诊断都落盘在 `<repo>/.review-loop/`；上下文压缩或进程被杀后先 `status`，再 `recover`（只读判定、只升级不降级）。
- **只审核不实现**：本会话只写状态目录与审核报告；交付代码的唯一写入方是 worker 子进程。回合后 HEAD 变化只告警不回滚，loop 从不 commit / stash / reset。
- **看门狗与停止**：日志/会话静默超时或总时长超限即杀整个进程组；`stop` 只写停止标志并只杀本回合子进程组；运行中额度不足首击即杀、持续限流按阈值杀。
- **多执行器**：统一 `driver.py` + 可插拔适配器（`scripts/adapters/`），各 CLI 的命令形态、输出解析、会话存储、模型实测差异都封装在适配器内。
- **派发必报模型**：每次派发与回合结束都汇报服务商 / 模型 / 思考强度（实测值优先，声明值明确标注「未实测」，缺失写未知，不编造）。

## 支持的执行器

| 执行器 | CLI | 会话 id | 会话日志 / 模型实测 | 专属能力 |
| --- | --- | --- | --- | --- |
| `zcode`（默认） | `zcode.cjs -p ... --json` | `sess_...` | `~/.zcode` DB + rollout | 锁 preflight 与受控自清理、跨仓库全局排队锁、presence 判忙、`manual` 降级通道、`--session sess_xxx` attach、`--attach` |
| `codex` | `codex exec ... --json` | UUID | `$CODEX_HOME/sessions/**/rollout-*.jsonl` | — |
| `claude` | `claude -p --output-format json` | UUID | `$CLAUDE_CONFIG_DIR/projects/<cwd>/<sid>.jsonl` | 自动禁用 Skill 工具防角色串台 |
| `agy` | `agy -p ... --output-format json` | UUID | `~/.gemini/antigravity-cli`（`history.jsonl` 反查） | 模型不可实测，回退 `--model` 声明值 |
| `mcode` | `mcode exec ... --output-format json` | `mvs_...` | `~/.minimax/v2/sessions/**`（含思考强度） | — |
| `workbuddy` | `codebuddy -p --output-format json`（`cbc` 同） | UUID | `~/.codebuddy/projects/<cwd>/<sid>.jsonl` | `--disallowedTools Skill` |

各执行器的命令参数、输出结构、存储路径、错误分类与已知坑见 [`references/adapters/`](references/adapters/)。

## 快速开始

把仓库放进 agent skills 目录（例如 `~/.agents/skills/agent-review-loop`），然后在目标 git 仓库里：

```bash
SK=~/.agents/skills/agent-review-loop/scripts

# 1. 自检（不消耗模型调用）；首次使用可加 probe 验证登录态与写权限
python3 $SK/driver.py doctor --repo "$PWD"
python3 $SK/driver.py probe  --repo "$PWD"

# 2. 初始化（默认执行器 zcode；可选 codex / claude / agy / mcode / workbuddy）
python3 $SK/loop_state.py init --repo "$PWD" --executor zcode --session new --max-rounds 8 \
  --verify "pnpm test" --verify "pnpm typecheck" \
  [--task-file plan.md] [--model "provider/model$level"] [--exclude ".scratch/**"]

# 3. 准备并派发初始任务（后台运行 run-round，阻塞至本轮结束）
python3 $SK/loop_state.py prepare-send --repo "$PWD" --kind initial
python3 $SK/driver.py run-round --repo "$PWD"

# 4. 审核后记录轮次
python3 $SK/loop_state.py record-review --repo "$PWD" --round 1 --must 1 --should 4 --nice 2 \
  --review-file .review-loop/reviews/round-1.md

# 5. 还有 Must/Should → 发回同一会话
python3 $SK/loop_state.py prepare-send --repo "$PWD" --kind review --round 2
python3 $SK/driver.py run-round --repo "$PWD"
```

- 审核前用 `loop_state.py scope --repo "$PWD"` 拿到本轮交付文件清单；`record-review` 的 `--must/--should` 为 0 时自动进入 `passed`。
- `--session new` 适用于所有执行器；`--session sess_xxx` attach 与 `--mode manual` 仅 zcode 支持。
- `--model provider/model[$level]`：codex / claude / agy / mcode / workbuddy 会显式传给 CLI；zcode 仅作 attach 期望校验（换模型需在桌面端切换后 attach）。不传则用各 CLI 自身默认模型。
- 完整流程、暂停/恢复、汇报规则见 [`SKILL.md`](SKILL.md)。

## 常用命令

```bash
python3 $SK/loop_state.py status  --repo "$PWD"     # 阶段、pendingSend、nextAction、模型信息
python3 $SK/loop_state.py scope   --repo "$PWD"     # 基线以来的交付文件清单
python3 $SK/loop_state.py verify  --repo "$PWD"     # 复跑 --verify 命令（不改 phase）
python3 $SK/driver.py stop        --repo "$PWD"     # 停止运行中的回合（只杀本回合进程组）
python3 $SK/driver.py recover     --repo "$PWD"     # 进程被杀后的幂等恢复（绝不重发）
python3 $SK/loop_state.py pause   --repo "$PWD" --reason "..."
python3 $SK/loop_state.py resume  --repo "$PWD"
python3 $SK/loop_state.py reset   --repo "$PWD"     # 归档到 history/ 并清空
```

zcode 专属：

```bash
python3 $SK/driver.py run-round --repo "$PWD" --wait-lock-sec 1800   # 跨项目全局排队
python3 $SK/driver.py run-round --repo "$PWD" --allow-desktop-clean  # 桌面端开着时受控清理陈旧空锁
python3 $SK/driver.py doctor    --repo "$PWD" --fix                  # 单独执行锁清理
python3 $SK/zcode_session.py sessions --workspace "$PWD"             # attach 候选会话
```

## 状态目录

所有状态在 `<repo>/.review-loop/`（若仓库已有旧版 `.zcode-review-loop/state.json` 则就地沿用；`init` 自动写入 `.git/info/exclude`，不要提交）：

```
state.json          # phase / executor / session / baseline / rounds / pendingSend / limits / nextAction
reviews/round-N.md  # 每轮审核报告
prompts/            # 初始任务副本 + 每轮带 marker 的指令
logs/               # CLI 输出、stderr、meta、实时诊断 sidecar、回合结果、摘要、verify 日志
run.pid             # 当前回合进程记录
run.lock            # run-round 单飞锁
history/            # reset --archive 归档
```

阶段机：`idle → send_prepared → working → review_pending → review_ready → ... → passed`；任何异常 → `paused`（带 `pauseReason`）。

## 自测

```bash
python3 scripts/selftest.py               # 全部套件：core / zcode / codex / claude / agy / mcode / workbuddy
python3 scripts/selftest.py --only zcode  # 单个套件
```

自测完全离线（fake CLI + 临时目录），不会触碰真实 agent CLI、真实会话库或任何模型后端。

## 目录结构

```
SKILL.md                      # skill 入口：角色边界、执行器一览、流程与命令
references/
  review-protocol.md          # 审核报告格式、停止/升级规则、汇报模板
  adapters/{zcode,codex,claude,agy,mcode,workbuddy}.md
scripts/
  driver.py                   # 通用驱动：doctor / probe / run-round / stop / recover / wait-round / manual-copy
  loop_state.py               # 状态机：init / status / scope / prepare-send / record-review / verify / pause / resume / reset
  common.py                   # 公共工具：模型解析、快照差异、冷却、错误分类、JSON 提取
  adapters/                   # 执行器适配器（命令构建、输出解析、会话日志、监控、doctor）
  zcode_session.py            # zcode 会话辅助（attach 候选、manual 送达确认）
  selftest.py + tests/        # 离线自测
```

## 环境要求

- Python 3.10+（仅标准库；zcode manual 模式的剪贴板需要 macOS pyobjc AppKit，缺失时降级为输出全文手动复制）
- 对应执行器的 CLI 已安装并已登录（loop 不做任何登录操作）
- 目标仓库是 git 仓库；`ponytail-review` skill 用于每轮审核
