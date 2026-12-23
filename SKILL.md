---
name: zcode-review-loop
description: >
  Drive a headless ZCode CLI implementation <-> ponytail-review loop until no Must fix / Should fix remains.
  Use whenever the user asks for /zcode-review-loop, "zcode 实现我审核", "zcode 闭环", "让 zcode
  实现并审核循环", "审核并驱动 zcode 修改", "zcode review loop", or wants an external ZCode session
  to implement changes while the current session reviews each round and sends findings back.
  The skill handles state persistence, review scope, and headless ZCode CLI delivery
  (bundled zcode.cjs -p/--json/--resume) with fail-closed verification and a stall watchdog.
argument-hint: "[需求/计划文件或说明] [--session new|auto|sess_xxx] [--mode auto|manual] [--max-rounds 8]"
---

# ZCode 实现 ↔ ponytail-review 审核闭环

你（当前会话）是**审核者与驱动者**：用 `ponytail-review` 审核 ZCode 的交付，把 Must fix / Should fix 发回同一个 ZCode 会话让它修改，再审核，直到没有 Must fix 和 Should fix。ZCode 是另一个实现代理，通过**内置 headless CLI（`zcode.cjs -p <msg> --cwd <repo> --json [--resume <sid>]`）**驱动：发送、续聊、取结果都是子进程调用，不需要 ZCode 桌面应用运行、窗口可见、辅助功能权限或截屏点击。

核心原则：**fail-closed（不确定就暂停，绝不盲发/重发）**、**状态落盘可恢复**、**会话 ID 锁定**、**只动审核与派工，不 commit、不 stash、不还原用户工作区**、**本会话只做计划与审核，不直接实现**。

## 角色边界（硬约束：本会话不实现）

- 本会话在 loop 的**任何阶段**（初始化前、等待初始任务、审核轮次、暂停后、恢复后）都**不得**对目标仓库（`<repo>`）内除 `<repo>/.zcode-review-loop/` 之外的任何文件执行创建、修改、删除、重命名、回滚；也不得运行会改写交付代码的命令（如写回式 formatter/`--fix`、codemod、`git checkout --`、`git apply` 等）。读代码、跑只读检查可以。
- 允许本会话写入的范围只有：`<repo>/.zcode-review-loop/**`（state / reviews / prompts / logs）、以及把用户聊天里的需求原样转存到 `.zcode-review-loop/prompts/initial-task-source.md` 这类任务文件。
- **所有实现与修复只能交给 ZCode**（`prepare-send` → `run-round`，manual 模式走 `manual-copy` → 用户粘贴 → `wait-round`），包括"就改一行""顺手修一下"的小问题；审核发现一律只写进 `reviews/round-N.md`，由下一轮发回。
- 如果用户在流程中要求本会话直接实现或修改代码：有状态时先 `loop_state.py pause --repo <repo> --reason "用户要求本会话直接实现"`，向用户说明本 skill 下本会话只做计划与审核、不直接实现；只有用户明确要求中止/退出本 skill 流程后，才可按普通会话处理。
- 以上是提示词层约束，脚本无法强制拦截宿主模型自己的编辑工具；一旦发现自己在改仓库源码，立即停止并在汇报里如实说明（不要把改动冒充 ZCode 的交付）。
- 防 ZCode 角色串台（实测 ZCode 会扫描 `~/.agents/skills` 并按 prompt/路径里的 `zcode-review-loop` 字样自动加载本 skill 把自己当审核方拒绝实现）：给 ZCode 每轮指令首部都有【实现方角色声明】，`run-round` 传 `--disallowed-tools Skill` 禁掉 Skill 工具，子进程环境带 `ZCODE_LOOP_ACTIVE=1` 使 loop 三个脚本拒绝被它调用。若仍出现 ZCode 自称审核方/拒绝实现/0 改动：立即 pause 汇报，**不要在同一会话反复纠正**；归档该会话、用新任务重开。ZCode 侧细节见 `references/zcode-adapter.md`。

## 前置与依赖

