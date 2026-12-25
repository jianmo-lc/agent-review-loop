---
name: agent-review-loop
description: >
  Drive a headless implementation agent through a plan/review loop until no Must fix / Should fix remains.
  The current session reviews each round with ponytail-review and sends findings back to the same
  implementation session. Executors: zcode (default), codex, claude, agy, mcode, workbuddy.
  Use whenever the user asks for /agent-review-loop, "X 实现我审核", "X 闭环", "让 X 实现并审核循环",
  "审核并驱动 X 修改", "review loop", or wants an external agent session (ZCode / Codex CLI / Claude Code /
  Antigravity CLI / MiniMax Code / WorkBuddy Code) to implement changes while the current session reviews each round and
  sends findings back. The skill handles state persistence, review scope, headless CLI delivery with
  fail-closed verification, a stall watchdog and session-id locking.
argument-hint: "[需求/计划文件或说明] [--executor zcode|codex|claude|agy|mcode|workbuddy] [--model provider/model$level] [--session new|sess_xxx] [--mode auto|manual] [--max-rounds 8]"
---

# 实现代理 ↔ ponytail-review 审核闭环（agent-review-loop）

你（当前会话）是**审核者与驱动者**：用 `ponytail-review` 审核执行方（worker）的交付，把 Must fix / Should fix 发回**同一个** worker 会话让它修改，再审核，直到没有 Must fix 和 Should fix。worker 是另一个实现代理，通过各自的原生 headless CLI 驱动（子进程调用，不需要桌面应用窗口可见或截屏点击）。默认执行器是 ZCode，也可用 `--executor` 选 Codex CLI / Claude Code / Antigravity CLI / MiniMax Code / WorkBuddy Code（CLI 名 `codebuddy` / `cbc`）。

核心原则：**fail-closed（不确定就暂停，绝不盲发/重发）**、**状态落盘可恢复**、**会话 ID 锁定**、**只动审核与派工，不 commit、不 stash、不还原用户工作区**、**本会话只做计划与审核，不直接实现**。

各执行器的命令形态、输出解析、存储位置、模型实测方式与已知坑见 `references/adapters/`：`zcode.md`（默认，含锁/全局排队/manual 细节）、`codex.md`、`claude.md`、`agy.md`、`mcode.md`、`workbuddy.md`。

## 执行器一览

| 维度 | zcode（默认） | codex | claude | agy | mcode | workbuddy |
| --- | --- | --- | --- | --- | --- | --- |
| 名称 | ZCode CLI（内置 `zcode.cjs`） | Codex CLI | Claude Code | Antigravity CLI | MiniMax Code | WorkBuddy Code（`codebuddy` / `cbc`） |
| 调用 | `-p <prompt> --cwd <repo> --json --mode yolo [--resume sid]` | `exec [resume sid] --json -o <last> ... -`（stdin） | `-p --output-format json [--resume sid] ...`（stdin） | `-p <prompt> --output-format json [--conversation sid] --mode accept-edits ...` | `exec --cwd <repo> --output-format json --permission full --prompt-mode coding [--session sid] --input -`（stdin） | `-p --output-format json [--resume sid] ...`（stdin） |
| 会话 id | `sess_...` | UUID | UUID | UUID（`conversation_id`） | `mvs_<hex>` | UUID |
| 会话存储 | `~/.zcode/cli/db/db.sqlite` + `cli/rollout/model-io-<sid>.jsonl` | `$CODEX_HOME/sessions/**/rollout-*-<sid>.jsonl` | `$CLAUDE_CONFIG_DIR/projects/<cwd 编码>/<sid>.jsonl` | `~/.gemini/antigravity-cli/conversations/<sid>.db` + `history.jsonl` | `~/.minimax/v2/sessions/**/session_<b64(sid)>/`（`messages.jsonl`、`llm-call.json`） | `$CODEBUDDY_CONFIG_DIR/projects/<cwd 编码>/<sid>.jsonl`（`~/.codebuddy`） |
| 模型实测 | rollout 顶层 `model` / DB `runtime/model_selection` | rollout `turn_context` | transcript `assistant.message.model` + `modelUsage` | **不可实测**，回退 `--model` 声明值 | `messages.jsonl` + `llm-call.json`（含思考强度） | transcript `message.model`/`effort` + `modelUsage` |
| `--model` | 不支持（仅 attach 期望校验；换模型在桌面端切换后 attach） | `--model <modelId> [--effort]` | 同左 | 同左 | `--model <provider>/<modelId> [--effort]`（provider `mcode` 归一化为 `minimax`） | `--model <modelId> [--effort]` |
| 运行监控 | rollout 增量 + stderr | 输出日志 + JSONL 错误事件 + stderr | 会话日志 transcript + stderr | 输出日志 + stderr | 会话日志 transcript + stderr | 会话日志 transcript + stderr |
| 角色串台防线 | `--disallowed-tools Skill` + `ZCODE_LOOP_ACTIVE=1` + 每轮角色声明 | 每轮角色声明 | `--disallowedTools Skill` + 角色声明 | `--disable-slash-commands` + 角色声明 | 每轮角色声明 | `--disallowedTools Skill` + 角色声明 |
| 附加能力 | 锁 preflight、跨仓库全局排队锁、presence 检查、manual 降级、attach、`--attach` | 无 | 无 | 无 | 无 | 无 |

