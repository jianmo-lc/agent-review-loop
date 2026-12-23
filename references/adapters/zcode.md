# ZCode 适配细节（headless CLI，默认执行器）

本文件是 `agent-review-loop` 的 zcode 执行器参考。zcode 是唯一具备完整能力（锁 preflight、跨仓库全局排队锁、presence 检查、manual 降级通道、模型实测）的执行器；其余执行器只实现会话续聊 + 输出解析 + 会话日志监控，详见同目录 `codex.md` / `claude.md` / `agy.md` / `mcode.md`。

## CLI 定位与调用（本机实测 v0.18.4）

- 应用内置 CLI：`/Applications/ZCode.app/Contents/Resources/glm/zcode.cjs`（带 `#!/usr/bin/env node` 的打包脚本）；Windows 为 `~/AppData/Local/Programs/ZCode/resources/glm/zcode.cjs`。独立安装的 `zcode` CLI 在 PATH 时也可用。解析顺序：`ZCODE_CLI_PATH` 环境变量 → `shutil.which("zcode")` → 平台默认路径。
- `.cjs` 需要 `node` 在 PATH（本机 volta node v24）；应用自带的 `node-runtime/` 目录里没有 node 二进制，不作为回退。
- 调用形态：`zcode.cjs -p <prompt> --cwd <folder> --json --mode yolo [--resume <sess_...>] [--attach <abs file>]`。不传 `--resume` 即新会话；续聊必须传目标会话 ID。
- **prompt 长度保护（D10）**：`-p` 内容超过 `MAX_CLI_PROMPT_BYTES`（100000 字节，`ZCODE_LOOP_MAX_PROMPT_BYTES` 可覆盖，<=0 关闭）时，`prepare_cli_prompt` 把全文写入系统临时目录 `zcode-loop-prompt-*.txt`，`-p` 只传「完整任务内容较长…已写入文件 <path>…请先完整读取该文件」的文件指针（marker 保留在首行，保证首轮 rollout 反查命中）；子进程退出后临时文件在 `finally` 删除；`.meta` 记录 `# prompt: {"mode":"file"|"inline","bytes":N,"maxBytes":M}`。当前 loop 每轮消息都很短，正常走 inline。
- **必需环境变量**：`ZCODE_BUILTIN_PROVIDER_CONFIG_FILE=<app>/Contents/Resources/config/provider/zcode-builtin.json`。内置 CLI 按 `dirname(cli)/../config/provider/` 反推 provider 列表，实际却找不到，需显式指路（同 agent-cast `call_zcode`）。独立 CLI 无此文件时忽略即可。
- 防递归/防宿主干扰：派出去的子进程环境清掉 `CLAUDECODE`、`CLAUDE_CODE_ENTRYPOINT`、`CODEX_THREAD_ID`、`CODEX_CI`、`CODEX_SANDBOX`、`ANTIGRAVITY_AGENT`、`ANTIGRAVITY_CONVERSATION_ID`，并注入 `ZCODE_LOOP_ACTIVE=1`。
- 进程组：`subprocess.Popen(..., start_new_session=True)`；看门狗超时 `os.killpg(SIGTERM → SIGKILL)` 整组杀掉。

## flags 清单（`zcode.cjs --help`，v0.18.4）

```
-p, --prompt <text>         单轮无 TUI 执行
--cwd <path>                工作目录
--json                      机器可读 JSON 输出（stdout 一次性打印最终结果）
--resume <sessionId>        按 sess_... 续聊已有会话
-c, --continue              续最近会话（loop 不用）
--mode <build|edit|plan|yolo|guarded>   权限模式；--prompt 默认 yolo（能改文件、跑命令、不被审批卡住）
--attach <path>             随 prompt 附加本地文件（可重复）；loop 里消息正文已含绝对路径，attach 是可选加强
--disallowed-tools <tools...>  整个工具禁用（loop 实际传 `Skill` 防角色串台；不支持 git commit 这类命令级 pattern，所以 commit 仍靠 prompt 约束 + HEAD 断言）
--surface <terminal|desktop>
--agent-always-background <on|off>
--no-color / --verbose
login [zai|bigmodel]        终端内登录（登录只能用户自己做）
```