- ZCode 桌面应用已安装并登录过（登录态共享），或独立 `zcode` CLI 在 PATH；`node` 可用。先跑 `zcode_cli.py doctor` 自检（不消耗模型调用）。可选 `zcode_cli.py probe` 做登录态/写权限探针（消耗一次极小模型调用，仅在首次使用或怀疑登录失效时跑）。
- 每轮审核前加载 `ponytail-review` skill 并严格按其格式输出。
- `python3`（macOS 标准库即可；manual 降级的剪贴板需要 pyobjc AppKit，缺失时输出全文让用户手动复制）。
- 先检查仓库验证命令（`package.json` scripts / Makefile / README），作为 `--verify` 传给 `init`。
- 两种模式：`auto`（默认，CLI 派工+取结果全自动）；`manual`（降级：仅支持 attach 已有会话，人工粘贴发送，`wait-round` 只盯 rollout 等完成）。
- 受限宿主里 `ps` 可能不可用（`doctor` 报 `processScanOk=false`）：`--session new` 首轮不受影响；attach/resume 轮优先用 `session_runtime_presence` 存活 pid 判忙（可 `run-round --ignore-presence-pids` 跳过，防 pid 复用误判），再回退 rollout 活跃度判断（120 秒内有写入先剔除上一轮自己刚结束的 stop 条目/完成宽限，剩下的才算在飞、拒绝发送）；`recover` 在 rollout 静默时按中断处理。
- **模型选择（不覆盖）**：ZCode CLI 无 `--model`，loop 绝不改写 `provider_config.json`/默认模型。要换模型：请用户在桌面端切好模型后 `--session sess_xxx` attach。`init --model provider/model[$level]` 只作为 attach 会话的期望模型，与 DB 实际模型不符直接拒绝；`--require-model` 时运行回合实际模型不符 → `model_mismatch` 暂停（默认只 warning，见 `status.session.model` / `pendingSend.modelWarning`）。
- 运行 loop 期间建议退出 ZCode 桌面端：headless CLI 与桌面端共用 `~/.zcode` 文件锁。`run-round` 发送前做**锁 preflight**：只对「空目录且命中启动锁位置」的残留锁阻断（`lock_preflight` 暂停，detail 给出逐条 `rmdir '<path>'` 清理命令，注明"退出 ZCode 桌面端后执行"）；非空锁目录=其他进程持有的活锁、0 字节锁文件，只报告不阻断。`--require-no-desktop` 可在桌面端运行（`pgrep -x ZCode` 探测）时阻断；默认只记录。`doctor` 用 `staleLocks/locksBlocking/desktopRunning` 报告这些。`run-round` 默认对满足安全闸门（桌面端未运行、无存活 zcode CLI 进程/会话、锁为空目录且年龄 ≥ `--lock-min-age-sec` 默认 1s）的残留空锁在 preflight 与回合结束后各做一次受控 `rmdir` 自清理（结果见 `preflight.cleanedLocks/postClean`；`--no-auto-clean-locks` 关闭）；不满足闸门时不删，仍 `lock_preflight` 暂停并在 detail 说明原因。`doctor --fix` 可单独执行同样的受控清理。preflight 没拦住的启动期锁超时仍走 `lock_timeout` 暂停。
- **多项目并行（全局排队）**：ZCode CLI 在 `~/.zcode` 上的文件锁是全局串行的，多个项目的 ZCode 回合同时跑会撞 `Timed out ... waiting for the ZCode file lock`（实测一个成功一个失败）。`run-round` 先拿本仓库 `run.lock`（同仓库重复启动立刻拒绝），再拿跨仓库全局排队锁（`~/.zcode-review-loop/global.lock`，可用 `ZCODE_LOOP_GLOBAL_LOCK` 覆盖）：默认拿不到立刻 `global_lock_busy`（不发送）；给 `--wait-lock-sec <秒>` 则轮询排队，等前一个回合释放再开始，超时报 `global_lock_timeout`（同样不发送，稍后重跑 run-round 即可，无需重新 prepare-send）。`doctor.globalLock` 报告当前持有者。
- **失败冷却**：回合结果 `rate_limited` / `quota_exceeded` 会写 `state.failureCooldown`（默认 300s，`state.limits.failureCooldownSec` 可调，`ZCODE_LOOP_FAILURE_COOLDOWN_SEC` 可覆盖）。冷却期内 `run-round` 直接拒绝并报 `cooldown_active`（不发送，`status.failureCooldown` 可见剩余秒数）；确认已恢复可加 `--force-cooldown` 立即重试，成功后清除记录。
- **长 prompt 保护**：`run-round` 的 `-p` 参数超过 100KB（`ZCODE_LOOP_MAX_PROMPT_BYTES` 可调）时写入临时文件，只把文件路径指针传给 CLI（marker 保留在首行），回合结束后删除临时文件；meta 里记录 `# prompt: {"mode":"file"|"inline",...}`。
- **桌面端开着也能跑（实测）**：桌面端运行时 headless CLI 回合可正常完成（写入文件、模型正常；CLI stderr 仅有一条 `ZCode Built-in 刷新失败: Timed out ... zcode-builtin-refresh.json.lock` 的降级告警），前提是 `~/.zcode` 没有残留空锁——有 5 个空锁目录时 CLI 启动 8s 后以 `Timed out ... marketplace.json.lock` 退出。每轮 CLI 结束仍会留下 5 个空锁目录；桌面端在跑时默认自清理闸门不放行，下一轮会 `lock_preflight`。加 `--allow-desktop-clean` 可在桌面端运行时受控清理陈旧空锁：桌面端自身常驻的 `zcode-cli`/`zcode-host-local-*` 进程和它自己会话的 presence 行都不算「有 headless 回合在飞」，改看 `zcode.cjs` headless 进程（必须无）、且锁年龄 ≥ `--desktop-lock-min-age-sec`（默认 15s，避开桌面端瞬态持锁）；不满足仍 `lock_preflight`。刚生成的空锁（< 阈值）preflight 会等到年龄达标再清一次（`preflight.autoCleanWait`）。`doctor --fix --allow-desktop-clean` 同效；`--require-no-desktop` 仍可强制要求退出桌面端。