公共能力（所有执行器）：`doctor` / `probe` / `run-round` / `stop` / `recover`；会话 id 首轮锁定 + 续轮断言；`changedFiles` 半成品差异；HEAD 断言；失败冷却（`rate_limited`/`quota_exceeded` 后默认 300s 冷却拒绝自动重试）；长 prompt 保护（>100KB 落临时文件只传指针，marker 留在首行）；回合看门狗（stalled / timeout 杀进程组）；运行中 quota 首击即杀、持续限流按阈值杀。

## 角色边界（硬约束：本会话不实现）

- 本会话在 loop 的**任何阶段**（初始化前、等待初始任务、审核轮次、暂停后、恢复后）都**不得**对目标仓库（`<repo>`）内除状态目录之外的任何文件执行创建、修改、删除、重命名、回滚；也不得运行会改写交付代码的命令（如写回式 formatter/`--fix`、codemod、`git checkout --`、`git apply` 等）。读代码、跑只读检查可以。
- 允许本会话写入的范围只有：`<repo>/.review-loop/**`（state / reviews / prompts / logs；若仓库已有旧版 `.zcode-review-loop/state.json` 则沿用该目录），以及把用户聊天里的需求原样转存到 `prompts/initial-task-source.md` 这类任务文件。
- **所有实现与修复只能交给执行方**（`prepare-send` → `run-round`，zcode manual 模式走 `manual-copy` → 用户粘贴 → `wait-round`），包括"就改一行""顺手修一下"的小问题；审核发现一律只写进 `reviews/round-N.md`，由下一轮发回。
- 如果用户在流程中要求本会话直接实现或修改代码：有状态时先 `loop_state.py pause --repo <repo> --reason "用户要求本会话直接实现"`，向用户说明本 skill 下本会话只做计划与审核、不直接实现；只有用户明确要求中止/退出本 skill 流程后，才可按普通会话处理。
- 以上是提示词层约束，脚本无法强制拦截宿主模型自己的编辑工具；一旦发现自己在改仓库源码，立即停止并在汇报里如实说明（不要把改动冒充执行方的交付）。
- 防角色串台（执行方可能扫描 `~/.agents/skills` 并加载本 skill 把自己当审核方拒绝实现）：每轮指令首部都带【实现方角色声明】；子进程环境带 `REVIEW_LOOP_ACTIVE=1`（zcode 另带 `ZCODE_LOOP_ACTIVE=1`）使 loop 脚本拒绝被 worker 调用；zcode/claude/workbuddy 额外禁用 Skill 工具，agy 禁用 slash command。若仍出现执行方自称审核方/拒绝实现/0 改动：立即 pause 汇报，**不要在同一会话反复纠正**；归档该会话、用新任务重开。

