# Claude Code 适配细节（执行器 `claude`）

`agent-review-loop` 的 Claude Code 执行器：原生 headless `claude -p`（本机实测 claude 2.1.357）。只实现会话续聊、输出解析、会话日志模型实测与错误分类；无锁 preflight / 全局排队锁 / presence 检查 / manual 降级通道。

## CLI 定位

解析顺序：`CLAUDE_CLI_PATH` → `shutil.which("claude")` → `~/.local/bin/claude` → `~/.claude/local/claude` → `/opt/homebrew/bin/claude` → `/usr/local/bin/claude`。

## 调用形态

```
claude -p --output-format json [--resume <session_id>] [--model <modelId>] [--effort <level>] \
    --permission-mode acceptEdits \
    --settings '{"sandbox":{"enabled":true,"autoAllowBashIfSandboxed":true}}' \
    --disallowedTools Skill
```

- prompt 走 **stdin**（`PROMPT_VIA_STDIN=True`）；不传 `--cwd`，子进程 `cwd` 即 `<repo>`。
- 首轮不带 `--resume`；续轮 `--resume <sid>`。
- 权限：非 Windows 用 `--permission-mode acceptEdits` + sandbox 设置（sandbox 内 bash 自动放行，越界命令会被拒）；Windows 不支持该 sandbox 设置，改用 `--permission-mode bypassPermissions`。
- `--disallowedTools Skill` 禁掉 Skill 工具，防止 worker 加载本技能把自己当审核方（与 ZCode 同款防线）。
- `--model` / `--effort` 只在 `state.modelSelection` 存在时传入；`--effort` 接受 `low/medium/high/xhigh/max`。

## 输出与解析

stdout 是单个 JSON 对象：

```json
{
  "type": "result", "subtype": "success", "is_error": false,
  "result": "最终回复",
  "session_id": "9f0c...-...",
  "modelUsage": {"<实际模型名>": {"inputTokens": ..., "outputTokens": ...}},
  "usage": {...}
}
```

- `session_id` 取 `session_id`/`sessionId`（UUID）；首轮必须合法并写回 state，续轮必须与 state 相等。
- `response` 取 `result`；`model` 取 `modelUsage` 的第一个键（驱动会写成 `claude/<model>`，若日志里有 effort 则 `claude/<model>$<effort>`）。
- 失败判定：无 JSON → 对 stdout/stderr 尾部 `classify_text`；`is_error` 或退出码非 0 或 `result` 为空 → 对 `result` + stderr 做分类，命中 `quota_exceeded`/`rate_limited`/`login_required` 按对应结果落盘，否则 `cli_failed`（rc≠0）/ `bad_json`（rc=0）。
- 错误分类在通用规则（`classify_runtime_error`）之上追加 Claude 特有措辞：
  - 限流：`usage limit` / `limit reached` / `hit your ... limit` / `usage exceeds` / `frequency limit` / `overloaded` / `529` → `rate_limited`；
  - 额度：`credit balance` / `out of credits` / `usage credits` / `额度` / `余额` → `quota_exceeded`。
- **噪声**：`[claude-code:unrecognized_model]`（自定义端点模型名不在内置表里）忽略；ANSI 转义序列先剥离再匹配。

## 会话日志与模型实测

- 会话记录：`$CLAUDE_CONFIG_DIR/projects/<cwd 编码>/<session_id>.jsonl`（`CLAUDE_CONFIG_DIR` 默认 `~/.claude`；`encode_cwd` 把工作目录绝对路径的 `/` 换成 `-`）。`rollout_path_for(sid)` 会遍历 `projects/*/<sid>.jsonl` 取最新。
- 条目：`type=assistant` 的 `message.model`、`effort`/`perTurnEffort`、`message.stop_reason=="end_turn"`；`isSidechain=true` 的子代理条目跳过。`session_model(sid)` 返回 `claude/<model>$<effort>`（无 effort 则 `claude/<model>`），驱动回合结束后写入 `state.session.model`（`modelActual=True`）。
- marker 反查：`_is_user_prompt` 只认 `type=user` 且非 `tool_result` 的用户消息文本；`latest_marker_entry` / `find_session_by_marker` 据此在 `projects/*/*.jsonl` 找本轮 marker（`recover` 用）。
- 运行期监控 `ClaudeMonitor`（继承 `LogMonitor`）：tail stdout/err 日志；轮询会话 transcript 尾部，从 `assistant` 条目实时更新 `model`（`claude/<model>$<effort>`）与进度；stdout 中 `is_error` 的 JSON 结果即时分类（quota/login 首击即杀）。transcript 路径未知时用 marker+起始时间找最新含 marker 的 jsonl。`STALL_SUBJECT = "会话日志"`。

## doctor

`driver.py doctor --repo <repo>`（或 `--executor claude`）输出：`ok, cliPath, cliVersion, claudeHome, projectsDir, projectsDirExists, authConfigured, warnings`。`authConfigured` 为真当且仅当存在 `ANTHROPIC_API_KEY` / `ANTHROPIC_AUTH_TOKEN` 环境变量，或 `~/.claude/settings.json` / `~/.claude.json`；否则警告先登录。`projects` 目录缺失只警告（首轮后生成）。

## probe

`driver.py probe` 在临时目录跑一轮写 `probe.txt` 的最小任务，校验 `response` 非空且文件写出；若 stderr 早期出现登录类报错会提前杀掉并返回 `login_required: ...`（不干等超时）。

## 实测记录

- 本机 probe：ok。
- 本机端到端 round 0（`/tmp/claude-e2e`）：`review_pending`，`hello.txt` 写出，实际模型 `claude/deepseek-flash$low`（自定义端点，`[claude-code:unrecognized_model]` 噪声已忽略）。