- **模型不能按次指定**：模型跟随 ZCode 自己的设置；`defaultModelSelection` 位于个人配置仓库（`config.defaultModelSelection`），loop 绝不改写 provider 配置。换模型只能用户在桌面端切好后 attach 新会话。
- `--resume` 不存在的会话：exit 1，stderr `Error: Session not found: sess_...`，stdout 无 JSON（→ `cli_failed`，detail 可见 Session not found）。

## 模型解析事实（实测 `~/.zcode` schema）

- `session_entry` 表：`session_id` / `type` / `data` / `time_created`。实际模型取 `type='runtime/model_selection'` 的最新一行，`data` 是 JSON：`{"modelSelection":{"providerId":...,"modelId":...,"options":{"reasoningLevel":...}}}`（注意列名是 `data` 不是 `value`）。格式化为 `provider/model[$level]`（`zcode_common.session_model` 批量 IN 查询，`list_sessions`/`session_info`/`sessions` 命令都带 `model` 字段）。
- `init --model "p/m$max"` 只做期望校验（解析为 providerId/modelId/reasoningLevel，与 DB 实际逐维比对；期望未给的维度不比较）：attach 时与实际不符直接拒绝；运行回合后不符 → `--require-model` 时 `model_mismatch` 暂停，否则写 `pendingSend.modelWarning` 只告警。实际模型来源优先 rollout 条目**顶层 `model` 字段**（实测 `{providerId, modelId}`，本机 model-io-*.jsonl 核对；`request.modelSelection`/`modelSelection` 为旧结构回退），再回退 `session_model(sid)`，写 `state.session.model`。
- **汇报用 `modelInfo`（`zcode_common.format_model_info`）**：把 `provider/model[$level]` 解析为 `{raw, providerId, providerName, modelId, reasoningLevel, display}`；`providerName` 依次查个人 `provider_config.json` 的 `providerConfigRules.providerRules` → 桌面端 `config.json` 的 `provider` 段（含 `builtin:` 前缀）→ ZCode 内置 `zcode-builtin.json` 的 `providerRules`/`templateRules`，查不到为 `null`（`display` 回退显示 providerId）。`raw` 缺失时 `display` 为「未知（尚未取得实际模型）」，不编造。字段出现在：`prepare-send`/`mark-sent` 返回（预计：attach 取 `session.model`，new 取 `provider_config.json` 的 `defaultModelSelection`，附 `source`）、`run-round`/`wait-round`/`recover` 结果（实际，附 `model`）、`status.modelInfo`（session 或运行中 sidecar 的 model）、`status.rounds[].model` / `initial.model`（每轮实际模型）、结果日志 `round-*.json` 与 sidecar/diag 的 `modelInfo`。

## `--json` 输出（实测）

stdout 是单个多行 pretty-printed JSON 对象（exit 0 时）：

```json
{
  "sessionId": "sess_5c725ce0-32a6-4ba6-94ca-844a5d57bfb3",
  "traceId": "...", "turnId": "turn_...",
  "response": "ok",
  "usage": { "modelRequestCount": 1, "inputTokens": 21005, "outputTokens": 5, "totalTokens": 21010, ... },
  "eventCount": 11,
  "projection": { "status": "idle", "turnCount": 1, "contextUsed": 21010, "contextWindow": 200000 }
}
```