## 前置与依赖

- 对应执行器的 CLI 已安装并已由用户登录过（loop 不做任何登录操作；登录只能用户自己在终端完成）。先跑 `driver.py doctor --repo "$PWD"` 自检（不消耗模型调用）。首次使用或怀疑登录失效时跑 `driver.py probe`（消耗一次极小模型调用，在临时目录验证回复与写文件权限；未登录的 CLI 若挂在 OAuth 等待上会被提前识别并终止）。
- 每轮审核前加载 `ponytail-review` skill 并严格按其格式输出。
- `python3`（macOS 标准库即可；zcode manual 降级的剪贴板需要 pyobjc AppKit，缺失时输出全文让用户手动复制）。
- 先检查仓库验证命令（`package.json` scripts / Makefile / README），作为 `--verify` 传给 `init`。
- 两种模式：`auto`（默认，CLI 派工+取结果全自动）；`manual`（降级：**仅 zcode**，仅支持 attach 已有会话，人工粘贴发送，`wait-round` 只盯 rollout 等完成）。非 zcode 执行器只支持 `--session new --mode auto`。
- **模型选择**：
  - zcode：CLI 无 `--model`，loop 绝不改写 `provider_config.json`/默认模型。要换模型：用户在桌面端切好后 `--session sess_xxx` attach。`init --model provider/model[$level]` 只作为 attach 会话的期望模型，与 DB 实际模型不符直接拒绝。
  - codex / claude / agy / mcode / workbuddy：`init --model provider/model[$level]` 会显式传给 CLI（`--model <modelId>` + 合法时加 `--effort <level>`，mcode 传 `provider/modelId`）；不传则用 CLI 自身默认。`--require-model` 时运行回合实际模型与 `--model` 不符 → `model_mismatch` 暂停（默认只 warning，见 `status.session.model` / `pendingSend.modelWarning`）。agy 无法实测模型，`modelInfo` 回退声明值并显示「（执行方声明，未实测）」。
- **zcode 专属运行约束**（详见 `references/adapters/zcode.md`）：运行 loop 期间建议退出 ZCode 桌面端（headless CLI 与桌面端共用 `~/.zcode` 文件锁）；`run-round` 发送前做锁 preflight 与受控自清理（残留空锁目录不满足安全闸门 → `lock_preflight` 暂停；`doctor --fix` 可单独清理；`--allow-desktop-clean` 支持桌面端开着时受控清理）；跨仓库全局排队锁（`~/.zcode-review-loop/global.lock`，`--wait-lock-sec` 可排队等待，默认拿不到立刻 `global_lock_busy`）；`--require-no-desktop` 可强制要求退出桌面端；`--session sess_xxx` attach 桌面端会话时用 presence 判忙（`--ignore-presence-pids` 逃生），`ps` 不可用（`doctor.processScanOk=false`）时回退 rollout 活跃度判断。
- 非 zcode 执行器无锁 preflight / 全局排队锁 / presence 检查；`--attach` 仅 zcode 支持。

脚本目录：`~/.agents/skills/agent-review-loop/scripts/`（下文写作 `$SK`）。所有脚本输出 JSON，失败退出码非 0。

## 状态与文件

状态都在 `<repo>/.review-loop/`（若已有旧版 `.zcode-review-loop/state.json` 则就地沿用旧目录；`init` 会自动把两个目录名都加入 `.git/info/exclude`，不要提交）：

