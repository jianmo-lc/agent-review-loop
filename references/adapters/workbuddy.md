# WorkBuddy Code 适配细节（执行器 `workbuddy`）

`agent-review-loop` 的 WorkBuddy 执行器。WorkBuddy 的 CLI 形态就是 **CodeBuddy Code**：命令 `codebuddy` / `cbc`（npm 包 `@tencent-ai/codebuddy-code`，已更名 WorkBuddy Code）；WorkBuddy AI.app 也内置同一套 CLI（`@genie/agent-cli`，位于 `app.asar.unpacked/cli/bin/codebuddy`）。本机独立安装版本 v2.191.3，App 内置版本 v2.185.0。

接口与 Claude Code 高度同族：`-p/--print`、`--output-format json|stream-json`、`--resume <sid>`、`--session-id <uuid>`、`--model`、`--effort`、`--permission-mode`、`--disallowedTools`、`--settings`、`--serve`（REST/ACP）、`--acp`。

## CLI 定位

解析顺序：`WORKBUDDY_CLI_PATH` → `CODEBUDDY_CLI_PATH` → `shutil.which("codebuddy")` → `shutil.which("cbc")` → `~/.volta/bin/codebuddy` → `~/.local/bin/codebuddy` → `/opt/homebrew/bin/codebuddy` → `/usr/local/bin/codebuddy` → `/Applications/WorkBuddy AI.app/Contents/Resources/app.asar.unpacked/cli/bin/codebuddy`。命中后返回 `abspath`（不 `realpath`：volta 的 `bin/codebuddy` 指向 volta-shim）。

## 调用形态

```
codebuddy -p --output-format json [--resume <session_id>] [--model <modelId>] [--effort <level>] \
    --permission-mode acceptEdits \
    --settings '{"sandbox":{"enabled":true,"autoAllowBashIfSandboxed":true}}' \
    --disallowedTools Skill
```

- prompt 走 **stdin**（`-p` 且无位置参数时读取 stdin 直到 EOF；`PROMPT_VIA_STDIN=True`）；子进程 `cwd` 即 `<repo>`。
- 首轮不带 `--resume`；续轮 `--resume <sid>`。
- 权限：非 Windows 用 `--permission-mode acceptEdits` + sandbox 设置（与 claude 适配器一致，codebuddy 的 `sandbox.enabled` / `autoAllowBashIfSandboxed` 配置键同名）；Windows 用 `--permission-mode bypassPermissions`。
- `--disallowedTools Skill` 禁掉 Skill 工具，防止 worker 加载本技能把自己当审核方。
- `--model` / `--effort` 只在 `state.modelSelection` 存在时传入；`--effort` 接受 `minimal/low/medium/high/xhigh/max`。
- 可用模型 id（`codebuddy --help`）：`default-model`、`fast-model`、`balanced-model`、`primary-model`、`deep-model`、`hy4-preview`、`hy3`、`deepseek-v4.1-flash`、`gpt-6-astra`、`gpt-5.6-sol`、`gpt-5.6-terra`、`gpt-5.6-luna`、`gpt-5.5`、`gpt-5.4`、`gemini-3.5-flash`、`glm-5.3-flash`、`glm-5.3`、`glm-5.2`、`kimi-k3`、`kimi-k2.6`、`kimi-k2.8-preview`；另有 `--fallback-model`。

## 输出与解析

stdout 是单个 JSON 对象（与 Claude Code 的 result JSON 同构）：

```json
{
  "type": "result", "subtype": "success", "is_error": false,
  "result": "最终回复",
  "session_id": "01a2ab38-0cc0-7031-b78e-6b4c00445442",
  "modelUsage": {"<实际模型名>": {"inputTokens": 10, "outputTokens": 2}},
  "usage": {"input_tokens": 10, "output_tokens": 2}
}
```

- `session_id` 取 `session_id`/`sessionId`（UUID）；首轮必须合法并写回 state，续轮必须与 state 相等。
- `response` 取 `result`；`model` 取 `modelUsage` 的第一个键；若 transcript 有 effort 则记作 `workbuddy/<model>$<effort>`。
- 失败判定：无 JSON → 对 stdout/stderr 尾部 `classify_text`；`is_error` 或退出码非 0 或 `result` 为空 → 对 `result` + stderr 分类，命中 `quota_exceeded`/`rate_limited`/`login_required` 按对应结果落盘，否则 `cli_failed` / `bad_json`。
- 错误分类在通用规则之上追加：
  - 鉴权 `_AUTH_RE`：`authentication required`、`please use /login`、`not logged in`、`login required`、`authentication failed`、`unauthorized`、`invalid api key`、`invalid ... token`、`oauth` → `login_required`；
  - 额度 `_QUOTA_RE`：`credit balance`、`out of credits`、`insufficient balance`、`quota`、`额度`、`余额不足`、`欠费` → `quota_exceeded`；
  - 限流 `_LIMIT_RE`：`usage limit`、`limit reached`、`rate limit`、`too many requests`、`overloaded`、`429`、`529` 等 → `rate_limited`。
