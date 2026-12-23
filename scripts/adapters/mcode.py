#!/usr/bin/env python3
"""MiniMax Code (mcode) executor adapter for agent-review-loop.

Native mcode 0.9.x headless integration:
  mcode exec --cwd <repo> --output-format json --permission full --prompt-mode coding \
      [--session <id>] [--model <provider/model>] [--effort <level>] --input -   (prompt on stdin)
Output is a JSON object on stdout:
  {schemaVersion, type:"exec.result", runId, sessionId:"mvs_...", turnId, status:"succeeded",
   output, requestedModel:{providerId,modelId,variant}, model:{...}, usage, durationMs}
Session transcripts live under ~/.minimax/v2/sessions/YYYY/MM/DD/<time>-session_<base64url(sid)>/
  manifest.json, messages.jsonl (role/content/model/provider/stopReason), llm-call.json (thinkingLevel).
"""
from __future__ import annotations

import base64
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

EXECUTOR = "mcode"
LABEL = "MiniMax Code"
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

SESSION_ID_RE = re.compile(r"^mvs_[0-9a-zA-Z]{16,64}$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_MCODE_RATE_RE = re.compile(r"rate[_ -]?limit|too many requests|frequency limit|usage exceeds|overloaded|\b429\b|\b529\b", re.I)
_MCODE_QUOTA_RE = re.compile(r"insufficient[_ ]?balance|quota|余额不足|额度|欠费|payment[_ ]?required", re.I)
_MCODE_AUTH_RE = re.compile(r"not logged in|login required|invalid.*token|unauthori[sz]ed|\b401\b|authentication", re.I)

_EFFORT_VALUES = {"low", "medium", "high", "xhigh", "max"}


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text or "")


def classify_text(text: str) -> str | None:
    t = strip_ansi(text)
    if not t:
        return None
    if _MCODE_QUOTA_RE.search(t):
        return "quota_exceeded"
    if _MCODE_AUTH_RE.search(t):
        return "login_required"
    if _MCODE_RATE_RE.search(t):
        return "rate_limited"
    return classify_runtime_error(t)


def classify_line(line: str) -> str | None:
    return classify_text(line)


def minimax_home() -> str:
    return os.environ.get("MCODE_HOME") or os.path.expanduser("~/.minimax")


def sessions_root() -> str:
    return os.path.join(minimax_home(), "v2", "sessions")


def _sid_b64(sid: str) -> str:
    return base64.urlsafe_b64encode(sid.encode("utf-8")).decode("ascii").rstrip("=")


def _candidate_binaries() -> list[str]:
    out = []
    for cand in (
        shutil.which("mcode"),
        os.path.expanduser("~/.local/bin/mcode"),
        os.path.expanduser("~/.volta/bin/mcode"),
        "/opt/homebrew/bin/mcode",
        "/usr/local/bin/mcode",
    ):
        if cand and cand not in out:
            out.append(cand)
    return out


def resolve_binary() -> str:
    env = os.environ.get("MCODE_CLI_PATH")
    if env:
        if os.path.isfile(env):
            return os.path.abspath(env)
        raise LoopError(f"MCODE_CLI_PATH 指向的文件不存在：{env}")
    for cand in _candidate_binaries():
        if os.path.isfile(cand):
            return os.path.abspath(cand)
    raise LoopError("未找到 MiniMax Code CLI：把 mcode 放进 PATH，或设置 MCODE_CLI_PATH")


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
    provider = spec["providerId"]
    if provider == "mcode":
        # 执行器名当 provider 传入时归一化到 mcode 的真实 provider
        provider = "minimax"
    args = ["--model", f"{provider}/{spec['modelId']}"]
    level = spec.get("reasoningLevel")
    if level and level.lower() in _EFFORT_VALUES:
        args += ["--effort", level.lower()]
    return args


