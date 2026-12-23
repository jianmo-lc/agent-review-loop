#!/usr/bin/env python3
"""Codex CLI executor adapter for agent-review-loop.

Native Codex headless integration (codex-cli 0.180.x):
  codex exec --json -o <last> --skip-git-repo-check -c sandbox_mode="workspace-write" \
      [-C <repo>] [--model <m>] [--effort <level>] -            (prompt on stdin)
  codex exec resume <thread_id> --json -o <last> --skip-git-repo-check \
      -c sandbox_mode="workspace-write" [--model <m>] [--effort <level>] -
Output is JSONL on stdout: thread.started(thread_id), item.completed(agent_message|error),
turn.completed(usage), turn.failed/error. Session transcripts live under
$CODEX_HOME/sessions/YYYY/MM/DD/rollout-*.jsonl (session_meta/turn_context/response_item).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from adapters import LogMonitor, base_env  # noqa: E402
from common import (  # noqa: E402
    LoopError,
    classify_runtime_error,
    iso_now,
    parse_model_spec,
)

EXECUTOR = "codex"
LABEL = "Codex CLI"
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
STALL_SUBJECT = "输出日志"
PROBE_PROMPT = "Create a file named probe.txt in the current directory whose content is: ok. Then reply with only: done"
PROMPT_VIA_STDIN = True

SESSION_ID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
# Rust 模块路径（如 codex_login::auth::manager）里含 "login" 等词，分类前先剥离，避免误判登录错误
_MODULE_PATH_RE = re.compile(r"\b[a-z_][a-z0-9_]*(?:::[a-z0-9_]+)+\b")
# 已知无害噪声：stderr 里刷新 token 失败只影响遥测/刷新，不影响本回合
_NOISE_RE = re.compile(r"Failed to refresh token", re.I)

# codex 允许的推理强度（新版本支持 minimal/low/medium/high/xhigh）
_EFFORT_VALUES = {"minimal", "low", "medium", "high", "xhigh"}


def strip_module_paths(text: str) -> str:
    return _MODULE_PATH_RE.sub("", text or "")


def classify_line(line: str) -> str | None:
    if not line or _NOISE_RE.search(line):
        return None
    return classify_runtime_error(strip_module_paths(line))


def classify_text(text: str) -> str | None:
    """Classify free-form output (probe tail etc.) with the same noise filtering as stderr lines."""
    cleaned = strip_module_paths("\n".join(ln for ln in (text or "").splitlines() if not _NOISE_RE.search(ln)))
    return classify_runtime_error(cleaned)


def codex_home() -> str:
    return os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")


def sessions_dir() -> str:
    return os.path.join(codex_home(), "sessions")


def _candidate_binaries() -> list[str]:
    out = []
    for cand in (
        shutil.which("codex"),
        os.path.expanduser("~/.volta/bin/codex"),
        os.path.expanduser("~/.local/bin/codex"),
        "/opt/homebrew/bin/codex",
        "/usr/local/bin/codex",
    ):
        if cand and cand not in out:
            out.append(cand)
    return out


def resolve_binary() -> str:
    env = os.environ.get("CODEX_CLI_PATH")
    if env:
        if os.path.isfile(env):
            return os.path.abspath(env)
        raise LoopError(f"CODEX_CLI_PATH 指向的文件不存在：{env}")
    for cand in _candidate_binaries():
        if os.path.isfile(cand):
            # 不 realpath：volta 的 bin/codex 是指向 volta-shim 的符号链接，解析后会拒绝直接调用
            return os.path.abspath(cand)
    raise LoopError("未找到 Codex CLI：把 codex 放进 PATH，或设置 CODEX_CLI_PATH")


def binary_version(cli: str) -> str | None:
    try:
        proc = subprocess.run([cli, "--version"], capture_output=True, text=True, timeout=30)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    return (proc.stdout.strip() or proc.stderr.strip()) or None


def build_env(cli: str) -> dict:
    return base_env()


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


def build_command(*, cli, repo, prompt_arg, prompt_meta=None, sid=None, mode="yolo", marker=None, attach_paths=None, state=None, out_log=None, err_log=None):
    if attach_paths:
        raise LoopError("--attach 仅 ZCode 执行器支持")
    state = state or {}
    last_file = (out_log + ".last.txt") if out_log else os.path.join(tempfile.gettempdir(), f"codex-last-{os.getpid()}.txt")
    cmd = [cli, "exec"]
    if sid:
        cmd += ["resume", sid]
    cmd += [
        "--json",
        "-o", last_file,
        "--skip-git-repo-check",
        "-c", 'sandbox_mode="workspace-write"',
    ]
    if not sid:
        cmd += ["-C", repo]
    cmd += _model_args(state)
    cmd += ["-"]
    return cmd


def _parse_jsonl(text: str) -> list[dict]:
    out = []
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _event_error_message(obj: dict) -> str:
    t = obj.get("type")
    if t == "turn.failed":
        err = obj.get("error")
        if isinstance(err, dict):
            return str(err.get("message") or err.get("error") or "")
        return str(err or obj.get("message") or "")
    if t == "error":
        msg = obj.get("message")
        if msg is None and isinstance(obj.get("error"), dict):
            msg = obj["error"].get("message")
        return str(msg or obj.get("error") or "")
    return ""


def parse_output(*, out_text, err_text, returncode, marker=None, sid=None, monitor=None):
    events = _parse_jsonl(out_text)
    returned_sid = None
    response = ""
    err_msgs: list[str] = []
    for obj in events:
        t = obj.get("type")
        if t == "thread.started":
            tid = obj.get("thread_id") or obj.get("threadId")
            if tid:
                returned_sid = str(tid)
        elif t == "item.completed":
            item = obj.get("item") or {}
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype == "agent_message":
                txt = item.get("text")
                if isinstance(txt, str) and txt.strip():
                    response = txt.strip()
            elif itype == "error":
                msg = str(item.get("message") or item.get("text") or "")
                if msg:
                    err_msgs.append(msg)
        elif t in ("error", "turn.failed"):
            msg = _event_error_message(obj)
            if msg:
                err_msgs.append(msg)
    if not response and monitor is not None:
        last_file = getattr(monitor, "last_file", None)
        if last_file:
            try:
                with open(last_file, "r", encoding="utf-8", errors="replace") as f:
                    response = f.read().strip()
            except OSError:
                pass
    tail = ((out_text or "").strip() + "\n" + (err_text or "").strip())[-800:]
    if not response or returncode != 0:
        err_blob = "\n".join(err_msgs + [err_text or ""])[-4000:]
        kind = classify_runtime_error(strip_module_paths(err_blob))
        if kind in ("quota_exceeded", "rate_limited", "login_required"):
            return {
                "ok": False,
                "response": "",
                "session_id": returned_sid,
                "error_kind": kind,
                "error_detail": f"CLI 退出（code={returncode}）前报 {kind}：{(err_msgs[-1] if err_msgs else tail[-300:])}",
            }
        res = "cli_failed" if returncode != 0 else "bad_json"
        detail = (err_msgs[-1] if err_msgs else "") or tail[-400:] or "CLI 无有效输出"
        return {"ok": False, "response": "", "session_id": returned_sid, "error_kind": res, "error_detail": detail}
    return {"ok": True, "response": response, "session_id": returned_sid}


def session_id_valid(sid) -> bool:
    return isinstance(sid, str) and bool(SESSION_ID_RE.match(sid))


def rollout_path_for(sid: str) -> str:
    """Locate the Codex session transcript for ``sid`` (rollout-<ts>-<sid>.jsonl)."""
    base = sessions_dir()
    if not sid or not os.path.isdir(base):
        return ""
    suffix = f"{sid}.jsonl"
    best = ""
    for root, _dirs, files in os.walk(base):
        for fn in files:
            if fn.endswith(suffix) or (sid in fn and fn.endswith(".jsonl")):
                path = os.path.join(root, fn)
                if not best or os.path.getmtime(path) > os.path.getmtime(best):
                    best = path
    return best


def bind_session(fresh: dict, sid: str, repo: str) -> None:
    sess = fresh.setdefault("session", {})
    sess["id"] = sid
    sess["directory"] = repo
    sess["ownedByLoop"] = True
    sess["rolloutPath"] = rollout_path_for(sid) or None


def session_model(sid: str) -> str | None:
    path = rollout_path_for(sid)
    if not path:
        return None
    model = None
    effort = None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"turn_context"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if obj.get("type") != "turn_context":
                    continue
                payload = obj.get("payload") or {}
                m = payload.get("model")
                e = payload.get("effort") or payload.get("reasoning_effort")
                if m:
                    model = str(m)
                if e:
                    effort = str(e)
    except OSError:
        return None
    if not model:
        return None
    return f"codex/{model}${effort}" if effort else f"codex/{model}"


def _user_text(payload: dict) -> str:
    content = payload.get("content")
    if isinstance(content, str):
        return content
    parts = []
    if isinstance(content, list):
        for c in content:
            if isinstance(c, dict) and isinstance(c.get("text"), str):
                parts.append(c["text"])
    return "\n".join(parts)


def _scan_session(path: str, marker: str | None = None) -> dict:
    """Scan a codex session jsonl: find marker prompt, assistant reply, completion, model."""
    info = {"sessionId": None, "cwd": None, "marker_seen": False, "assistant": "", "complete": False, "model": None, "effort": None}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                t = obj.get("type")
                payload = obj.get("payload") or {}
                if t == "session_meta":
                    info["sessionId"] = payload.get("id") or payload.get("session_id") or info["sessionId"]
                    info["cwd"] = payload.get("cwd") or info["cwd"]
                elif t == "turn_context":
                    m = payload.get("model")
                    e = payload.get("effort") or payload.get("reasoning_effort")
                    if m:
                        info["model"] = str(m)
                    if e:
                        info["effort"] = str(e)
                elif t == "response_item":
                    role = payload.get("role")
                    if role == "user":
                        txt = _user_text(payload)
                        if marker is None or marker in txt:
                            if marker is not None:
                                info["marker_seen"] = True
                                info["assistant"] = ""
                                info["complete"] = False
                            info["user_text"] = txt
                    elif role == "assistant" and info["marker_seen"]:
                        txt = _user_text(payload)
                        if txt.strip():
                            info["assistant"] = txt.strip()
                elif t == "event_msg":
                    if payload.get("type") == "task_complete" and info["marker_seen"]:
                        info["complete"] = True
    except OSError:
        pass
    return info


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


def find_session_by_marker(marker: str, since_ms: int) -> str | None:
    base = sessions_dir()
    if not os.path.isdir(base) or not marker:
        return None
    since_ts = int(since_ms) / 1000.0 - 60
    best: tuple[float, str] | None = None
    for root, _dirs, files in os.walk(base):
        for fn in files:
            if not fn.endswith(".jsonl"):
                continue
            path = os.path.join(root, fn)
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if mtime < since_ts:
                continue
            info = _scan_session(path, marker)
            if not info.get("marker_seen"):
                continue
            sid = info.get("sessionId") or _sid_from_filename(fn)
            if sid and (best is None or mtime > best[0]):
                best = (mtime, sid)
    return best[1] if best else None


def _sid_from_filename(fn: str) -> str | None:
    m = re.search(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})", fn)
    return m.group(1) if m else None


class CodexMonitor(LogMonitor):
    """Live monitor: stderr noise-filtered classification + stdout JSONL error events."""

    def __init__(self, out_path: str, err_path: str, *, last_file: str | None = None):
        super().__init__(out_path, err_path, classify=classify_line)
        self.last_file = last_file
        self._out_events: list[dict] = []
        self._on_out_line = self._handle_out

    def _handle_out(self, line: str, mon) -> None:
        if not line.startswith("{"):
            return
        try:
            obj = json.loads(line)
        except ValueError:
            return
        if not isinstance(obj, dict):
            return
        t = obj.get("type")
        if t in ("error", "turn.failed"):
            msg = _event_error_message(obj)
            kind = classify_runtime_error(strip_module_paths(msg)) if msg else None
            if kind:
                self._out_events.append({"kind": kind, "message": msg[:300], "source": "stdout"})
        elif t == "item.completed":
            item = obj.get("item") or {}
            if isinstance(item, dict) and item.get("type") == "error":
                msg = str(item.get("message") or item.get("text") or "")
                kind = classify_runtime_error(strip_module_paths(msg)) if msg else None
                if kind:
                    self._out_events.append({"kind": kind, "message": msg[:300], "source": "stdout"})
        elif t == "thread.started":
            tid = obj.get("thread_id") or obj.get("threadId")
            if tid:
                self.extra["threadId"] = tid

    def poll(self) -> list[dict]:
        events = super().poll()
        if self._out_events:
            out = self._out_events + events
            self._out_events = []
            return out
        return events


def make_monitor(*, repo, marker, sid, out_log, err_log, started, cli=None, state=None, session=None):
    last_file = (out_log + ".last.txt") if out_log else None
    return CodexMonitor(out_log, err_log, last_file=last_file)


def doctor_details(repo: str, cli: str, args, out: dict) -> bool:
    out.setdefault("warnings", [])
    ver = binary_version(cli)
    out["cliVersion"] = ver
    if not ver:
        out["reason"] = "`codex --version` 运行失败：CLI 环境异常"
        return False
    out["codexHome"] = codex_home()
    auth = os.path.join(out["codexHome"], "auth.json")
    out["authFileExists"] = os.path.isfile(auth)
    if not out["authFileExists"]:
        out["warnings"].append("未找到 ~/.codex/auth.json：可能未登录（先运行 codex login）")
    out["sessionsDir"] = sessions_dir()
    out["sessionsDirExists"] = os.path.isdir(out["sessionsDir"])
    if not out["sessionsDirExists"]:
        out["warnings"].append("未找到 Codex sessions 目录：首轮后可正常写入，recover 依赖它反查会话")
    out["ok"] = True
    return True