```
state.json          # 阶段、执行器（executor）、会话（含 sessionId/model）、基线、轮次、pendingSend、limits、nextAction（version 2）
reviews/round-N.md  # 每轮 ponytail-review 报告
prompts/            # 初始任务副本 + 每轮带 marker 的短指令
logs/               # run-*.log（CLI 原始输出）、run-*.err.log、run-*.meta（命令行头部）、
                    # run-*.meta.json（实时诊断 sidecar：pid/elapsed/model/rollout/stderr 统计，≥5s 刷新）、
                    # round-*.json（结果，含 diag 与 changedFiles）、每轮 worker 摘要、verify-*.log
run.pid             # 当前回合进程记录（pythonPid/childPid/childPgid/marker/startedAt；结束后补 endedAt/endResult，保留供诊断）
run.lock            # run-round 单飞锁
stop.requested      # stop 命令写入的停止标志，run-round 收尾时清除（瞬时文件）
history/            # reset --archive 的归档目录（<loopId>-<时间戳>/）
```

**每次开始、续聊或压缩上下文后，先运行 `loop_state.py status --repo <repo>` 并信任 `state.json` 的 `phase` / `pendingSend` / `nextAction`；不要重复发送已发送的指令。** 执行器由 `state.executor` 持久化（缺省 `zcode`）；`driver.py doctor/probe` 可用 `--executor` 临时覆盖检查对象。

阶段机：`idle` →（`send_prepared` → `working`）→ `review_pending` → `review_ready`（有小问题待发回）→ ... → `passed`；任何不安全/异常情况 → `paused`（带 `pauseReason`）。

## 命令速查

```bash
SK=~/.agents/skills/agent-review-loop/scripts

# 自检与初始化
python3 $SK/driver.py doctor --repo "$PWD"
python3 $SK/driver.py probe --repo "$PWD"        # 可选：首次使用/怀疑登录失效（--executor 可覆盖）
python3 $SK/loop_state.py init --repo "$PWD" --executor zcode --session new --max-rounds 8 \
  --verify "pnpm test" --verify "pnpm typecheck" [--exclude ".scratch/**"] [--include-current] [--task-file <plan.md>] \
  [--model "prov/model$level" --require-model] [--baseline-verify] [--force（覆盖已有 state）]
python3 $SK/loop_state.py status --repo "$PWD"
python3 $SK/loop_state.py scope --repo "$PWD"

# 每轮：准备 → 后台运行 → 审核
python3 $SK/loop_state.py prepare-send --repo "$PWD" --kind initial      # 或 --kind review --round N
python3 $SK/driver.py run-round --repo "$PWD"                            # 后台运行，阻塞至本轮结束
#   多项目并行（仅 zcode）：run-round --repo "$PWD" --wait-lock-sec 1800（全局排队）；冷却期内强制重试：--force-cooldown
#   桌面端开着跑（仅 zcode）：run-round --repo "$PWD" --allow-desktop-clean
python3 $SK/loop_state.py record-review --repo "$PWD" --round N --must 1 --should 4 --nice 3 \
  --review-file .review-loop/reviews/round-N.md

# 运行中回合的停止（单写者：只杀 run-round 的子进程组，不碰桌面端/宿主 shell）
python3 $SK/driver.py stop --repo "$PWD" [--wait 10]

# 后台任务被打断/取消后的恢复（绝不重发；只升级不降级）
python3 $SK/driver.py recover --repo "$PWD" [--verify]

# 验证命令与归档重开
python3 $SK/loop_state.py verify --repo "$PWD" [--timeout-sec 300] [--only N]
python3 $SK/loop_state.py reset --repo "$PWD" [--no-archive] [--force]   # 归档到 history/ 并清空，之后可重新 init

# manual 降级通道（仅 zcode + attach 会话）
python3 $SK/driver.py manual-copy --repo "$PWD"
python3 $SK/zcode_session.py delivered --session <sid> --marker <marker> --wait 10
python3 $SK/loop_state.py mark-sent --repo "$PWD" --marker <marker> --via manual
python3 $SK/loop_state.py mark-delivered --repo "$PWD" --marker <marker> --message-id <id> --time-created <ts>
python3 $SK/driver.py wait-round --repo "$PWD"                           # 后台运行

python3 $SK/loop_state.py pause --repo "$PWD" --reason "..."
python3 $SK/loop_state.py resume --repo "$PWD"
```