- **未登录行为**：CLI 在 stderr 打印 `Authentication required. Please use /login command to sign in to your account` 并以 **退出码 0** 退出（不输出 JSON）。适配器据此判 `login_required`；`probe` 会在轮询 stderr 时提前识别并杀掉进程组，不干等超时。

## 会话日志与模型实测

- 存储根：`$CODEBUDDY_CONFIG_DIR`（默认 `~/.codebuddy`）；会话记录在 `projects/<cwd 编码>/<session_id>.jsonl`（编码规则：工作目录绝对路径的 `/` 换成 `-`，与 Claude Code 相同；macOS 下 `/tmp` 会以 `/private/tmp` 出现）。`rollout_path_for(sid)` 扫描 `projects/*/<sid>.jsonl` 取最新。
- 条目格式（实测）：
  ```json
  {"type":"message","role":"user","sessionId":"...","cwd":"...","content":[{"type":"input_text","text":"..."}]}
  {"type":"message","role":"assistant","sessionId":"...","cwd":"...","status":"completed",
   "content":[{"type":"output_text","text":"..."}],"providerData":{"agent":"cli", "...": "..."}}
  {"type":"file-history-snapshot", ...}
  ```
  `status` 取值见 `incomplete`（失败/中断）/ `completed`（正常完成）/ `error`；工具回灌的 user 条目 `content` 为 `tool_result`，`_is_user_prompt` 会排除。
- `_scan_session` 兼容两种格式：CodeBuddy 原生（`type:"message"` + `role` + 顶层 `content`）与 Claude 风格（`type:"user"|"assistant"` + `message`）；`session_model(sid)` 返回 `workbuddy/<model>$<effort>`（无 effort 则 `workbuddy/<model>`），驱动回合结束后写入 `state.session.model`（`modelActual=True`）。
- marker 反查：`latest_marker_entry` / `find_session_by_marker` 按 user 条目文本里的本轮 marker 查找，用于 `recover` 找回首轮会话 id 与升级 done。
- 运行期监控 `WorkbuddyMonitor`（继承 `LogMonitor`）：tail stdout/err 日志；轮询 transcript 尾部实时更新 `model` 与进度；stdout 中 `is_error` 的 JSON 结果即时分类。`STALL_SUBJECT = "会话日志"`。

## doctor

`driver.py doctor --repo <repo>`（或 `--executor workbuddy`）输出：`ok, cliPath, cliVersion, codebuddyHome, projectsDir, projectsDirExists, authConfigured, warnings`。`authConfigured` 为真当且仅当存在 `CODEBUDDY_AUTH_TOKEN` / `CODEBUDDY_API_KEY` 环境变量，或 `~/.codebuddy` 下有 `.credentials.json` / `credentials.json` / `settings.json`；否则警告先在终端运行 `codebuddy` 并用 `/login` 登录。`projects` 目录缺失只警告（首轮后生成）。

## probe 与登录态

- `driver.py probe` 在临时目录跑一轮写 `probe.txt` 的最小任务，校验 `response` 非空且文件写出。
- **CLI 登录态与桌面 App 不共享**：WorkBuddy AI 桌面 App 的登录态保存在 `~/.workbuddy-ai/auth/workbuddy-desktop-ai.info`，是加密的 `$wbEncrypted` envelope，只有桌面 App 能解；`codebuddy` CLI 使用 `~/.codebuddy`（credentials / keychain service `agent-cli`）。因此要作为执行器使用，需要用户在终端运行一次 `codebuddy`（TUI 内执行 `/login`）完成登录。
- 本机 2026-12-25 实测：独立 `codebuddy` v2.191.3 与 WorkBuddy AI.app 内置 CLI 均未登录，`-p` 直接返回 `Authentication required...`；两者共用 `~/.codebuddy` 状态目录。适配器由 27 项 fake-CLI 离线自测覆盖（`python3 scripts/selftest.py --only workbuddy`）；真实 probe 待登录后运行 `driver.py probe --executor workbuddy` 验证。

## 注意事项

- 无 `--attach`（传了会抛 `LoopError`）；无锁 preflight / 全局排队锁 / presence / manual 降级 / attach 会话。
- WorkBuddy AI.app 本身是 Electron GUI，没有公开 headless 入口；纳入的是它的 CLI 形态（`codebuddy` / `cbc`），不是桌面 App。
- 与 claude 适配器一样，`--settings` 传入 sandbox 设置；若某些版本不接受内联 JSON，可改用 `-y/--dangerously-skip-permissions`（当前实现未使用，保持与 claude 一致的最小权限策略）。