def build_command(*, cli, repo, prompt_arg, prompt_meta=None, sid=None, mode="yolo", marker=None, attach_paths=None, state=None, out_log=None, err_log=None):
    if attach_paths:
        raise LoopError("--attach 仅 ZCode 执行器支持")
    state = state or {}
    cmd = [
        cli,
        "exec",
        "--cwd", repo,
        "--output-format", "json",
        "--permission", "full",
        "--prompt-mode", "coding",
    ]
    if sid:
        cmd += ["--session", sid]
    cmd += _model_args(state)
    cmd += ["--input", "-"]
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
                "error_detail": f"MiniMax Code 退出（code={returncode}）前报 {kind}：{tail[-300:]}",
            }
        res = "cli_failed" if returncode != 0 else "bad_json"
        return {
            "ok": False,
            "response": "",
            "session_id": None,
            "error_kind": res,
            "error_detail": tail[-400:] or "MiniMax Code 无有效输出",
        }
    returned_sid = data.get("sessionId") or data.get("session_id") or None
    response = str(data.get("output") or "").strip()
    status = str(data.get("status") or "").lower()
    model_obj = data.get("model") or data.get("requestedModel") or {}
    model_str = None
    if isinstance(model_obj, dict) and model_obj.get("modelId"):
        model_str = f"{model_obj.get('providerId') or 'minimax'}/{model_obj['modelId']}"
    if status != "succeeded" or not response or returncode != 0:
        err_text_blob = "\n".join(
            [str(data.get("error") or ""), response, strip_ansi(err_text or "")]
        )[-4000:]
        kind = classify_text(err_text_blob)
        if kind in ("quota_exceeded", "rate_limited", "login_required"):
            return {
                "ok": False,
                "response": "",
                "session_id": returned_sid,
                "error_kind": kind,
                "error_detail": f"MiniMax Code 退出（code={returncode}）前报 {kind}：{(str(data.get('error') or '') or response or tail)[-300:]}",
            }
        res = "cli_failed" if (returncode != 0 or status != "succeeded") else "bad_json"
        detail = str(data.get("error") or "") or response or tail[-400:] or f"MiniMax Code status={status}"
        return {
            "ok": False,
            "response": response,
            "session_id": returned_sid,
            "error_kind": res,
            "error_detail": detail,
        }
    return {"ok": True, "response": response, "session_id": returned_sid, "model": model_str}


def session_id_valid(sid) -> bool:
    return isinstance(sid, str) and bool(SESSION_ID_RE.match(sid))


def _iter_session_dirs():
    root = sessions_root()
    if not os.path.isdir(root):
        return
    for cur, dirs, _files in os.walk(root):
        for d in list(dirs):
            if "session_" in d:
                yield os.path.join(cur, d)
                dirs.remove(d)


def _session_dir_for(sid: str) -> str:
    if not sid:
        return ""
    want = f"session_{_sid_b64(sid)}"
    for dp in _iter_session_dirs():
        if os.path.basename(dp).endswith(want):
            return dp
    return ""


def rollout_path_for(sid: str) -> str:
    dp = _session_dir_for(sid)
    if not dp:
        return ""
    path = os.path.join(dp, "messages.jsonl")
    return path if os.path.isfile(path) else ""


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
            if isinstance(c, dict) and c.get("type") == "text" and isinstance(c.get("text"), str):
                parts.append(c["text"])
    return "\n".join(parts)