## 流程

### 0. 初始化

1. 确认在 git 仓库内，选执行器（用户没指定就 `zcode`），跑 `driver.py doctor`（CLI 路径/版本/登录前置/会话存储目录）。首次使用或怀疑登录失效时加跑 `driver.py probe`。
2. 选择会话模式：
   - `--session new`（默认，所有执行器）：首轮由 CLI 新建会话，成功后把返回的 `sessionId` 写回 state 并**锁死**在它上面。
   - `--session sess_xxx`（attach，**仅 zcode**）：接管用户已有的 ZCode 会话；用 `zcode_session.py sessions --workspace "$PWD"` 列出候选（默认隐藏 subagent 与归档会话，`--all` 看全量），多个候选时让用户选，不要猜。attach 会话若桌面端正开着并有在飞回合，run-round 会 `session_busy` 暂停。
   - `manual` 模式只允许配合 zcode 显式 `--session sess_xxx`（`init` 直接拒绝 `manual + new` 及非 zcode 的 manual）。
3. 选择启动方式：
   - **带实现任务**：有文件传 `--task-file <file>`；只有聊天文字就写入 `.review-loop/prompts/initial-task-source.md`（旧目录沿用则为 `.zcode-review-loop/...`）再传给 `--task-file`。**initial 计划分 milestone**：把任务拆成有明确完成标志的小步（如「写模块 A 并跑通 X → 再做 B」），让半成品中断时容易判断归属。然后 `prepare-send --kind initial`。
   - **接管已完成改动**（用户说「已经实现完了，开始审核」）：`init --include-current`，用 `--exclude` 排除与本次交付无关的既有脏文件（如 `.scratch/**`）；先跑 `scope` 把将审核的文件清单报给用户确认归属。
   - **默认（future 基线）**：记录启动时已有脏文件哈希；审核范围只包含启动后新增/变化的文件，不碰无关改动。基线不干净时 init 会把前 10 个路径写进 `warnings`；`init --baseline-verify` 可对脏基线预跑一次 verify，结果存 `baseline.verifyHealth`（区分"本来就不通过"与 worker 改坏）。
4. 向用户简报：执行器与模型（如指定）、会话模式（new/attach 的 id+标题）、模式（auto/manual）、基线（HEAD + 既有脏文件数）、`nextAction`。之后无需逐轮确认。
5. **并行约束**：loop 运行期间不要让本会话的 subagent 并行改 `<repo>`（半成品归属会混入 `changedFiles`）；执行方会话本身可能带 subagent，attach 桌面端会话时注意桌面端也可能对同一会话发消息——CLI 建的会话在桌面端可见，双方都能写，不要两头同时派工。

### 1. 发送指令（初始任务或每轮审核结果）

`prepare-send` 生成唯一 marker（形如 `[review-loop:ab12cd:review:r1:9f2a]`）和短指令文件：首行 marker，正文指向审核/任务文件绝对路径，并要求修 Must/Should、跑验证命令、回复摘要、不 commit。marker 是审计与恢复锚点（会话日志/DB 反查都靠它），不承担上下文传递——上下文靠执行方持久化的会话历史。

**auto 模式（默认）：** `prepare-send` 后，用宿主的后台运行机制（如 Bash `run_in_background`）启动：

```bash
python3 $SK/driver.py run-round --repo "$PWD"
```