脚本目录：`~/.agents/skills/zcode-review-loop/scripts/`（下文写作 `$SK`）。所有脚本输出 JSON，失败退出码非 0。

## 状态与文件

状态都在 `<repo>/.zcode-review-loop/`（`init` 会自动加入 `.git/info/exclude`，不要提交）：

```
state.json          # 阶段、会话（含 sessionId/model）、基线、轮次、pendingSend、limits、nextAction（version 2）
reviews/round-N.md  # 每轮 ponytail-review 报告
prompts/            # 初始任务副本 + 每轮带 marker 的短指令
logs/               # run-*.log（CLI 原始输出）、run-*.err.log、run-*.meta（命令行头部）、
                    # run-*.meta.json（实时诊断 sidecar：pid/elapsed/model/rollout/stderr 统计，≥5s 刷新）、
                    # round-*.json（结果，含 diag 与 changedFiles）、每轮 ZCode 摘要、verify-*.log
run.pid             # 当前回合进程记录（pythonPid/childPid/childPgid/marker/startedAt；结束后补 endedAt/endResult，保留供诊断）
run.lock            # run-round 单飞锁
stop.requested      # stop 命令写入的停止标志，run-round 收尾时清除（瞬时文件）
history/            # reset --archive 的归档目录（<loopId>-<时间戳>/）
```

**每次开始、续聊或压缩上下文后，先运行 `loop_state.py status --repo <repo>` 并信任 `state.json` 的 `phase` / `pendingSend` / `nextAction`；不要重复发送已发送的指令。**

阶段机：`idle` →（`send_prepared` → `zcode_working`）→ `review_pending` → `review_ready`（有小问题待发回）→ ... → `passed`；任何不安全/异常情况 → `paused`（带 `pauseReason`）。

## 命令速查