解析用 `zcode_common.extract_json_object`：正向扫 `{` 边界做 `raw_decode`，只接受含 `response`/`sessionId` 键的**顶层**对象（pretty-print 嵌套输出里从尾部反向扫会误取最内层如 `projection`），找不到时退回扫到的第一个 dict；容忍前后噪声。loop 只取 `response`（最终回答 → 摘要文件）与 `sessionId`（回写/断言）。登录/鉴权失败按 `AUTH_ERROR_RE`（login/sign-in/登录/authenticat/unauthorized/api key/not logged in）匹配 stdout+stderr 尾部 → `login_required`。

## 数据存储与桌面版共用

- 会话/消息库：`~/.zcode/cli/db/db.sqlite`（WAL 模式，只读连接 `file:...?mode=ro`）。
  - `session(id, title, directory, path, owner_project_path, time_created, time_updated, time_deleted, time_archived, ...)`：CLI 新建的会话也在 `session` 表里，`directory/path/owner_project_path` = `--cwd` 值，title = prompt 首段。
  - `message(id, session_id, time_created, data)`：`json_extract(data,'$.role')='user'` 且 `instr(data, marker)>0` 确认指令落库；`recover` 反查首轮会话 ID 也走这里。
  - `session_entry(id, session_id, type, data, time_created)`：`type='runtime/model_selection'` 存实际模型（见上节）。
  - `session_runtime_presence(session_id, owner_id, process_id)`：会话活跃进程行（owner 形如 `58051:46fd…`，可含 subagent）。`presence_pids(sid)` 返回 `[{ownerId, processId, alive}]`；`run-round` 发送前发现 alive pid → `session_busy`（`--ignore-presence-pids` 逃生）；`doctor/status` 的 `residue.presencePidsAlive` 只列出不杀。
- 模型调用日志：`~/.zcode/cli/rollout/model-io-<sessionId>.jsonl`，每行 JSON 含 `request.messages` 与 `response.finishReason/text/completedAt`；同一轮长任务多条（`tool-calls` → `stop`），文件尾可能有不带 marker 的条目（如标题生成）——所以判定必须**反向找含本轮唯一 marker 的最新完整条目**（`find_latest_marker_entry`），而不是看最后一行。`--json` 模式下最终结果要等进程退出才打印，看门狗用 rollout mtime + 增量扫描（`RolloutTail`：按字节 offset 逐行解析，统计 lines/toolCalls/model/lastFinishReason 并收集条目 `error`）。
- 与桌面版并存：同一 DB/rollout，CLI 建的会话桌面端可见，桌面会话 CLI 也能 `--resume`。attach 模式下若桌面端正对同一会话生成，`run-round` 发送前用 `ps` 扫 `zcode.cjs` 进程（含会话 ID 或 `--cwd`）→ `session_busy` 暂停，不并发写。`--session new` 的会话归 loop 所有，不要求桌面应用打开。

## 会话延续规则（已拍板）

1. `--session new`：首轮命令不带 `--resume`，CLI 新建会话；返回的 `sessionId` 必须合法并原子写回 `state.session.id`（失败 → `paused(no_session_id)`，不进审核）。
2. 之后每轮一律 `--resume <state.session.id>`；`run-round` 没有 `--new`/`--reset-session`，换会话只能重新 `init`。
3. 每轮返回 `sessionId` 必须等于 state 里的（不等 → `paused(session_mismatch)`，不自动改写、不重发）。
4. 上一次首次发送若**可能已创建会话**而 `session.id` 为空（result ∈ `no_session_id`/`interrupted`/`stalled`/`timeout`/`session_mismatch`/`bad_json`，或结果未知）→ `run-round` 拒绝，先 `recover` 按 marker 反查 DB：查到会话 → 按 rollout 判 done/interrupted；查不到 → `session_unknown`（= 已确认 DB 无本 marker、CLI 未建成会话），允许 resume 后重新 prepare 重试首轮。`login_required`/`cli_failed` 发生在建会话之前，处理后可直接重试。
5. attach 模式首轮即 `--resume sess_xxx`，断言规则相同。

## doctor / probe / recover / stop 排障