`run-round` 阻塞到本轮结束：单飞锁防并发 →（zcode：**全局排队锁** → **锁 preflight**/受控自清理，不通过 → `lock_preflight` 暂停且不发送）→ 按 `state.executor` 组装命令（zcode `-p <msg> --cwd <repo> --json --mode yolo [--resume <sid>]`；codex/claude/mcode/workbuddy 从 stdin 喂 prompt；agy 把 prompt 放 argv；prompt 超 100KB 自动改传临时文件指针；首轮无 resume/session 参数，之后一律带 state 里的会话 id）→ 写 `run.pid` → 看门狗（默认 2s 轮询）盯 `stop.requested` 标志、输出日志/会话日志 **增量扫描**（结构化错误与 stderr 关键词：quota 首击即杀；限流 ≥3 次或持续 ≥180s 才杀）、日志/会话 mtime 静默与总时长 → 每 ≥5s 刷新实时诊断 sidecar `logs/run-*.meta.json` → 退出后解析 JSON/JSONL 的回复与 session id → **sessionId 断言**（首轮必须拿到合法 id 并写回 state；续轮必须与 state 相等，否则 `session_mismatch` 暂停）→ **HEAD 断言**（变了即 `head_changed` 暂停告警，不回滚）→ 记录实际模型到 `session.model` 并按 `--model` 期望校验 → 计算 `changedFiles`（相对 `preSendFiles` 快照的半成品差异）→ 落盘摘要并把 `phase` 推到 `review_pending` 或 `paused`。`run-round` 结束后 `run.pid` 带 `endedAt/endResult`，`status.runtime`/`status.residue` 可查残留。发送前若处于 `failureCooldown` 冷却期（上次 `rate_limited`/`quota_exceeded`，默认 300s）会直接 `cooldown_active` 拒绝；确认已恢复可加 `--force-cooldown`。

宿主拿到后台完成通知后直接 `loop_state.py status --repo "$PWD"` 读结果；done 时读 `logs/` 里的 worker 摘要（整合进审核的验证声明，注明是否我方复跑测试）。**不要在前台阻塞跑 run-round，也不要反复轮询。**

**派发后必须汇报执行模型（硬规则）**：每次任务派发后（auto：后台启动 `run-round` 后；manual：`mark-sent` 成功后）立即向用户汇报本轮执行任务的**模型服务商、模型、思考强度**，格式：`模型：<providerName>（<providerId>）/ <modelId> / 强度 <reasoningLevel>`。派发时用 `prepare-send`/`mark-sent` 返回的 `modelInfo`（预计：已有实际模型取 `session.model`；否则取 `init --model` 声明值；zcode new 取 `provider_config.json` 默认选择）；回合结束后用 `run-round`/`wait-round` 返回的 `modelInfo` 或 `status.modelInfo`（实际，来自会话日志/DB/输出）核对，若实际与预计不一致必须追加更正。`modelInfo.display` 带「（执行方声明，未实测）」时照实说明（如 agy 无法实测模型）。`modelInfo.raw` 为空时如实写「未知（尚未取得实际模型）」，**不得省略、不得猜测或编造服务商/模型/强度**。暂停/失败汇报也要带最近一次 `modelInfo`；最终汇报轮次表包含每轮执行模型（`status.rounds[].model` / `initial.model`）。

**manual 模式（降级，仅 zcode + attach 会话）：**

1. `driver.py manual-copy`：输出指令全文（尽量写入剪贴板）+ 目标会话标题/ID。
2. 请用户确认目标会话后手动粘贴发送并回复已发送。
3. `zcode_session.py delivered --session <sid> --marker <marker> --wait 10` 在 DB 确认 marker 送达；未确认就提醒用户，不要进入下一步。
4. `loop_state.py mark-sent --via manual` + `mark-delivered --message-id <id> --time-created <ts>`。
5. 后台运行 `driver.py wait-round`（只盯 rollout：`stop` 且 rollout/工作区安静 → done；静默 7 分钟 → stalled；55 分钟 → timeout）。不猜窗口、不自动粘贴、不做进程判定。

### 2. 完成判定、停止与恢复