def _scan_session(path: str, marker: str | None = None) -> dict:
    """Scan an mcode messages.jsonl: marker prompt, assistant reply, completion, model."""
    info = {
        "sessionId": None,
        "marker_seen": False,
        "assistant": "",
        "complete": False,
        "model": None,
        "provider": None,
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
                msg = obj.get("message")
                if not isinstance(msg, dict):
                    continue
                role = msg.get("role")
                if role == "user":
                    txt = _content_text(msg.get("content"))
                    if marker is None or marker in txt:
                        if marker is not None:
                            info["marker_seen"] = True
                            info["assistant"] = ""
                            info["complete"] = False
                elif role == "assistant":
                    m = msg.get("model")
                    p = msg.get("provider")
                    if m:
                        info["model"] = str(m)
                    if p:
                        info["provider"] = str(p)
                    if marker is not None and not info["marker_seen"]:
                        continue
                    txt = _content_text(msg.get("content"))
                    if txt.strip():
                        info["assistant"] = txt.strip()
                    if msg.get("stopReason") == "stop":
                        info["complete"] = True
    except OSError:
        pass
    return info


def _thinking_level(session_dir: str) -> str | None:
    try:
        with open(os.path.join(session_dir, "llm-call.json"), "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    level = data.get("thinkingLevel")
    if isinstance(level, str) and level and level.lower() != "default":
        return level.lower()
    return None


def session_model(sid: str) -> str | None:
    dp = _session_dir_for(sid)
    if not dp:
        return None
    info = _scan_session(os.path.join(dp, "messages.jsonl"), marker=None)
    if not info.get("model"):
        return None
    provider = info.get("provider") or "minimax"
    level = _thinking_level(dp)
    return f"{provider}/{info['model']}${level}" if level else f"{provider}/{info['model']}"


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


def _session_manifest_id(session_dir: str) -> str | None:
    try:
        with open(os.path.join(session_dir, "manifest.json"), "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    sid = data.get("sessionId") if isinstance(data, dict) else None
    return str(sid) if sid and SESSION_ID_RE.match(str(sid)) else None


def find_session_by_marker(marker: str, since_ms: int) -> str | None:
    if not marker:
        return None
    since_ts = int(since_ms) / 1000.0 - 60
    best: tuple[float, str] | None = None
    for dp in _iter_session_dirs():
        path = os.path.join(dp, "messages.jsonl")
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if mtime < since_ts:
            continue
        info = _scan_session(path, marker)
        if not info.get("marker_seen"):
            continue
        sid = _session_manifest_id(dp)
        if sid and (best is None or mtime > best[0]):
            best = (mtime, sid)
    return best[1] if best else None


def _find_newest_session_with_marker(marker: str, started: float) -> str:
    best: tuple[float, str] | None = None
    for dp in _iter_session_dirs():
        path = os.path.join(dp, "messages.jsonl")
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if mtime < started - 2:
            continue
        if marker:
            try:
                with open(path, "rb") as f:
                    f.seek(0, os.SEEK_END)
                    size = f.tell()
                    f.seek(max(0, size - 512_000))
                    blob = f.read().decode("utf-8", errors="replace")
            except OSError:
                continue
            if marker not in blob:
                continue
        if best is None or mtime > best[0]:
            best = (mtime, path)
    return best[1] if best else ""


class McodeMonitor(LogMonitor):
    """Live monitor: stderr classification + session transcript tail (model/progress/mtime)."""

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
            self.transcript = _find_newest_session_with_marker(self.marker or "", self.started)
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
            msg = obj.get("message")
            if isinstance(msg, dict) and msg.get("role") == "assistant" and msg.get("model"):
                provider = msg.get("provider") or "minimax"
                level = _thinking_level(os.path.dirname(self.transcript)) if self.transcript else None
                self.model = f"{provider}/{msg['model']}${level}" if level else f"{provider}/{msg['model']}"
            self._t_lines += 1
            self.progress += 1

    def _on_out_line(self, line: str, mon) -> None:
        if not line.startswith("{"):
            return
        try:
            obj = json.loads(line)
        except ValueError:
            return
        if isinstance(obj, dict) and str(obj.get("status") or "").lower() not in ("", "succeeded"):
            kind = classify_line(str(obj.get("error") or obj.get("output") or ""))
            if kind:
                self._out_json_errors.append({"kind": kind, "message": str(obj.get("error") or "")[:300], "source": "stdout"})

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
    return McodeMonitor(out_log, err_log, transcript=transcript, marker=marker, started=started)


def doctor_details(repo: str, cli: str, args, out: dict) -> bool:
    out.setdefault("warnings", [])
    ver = binary_version(cli)
    out["cliVersion"] = ver
    if not ver:
        out["reason"] = "`mcode --version` 运行失败：CLI 环境异常"
        return False
    out["minimaxHome"] = minimax_home()
    out["sessionsDir"] = sessions_root()
    out["sessionsDirExists"] = os.path.isdir(out["sessionsDir"])
    if not out["sessionsDirExists"]:
        out["warnings"].append("未找到 ~/.minimax/v2/sessions：首轮后可正常写入，recover 依赖它反查会话")
    auth_dir = os.path.join(minimax_home(), "auth")
    out["authDirExists"] = os.path.isdir(auth_dir)
    if not out["authDirExists"]:
        out["warnings"].append("未找到 ~/.minimax/auth：可能未登录（先在终端运行 mcode 完成登录）")
    out["ok"] = True
    return True