- `zcode_cli.py doctor [--fix] [--lock-min-age-sec N]`：输出 `{ok, cliPath, cliVersion, nodePath, providerConfig, dbPath, dbExists, warnings, reason, staleLocks, locksBlocking, desktopRunning, pgrepOk, runtimeResidue, processScanOk, cleanedLocks, globalLock}`；`--fix` 会做一次受控自清理（结果在 `autoClean`/`cleanedLocks`）；不查窗口/屏幕/辅助功能权限。ok=false 按 reason 处理（CLI 缺失 → 装应用或设 `ZCODE_CLI_PATH`；node 缺失 → 装 Node.js；`--version` 失败 → CLI/node 环境异常）。`runtimeResidue` 在 `--repo` 有 loop state 时给出 `run.pid` 内容/存活与 presence 活 pid。`globalLock = {path, held, holder}` 报告跨仓库排队锁当前是否被占用及持有者（`holder` 为 `{pid, repo, marker, startedAt}` JSON 文本）。
- `zcode_cli.py probe`：空临时目录里让 CLI 新建 `probe.txt` 写 ok 并回复；校验 `response` 非空 + 文件写出。消耗一次极小模型调用，用于登录态/写权限自检，非必跑。
- `zcode_cli.py stop --repo <repo> [--wait 10]`（**单写者**）：读 `run.pid` + `run.lock`；空闲即 `alreadyStopped`（不动 state）。否则写 `stop.requested`，只向 `childPgid` 发 SIGTERM，`--wait` 内等 `run.pid.endedAt`（正常路径由 run-round 看到标志自己落 `stopped`）；超时且 child 仍活 → SIGKILL 组；python 仍活/僵住 → SIGKILL pythonPid 并持锁兜底 `_finish_round(stopped)`。绝不杀桌面端/宿主 shell；返回 `stopReport{killedPids, killedGroups, escalatedToKill, elapsedMs, runPidEnded, presencePidsAlive}`。
- `zcode_cli.py recover [--verify]`：锁占用 / run.pid 存活 / ps 扫到本 marker 进程 → `stillRunning`（state 不动，run.pid 存活时附 stop 提示）；复查名单 `RECHECK_RESULTS = interrupted/no_session_id/session_unknown/stopped/quota_exceeded/rate_limited`，名单外的既有结论 → `noActionNeeded`；rollout 最新 marker 条目 `stop` → 升 done（**只升级不降级**）；`stopped/quota_exceeded/rate_limited` 未发现完成条目 → 返回 `kept:true` 维持原 result 不改写；条目未完成且无存活进程 → `interrupted`；首轮 `session.id` 为空时用 marker 反查 `message` 表找回会话 ID（查不到 → `session_unknown`）。`--verify` 在所有给出结论的分支附 verify 结果并写 `pendingSend.verify`。绝不重发。
- 日志：`logs/run-<kind>-r<N>-<short>.log`（CLI 原始 stdout，JSON 解析只看它）、`logs/run-<kind>-r<N>-<short>.err.log`（仅 stderr 正文）、`logs/run-<kind>-r<N>-<short>.meta`（头部：`# run-round ...`、`# prompt: {...}`、`# cmd: ...` 完整命令行；inline 模式含 prompt 全文，file 模式含指针与临时文件路径）、`logs/run-<kind>-r<N>-<short>.meta.json`（**实时诊断 sidecar**，见下节）、`logs/round-<kind>-r<N>-<ts>.json`（结果，含 `diag`/`changedFiles`）、`logs/<kind>-r<N>-<ts>-zcode-summary.txt`（done 时的最终回答）、`logs/verify-<ts>.log`（verify 输出）。鉴权/错误关键词匹配只用 stdout+stderr 正文，绝不碰 meta（prompt/路径可能含 "login" 等词）。
- 进程扫描（`ps -axo command=`）不可用（如受限沙箱）时按需降级，不阻塞主链路：`--session new` 首轮跳过 ps 检查（run.pid 与 presence 检查保留）；attach/resume 轮优先 presence 存活 pid，回退 rollout 活跃度判断——120s 内有写入先剔除「上一轮自己刚结束」的产物（最新 marker 条目 `stop`，或 mtime 落在上一轮完成时间 +60s 宽限内），剩下的才算在飞 → `session_busy` 拒发；`recover` 在 rollout 已 `stop` 时判 done、静默 ≥120s 按 interrupted 落盘、仍有写入则返回 `stillRunning/unknown` 不下结论。`doctor` 用 `processScanOk` 报告 ps 能力、`pgrepOk` 报告 pgrep 能力。

