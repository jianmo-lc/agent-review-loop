#!/usr/bin/env python3
"""WorkBuddy Code executor adapter for agent-review-loop.

WorkBuddy's CLI form is CodeBuddy Code (`codebuddy` / `cbc`, package
`@tencent-ai/codebuddy-code`; the WorkBuddy AI.app also bundles the same CLI as
`@genie/agent-cli` under app.asar.unpacked/cli/bin/codebuddy).

Headless integration (codebuddy 2.x):
  codebuddy -p --output-format json [--resume <session_id>] [--model <m>] [--effort <level>] \
      --permission-mode acceptEdits --settings '{"sandbox":{"enabled":true,"autoAllowBashIfSandboxed":true}}' \
      --disallowedTools Skill            (prompt on stdin; Windows: --permission-mode bypassPermissions)
Output is a single JSON object on stdout:
  {type:"result", subtype, is_error, result, session_id, modelUsage:{<model>: {...}}, usage, ...}
Session transcripts live under $CODEBUDDY_CONFIG_DIR/projects/<encoded-cwd>/<session_id>.jsonl
(entries: {type:"message", role:"user"|"assistant", content:[{type:"input_text"|"output_text", text}],
status:"completed"|"incomplete", sessionId, cwd, ...}).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from adapters import LogMonitor, base_env  # noqa: E402
from common import (  # noqa: E402
    LoopError,
    classify_runtime_error,
    extract_json_object,
    iso_now,
    parse_model_spec,
)

EXECUTOR = "workbuddy"
LABEL = "WorkBuddy Code"
CAPABILITIES = {
    "session": True,
    "rollout": True,
    "lockPreflight": False,
    "presence": False,
    "manual": False,
    "globalLock": False,
    "errorClassification": True,
    "modelActual": True,
}
STALL_SUBJECT = "会话日志"
PROBE_PROMPT = "Create a file named probe.txt in the current directory whose content is: ok. Then reply with only: done"
PROMPT_VIA_STDIN = True

SESSION_ID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# WorkBuddy / CodeBuddy 特有措辞：未登录时 CLI 直接输出该提示并以 0 退出
_AUTH_RE = re.compile(
    r"authentication required|please use /login|not logged in|login required|authentication failed"
    r"|unauthori[sz]ed|invalid[_ ]?api[_ ]?key|invalid.*token|oauth",
    re.I,
)
# 额度/限流措辞（通用规则覆盖不到的部分）
_QUOTA_RE = re.compile(r"credit balance|out of credits|insufficient[_ ]?balance|quota|额度|余额不足|欠费", re.I)
_LIMIT_RE = re.compile(
    r"usage limit|limit reached|hit your .{0,20}limit|usage exceeds|frequency limit|rate[_ -]?limit"
    r"|too many requests|overloaded|\b429\b|\b529\b",
    re.I,
)

# CodeBuddy --effort 取值
_EFFORT_VALUES = {"minimal", "low", "medium", "high", "xhigh", "max"}
# 视为“本轮完成”的 transcript 状态
_DONE_STATUS = {"completed", "complete", "success", "done"}


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text or "")


def classify_line(line: str) -> str | None:
    if not line:
        return None
    cleaned = strip_ansi(line)
    kind = classify_runtime_error(cleaned)
    if kind:
        return kind
    if _AUTH_RE.search(cleaned):
        return "login_required"
    if _QUOTA_RE.search(cleaned):
        return "quota_exceeded"
    if _LIMIT_RE.search(cleaned):
        return "rate_limited"
    return None


def classify_text(text: str) -> str | None:
    for ln in strip_ansi(text).splitlines():
        kind = classify_line(ln)
        if kind:
            return kind
    return None


def codebuddy_home() -> str:
    return os.environ.get("CODEBUDDY_CONFIG_DIR") or os.path.expanduser("~/.codebuddy")


def projects_dir() -> str:
    return os.path.join(codebuddy_home(), "projects")


def encode_cwd(path: str) -> str:
    """CodeBuddy 把工作目录绝对路径的 / 换成 - 作为 projects 子目录名。"""
    return os.path.abspath(path).replace("/", "-")


def _candidate_binaries() -> list[str]:
    out = []
    for cand in (
        shutil.which("codebuddy"),
        shutil.which("cbc"),
        os.path.expanduser("~/.volta/bin/codebuddy"),
        os.path.expanduser("~/.local/bin/codebuddy"),
        "/opt/homebrew/bin/codebuddy",
        "/usr/local/bin/codebuddy",
        "/Applications/WorkBuddy AI.app/Contents/Resources/app.asar.unpacked/cli/bin/codebuddy",
    ):
        if cand and cand not in out:
            out.append(cand)
    return out


def resolve_binary() -> str:
    for env_name in ("WORKBUDDY_CLI_PATH", "CODEBUDDY_CLI_PATH"):
        env = os.environ.get(env_name)
        if env:
            if os.path.isfile(env):
                return os.path.abspath(env)
            raise LoopError(f"{env_name} 指向的文件不存在：{env}")
    for cand in _candidate_binaries():
        if os.path.isfile(cand):
            # 不 realpath：volta 的 bin/codebuddy 指向 volta-shim，解析后会拒绝直接调用
            return os.path.abspath(cand)
    raise LoopError("未找到 WorkBuddy / CodeBuddy CLI：把 codebuddy 放进 PATH，或设置 WORKBUDDY_CLI_PATH / CODEBUDDY_CLI_PATH")


def binary_version(cli: str) -> str | None:
    try:
        proc = subprocess.run([cli, "--version"], capture_output=True, text=True, timeout=30)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    return (proc.stdout.strip() or proc.stderr.strip()) or None


def build_env(cli: str) -> dict:
    """干净的独立 CLI 环境。

    桌面端（WorkBuddy AI.app）会把宿主会话的 CODEBUDDY_* / WORKBUDDY_* 变量注入子进程，
    其中 CODEBUDDY_HOST / CODEBUDDY_CUSTOM_HEADERS / CODEBUDDY_ENV_FILE 等会让 CLI 以
    桌面端身份运行并混用宿主上下文；这里只保留用户显式配置的凭据/配置类变量。
    """
    env = base_env()
    keep = {
        "CODEBUDDY_CONFIG_DIR",
        "CODEBUDDY_AUTH_TOKEN",
        "CODEBUDDY_API_KEY",
        "CODEBUDDY_BASE_URL",
        "CODEBUDDY_MODEL",
        "CODEBUDDY_SMALL_FAST_MODEL",
        "CODEBUDDY_BIG_SLOW_MODEL",
        "CODEBUDDY_INTERNET_ENVIRONMENT",
        "CODEBUDDY_CLI_PATH",
        "WORKBUDDY_CLI_PATH",
        "WORKBUDDY_BASE_URL",
    }
    for key in list(env):
        if key in keep:
            continue
        if key.startswith(("CODEBUDDY_", "WORKBUDDY_")):
            env.pop(key, None)
    # 会话域与产品默认端点不一致（登录在 www.codebuddy.cn，默认端点 copilot.tencent.com）时，
    # CLI 会把刷新钉到会话域，换回来的 token 不被默认端点接受（401 endpoint mismatch）。
    # 未显式配置时，按已登录会话的 domain 推导业务 API 基址（CLI 直接把该值当模型基址，需带 /v2）。
    if not env.get("CODEBUDDY_BASE_URL"):
        base = env.get("WORKBUDDY_BASE_URL") or session_base_url()
        if base:
            env["CODEBUDDY_BASE_URL"] = base
    return env


def _auth_dirs() -> list[str]:
    override = os.environ.get("CODEBUDDY_AUTH_DIR")
    if override:
        return [override]
    dirs = []
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        if appdata:
            dirs.append(os.path.join(appdata, "CodeBuddyExtension", "Data", "Public", "auth"))
    elif sys.platform == "darwin":
        dirs.append(os.path.expanduser("~/Library/Application Support/CodeBuddyExtension/Data/Public/auth"))
    else:
        dirs.append(os.path.expanduser("~/.config/CodeBuddyExtension/Data/Public/auth"))
    return dirs


def session_auth() -> dict:
    """Read CLI login session metadata (auth.domain / expiry) from the CodeBuddy auth file."""
    candidates = []
    for d in _auth_dirs():
        if not os.path.isdir(d):
            continue
        preferred = os.path.join(d, "Tencent-Cloud.coding-copilot.info")
        if os.path.isfile(preferred):
            candidates.append(preferred)
        try:
            for fn in sorted(os.listdir(d)):
                if fn.endswith(".info"):
                    p = os.path.join(d, fn)
                    if p not in candidates:
                        candidates.append(p)
        except OSError:
            continue
    for path in candidates:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                obj = json.load(f)
        except (OSError, ValueError):
            continue
        auth = obj.get("auth") if isinstance(obj, dict) else None
        if not isinstance(auth, dict):
            continue
        domain = str(auth.get("domain") or "").strip()
        if domain and not re.match(r"^[A-Za-z0-9.-]+$", domain):
            domain = ""
        return {
            "path": path,
            "domain": domain or None,
            "accessToken": bool(auth.get("accessToken")),
            "expiresAt": auth.get("expiresAt"),
            "lastRefreshTime": auth.get("lastRefreshTime"),
        }
    return {"path": None, "domain": None, "accessToken": False, "expiresAt": None, "lastRefreshTime": None}


def session_base_url() -> str | None:
    domain = session_auth().get("domain")
    if not domain:
        return None
    return f"https://{domain}/v2"


def _model_args(state: dict) -> list[str]:
    spec_raw = state.get("modelSelection") or (state.get("session") or {}).get("modelExpected")
    if not spec_raw:
        return []
    spec = parse_model_spec(spec_raw)
    args = ["--model", spec["modelId"]]
    level = spec.get("reasoningLevel")
    if level and level.lower() in _EFFORT_VALUES:
        args += ["--effort", level.lower()]
    return args


def _permission_args() -> list[str]:
    if os.name == "nt":
        return ["--permission-mode", "bypassPermissions"]
    box = {"sandbox": {"enabled": True, "autoAllowBashIfSandboxed": True}}
    return ["--permission-mode", "acceptEdits", "--settings", json.dumps(box)]


def build_command(*, cli, repo, prompt_arg, prompt_meta=None, sid=None, mode="yolo", marker=None, attach_paths=None, state=None, out_log=None, err_log=None):
    if attach_paths:
        raise LoopError("--attach 仅 ZCode 执行器支持")
    state = state or {}
    cmd = [cli, "-p", "--output-format", "json"]
    if sid:
        cmd += ["--resume", sid]
    cmd += _model_args(state)
    cmd += _permission_args()
    # 禁止 worker 加载本技能（Skill 工具名与 Claude Code 一致）
    cmd += ["--disallowedTools", "Skill"]
    return cmd


def _is_result_obj(obj) -> bool:
    return isinstance(obj, dict) and (
        obj.get("type") == "result" or "result" in obj or "session_id" in obj or "sessionId" in obj
    )


def _parse_result_payload(out_text: str) -> dict:
    """Extract the final result object from stdout.

    Real CLI output varies: a single JSON object, a JSON array wrapping the result object
    (``[{...}]``), or one JSON object per line (stream). Prefer type=="result".
    """
    cleaned = strip_ansi(out_text or "").strip()
    if not cleaned:
        return {}
    try:
        whole = json.loads(cleaned)
    except ValueError:
        whole = None
    if isinstance(whole, dict):
        return whole
    if isinstance(whole, list):
        dicts = [x for x in whole if isinstance(x, dict)]
        for obj in reversed(dicts):
            if obj.get("type") == "result":
                return obj
        for obj in reversed(dicts):
            if _is_result_obj(obj):
                return obj
        if dicts:
            return dicts[-1]
    # stream / concatenated objects: scan top-level JSON values in order
    decoder = json.JSONDecoder()
    found: list[dict] = []
    pos = 0
    n = len(cleaned)
    while pos < n:
        idx = cleaned.find("{", pos)
        if idx == -1:
            break
        try:
            obj, end = decoder.raw_decode(cleaned, idx)
        except ValueError:
            pos = idx + 1
            continue
        if isinstance(obj, dict):
            if obj.get("type") == "result":
                return obj
            found.append(obj)
            pos = max(end, idx + 1)
        else:
            pos = idx + 1
    for obj in reversed(found):
        if _is_result_obj(obj):
            return obj
    if found:
        return found[0]
    return extract_json_object(cleaned)


def parse_output(*, out_text, err_text, returncode, marker=None, sid=None, monitor=None):
    data = _parse_result_payload(out_text)
    tail = (strip_ansi(out_text or "").strip() + "\n" + strip_ansi(err_text or "").strip())[-800:]
    if not data:
        kind = classify_text(tail)
        if kind:
            return {
                "ok": False,
                "response": "",
                "session_id": None,
                "error_kind": kind,
                "error_detail": f"WorkBuddy Code 退出（code={returncode}）前报 {kind}：{tail[-300:]}",
            }
        res = "cli_failed" if returncode != 0 else "bad_json"
        return {
            "ok": False,
            "response": "",
            "session_id": None,
            "error_kind": res,
            "error_detail": tail[-400:] or "WorkBuddy Code 无有效输出",
        }
    returned_sid = data.get("session_id") or data.get("sessionId")
    response = str(data.get("result") or "").strip()
    model = None
    usage = data.get("modelUsage")
    if isinstance(usage, dict) and usage:
        model = next(iter(usage.keys()), None)
    if data.get("is_error") or returncode != 0 or not response:
        err_blob = "\n".join([str(data.get("result") or ""), strip_ansi(err_text or "")])[-4000:]
        kind = classify_text(err_blob)
        if kind in ("quota_exceeded", "rate_limited", "login_required"):
            return {
                "ok": False,
                "response": "",
                "session_id": returned_sid,
                "error_kind": kind,
                "error_detail": f"WorkBuddy Code 退出（code={returncode}）前报 {kind}：{(data.get('result') or tail)[-300:]}",
            }
        res = "cli_failed" if returncode != 0 else "bad_json"
        detail = str(data.get("result") or "") or tail[-400:] or "WorkBuddy Code 无有效输出"
        return {
            "ok": False,
            "response": "",
            "session_id": returned_sid,
            "error_kind": res,
            "error_detail": detail,
        }
    return {"ok": True, "response": response, "session_id": returned_sid, "model": model}


def session_id_valid(sid) -> bool:
    return isinstance(sid, str) and bool(SESSION_ID_RE.match(sid))


def rollout_path_for(sid: str) -> str:
    """Locate the CodeBuddy transcript for ``sid`` under projects/*/<sid>.jsonl."""
    base = projects_dir()
    if not sid or not os.path.isdir(base):
        return ""
    best = ""
    try:
        entries = os.listdir(base)
    except OSError:
        return ""
    for name in entries:
        path = os.path.join(base, name, f"{sid}.jsonl")
        if os.path.isfile(path):
            if not best or os.path.getmtime(path) > os.path.getmtime(best):
                best = path
    return best


def bind_session(fresh: dict, sid: str, repo: str) -> None:
    sess = fresh.setdefault("session", {})
    sess["id"] = sid
    sess["directory"] = repo
    sess["ownedByLoop"] = True
    sess["rolloutPath"] = rollout_path_for(sid) or None


def _content_text(content) -> str:
    if isinstance(content, str):
        return content
    parts = []
    if isinstance(content, list):
        for c in content:
            if isinstance(c, dict) and c.get("type") in ("text", "input_text", "output_text") and isinstance(c.get("text"), str):
                parts.append(c["text"])
    return "\n".join(parts)


def _is_user_prompt(obj: dict) -> bool:
    """WorkBuddy transcript: {type:"message", role:"user", content:[...]}; also tolerate Claude-style entries."""
    if obj.get("isSidechain"):
        return False
    if obj.get("type") == "message" and obj.get("role") == "user":
        content = obj.get("content")
    elif obj.get("type") == "user":
        msg = obj.get("message")
        if not isinstance(msg, dict) or msg.get("role") != "user":
            return False
        content = msg.get("content")
    else:
        return False
    if isinstance(content, list):
        # 工具结果回灌也是 role=user；只认真实的文本提问
        kinds = [c.get("type") for c in content if isinstance(c, dict)]
        if kinds and all(k == "tool_result" for k in kinds):
            return False
    return True


def _assistant_fields(obj: dict) -> dict | None:
    """Return {text, model, effort, complete} for an assistant message entry, else None."""
    if obj.get("isSidechain"):
        return None
    msg = obj.get("message") if isinstance(obj.get("message"), dict) else None
    is_msg = obj.get("type") == "message" and obj.get("role") == "assistant"
    is_claude = obj.get("type") == "assistant" and msg is not None
    if not (is_msg or is_claude):
        return None
    content = obj.get("content") if is_msg else msg.get("content")
    pd = obj.get("providerData") if isinstance(obj.get("providerData"), dict) else {}
    model = (
        obj.get("model")
        or (msg or {}).get("model")
        or pd.get("model")
        or pd.get("requestModelId")
        or obj.get("modelId")
    )
    effort = obj.get("effort") or obj.get("perTurnEffort") or obj.get("reasoningEffort") or (msg or {}).get("effort")
    status = str(obj.get("status") or "").lower()
    stop_reason = (msg or {}).get("stop_reason")
    complete = status in _DONE_STATUS or stop_reason == "end_turn"
    return {
        "text": _content_text(content),
        "model": str(model) if model else None,
        "effort": str(effort) if effort else None,
        "complete": complete,
    }


def _scan_session(path: str, marker: str | None = None) -> dict:
    """Scan a WorkBuddy/CodeBuddy transcript: marker prompt, assistant reply, completion, model."""
    info = {
        "sessionId": None,
        "cwd": None,
        "marker_seen": False,
        "assistant": "",
        "complete": False,
        "model": None,
        "effort": None,
    }
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                t = obj.get("type")
                if not info["sessionId"]:
                    sid = obj.get("sessionId") or obj.get("session_id")
                    if not sid and isinstance(obj.get("message"), dict):
                        sid = obj["message"].get("sessionId")
                    if sid:
                        info["sessionId"] = sid
                if not info["cwd"] and obj.get("cwd"):
                    info["cwd"] = obj.get("cwd")
                if _is_user_prompt(obj):
                    content = obj.get("content") if t == "message" else (obj.get("message") or {}).get("content")
                    txt = _content_text(content)
                    if marker is None or marker in txt:
                        if marker is not None:
                            info["marker_seen"] = True
                            info["assistant"] = ""
                            info["complete"] = False
                    continue
                fields = _assistant_fields(obj)
                if fields is None:
                    continue
                if fields["model"]:
                    info["model"] = fields["model"]
                if fields["effort"]:
                    info["effort"] = fields["effort"]
                if marker is not None and not info["marker_seen"]:
                    continue
                txt = fields["text"]
                if txt.strip():
                    info["assistant"] = txt.strip()
                if fields["complete"]:
                    info["complete"] = True
    except OSError:
        pass
    return info


def session_model(sid: str) -> str | None:
    path = rollout_path_for(sid)
    if not path:
        return None
    info = _scan_session(path, marker=None)
    if not info.get("model"):
        return None
    return f"workbuddy/{info['model']}${info['effort']}" if info.get("effort") else f"workbuddy/{info['model']}"


def latest_marker_entry(rollout: str, marker: str) -> dict | None:
    if not rollout or not os.path.isfile(rollout):
        return None
    info = _scan_session(rollout, marker)
    if not info.get("marker_seen"):
        return None
    return {
        "finishReason": "stop" if info.get("complete") else None,
        "text": info.get("assistant") or "",
    }


def rollout_mtime(rollout: str) -> float:
    try:
        return os.path.getmtime(rollout)
    except OSError:
        return 0.0


def _iter_project_files():
    base = projects_dir()
    if not os.path.isdir(base):
        return
    for root, _dirs, files in os.walk(base):
        for fn in files:
            if fn.endswith(".jsonl"):
                yield os.path.join(root, fn)


def find_session_by_marker(marker: str, since_ms: int) -> str | None:
    if not marker:
        return None
    since_ts = int(since_ms) / 1000.0 - 60
    best: tuple[float, str] | None = None
    for path in _iter_project_files():
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if mtime < since_ts:
            continue
        info = _scan_session(path, marker)
        if not info.get("marker_seen"):
            continue
        sid = info.get("sessionId") or os.path.splitext(os.path.basename(path))[0]
        if sid and SESSION_ID_RE.match(sid) and (best is None or mtime > best[0]):
            best = (mtime, sid)
    return best[1] if best else None


def _find_newest_transcript_with_marker(marker: str, started: float) -> str | None:
    best: tuple[float, str] | None = None
    for path in _iter_project_files():
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if mtime < started - 2:
            continue
        if not marker:
            if best is None or mtime > best[0]:
                best = (mtime, path)
            continue
        # 只扫尾部（大 prompt 时 marker 在尾部附近；新会话文件不会太大）
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 512_000))
                blob = f.read().decode("utf-8", errors="replace")
        except OSError:
            continue
        if marker in blob and (best is None or mtime > best[0]):
            best = (mtime, path)
    return best[1] if best else None


class WorkbuddyMonitor(LogMonitor):
    """Live monitor: stderr classification + transcript tail (model/effort/progress/mtime)."""

    def __init__(self, out_path: str, err_path: str, *, transcript: str | None = None, marker: str | None = None, started: float = 0.0):
        super().__init__(out_path, err_path, classify=classify_line)
        self.transcript = transcript or None
        self.marker = marker
        self.started = started
        self._t_offset = 0
        self._t_lines = 0
        self._out_json_errors: list[dict] = []

    def _poll_transcript(self) -> None:
        if self.transcript is None:
            self.transcript = _find_newest_transcript_with_marker(self.marker or "", self.started)
            if self.transcript is None:
                return
        try:
            size = os.path.getsize(self.transcript)
        except OSError:
            return
        if size < self._t_offset:
            self._t_offset = 0
        if size == self._t_offset:
            return
        try:
            with open(self.transcript, "rb") as f:
                f.seek(self._t_offset)
                data = f.read(min(size - self._t_offset, 1 << 20))
        except OSError:
            return
        self._t_offset += len(data)
        for raw in data.decode("utf-8", errors="replace").splitlines():
            s = raw.strip()
            if not s.startswith("{"):
                continue
            try:
                obj = json.loads(s)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            fields = _assistant_fields(obj)
            if fields is not None and fields["model"]:
                model = fields["model"]
                effort = fields["effort"]
                self.model = f"workbuddy/{model}${effort}" if effort else f"workbuddy/{model}"
            self._t_lines += 1
            self.progress += 1

    def _on_out_line(self, line: str, mon) -> None:
        if not line.startswith("{"):
            return
        try:
            obj = json.loads(line)
        except ValueError:
            return
        if not isinstance(obj, dict):
            return
        if obj.get("is_error"):
            msg = str(obj.get("result") or "")
            kind = classify_line(msg)
            if kind:
                self._out_json_errors.append({"kind": kind, "message": msg[:300], "source": "stdout"})

    def poll(self) -> list[dict]:
        events = super().poll()
        self._poll_transcript()
        if self._out_json_errors:
            out = self._out_json_errors + events
            self._out_json_errors = []
            return out
        return events

    def mtime(self) -> float:
        best = super().mtime()
        if self.transcript:
            try:
                best = max(best, os.path.getmtime(self.transcript))
            except OSError:
                pass
        return best

    def summary(self) -> dict:
        data = super().summary()
        data["transcript"] = {"path": self.transcript, "bytes": self._t_offset, "lines": self._t_lines}
        return data


def make_monitor(*, repo, marker, sid, out_log, err_log, started, cli=None, state=None, session=None):
    session = session or {}
    transcript = session.get("rolloutPath") if sid else None
    if sid and not transcript:
        transcript = rollout_path_for(sid)
    return WorkbuddyMonitor(out_log, err_log, transcript=transcript, marker=marker, started=started)


def doctor_details(repo: str, cli: str, args, out: dict) -> bool:
    out.setdefault("warnings", [])
    ver = binary_version(cli)
    out["cliVersion"] = ver
    if not ver:
        out["reason"] = "`codebuddy --version` 运行失败：CLI 环境异常"
        return False
    home = codebuddy_home()
    out["codebuddyHome"] = home
    out["projectsDir"] = projects_dir()
    out["projectsDirExists"] = os.path.isdir(out["projectsDir"])
    if not out["projectsDirExists"]:
        out["warnings"].append("未找到 ~/.codebuddy/projects：首轮后可正常写入，recover 依赖它反查会话")
    sess = session_auth()
    out["sessionDomain"] = sess.get("domain")
    out["sessionAuthFile"] = sess.get("path")
    env_base = os.environ.get("CODEBUDDY_BASE_URL") or os.environ.get("WORKBUDDY_BASE_URL")
    out["baseUrl"] = env_base or session_base_url()
    has_env = bool(os.environ.get("CODEBUDDY_AUTH_TOKEN") or os.environ.get("CODEBUDDY_API_KEY"))
    has_cfg = any(
        os.path.isfile(os.path.join(home, name))
        for name in (".credentials.json", "credentials.json", "settings.json")
    )
    out["authConfigured"] = has_env or has_cfg or bool(sess.get("accessToken"))
    if not out["authConfigured"]:
        out["warnings"].append(
            "未见 WorkBuddy / CodeBuddy 鉴权配置：先在终端运行 codebuddy 并用 /login 登录"
        )
    out["ok"] = True
    return True
