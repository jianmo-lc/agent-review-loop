# Antigravity CLI 适配细节（执行器 `agy`）

`agent-review-loop` 的 Antigravity CLI 执行器：原生 headless `agy -p`（本机实测 agy 1.6.3）。只实现会话续聊、输出解析、错误分类与基于 `history.jsonl` 的 marker 反查；**不做模型实测**（`modelActual=False`），模型信息回退到 `--model` 声明值并标注「执行方声明，未实测」。

## CLI 定位

解析顺序：`AGY_CLI_PATH` → `shutil.which("agy")` → `~/.local/bin/agy` → `/opt/homebrew/bin/agy` → `/usr/local/bin/agy`。

## 调用形态

```
agy -p <prompt> --output-format json [--conversation <id>] [--model <modelId>] [--effort <level>] \
    --mode accept-edits [--dangerously-skip-permissions] --disable-slash-commands
```

- prompt 走 **argv**（`PROMPT_VIA_STDIN=False`；超长 prompt 的临时文件指针逻辑由驱动统一处理，agy 收到的是文件指针文本）。
- 首轮不带 `--conversation`；续轮 `--conversation <sid>`。
- 权限模式映射：`mode == "plan"` → `--mode plan`；`mode in ("yolo","auto")`（驱动默认 `auto`）→ `--mode accept-edits --dangerously-skip-permissions`；其余 → `--mode accept-edits`。
- `--disable-slash-commands` 防止 worker 在 print 模式展开 slash command / 加载本技能。
- `--model` / `--effort` 只在 `state.modelSelection` 存在时传入；`--effort` 接受 `none/low/medium/high/xhigh/max`。可用模型名形如 `gemini-helium-{high,xhigh,medium,low}`、`gemini-4-hydrogen-{high,xhigh,medium,low}`。

## 输出与解析

stdout 是单个 JSON 对象：

```json
{
  "conversation_id": "364bca83-9104-4894-92b9-3f42235e90a7",
  "status": "SUCCESS",
  "response": "最终回复",
  "error": null,
  "finished_reason": "print_timeout | interrupted | error（正常结束时不出现）",
  "duration_seconds": 38, "num_turns": 3, "usage": {...}
}
```

- `session_id` 取 `conversation_id`/`conversationId`（UUID）；首轮必须合法并写回 state，续轮必须与 state 相等。
- `response` 取 `response`。
- 解析优先级（`parse_output`）：
  1. 对 `error` → `response` → 尾部文本做分类，命中 `quota_exceeded` / `rate_limited` / `login_required` 即返回；
  2. `error` 命中 `violation of terms` / `permission_denied` → `cli_failed`（账号受限，不要重试）；
  3. `finished_reason`：`print_timeout` → `timeout`；`interrupted` → `interrupted`；其他 → `cli_failed`；
  4. `error` 非空 / `status` 为 ERROR/FAILED/FAILURE/CANCELLED / 退出码非 0 → `cli_failed`；
  5. `response` 为空 → `bad_json`；否则成功。
- agy 特有错误正则：
  - 鉴权 `_AGY_AUTH_RE`：`authentication required|authentication failed|please visit the url to log in|oauth|not signed in|sign.?in required`；
  - 额度 `_AGY_QUOTA_RE`：`resource_exhausted|quota reached|quota exceeded|individual quota|insufficient quota`；
  - 限流 `_AGY_RATE_RE`：`rate[_ -]?limit|too many requests|overloaded|429|529`。

## 存储与 marker 反查

- 存储根：`~/.gemini/antigravity-cli/`
  - `conversations/<conversation_id>.db`（sqlite）——`rolloutPath` 指向它，但不解析其内容做模型实测；
  - `history.jsonl`——每行含 `conversationId`、`timestamp`、`display`（prompt 文本）、`workspace`，用于 `latest_marker_entry` / `find_session_by_marker` 反查本轮 marker；
  - `presence/<conversation_id>.lock`、`conversation_summaries.db`。
- `rollout_path_for(sid)` 返回 `conversations/<sid>.db`；marker 查找先读 `history.jsonl`，找不到时回退到对 `conversations/<sid>.db` 及其 WAL 做原始字节扫描。

## 监控

`AgyMonitor`（继承 `LogMonitor`）：tail stdout/stderr 日志并按 agy 正则分类（quota/login 首击即杀、rate 按阈值）；无会话日志 tail（`STALL_SUBJECT = "输出日志"`，看门狗以输出日志静默计 stalled）。

## doctor

`driver.py doctor --repo <repo>`（或 `--executor agy`）输出：`ok, cliPath, cliVersion, agyHome, conversationsDir, conversationsDirExists, historyExists, oauthCredsExists, warnings`。`oauthCredsExists` 检查 `~/.gemini/oauth_creds.json`；缺失时警告先在终端完成 `agy` 登录。

## probe 与登录态

- `driver.py probe` 在临时目录跑一轮写 `probe.txt` 的最小任务，校验 `response` 非空且文件写出。
- 未登录时 `agy -p` 会进入 OAuth 等待并打印登录 URL，因此 probe 实现里会**轮询 stderr 增量**，一旦 `classify_text` 命中 `login_required` 立即杀进程组并返回 `{"ok": false, "reason": "login_required: ..."}`，不干等到 `--timeout-sec`。
- 登录态由 agy 自己持久化在 macOS 钥匙串（`gemini` / `antigravity` 条目），`agy login --status` 可查；**不需要每次调用重新登录**，loop 也不做任何登录操作。
- OAuth 授权码是一次性的、绑定发起进程的 PKCE verifier，不能把别的进程拿到的 code 喂给新起的登录流程（会报 `invalid_grant: Invalid code verifier`）。
- 若运行环境注入了不可达的 `HTTP_PROXY` / `HTTPS_PROXY`（例如某些沙箱代理），agy 刷新 Google token 会 502 并表现为鉴权失败/`login_required`；本机实测去掉这些环境变量后 `agy login --status` 正常且 probe / 端到端回合均成功。遇到疑似「明明登录了却报未登录」先检查代理环境变量。

## 实测记录

- 本机 probe（清掉沙箱注入的代理变量后）：`{"ok": true, "response": "done", "wroteProbeFile": true}`。
- 本机端到端 round 0（`/tmp/agy-e2e`）：`review_pending`，`hello.txt` 写出，会话 `364bca83-9104-4894-92b9-3f42235e90a7`，约 38s；模型信息为声明值 `gemini-helium-low`（标注「执行方声明，未实测」）。