## 运行期产物与实时诊断

- `<state>/run.pid`（JSON，原子写）：`{pythonPid, childPid, childPgid, marker, kind, round, sessionId, startedAt, endedAt, endResult}`。`run-round` 在 Popen 成功后立即写；**endedAt/endResult 在结论落盘后一起补写**（`stop` 等 endedAt 出现时 state 必已收尾）；文件保留供诊断不删除。不记录 pythonPgid（避免误杀宿主 shell 组）。
- `<state>/stop.requested`（JSON `{requestedAtMs, requestedAt}`）：仅 `stop` 写；`run-round` 每轮看门狗最先检查它（优先于进程存活判定），finally 清除。
- `<state>/logs/run-<kind>-r<N>-<short>.meta.json`（实时 sidecar，≥5s 原子刷新 + 退出终版）：`{pid, pgid, pythonPid, kind, round, marker, sessionId, startedAt, elapsedSec, model, modelInfo, rollout:{path,bytes,lines,toolCalls,lastFinishReason}, stderr:{bytes,errorsByType,lastError}, endedAt, result}`。`status.runtime` 在 `zcode_working/send_prepared` 阶段读取最新匹配 pending marker 的 sidecar 并附 `alive`。
- 退出后诊断 `diag`（进 round-*.json、pendingSend.diag、rounds/initial 条目）：`{model, modelInfo, rollout:{...}, stderr:{...}, elapsedSec}`；`changedFiles`（同处记录）：相对 `pendingSend.preSendFiles`（prepare-send 时快照）的 `{added, modified, removed}`——本轮才变脏的已跟踪文件经 `git ls-files` 归入 modified。
- **运行中错误分类（D6）**：`classify_runtime_error` 优先级 `quota_exceeded > login_required > rate_limited`；quota 只认强短语（`insufficient_quota/balance`、`预扣费额度`、`剩余额度`、`余额不足`、`欠费`、`exceeded your current quota`、`payment required`）或 rollout 结构化 `error.message`（**没有**裸 `余额`、`402 `）；429 必须带限流语境（`rate limit`/`too many requests`/`限流`/`429 too many`）。看门狗增量扫描命中：quota/login 首击即杀；rate_limited ≥3 次或首击 ≥180s 才杀；进程退出后 stderr 再补分类一次（快速失败场景）。

## `~/.zcode` 文件锁全清单与阻断谓词

