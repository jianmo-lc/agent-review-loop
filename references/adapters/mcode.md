# MiniMax Code 适配细节（执行器 `mcode`）

`agent-review-loop` 的 MiniMax Code 执行器：原生 headless `mcode exec`（本机实测 mcode 0.9.2）。实现会话续聊、输出解析、会话日志模型实测（含思考强度）、错误分类与基于会话目录的 marker 反查。

## CLI 定位

解析顺序：`MCODE_CLI_PATH` → `shutil.which("mcode")` → `~/.local/bin/mcode` → `~/.volta/bin/mcode` → `/opt/homebrew/bin/mcode` → `/usr/local/bin/mcode`。

## 调用形态

```
mcode exec --cwd <repo> --output-format json --permission full --prompt-mode coding \
    [--session <sid>] [--model <provider>/<modelId>] [--effort <level>] --input -
```

- prompt 走 **stdin**（`--input -`，`PROMPT_VIA_STDIN=True`）；`--cwd <repo>` 显式指定工作目录。
- 首轮不带 `--session`；续轮 `--session <sid>`。
- `--model` / `--effort` 只在 `state.modelSelection` 存在时传入：`--model` 传 `providerId/modelId`，其中 provider 写 `mcode` 时归一化为真实 provider `minimax`；`--effort` 接受 `low/medium/high/xhigh/max`。
- 权限 `--permission full` + `--prompt-mode coding`（与 loop 的 auto 模式对应）。

## 输出与解析

stdout 是单个 JSON 对象：

```json
{
  "schemaVersion": 1, "type": "exec.result",
  "runId": "...", "sessionId": "mvs_<32位hex>", "turnId": "...",
  "status": "succeeded",
  "output": "最终回复",
  "requestedModel": {"providerId": "minimax", "modelId": "MiniMax-M3.1-Flash", "variant": "thinking"},
  "model": {"providerId": "minimax", "modelId": "MiniMax-M3.1-Flash", "variant": "thinking"},
  "usage": {...}, "durationMs": 12345
}
```

- `session_id` 取 `sessionId`/`session_id`，格式 `mvs_[0-9a-zA-Z]{16,64}`（`SESSION_ID_RE`）；首轮必须合法并写回 state，续轮必须与 state 相等。
- `response` 取 `output`；`model` 取 `model`（缺失回退 `requestedModel`）拼成 `<providerId>/<modelId>`（驱动再按会话日志补思考强度，见下）。
- 失败判定：`status != "succeeded"` 或 `output` 为空或退出码非 0 → 对 `error` + `output` + stderr 尾部做分类，命中 `quota_exceeded` / `rate_limited` / `login_required` 按对应结果落盘；否则 `cli_failed`（rc≠0 或 status≠succeeded）/ `bad_json`（rc=0 且 succeeded 但空输出）。
- 错误正则：
  - 限流 `_MCODE_RATE_RE`：`rate[_ -]?limit|too many requests|frequency limit|usage exceeds|overloaded|429|529`；
  - 额度 `_MCODE_QUOTA_RE`：`insufficient[_ ]?balance|quota|余额不足|额度|欠费|payment[_ ]?required`；
  - 鉴权 `_MCODE_AUTH_RE`：`not logged in|login required|invalid.*token|unauthori[sz]ed|401|authentication`。

## 会话存储与模型实测

- 存储根：`$MCODE_HOME`（默认 `~/.minimax`）下的 `v2/sessions/YYYY/MM/DD/HH-MM-SS-mmm-session_<base64url(sid) 去 padding>/`：
  - `manifest.json`：含 `sessionId`；
  - `messages.jsonl`：每条 `{message_id, turn_id, message:{role, content:[{type:"text",text}], provider, model, stopReason}}`；`role=="user"` 的文本可能带 system-reminder 前缀（marker 查找用子串匹配）；`role=="assistant"` 的 `stopReason` 正常为 `"stop"`；
  - `llm-call.json`：含 `model`、`provider`、`thinkingLevel`（如 `"default"`）。
- 目录匹配：`_sid_b64(sid)` 为 `base64.urlsafe_b64encode(sid).rstrip("=")`；`_iter_session_dirs` 用 `os.walk` 收集目录名含 `session_` 的目录，`_session_dir_for(sid)` 匹配 `endswith("session_"+b64)`（真实目录名形如 `19-21-49-185-session_<b64>`）。`rollout_path_for(sid)` 返回该目录下的 `messages.jsonl`。
- `session_model(sid)`：从 `messages.jsonl` 最后一条 assistant 消息取 `provider`（默认 `minimax`）/`model`，再从 `llm-call.json` 取 `thinkingLevel`；非 `default` 时拼成 `<provider>/<model>$<level>`，默认模型形如 `minimax/MiniMax-M3.1-Flash`（variant thinking）。驱动回合结束后写入 `state.session.model`（`modelActual=True`）。
- marker 反查：`latest_marker_entry` / `find_session_by_marker` / `_find_newest_session_with_marker` 在会话 `messages.jsonl` 的 user 消息文本里找本轮 marker，用于 `recover` 反查首轮会话 id。
- 运行期监控 `McodeMonitor`（继承 `LogMonitor`）：tail stdout/err 日志；轮询会话 transcript 尾部，从 assistant 消息实时更新 `model`（含 `_thinking_level`）与进度；stdout 的 JSON 错误即时分类。`STALL_SUBJECT = "会话日志"`。

## doctor

`driver.py doctor --repo <repo>`（或 `--executor mcode`）输出：`ok, cliPath, cliVersion, minimaxHome, sessionsDir, sessionsDirExists, authDirExists, warnings`。`sessions` 目录缺失只警告（首轮后生成）；`~/.minimax/auth` 缺失提示可能未登录（先在终端运行 `mcode` 完成登录）。

## probe

`driver.py probe` 在临时目录跑一轮写 `probe.txt` 的最小任务，校验 `response` 非空且文件写出；stderr 早期出现登录类报错会提前杀掉并返回 `login_required`。

## 本机环境注意事项（非适配器逻辑）

- **残留 auth 锁目录**：mcode 异常退出后可能留下空目录 `~/.minimax/auth/auth.lock.lock`，后续调用以退出码 4 报 `Lock file is already being held` / `[safe-delete] broker denied delete`。确认无 mcode 进程在跑后清掉该目录即可（`rmdir`/`rm` 被沙箱 safe-delete 拦截时可用 `mv <dir> /tmp/`）。loop 不会自动清理它（mcode 执行器无锁 preflight 能力）。
- **better-sqlite3 原生绑定**：若 `mcode` 启动报 `Could not locate the bindings file`（缺 `node_modules/better-sqlite3/build/Release/better_sqlite3.node`），需 `npm rebuild better-sqlite3`，或把缓存的 prebuild 包解压到 `build/Release/`。

## 实测记录

- 本机 probe（`/tmp/mcode-probe6`，清理锁目录前）：成功执行，产出会话 `mvs_afef8d94054c44589586efcb3e5e427b`；后续再次调用被上述残留 auth 锁目录阻断（环境问题，非适配器缺陷）。
- 适配器行为由 28 项 fake-CLI 自测覆盖（`python3 scripts/selftest.py --only mcode`）。