```bash
SK=~/.agents/skills/zcode-review-loop/scripts

# 自检与初始化
python3 $SK/zcode_cli.py doctor --repo "$PWD"
python3 $SK/loop_state.py init --repo "$PWD" --session new --max-rounds 8 \
  --verify "pnpm test" --verify "pnpm typecheck" [--exclude ".scratch/**"] [--include-current] [--task-file <plan.md>] \
  [--model "prov/model$level" --require-model（仅 attach）] [--baseline-verify] [--force（覆盖已有 state）]
python3 $SK/loop_state.py status --repo "$PWD"
python3 $SK/loop_state.py scope --repo "$PWD"

# 每轮：准备 → 后台运行 → 审核
python3 $SK/loop_state.py prepare-send --repo "$PWD" --kind initial      # 或 --kind review --round N
python3 $SK/zcode_cli.py run-round --repo "$PWD"                         # 后台运行，阻塞至本轮结束
#   多项目并行：run-round --repo "$PWD" --wait-lock-sec 1800（全局排队）；冷却期内强制重试：--force-cooldown
#   桌面端开着跑：run-round --repo "$PWD" --allow-desktop-clean（桌面端运行时也受控清理陈旧空锁，默认 15s 年龄阈值）
python3 $SK/loop_state.py record-review --repo "$PWD" --round N --must 1 --should 4 --nice 3 \
  --review-file .zcode-review-loop/reviews/round-N.md

# 运行中回合的停止（单写者：只杀 run-round 的子进程组，不碰桌面端/宿主 shell）
python3 $SK/zcode_cli.py stop --repo "$PWD" [--wait 10]

# 后台任务被打断/取消后的恢复（绝不重发；只升级不降级）
python3 $SK/zcode_cli.py recover --repo "$PWD" [--verify]

# 验证命令与归档重开
python3 $SK/loop_state.py verify --repo "$PWD" [--timeout-sec 300] [--only N]
python3 $SK/loop_state.py reset --repo "$PWD" [--no-archive] [--force]   # 归档到 history/ 并清空，之后可重新 init

# manual 降级通道（仅 attach 会话）
python3 $SK/zcode_cli.py manual-copy --repo "$PWD"
python3 $SK/zcode_session.py delivered --session <sid> --marker <marker> --wait 10
python3 $SK/loop_state.py mark-sent --repo "$PWD" --marker <marker> --via manual
python3 $SK/loop_state.py mark-delivered --repo "$PWD" --marker <marker> --message-id <id> --time-created <ts>
python3 $SK/zcode_cli.py wait-round --repo "$PWD"                        # 后台运行

python3 $SK/loop_state.py pause --repo "$PWD" --reason "..."
python3 $SK/loop_state.py resume --repo "$PWD"
```

## 流程

### 0. 初始化

1. 确认在 git 仓库内，跑 `zcode_cli.py doctor`（CLI 路径/node/登录前置/DB）。首次使用或怀疑登录失效时加跑 `zcode_cli.py probe`。
2. 选择会话模式：
   - `--session new`（默认）：首轮由 CLI 新建会话，成功后把返回的 `sessionId` 写回 state 并**锁死**在它上面；整个闭环不要求桌面应用打开。
   - `--session sess_xxx`（attach）：接管用户已有的 ZCode 会话；用 `zcode_session.py sessions --workspace "$PWD"` 列出候选（默认隐藏 subagent 与归档会话，`--all` 看全量），多个候选时让用户选，不要猜。attach 会话若桌面端正开着并有在飞回合，run-round 会 `session_busy` 暂停。
   - `manual` 模式只允许配合显式 `--session sess_xxx`（`init` 直接拒绝 `manual + new`）。
3. 选择启动方式：
   - **带实现任务**：有文件传 `--task-file <file>`；只有聊天文字就写入 `.zcode-review-loop/prompts/initial-task-source.md` 再传给 `--task-file`。**initial 计划分 milestone**：把任务拆成有明确完成标志的小步（如「写模块 A 并跑通 X → 再做 B」），让半成品中断时容易判断归属。然后 `prepare-send --kind initial`。
   - **接管已完成改动**（用户说「zcode 已经实现完了，开始审核」）：`init --include-current`，用 `--exclude` 排除与本次交付无关的既有脏文件（如 `.scratch/**`）；先跑 `scope` 把将审核的文件清单报给用户确认归属。
   - **默认（future 基线）**：记录启动时已有脏文件哈希；审核范围只包含启动后新增/变化的文件，不碰无关改动。基线不干净时 init 会把前 10 个路径写进 `warnings`；`init --baseline-verify` 可对脏基线预跑一次 verify，结果存 `baseline.verifyHealth`（区分"本来就不通过"与 ZCode 改坏）。
4. 向用户简报：会话模式（new/attach 的 id+标题）、模式（auto/manual）、基线（HEAD + 既有脏文件数）、`nextAction`。之后无需逐轮确认。
5. **并行约束**：loop 运行期间不要让本会话的 subagent 并行改 `<repo>`（半成品归属会混入 `changedFiles`）；ZCode 会话本身可能带 subagent（`session_runtime_presence` 里 ownerId 可见），attach 桌面端会话时注意桌面端也可能对同一会话发消息——CLI 建的会话在桌面端可见，双方都能写，不要两头同时派工。