- 扫描（`scan_zcode_locks`）：os.walk `ZCODE_HOME` 深度 ≤8 收集 `*.lock`（目录或文件），跳过 `v2/bots-runtime-locks/` 前缀（微信 bot 等运行时活锁，非空属正常）；另并入 provider 配置目录旁的 `*.json.lock`。每项 `{path, rel, isDir, empty, ageSec, blocking, live}`。
- **阻断谓词（D1）**：`blocking = isDir and empty and rel 命中启动锁 glob`。启动锁位置：`cli/plugins/marketplaces/*/*.json.lock`、`v2/runtime/provider/*/*/endpoint-*/zcode-builtin*.json.lock`、`v2/credentials.json.keyring.lock`、`agents/*.md.lock`、顶层/`cli/`/`v2/` 下的 `*.json.lock`。**非空锁目录 = 其他进程持有的活锁（只报告）；0 字节锁文件自动不阻断**（不靠名字白名单）。已知现场形态：6 个空目录锁 + `v2/bots-runtime-locks/weixin-polling/<hash>.lock`（含 owner.json+lease，非阻断）+ `computer-use/.zcode-cua-helper-install.lock`（0 字节文件，非阻断）。
- `run-round` 在 mark_sent **之前** preflight：blocking 非空时先尝试受控自清理（`clean_stale_zcode_locks`：要求 `desktop_zcode_processes().ok && !running`、`zcode_cli_processes().ok && !running`（`pgrep -f zcode.cjs|zcode-cli`）、`live_presence_pids()` 为空、锁为空目录且 `ageSec >= --lock-min-age-sec`（默认 1s）；只删 `zcode_home` 内命中 `CLI_STARTUP_LOCK_GLOBS` 的目录）。清理成功 → 继续本轮（`preflight.cleanedLocks`）；仍有残留或闸门不满足 → `lock_preflight` 暂停（不发送、不算"可能已建会话"，清完锁可直接重试，无需 recover；detail 含逐条 `rmdir '<path>'` 与未自动清理原因；`--lock-grace-sec` 可对新出现的锁等一个宽限后重扫一次；`--no-auto-clean-locks` 关闭自清理）。回合结束、子进程退出后再做一次 `min_age_sec=0` 的自清理（`preflight.postClean`），清掉本轮 CLI 遗留的锁。桌面端用 `pgrep -x ZCode` 探测（只匹配主进程，不匹配 `zcode-mcp-*`/`zcode-cli`/Helper；`doctor.desktopRunning` 上报）：默认只记入 info，`--require-no-desktop` 时运行中即阻断。
- **桌面端运行时（D12，实测）**：桌面端在跑时 CLI 回合可正常完成（前提是无残留空锁；有 5 个空锁目录时 probe 8s 后以 `Timed out ... marketplace.json.lock` 失败）。桌面端会常驻 `zcode-cli` / `zcode-host-local-*` 进程并在 `session_runtime_presence` 留下自己的会话行，所以原 `zcode_cli_processes` / `live_presence_pids` 闸门在桌面端运行时恒不满足。`--allow-desktop-clean`（doctor `--fix` 同名）放行桌面端场景：`headless_zcode_processes()`（`pgrep -f zcode.cjs`，桌面端不跑它）必须无进程、锁年龄 ≥ `max(--lock-min-age-sec, --desktop-lock-min-age-sec)`（默认 15s，大于锁等待 8s 超时以避开桌面端瞬态持锁）；不再看桌面端自身的 presence 行与 `zcode-cli` 辅助进程。preflight 若发现只剩 `too_young` 跳过，会等到年龄达标再清一次（`preflight.autoCleanWait`）。不传该 flag 时行为与原来一致（桌面端在跑 → `desktop_running` 不清理 → `lock_preflight`）。`--require-no-desktop` 仍可强制要求退出桌面端。
- 桌面端/CLI 并发抢锁仍可能让启动卡 `Timed out ... lock` → `lock_timeout` 暂停（preflight 的兜底路径）；受控自清理只在上述安全闸门全部满足时删除空锁目录，闸门不满足（桌面端/CLI 进程在跑、活跃会话、非空锁）一律不删。
- **全局排队锁（D9，多项目并行）**：实测两个 ZCode 调用并发时一个成功、另一个以 `Timed out after 8003ms waiting for the ZCode file lock: .../marketplace.json.lock` 失败；预置陈旧空锁时 CLI 仍能成功（只在日志里对 builtin-refresh 锁等 8s 超时降级）。因此 `run-round` 在 `_run_lock`（本仓库 `run.lock`）之后、preflight 之前拿跨仓库 flock `~/.zcode-review-loop/global.lock`（`global_lock_path()`，`ZCODE_LOOP_GLOBAL_LOCK` 可覆盖；锁内容 `{pid, repo, marker, startedAt}`，释放时清空）：`--wait-lock-sec 0`（默认）拿不到立刻抛 `global_lock_busy`；`>0` 轮询排队（每 15s 打印 still waiting），超时抛 `global_lock_timeout`——两者都不发送、不改 state，稍后重跑 `run-round` 即可。`doctor.globalLock` 可查占用。
- **失败冷却（D11）**：`apply_round_result` 在结果为 `rate_limited`/`quota_exceeded` 时写 `state.failureCooldown = {result, atMs, untilMs, cooldownSec}`（默认 300s，`state.limits.failureCooldownSec` / `ZCODE_LOOP_FAILURE_COOLDOWN_SEC` 可调），`nextAction` 附冷却截止时间；`done` 时清除。`run-round` 入口检查 `active_failure_cooldown(state)`：生效中直接抛 `cooldown_active`（不发送）；`--force-cooldown` 忽略并清除后继续（若再次失败会重新记冷却）。`status.failureCooldown` 给出剩余秒数；`resume` 的 `nextAction` 也会提示冷却剩余。

