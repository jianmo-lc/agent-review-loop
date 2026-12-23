#!/usr/bin/env python3
"""Antigravity CLI (agy) executor adapter for agent-review-loop.

Native agy 1.6.x headless integration:
  agy -p <prompt> --output-format json [--conversation <id>] [--model <m>] [--effort <level>]
      --mode accept-edits [--dangerously-skip-permissions] --disable-slash-commands
Output is a JSON object on stdout:
  {conversation_id, status, response, error, finished_reason?}
`finished_reason` is omitted when the turn completes normally; otherwise it is
print_timeout | interrupted | error.
Conversation storage lives under ~/.gemini/antigravity-cli:
  conversations/<conversation_id>.db (sqlite), history.jsonl (prompt -> conversationId),
  presence/<conversation_id>.lock, conversation_summaries.db.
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
    parse_model_spec,
)

EXECUTOR = "agy"
LABEL = "Antigravity CLI"
CAPABILITIES = {
    "session": True,
    "rollout": False,
    "lockPreflight": False,
    "presence": False,
    "manual": False,
    "globalLock": False,
    "errorClassification": True,
    "modelActual": False,
}
STALL_SUBJECT = "输出日志"
PROBE_PROMPT = "Create a file named probe.txt in the current directory whose content is: ok. Then reply with only: done"
PROMPT_VIA_STDIN = False

SESSION_ID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# agy 特有措辞（未登录时 print 模式会等 OAuth 并输出提示 URL）
_AGY_AUTH_RE = re.compile(
    r"authentication required|authentication failed|please visit the url to log in|oauth|not signed in|sign.?in required",
    re.I,
)
_AGY_QUOTA_RE = re.compile(r"resource_exhausted|quota reached|quota exceeded|individual quota|insufficient quota", re.I)
_AGY_RATE_RE = re.compile(r"rate[_ -]?limit|too many requests|overloaded|\b429\b|\b529\b", re.I)
# 账号停用等不可重试错误（cast.py 同款）
_AGY_TERMS_RE = re.compile(r"violation of terms|permission_denied", re.I)

_EFFORT_VALUES = {"none", "low", "medium", "high", "xhigh", "max"}


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text or "")


def classify_text(text: str) -> str | None:
    t = strip_ansi(text)
    if not t:
        return None
    if _AGY_QUOTA_RE.search(t):
        return "quota_exceeded"
    if _AGY_AUTH_RE.search(t):
        return "login_required"
    if _AGY_RATE_RE.search(t):
        return "rate_limited"
    return classify_runtime_error(t)


def classify_line(line: str) -> str | None:
    return classify_text(line)


def agy_home() -> str:
    return os.environ.get("AGY_HOME") or os.path.expanduser("~/.gemini/antigravity-cli")


def conversations_dir() -> str:
    return os.path.join(agy_home(), "conversations")


def _candidate_binaries() -> list[str]:
    out = []
    for cand in (
        shutil.which("agy"),
        os.path.expanduser("~/.local/bin/agy"),
        "/opt/homebrew/bin/agy",
        "/usr/local/bin/agy",
    ):
        if cand and cand not in out:
            out.append(cand)
    return out


def resolve_binary() -> str:
    env = os.environ.get("AGY_CLI_PATH")
    if env:
        if os.path.isfile(env):
            return os.path.abspath(env)
        raise LoopError(f"AGY_CLI_PATH 指向的文件不存在：{env}")
    for cand in _candidate_binaries():
        if os.path.isfile(cand):
            return os.path.abspath(cand)
    raise LoopError("未找到 Antigravity CLI：把 agy 放进 PATH，或设置 AGY_CLI_PATH")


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
    cmd = [cli, "-p", prompt_arg, "--output-format", "json"]
    if sid:
        cmd += ["--conversation", sid]
    cmd += _model_args(state)
    if mode == "plan":
        cmd += ["--mode", "plan"]
    elif mode in ("yolo", "auto"):
        cmd += ["--mode", "accept-edits", "--dangerously-skip-permissions"]
    else:
        cmd += ["--mode", "accept-edits"]
    # 禁止 worker 在 print 模式展开 slash command / skill（防止加载本技能）
    cmd += ["--disable-slash-commands"]
    return cmd


def parse_output(*, out_text, err_text, returncode, marker=None, sid=None, monitor=None):
    data = extract_json_object(out_text)
    tail = (strip_ansi(out_text or "").strip() + "\n" + strip_ansi(err_text or "").strip())[-800:]
    if not data:
        kind = classify_text(tail)
        if kind:
            return {
                "ok": False,
                "response": "",
                "session_id": None,
                "error_kind": kind,
                "error_detail": f"Antigravity 退出（code={returncode}）前报 {kind}：{tail[-300:]}",
            }
        res = "cli_failed" if returncode != 0 else "bad_json"
        return {
            "ok": False,
            "response": "",
            "session_id": None,
            "error_kind": res,
            "error_detail": tail[-400:] or "Antigravity 无有效输出",
        }
    returned_sid = data.get("conversation_id") or data.get("conversationId") or None
    response = str(data.get("response") or "").strip()
    error = str(data.get("error") or "").strip()
    status = str(data.get("status") or "").upper()
    finished = data.get("finished_reason")

    def _fail(kind, detail, res=None):
        return {
            "ok": False,
            "response": response,
            "session_id": returned_sid,
            "error_kind": res or kind,
            "error_detail": detail,
        }

    classified = classify_text(error or response or tail)
    if classified in ("quota_exceeded", "rate_limited", "login_required"):
        return _fail(classified, f"Antigravity 退出（code={returncode}）前报 {classified}：{(error or response or tail)[-300:]}", classified)
    if _AGY_TERMS_RE.search(error or ""):
        return _fail("cli_failed", f"Antigravity 账号受限（不要重试）：{error[:300]}", "cli_failed")
    if finished:
        # 正常结束时不带 finished_reason；带了说明回合提前结束（可能有部分回复）
        if finished == "print_timeout":
            return _fail("timeout", "Antigravity 回合超过 --print-timeout 被截断" + (f"：{error[:200]}" if error else ""), "timeout")
        if finished == "interrupted":
            return _fail("interrupted", "Antigravity 回合被中断" + (f"：{error[:200]}" if error else ""), "interrupted")
        return _fail("cli_failed", error or f"Antigravity 回合提前结束（finished_reason={finished}）", "cli_failed")
    if error or status in ("ERROR", "FAILED", "FAILURE", "CANCELLED") or returncode != 0:
        detail = error or (f"status={data.get('status')}" if status else "") or tail[-400:] or "Antigravity 无有效输出"
        return _fail("cli_failed", detail, "cli_failed")
    if not response:
        return _fail("bad_json", tail[-400:] or "Antigravity 无有效输出", "bad_json")
    return {"ok": True, "response": response, "session_id": returned_sid}


def session_id_valid(sid) -> bool:
    return isinstance(sid, str) and bool(SESSION_ID_RE.match(sid))


def rollout_path_for(sid: str) -> str:
    path = os.path.join(conversations_dir(), f"{sid}.db")
    return path if sid and os.path.isfile(path) else ""


def bind_session(fresh: dict, sid: str, repo: str) -> None:
    sess = fresh.setdefault("session", {})
    sess["id"] = sid
    sess["directory"] = repo
    sess["ownedByLoop"] = True
    sess["rolloutPath"] = rollout_path_for(sid) or None


def cli_process_lines() -> list[str]:
    """Current agy CLI process command lines (ps scan; fail-closed)."""
    try:
        proc = subprocess.run(["ps", "-axo", "command="], capture_output=True, text=True, timeout=10)
    except Exception as exc:
        raise LoopError(f"进程扫描不可用（{type(exc).__name__}: {exc}），无法确认是否有并发 agy 进程") from exc
    if proc.returncode != 0:
        raise LoopError(f"ps 退出码 {proc.returncode}：进程扫描不可用，无法确认是否有并发 agy 进程")
    out = []
    for ln in proc.stdout.splitlines():
        s = ln.strip()
        if re.search(r"(^|/)agy(\s|$)", s):
            out.append(s)
    return out


def marker_process_alive(marker: str) -> bool:
    return any(marker in ln for ln in cli_process_lines())


def find_session_by_marker(marker: str, since_ms: int) -> str | None:
    """Locate the conversation created for ``marker``: history.jsonl first, then DB raw bytes."""
    if not marker:
        return None
    since_ts = int(since_ms) - 60_000
    # 1) history.jsonl: print-mode prompt 也会记录 display + conversationId
    hist = os.path.join(agy_home(), "history.jsonl")
    if os.path.isfile(hist):
        best: tuple[int, str] | None = None
        try:
            with open(hist, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if marker not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    cid = obj.get("conversationId")
                    ts = int(obj.get("timestamp") or 0)
                    if not cid or not SESSION_ID_RE.match(str(cid)):
                        continue
                    if ts and ts < since_ts:
                        continue
                    if best is None or ts >= best[0]:
                        best = (ts, str(cid))
        except OSError:
            best = None
        if best:
            return best[1]
    # 2) fallback: raw scan of conversation DB (+ WAL) for the marker bytes
    base = conversations_dir()
    if not os.path.isdir(base):
        return None
    needle = marker.encode("utf-8")
    since_s = since_ts / 1000.0
    best2: tuple[float, str] | None = None
    try:
        names = os.listdir(base)
    except OSError:
        return None
    for name in names:
        if not name.endswith(".db"):
            continue
        path = os.path.join(base, name)
        try:
            mtime = os.path.getmtime(path)
            wal = path + "-wal"
            if os.path.isfile(wal):
                mtime = max(mtime, os.path.getmtime(wal))
        except OSError:
            continue
        if mtime < since_s:
            continue
        hit = False
        for p in (path, path + "-wal"):
            if not os.path.isfile(p):
                continue
            try:
                with open(p, "rb") as f:
                    data = f.read()
            except OSError:
                continue
            if needle in data:
                hit = True
                break
        if hit:
            cid = name[:-3]
            if SESSION_ID_RE.match(cid) and (best2 is None or mtime > best2[0]):
                best2 = (mtime, cid)
    return best2[1] if best2 else None


class AgyMonitor(LogMonitor):
    """Live monitor: stderr classification (auth/quota/rate-limit)."""

    def __init__(self, out_path: str, err_path: str):
        super().__init__(out_path, err_path, classify=classify_line)


def make_monitor(*, repo, marker, sid, out_log, err_log, started, cli=None, state=None, session=None):
    return AgyMonitor(out_log, err_log)


def doctor_details(repo: str, cli: str, args, out: dict) -> bool:
    out.setdefault("warnings", [])
    ver = binary_version(cli)
    out["cliVersion"] = ver
    if not ver:
        out["reason"] = "`agy --version` 运行失败：CLI 环境异常"
        return False
    out["agyHome"] = agy_home()
    out["conversationsDir"] = conversations_dir()
    out["conversationsDirExists"] = os.path.isdir(out["conversationsDir"])
    out["historyExists"] = os.path.isfile(os.path.join(agy_home(), "history.jsonl"))
    if not out["conversationsDirExists"]:
        out["warnings"].append("未找到 agy conversations 目录：首轮后可正常写入，recover 依赖它反查会话")
    creds = os.path.expanduser("~/.gemini/oauth_creds.json")
    out["oauthCredsExists"] = os.path.isfile(creds)
    if not out["oauthCredsExists"]:
        out["warnings"].append("未找到 ~/.gemini/oauth_creds.json：可能未登录（先在终端运行 agy 完成登录）")
    out["ok"] = True
    return True