- 看门狗内置于 `run-round`：会话/输出日志静默 > 7 分钟（`stallQuietSec`）或总时长 > 55 分钟（`roundTimeoutSec`）→ 杀掉整个进程组 → `paused(stalled/timeout)`。运行中检测到额度不足（quota）立即杀；持续限流（≥3 次 / ≥180s）杀。
- **停止回合用 `driver.py stop --repo "$PWD"`**（单写者：写 `stop.requested` 并只向 run-round 的子进程组发信号，等它自己落 `stopped`；超时才升级 SIGKILL 并兜底落盘）。**绝不要直接杀宿主 shell 或进程树里其他 pid**；stop 只处理本 loop 的 `run.pid` 记录，桌面端/其他 worker 进程只列出不杀。
- 后台任务被宿主强杀（SIGKILL 场景 run-round 来不及收尾）：**先 `stop`**（清干净子进程组与标志），再**运行 `python3 $SK/driver.py recover --repo "$PWD"`**——它按 run.pid/会话日志/DB/存活进程幂等判定，**只升级不降级**（会话日志显示完成 → 升 `done`；`stopped/quota_exceeded/rate_limited` 未发现完成条目时维持原 result 不改写成 interrupted），绝不重发。SIGINT/SIGTERM 场景 run-round 自己会标记 `interrupted`。`recover --verify` 在结论上附 verify 命令的实际结果。
- 暂停轮的**半成品归属**：`status.lastChangedFiles` / `pendingSend.changedFiles` 列出本轮相对发送前快照的新增/修改文件（loop 不自动回滚）；interrupted/stalled/timeout/stopped/quota 轮都可能留下半成品，审核时先核对 `changedFiles` 与上轮交付的差异再决定保留或请用户处理。
- 结果为 paused：向用户汇报 `pauseReason` 并停下；不要自动重发、不要换会话、不要继续下一轮。用户处理后运行 `loop_state.py resume`。
- 结果为 done：进入审核。审核前可跑 `loop_state.py verify --repo "$PWD"` 复跑验证命令（不改 phase，日志写 `logs/verify-*.log`）。

### 3. 审核轮次

1. 下一轮号 = 已记录最大轮次 + 1（初始任务完成后为 1）。运行 `loop_state.py scope --repo "$PWD"` 获取基线以来交付文件清单；`count=0` 时先核查是否真的没有改动（不要编造审核），必要时暂停询问。
2. 加载并遵循 `ponytail-review` skill：完整阅读改动（`git diff <baseHead>` + 新增文件 + 必要上下文），负载假设写清楚；可以把 worker 声称的验证结果写进报告，但关键路径建议自己复跑相关测试，不要把未验证说成已验证。
3. 报告写入状态目录的 `reviews/round-N.md`（新目录 `.review-loop/reviews/round-N.md`；沿用旧目录时用 `.zcode-review-loop/reviews/round-N.md`），格式严格遵守 `references/review-protocol.md`（Must fix / Should fix / Nice to have 编号，每条含 What this is / Problem / Fix / If we skip it，末尾 `Verdict:` 与 `Lean:`）。
4. 运行 `record-review` 记录准确保留的 `--must/--should/--nice` 计数。
   - `must=0 && should=0` → `phase=passed`：**停止循环**，向用户交付最终汇报，不要把只有 Nice 的报告发回 worker。
   - 否则若 `round >= maxRounds` → `pause` 并汇报剩余问题，等用户裁决。
   - 否则 `prepare-send --kind review --round N`，回到第 1 步的后台 `run-round`（续同一会话）。

### 4. 结束与汇报