## ZCode 侧角色串台与 ~/.zcode 文件锁（实测事故与防线）

- **角色串台**：ZCode CLI 会把 `~/.agents/skills` 下所有 skill 当作 `user/agents` 可见（`zcode.cjs skills list` 能列出 66 个，含本 skill）。当 prompt/路径出现 `agent-review-loop`、`zcode-review-loop`、`[review-loop:...]`、`[zcode-loop:...]` 字样时，模型会调用 Skill 工具加载同名 skill，把自己当审核方并拒绝实现（还会运行 `loop_state.py pause`）；一旦加载，同会话后续轮次要求“不要加载”仍可能继续拒绝。防线：
  1. `run-round` 传 `--disallowed-tools Skill`，从工具集里移除 Skill；
  2. 每轮指令首部追加【实现方角色声明】（你是实现方、禁止加载任何 skill/读其文件、禁止运行 loop 脚本、只改业务代码；旧文案里的 “zcode-review-loop 第 N 轮” 已改为 “第 N 轮代码审核结果”）；
  3. 子进程 env 带 `ZCODE_LOOP_ACTIVE=1`，`loop_state.py` / `zcode_cli.py` / `zcode_session.py` 的 `main` 检测到即拒绝执行（防它改 loop 状态）；
  4. 仍出现自称审核方/拒绝实现/0 改动：pause 并归档该会话重开，不要在同一会话里反复纠正。
- **文件锁**：ZCode CLI 启动时会拿 `~/.zcode` 下的 mkdir 锁（`~/.zcode/cli/plugins/marketplaces/*/marketplace.json.lock`、provider 目录旁的 `zcode-builtin-refresh.json.lock`）。桌面端在运行/刷新，或崩溃残留空锁目录时，headless 启动会 8s 后报 `Timed out ... waiting for the ZCode file lock: ...` 并退出。`run-round` 把它识别为 `lock_timeout` 暂停（`nextAction` 指引退出/重启桌面端、确认无 zcode 进程后清理空锁目录再 resume）；`doctor` 用 `staleLocks` 列出这些锁，`doctor --fix` 或 `run-round` 的受控自清理会在安全闸门满足时自动 `rmdir` 空锁目录（详见上）。

## 刻意不做的（同 agent-cast 的取舍）

- 不做自动重试：失败即 `paused` 等用户；`rate_limited`/`quota_exceeded` 仅做 300s 冷却拒绝（`--force-cooldown` 可手动提前），不自动重发。
- 只读保障靠「scope + HEAD 断言 + 审阅环节」，不拿 CLI 的目录快照当安全边界（CLI 在 yolo 模式本来就能写）。
- `--effort`/模型选择不支持，按 ZCode 自己的设置跑。
