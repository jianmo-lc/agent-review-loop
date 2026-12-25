# 审核协议与报告模板

## 审核范围与基线模式

`loop_state.py init`（`--executor zcode|codex|claude|agy|mcode|workbuddy`，默认 zcode）记录 `baseline.head`（当前 HEAD）和当前脏工作区快照（路径→sha256，排除状态目录（`.review-loop/`，或沿用的 `.zcode-review-loop/`）和 `--exclude` 模式）。

- **future 模式（默认）**：适合 `init` 后由执行方实现新任务。`loop_state.py scope` 返回相对 `baseline.head` 有差异且相对基线快照有变化的文件（启动时已有且未变化的脏文件不纳入；之后被改动的既有脏文件会纳入）。
- **current 模式（`--include-current`）**：接管执行方已完成的改动。把启动时当前未提交改动全部视为交付范围，但仍建议用 `--exclude` 排除无关目录（`.scratch/**` 等），并把 `scope` 结果先向用户确认。
- 若循环期间 HEAD 被推进（例如用户手动 commit），`git diff <baseline.head>` 仍会覆盖这些改动；审核范围不会因此丢失。
- 只审核范围清单中的交付改动 + 理解所需上下文；**不要顺手改代码**：本会话只做计划与审核，除状态目录（`.review-loop/**`，或沿用的 `.zcode-review-loop/**`）外不写 `<repo>` 内任何文件，需要修的写进 `reviews/round-N.md` 发回执行方；也不把无关脏文件算进交付。

## 每轮交付范围：changedFiles 与上轮对比

- `prepare-send` 发送前对工作区做快照（`pendingSend.preSendFiles`）；回合结束由 `run-round` 计算差异并写入 `pendingSend.changedFiles` 与对应轮次条目：`{added, modified, removed}`（本轮才变脏的已跟踪文件归 modified；基线里已有的未改脏文件不出现）。`status.lastChangedFiles` / `status.lastRound.changedFiles` 直接可读。
- **审核前先对比**：本轮 `changedFiles` 与上轮交付文件求差——上轮修过、本轮消失/回退的文件要重点核查（防止修复时把别处改回去）；`added/modified` 之外没有其他文件被动过（loop 不自动回滚，执行方也不应碰范围外文件）。
- **半成品归属**：`interrupted / stalled / timeout / stopped / quota_exceeded / rate_limited` 的暂停轮都可能留下半成品——`changedFiles` 就是半成品清单（loop 不回滚）。恢复/重发前先与用户确认这些文件保留还是人工处理；半成品不应计入任何 done 轮的交付，也不应让本会话顺手改掉。
- 暂停轮 `recover` 升级为 done 时，`changedFiles` 已随结论落盘，按正常 done 轮审核。

## 每轮报告格式（状态目录 `reviews/round-N.md`，新循环为 `.review-loop/reviews/round-N.md`）

遵循 `ponytail-review` skill 的格式要求，至少包含：

```markdown
# Round N 审核结果（ponytail-review）

审核范围：...（scope 文件清单摘要 + 基线 HEAD → 当前 HEAD）
负载假设：...（运行时路径、并发/数据规模、协议假设等）
验证说明：执行方声称已跑 ...；我方本轮实际运行 ...（未运行则写明未验证）

（已修复上轮的确认：...）

## Must fix

### 1. <标题>
- **What this is**：...
- **Problem**：...
- **Fix**：...
- **If we skip it**：...

## Should fix

### 2. <标题>
...

## Nice to have（可选）

N. ...

Verdict: ...（Request changes / Pass）
Lean: ...
```

要求：
- 每条发现写清 `What this is / Problem / Fix / If we skip it`；按 Must fix、Should fix、Nice to have 分组连续编号。
- Must fix = 明确违背拍板/需求或会导致合理使用下的错误、数据丢失、安全问题；Should fix = 真实缺陷/风险/可执行性缺口；Nice = 可选优化。
- 只列发现，不在审核阶段修改代码。
- 末尾必须有 `Verdict:` 与 `Lean:` 行。
- 报告写成后，准确保留的计数传给 `record-review --must --should --nice`（只统计对应分组中的编号条目数）。

## 停止与升级规则

- `must == 0 && should == 0` → `phase=passed`，停止循环并最终汇报（Nice 不阻塞、不派工）。
- `round >= maxRounds` 且仍有 Must/Should → 暂停汇报，等用户裁决（不自动加轮）。
- 执行方明确拒绝某条发现、发现方案冲突、或本轮结果为 `stalled/timeout/session_mismatch/head_changed/login_required/quota_exceeded/rate_limited/lock_preflight/stopped/model_mismatch` 等 paused 态 → 暂停汇报，不盲发重试；半成品按 `changedFiles` 清单核对归属（见上节）。
- 每轮执行方完成后读取 `logs/` 摘要，核实其声明；关键路径建议复跑相关测试，最终通过前尽量复跑仓库验证命令并在汇报里如实标注。

## 最终汇报模板（PASS）

```markdown
循环已收敛：第 N 轮审核没有 Must fix 和 Should fix，审核通过。

| 轮次 | 结论 | 处理 |
| --- | --- | --- |
| 1 | X Must + Y Should | 已发回执行方并修复 |
| ... | ... | ... |

最终验证：`<命令>` → 实际结果（通过/失败/未复跑）。
改动摘要：...（按文件/模块一句话）
遗留 Nice to have：...（编号 + 原因；未采纳的写原因）
说明：未执行 git commit，改动保持未提交。
```

## 暂停汇报模板

说明：当前阶段/轮次、暂停原因、已保存文件（报告路径、state 路径、`logs/` 下 run 日志与结果日志）、目标会话与 marker 状态、恢复步骤（用户处理后 `loop_state.py resume`，再按阶段在后台重跑 `driver.py run-round` / `wait-round`）。

## 上下文压缩/中断恢复

1. 先跑 `loop_state.py status --repo <repo>`。
2. `phase=working`（旧版 `zcode_working` 同义；pendingSend 已发送且无 completedAtMs）：先跑 `python3 $SK/driver.py recover --repo <repo>`（幂等判定 done/interrupted/仍在运行，绝不重发）。不要再次发送 pendingSend。
3. `phase=send_prepared`：auto 模式在后台运行 `driver.py run-round --repo <repo>`（manual 模式走 manual-copy 流程）；不要盲发。
4. `phase=review_pending` / `review_ready`：按 `nextAction` 审核或 prepare-send。
5. `phase=paused`：把 `pauseReason` 告知用户；`login_required` 提示用户在终端重新登录对应 CLI（zcode `zcode login` / `codex login` / `claude` / `agy` / `mcode` / workbuddy `codebuddy` 后 `/login`）；处理后 `resume`，再按 `nextAction` 继续。
6. `phase=passed`：直接整理最终汇报。
