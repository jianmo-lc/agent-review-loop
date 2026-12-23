# Codex CLI 适配细节（执行器 `codex`）

`agent-review-loop` 的 Codex 执行器：原生 headless `codex exec`（本机实测 codex-cli 0.180.x）。只实现会话续聊、输出解析、会话日志模型实测与错误分类；无锁 preflight / 全局排队锁 / presence 检查 / manual 降级通道（`--attach` 会被拒绝）。

## CLI 定位

解析顺序：`CODEX_CLI_PATH` → `shutil.which("codex")` → `~/.volta/bin/codex` → `~/.local/bin/codex` → `/opt/homebrew/bin/codex` → `/usr/local/bin/codex`。命中后返回 `abspath` 而非 `realpath`（volta 的 `bin/codex` 是指向 volta-shim 的符号链接，解析后会拒绝直接调用）。

## 调用形态

```
codex exec [resume <thread_id>] --json -o <out_log>.last.txt \
    --skip-git-repo-check -c sandbox_mode="workspace-write" \
    [-C <repo>] [--model <modelId>] [--effort <level>] -
```

- prompt 走 **stdin**（`-` 结尾，`PROMPT_VIA_STDIN=True`）。
- 首轮不带 `resume`，带 `-C <repo>`；续轮 `codex exec resume <sid>`（会话自带 cwd，不再传 `-C`）。
- `--model` / `--effort` 只在 `state.modelSelection`（`init --model`）存在时传入；`--effort` 仅接受 `minimal/low/medium/high/xhigh`（大小写不敏感，非法值静默省略，不阻断）。
- `-o <file>` 让 CLI 把最终回复另写一份，作为 `item.completed` 缺失时的回退来源。

## 输出与解析

stdout 是 JSONL 事件流：

```json
{"type":"thread.started","thread_id":"0195...-..."}
{"type":"item.completed","item":{"type":"agent_message","text":"最终回复"}}
{"type":"item.completed","item":{"type":"error","message":"..."}}
{"type":"turn.failed","error":{"message":"..."}}
{"type":"turn.completed","usage":{...}}
```

- `session_id` 取 `thread.started.thread_id`（UUID，正则 `^[0-9a-fA-F]{8}-...$`）；首轮必须拿到合法 id 并写回 state，续轮必须与 state 相等，否则 `session_mismatch` 暂停。
- `response` 取最后一条 `item.completed` 且 `item.type=="agent_message"` 的 `text`；没有则读 `-o` 文件。
- 失败判定：`response` 为空或退出码非 0 → 收集 `item.type=="error"`、`error`、`turn.failed` 消息 + stderr 尾部做 `classify_runtime_error`（`quota_exceeded > login_required > rate_limited`）；命中则按对应结果落盘，否则 `cli_failed`（rc≠0）/ `bad_json`（rc=0 但无有效回复）。
- **噪声过滤**：分类前先 `strip_module_paths` 剥离 Rust 模块路径（如 `codex_login::auth::manager` 含 `login` 会误判登录错误）；stderr 中 `Failed to refresh token` 视为无害噪声忽略。

## 会话日志与模型实测

- 会话记录：`$CODEX_HOME/sessions/YYYY/MM/DD/rollout-<timestamp>-<thread_id>.jsonl`（`CODEX_HOME` 默认 `~/.codex`）；`rollout_path_for(sid)` 在 sessions 树下找文件名以 `<sid>.jsonl` 结尾（或含 sid 的 jsonl）的最新文件。
- 条目类型：`session_meta`、`turn_context`、`response_item` 等；`turn_context` 里带 `model` 与 `effort`，`session_model(sid)` 据此返回 `codex/<model>$<effort>`（无 effort 则 `codex/<model>`），驱动在回合结束后写入 `state.session.model`（`modelActual=True`）。
- marker 反查：`latest_marker_entry` / `find_session_by_marker` 扫描 rollout 的 `response_item`/用户消息文本找本轮 marker，用于 `recover` 找回首轮会话 id。
- 运行期监控 `CodexMonitor`（继承 `LogMonitor`）：tail stdout/err 日志，stdout 的 `error`/`turn.failed`/`item.type=error` 事件即时分类（quota/login 首击即杀）；stderr 增量分类；`thread.started` 记入 `extra.threadId`。rollout 文件本身不做 mtime 看门狗（`STALL_SUBJECT = "输出日志"`，以 stdout/stderr 日志静默计 stalled）。

## doctor

`driver.py doctor --repo <repo>`（state 无 executor 时用 `--executor codex`）输出：`ok, cliPath, cliVersion, codexHome, authFileExists, sessionsDir, sessionsDirExists, warnings`。`~/.codex/auth.json` 缺失提示可能未登录（先 `codex login`）；sessions 目录缺失只警告（首轮后会生成，`recover` 依赖它反查）。

## probe

`driver.py probe` 在临时目录执行一轮写 `probe.txt` 的最小任务，校验 `response` 非空且文件写出。会消耗一次极小模型调用。

## 注意事项

- 无 `--attach`（传了会抛 `LoopError`）。
- 模型实测来自 `turn_context`（rollout）；`--require-model` 时与 `--model` 期望逐维比对，不符 → `model_mismatch` 暂停。
- 进程按独立进程组启动（`start_new_session=True`），看门狗超时 `killpg`。