### 1. 发送指令（初始任务或每轮审核结果）

`prepare-send` 生成唯一 marker（形如 `[zcode-loop:ab12cd:review:r1:9f2a]`）和短指令文件：首行 marker，正文指向审核/任务文件绝对路径，并要求修 Must/Should、跑验证命令、回复摘要、不 commit。marker 是审计与恢复锚点（rollout/DB 反查都靠它），不承担上下文传递——上下文靠 ZCode 持久化的会话历史。

**auto 模式（默认）：** `prepare-send` 后，用宿主的后台运行机制（如 Bash `run_in_background`）启动：

```bash
python3 $SK/zcode_cli.py run-round --repo "$PWD"
```

`run-round` 阻塞到本轮结束：单飞锁防并发 → **全局排队锁**（跨项目串行，`--wait-lock-sec` 可排队等待）→ **锁 preflight**（残留空锁目录/桌面端检查 + 受控自清理，不通过 → `lock_preflight` 暂停且不发送）→ 组装 `zcode.cjs -p <msg> --cwd <repo> --json --mode yolo`（prompt 超 100KB 自动改传临时文件指针；首轮无 `--resume`，之后一律 `--resume <state.session.id>`）→ 写 `run.pid` → 看门狗（默认 2s 轮询）盯 `stop.requested` 标志、rollout/stderr **增量扫描**（rollout 结构化 `error` 与 stderr 关键词：quota 首击即杀；限流 ≥3 次或持续 ≥180s 才杀）、rollout mtime 静默与总时长 → 每 ≥5s 刷新实时诊断 sidecar `logs/run-*.meta.json` → 退出后解析 JSON 的 `response`/`sessionId` → **sessionId 断言**（首轮必须拿到合法 `sess_...` 并写回 state；续轮必须与 state 相等，否则 `session_mismatch` 暂停）→ **HEAD 断言**（变了即 `head_changed` 暂停告警，不回滚）→ 记录实际模型到 `session.model` 并按 `--model` 期望校验 → 计算 `changedFiles`（相对 `preSendFiles` 快照的半成品差异）→ 落盘摘要并把 `phase` 推到 `review_pending` 或 `paused`。`run-round` 结束后 `run.pid` 带 `endedAt/endResult`，`status.runtime`/`status.residue` 可查残留。发送前若处于 `failureCooldown` 冷却期（上次 `rate_limited`/`quota_exceeded`，默认 300s）会直接 `cooldown_active` 拒绝；确认已恢复可加 `--force-cooldown`。

宿主拿到后台完成通知后直接 `loop_state.py status --repo "$PWD"` 读结果；done 时读 `logs/` 里的 ZCode 摘要（整合进审核的验证声明，注明是否我方复跑测试）。**不要在前台阻塞跑 run-round，也不要反复轮询。**

**派发后必须汇报执行模型（硬规则）**：每次任务派发后（auto：后台启动 `run-round` 后；manual：`mark-sent` 成功后）立即向用户汇报本轮执行任务的**模型服务商、模型、思考强度**，格式：`模型：<providerName>（<providerId>）/ <modelId> / 强度 <reasoningLevel>`。派发时用 `prepare-send`/`mark-sent` 返回的 `modelInfo`（预计：attach 取会话实际模型，new 取 `provider_config.json` 默认选择）；回合结束后用 `run-round`/`wait-round` 返回的 `modelInfo` 或 `status.modelInfo`（实际，来自 rollout/DB）核对，若实际与预计不一致必须追加更正。`modelInfo.raw` 为空时如实写「未知（尚未取得实际模型）」，**不得省略、不得猜测或编造服务商/模型/强度**。暂停/失败汇报也要带最近一次 `modelInfo`；最终汇报轮次表包含每轮执行模型（`status.rounds[].model` / `initial.model`）。

**manual 模式（降级，仅 attach 会话）：**