- 通过时汇报：轮次表（每轮 must/should/结果/执行模型）、最终改动文件摘要、我方实际跑过的验证命令与结果、未采纳的 Nice to have（编号+原因）、未提交提醒（不要自行 commit）。
- 暂停/失败时汇报：当前轮、`pauseReason`（`login_required` / `stalled` / `timeout` / `session_mismatch` / `head_changed` / `interrupted` / `no_session_id` / `session_busy` / `lock_timeout` / `quota_exceeded`（额度不足，充值或换模型后重开/attach 新会话；进入 300s 冷却）/ `rate_limited`（持续限流，进入 300s 冷却）/ `lock_preflight`（zcode 残留锁且不满足自清理闸门，按 detail 清理或 `doctor --fix`）/ `stopped`（人工停止，用 changedFiles 查半成品，recover 可复查）/ `model_mismatch`（实际模型与 --model 期望不符）/ 达到轮数上限…）、执行模型（`modelInfo`：服务商/模型/强度）、已保存的报告与日志路径、`changedFiles` 半成品清单、恢复步骤（`stop`（如在跑）/ `recover` / `resume`）。`run-round` 启动前被拒绝的错误（不落 pause、不发送）：`global_lock_busy` / `global_lock_timeout`（zcode：另一个项目的回合在跑；稍后重跑或加 `--wait-lock-sec` 排队）、`cooldown_active`（限流/额度冷却中；等冷却结束或确认恢复后加 `--force-cooldown`）、`round_already_running`（本仓库已有回合）。

## 为什么这样够安全

- **不投错窗口/不覆盖草稿**：根本不接触 GUI；发送 = 子进程 argv/stdin，目标由 `--cwd` + 会话 id 精确指定。
- **会话不漂移**：`sessionId` 由 state 持有，每轮命令带上它、返回必须原样带回；CLI 若静默新建/换会话，`session_mismatch` 立即抓住。
- **不重复发送**：`run.lock` 单飞 +（zcode）跨仓库全局排队锁 + 发送前锁 preflight；`sentAtMs` 已置位即拒绝再次 run-round；恢复只走 `recover`（只读判定，不发送，只升级不降级）；`rate_limited`/`quota_exceeded` 后默认 300s 冷却期内拒绝自动重试。
- **不卡死**：会话/输出日志静默与总时长看门狗杀进程组；运行中 quota 首击即杀、持续限流按阈值杀。
- **停止不误伤**：`stop` 只写标志 + 只杀本回合子进程组（`run.pid` 记录的 childPgid），等 run-round 自己落 `stopped`；超时兜底才升级，全程不碰宿主 shell 与桌面端进程。
- **不悄悄 commit**：回合后 `git rev-parse HEAD` 对比基线，变了只告警暂停，不 reset 不 stash。
- **实现只发生在执行方**：本会话只写状态目录与审核报告，交付代码的唯一写入方是 worker 子进程（见「角色边界」；提示词约束，非沙箱强制）。
- **失败不静默**：任何解析/断言失败都 `paused` 落盘，等用户决定，绝不自动重试。

## 禁止事项

- 不在已有回合运行时并行启动 `run-round`（同仓库单飞锁会拒绝；zcode 跨项目会被全局锁拒绝/排队，不要绕）；不手改 `state.session.id` / `state.executor`。
- 不在 `session_mismatch` 后换会话重试；不在首轮 `no_session_id` 后新建第二个会话重发（先 `recover` 反查）。
- 不省略 `--cwd <repo>`；不用会话 id 以外的任何方式「接着聊」（没有 `--new`/`--reset-session` 开关，想换会话只能重新 `init`）。
- 不自动重启/重发；不自行 `git commit` / `git stash` / `git reset` / 还原任何既有改动；不把状态目录（`.review-loop/` 或沿用的 `.zcode-review-loop/`）提交。
- 不跳过审核直接把 Nice 或未审核的改动报告为通过；不编造测试结果。
- 不在任务派发后省略执行模型汇报，不编造/猜测模型服务商、模型或思考强度（以 `modelInfo` 为准，缺失就写未知）。
- **不直接实现/修改目标仓库代码**：不 Edit/Write 业务文件、不顺手修 Must/Should、不跑写回式 formatter/codemod/回滚；发现只写 `reviews/round-N.md`，修复全部发回 worker（详见「角色边界」）。
- 不在前台阻塞运行 `run-round`/`wait-round`（用宿主后台机制）。