1. `zcode_cli.py manual-copy`：输出指令全文（尽量写入剪贴板）+ 目标会话标题/ID。
2. 请用户确认目标会话后手动粘贴发送并回复已发送。
3. `zcode_session.py delivered --session <sid> --marker <marker> --wait 10` 在 DB 确认 marker 送达；未确认就提醒用户，不要进入下一步。
4. `loop_state.py mark-sent --via manual` + `mark-delivered --message-id <id> --time-created <ts>`。
5. 后台运行 `zcode_cli.py wait-round`（只盯 rollout：`stop` 且 rollout/工作区安静 → done；静默 7 分钟 → stalled；55 分钟 → timeout）。不猜窗口、不自动粘贴、不做进程判定。

### 2. 完成判定、停止与恢复

- 看门狗内置于 `run-round`：rollout 静默 > 7 分钟（`stallQuietSec`）或总时长 > 55 分钟（`roundTimeoutSec`）→ 杀掉整个进程组 → `paused(stalled/timeout)`。运行中检测到额度不足（quota）立即杀；持续限流（≥3 次 / ≥180s）杀。
- **停止回合用 `zcode_cli.py stop --repo "$PWD"`**（单写者：写 `stop.requested` 并只向 run-round 的子进程组发信号，等它自己落 `stopped`；超时才升级 SIGKILL 并兜底落盘）。**绝不要直接杀宿主 shell 或进程树里其他 pid**；stop 只处理本 loop 的 `run.pid` 记录，桌面端/其他 zcode 进程只列出不杀。
- 后台任务被宿主强杀（SIGKILL 场景 run-round 来不及收尾）：**先 `stop`**（清干净子进程组与标志），再**运行 `python3 $SK/zcode_cli.py recover --repo "$PWD"`**——它按 run.pid/rollout/DB/存活进程幂等判定，**只升级不降级**（rollout 显示完成 → 升 `done`；`stopped/quota_exceeded/rate_limited` 未发现完成条目时维持原 result 不改写成 interrupted），绝不重发。SIGINT/SIGTERM 场景 run-round 自己会标记 `interrupted`。`recover --verify` 在结论上附 verify 命令的实际结果。
- 暂停轮的**半成品归属**：`status.lastChangedFiles` / `pendingSend.changedFiles` 列出本轮相对发送前快照的新增/修改文件（loop 不自动回滚）；interrupted/stalled/timeout/stopped/quota 轮都可能留下半成品，审核时先核对 `changedFiles` 与上轮交付的差异再决定保留或请用户处理。
- 结果为 paused：向用户汇报 `pauseReason` 并停下；不要自动重发、不要换会话、不要继续下一轮。用户处理后运行 `loop_state.py resume`。
- 结果为 done：进入审核。审核前可跑 `loop_state.py verify --repo "$PWD"` 复跑验证命令（不改 phase，日志写 `logs/verify-*.log`）。

### 3. 审核轮次

1. 下一轮号 = 已记录最大轮次 + 1（初始任务完成后为 1）。运行 `loop_state.py scope --repo "$PWD"` 获取基线以来交付文件清单；`count=0` 时先核查是否真的没有改动（不要编造审核），必要时暂停询问。
2. 加载并遵循 `ponytail-review` skill：完整阅读改动（`git diff <baseHead>` + 新增文件 + 必要上下文），负载假设写清楚；可以把 zcode 声称的验证结果写进报告，但关键路径建议自己复跑相关测试，不要把未验证说成已验证。
3. 报告写入 `.zcode-review-loop/reviews/round-N.md`，格式严格遵守 `references/review-protocol.md`（Must fix / Should fix / Nice to have 编号，每条含 What this is / Problem / Fix / If we skip it，末尾 `Verdict:` 与 `Lean:`）。
4. 运行 `record-review` 记录准确保留的 `--must/--should/--nice` 计数。
   - `must=0 && should=0` → `phase=passed`：**停止循环**，向用户交付最终汇报，不要把只有 Nice 的报告发回 ZCode。
   - 否则若 `round >= maxRounds` → `pause` 并汇报剩余问题，等用户裁决。
   - 否则 `prepare-send --kind review --round N`，回到第 1 步的后台 `run-round`（续同一会话）。

### 4. 结束与汇报

- 通过时汇报：轮次表（每轮 must/should/结果/执行模型）、最终改动文件摘要、我方实际跑过的验证命令与结果、未采纳的 Nice to have（编号+原因）、未提交提醒（不要自行 commit）。
- 暂停/失败时汇报：当前轮、`pauseReason`（`login_required` / `stalled` / `timeout` / `session_mismatch` / `head_changed` / `interrupted` / `no_session_id` / `session_busy` / `lock_timeout` / `quota_exceeded`（额度不足，充值或桌面端换模型后 attach 新会话；进入 300s 冷却）/ `rate_limited`（持续限流，进入 300s 冷却）/ `lock_preflight`（残留锁且不满足自清理闸门，按 detail 清理或 `doctor --fix`）/ `stopped`（人工停止，用 changedFiles 查半成品，recover 可复查）/ `model_mismatch`（实际模型与 --model 期望不符）/ 达到轮数上限…）、执行模型（`modelInfo`：服务商/模型/强度）、已保存的报告与日志路径、`changedFiles` 半成品清单、恢复步骤（`stop`（如在跑）/ `recover` / `resume`）。`run-round` 启动前被拒绝的错误（不落 pause、不发送）：`global_lock_busy` / `global_lock_timeout`（另一个项目的 ZCode 回合在跑；稍后重跑或加 `--wait-lock-sec` 排队）、`cooldown_active`（限流/额度冷却中；等冷却结束或确认恢复后加 `--force-cooldown`）、`round_already_running`（本仓库已有回合）。

## 为什么这样够安全

- **不投错窗口/不覆盖草稿**：根本不接触 GUI；发送 = 子进程 argv，目标由 `--cwd` + `--resume` 精确指定。
- **会话不漂移**：`sessionId` 由 state 持有，每轮命令带上它、返回 JSON 必须原样带回；CLI 若静默新建/换会话，`session_mismatch` 立即抓住。
- **不重复发送**：`run.lock` 单飞 + 跨仓库全局排队锁 + 发送前锁 preflight（残留锁/桌面端在跑不盲发）；`sentAtMs` 已置位即拒绝再次 run-round；恢复只走 `recover`（只读判定，不发送，只升级不降级）；`rate_limited`/`quota_exceeded` 后默认 300s 冷却期内拒绝自动重试。
- **不卡死**：rollout 静默/总时长看门狗杀进程组；运行中 quota 首击即杀、持续限流按阈值杀。
- **停止不误伤**：`stop` 只写标志 + 只杀本回合子进程组（`run.pid` 记录的 childPgid），等 run-round 自己落 `stopped`；超时兜底才升级，全程不碰宿主 shell 与桌面端进程。
- **不悄悄 commit**：回合后 `git rev-parse HEAD` 对比基线，变了只告警暂停，不 reset 不 stash。
- **实现只发生在 ZCode**：本会话只写 `.zcode-review-loop/` 与审核报告，交付代码的唯一写入方是 ZCode 子进程（见「角色边界」；提示词约束，非沙箱强制）。
- **失败不静默**：任何解析/断言失败都 `paused` 落盘，等用户决定，绝不自动重试。

## 禁止事项

- 不在已有回合运行时并行启动 `run-round`（同仓库单飞锁会拒绝；跨项目会被全局锁拒绝/排队，不要绕）；不手改 `state.session.id`。
- 不在 `session_mismatch` 后换会话重试；不在首轮 `no_session_id` 后新建第二个会话重发（先 `recover` 反查）。
- 不省略 `--cwd <repo>`；不用 `--resume` 以外的任何方式「接着聊」（没有 `--new`/`--reset-session` 开关，想换会话只能重新 `init`）。
- 不自动重启/重发；不自行 `git commit` / `git stash` / `git reset` / 还原任何既有改动；不把 `.zcode-review-loop/` 提交。
- 不跳过审核直接把 Nice 或未审核的改动报告为通过；不编造测试结果。
- 不在任务派发后省略执行模型汇报，不编造/猜测模型服务商、模型或思考强度（以 `modelInfo` 为准，缺失就写未知）。
- **不直接实现/修改目标仓库代码**：不 Edit/Write 业务文件、不顺手修 Must/Should、不跑写回式 formatter/codemod/回滚；发现只写 `reviews/round-N.md`，修复全部发回 ZCode（详见「角色边界」）。
- 不在前台阻塞运行 `run-round`/`wait-round`（用宿主后台机制）。
