"""Shared helpers for the zcode-review-loop skill.

Only Python stdlib is required here; ZCode headless CLI helpers live at the bottom.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse

STATE_DIR_NAME = ".zcode-review-loop"
DEFAULT_MAX_ROUNDS = 8
DEFAULT_LIMITS = {
    "roundTimeoutSec": 55 * 60,
    "stallQuietSec": 7 * 60,
    "doneQuietSec": 45,
    "wsQuietSec": 30,
}
# 跨仓库全局排队锁（D9）：ZCode CLI 自身在 ~/.zcode 上的文件锁是全局串行的，多项目并行会撞 8s 锁超时；
# 多个 repo 的 run-round 通过这把独立的 flock 排队，而不是同时去撞 CLI 的锁。
GLOBAL_LOCK_ENV = "ZCODE_LOOP_GLOBAL_LOCK"
# 失败冷却（D11）：rate_limited / quota_exceeded 后一段时间内拒绝自动重试，避免连续撞限流/额度限制
DEFAULT_FAILURE_COOLDOWN_SEC = 300.0
FAILURE_COOLDOWN_RESULTS = ("rate_limited", "quota_exceeded")
# 命令行 prompt 长度保护（D10）：超过上限时落临时文件，只把文件路径指针传给 CLI（对齐 agent-cast 做法）
MAX_CLI_PROMPT_BYTES = 100_000


class LoopError(RuntimeError):
    pass


def now_ms() -> int:
    return int(time.time() * 1000)


def iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())


def zcode_home() -> str:
    return os.environ.get("ZCODE_HOME", os.path.expanduser("~/.zcode"))


def zcode_db_path() -> str:
    return os.environ.get("ZCODE_DB_PATH", os.path.join(zcode_home(), "cli", "db", "db.sqlite"))


def zcode_rollout_dir() -> str:
    return os.environ.get("ZCODE_ROLLOUT_DIR", os.path.join(zcode_home(), "cli", "rollout"))


def state_dir(repo: str) -> str:
    return os.path.join(repo, STATE_DIR_NAME)


def state_path(repo: str) -> str:
    return os.path.join(state_dir(repo), "state.json")


def ensure_state_dirs(repo: str) -> None:
    for sub in ("", "reviews", "prompts", "logs"):
        os.makedirs(os.path.join(state_dir(repo), sub), exist_ok=True)


def load_state(repo: str) -> dict:
    path = state_path(repo)
    if not os.path.exists(path):
        raise LoopError(f"未找到循环状态文件：{path}（先运行 loop_state.py init）")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_state(repo: str, state: dict) -> None:
    ensure_state_dirs(repo)
    path = state_path(repo)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def git(repo: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and proc.returncode != 0:
        raise LoopError(f"git {' '.join(args)} 失败：{proc.stderr.strip() or proc.stdout.strip()}")
    return proc


def is_git_repo(repo: str) -> bool:
    if not os.path.isdir(repo):
        return False
    proc = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def git_head(repo: str) -> str:
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def ensure_git_exclude(repo: str) -> None:
    proc = git(repo, "rev-parse", "--git-path", "info/exclude", check=False)
    if proc.returncode != 0:
        return
    rel = proc.stdout.strip()
    if not rel:
        return
    path = rel if os.path.isabs(rel) else os.path.join(repo, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    existing = ""
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            existing = f.read()
    entry = f"/{STATE_DIR_NAME}/"
    if entry not in existing.splitlines():
        with open(path, "a", encoding="utf-8") as f:
            if existing and not existing.endswith("\n"):
                f.write("\n")
            f.write(entry + "\n")


def matches_any(path: str, patterns: list[str]) -> bool:
    for pat in patterns or []:
        if not pat:
            continue
        p = pat.rstrip("/")
        if fnmatch.fnmatch(path, p) or fnmatch.fnmatch(path, p + "/**"):
            return True
        if path == p or path.startswith(p + "/"):
            return True
        if pat.endswith("/**"):
            prefix = pat[:-3].rstrip("/")
            if path == prefix or path.startswith(prefix + "/"):
                return True
    return False


def is_state_path(path: str) -> bool:
    return path == STATE_DIR_NAME or path.startswith(STATE_DIR_NAME + "/")


def git_status_entries(repo: str) -> list[tuple[str, str]]:
    proc = subprocess.run(
        ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        cwd=repo,
        capture_output=True,
    )
    if proc.returncode != 0:
        return []
    data = proc.stdout.decode("utf-8", errors="surrogateescape")
    tokens = data.split("\0")
    entries: list[tuple[str, str]] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if not tok:
            continue
        if len(tok) < 4:
            continue
        status = tok[:2]
        path = tok[3:]
        if status[0] in ("R", "C") or status[1] in ("R", "C"):
            if i < len(tokens) and tokens[i]:
                i += 1
        entries.append((status, path))
    return entries


def file_sha256(abs_path: str) -> str:
    try:
        if os.path.islink(abs_path):
            return "LINK:" + hashlib.sha256(os.readlink(abs_path).encode()).hexdigest()
        if not os.path.exists(abs_path):
            return "MISSING"
        if os.path.isdir(abs_path):
            return "DIR"
        h = hashlib.sha256()
        with open(abs_path, "rb") as f:
            for chunk in iter(lambda: f.read(256 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return "UNREADABLE"


def snapshot_workspace(repo: str, excludes: list[str] | None = None) -> dict[str, dict]:
    excludes = excludes or []
    out: dict[str, dict] = {}
    for status, path in git_status_entries(repo):
        if is_state_path(path) or matches_any(path, excludes):
            continue
        out[path] = {
            "status": status,
            "sha256": file_sha256(os.path.join(repo, path)),
        }
    return out


def scope_files(repo: str, state: dict) -> dict:
    baseline = state.get("baseline") or {}
    base_head = baseline.get("head")
    mode = baseline.get("mode", "future")
    excludes = list(state.get("excludePatterns") or [])
    excludes.append(f"{STATE_DIR_NAME}/**")
    base_files = baseline.get("files") or {}

    candidates: set[str] = set()
    if base_head:
        proc = git(repo, "diff", "--name-only", "-z", base_head, check=False)
        if proc.returncode == 0:
            for p in proc.stdout.split("\0"):
                if p:
                    candidates.add(p)
    # 未跟踪文件也要纳入（git diff 不会包含）
    for status, path in git_status_entries(repo):
        if status == "??":
            candidates.add(path)

    files = []
    for path in sorted(candidates):
        if is_state_path(path) or matches_any(path, excludes):
            continue
        abs_path = os.path.join(repo, path)
        sha = file_sha256(abs_path)
        base = base_files.get(path)
        if mode == "current":
            include = True
        else:
            include = base is None or base.get("sha256") != sha
        if include:
            files.append({"path": path, "sha256": sha})

    head_now = git_head(repo) if is_git_repo(repo) else None
    return {
        "baseHead": base_head,
        "currentHead": head_now,
        "mode": mode,
        "count": len(files),
        "files": [f["path"] for f in files],
    }


def workspace_digest(repo: str) -> tuple[str, list[str]]:
    h = hashlib.sha256()
    paths = []
    for status, path in git_status_entries(repo):
        if is_state_path(path):
            continue
        paths.append(path)
        h.update(path.encode("utf-8", errors="replace"))
        h.update(status.encode("utf-8", errors="replace"))
        h.update(file_sha256(os.path.join(repo, path)).encode())
    return h.hexdigest(), paths


def new_loop_id() -> str:
    return secrets.token_hex(3)


def new_marker(loop_id: str, kind: str, round_no: int) -> str:
    return f"[zcode-loop:{loop_id}:{kind}:r{round_no}:{secrets.token_hex(2)}]"


# ---------------------------------------------------------------------------
# ZCode session / delivery helpers
# ---------------------------------------------------------------------------

def _connect_ro() -> sqlite3.Connection:
    db = zcode_db_path()
    if not os.path.exists(db):
        raise LoopError(f"未找到 ZCode 数据库：{db}（ZCode 是否已安装并运行过？）")
    uri = "file:" + urllib.parse.quote(db) + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=2.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=2000")
    return con


def _model_from_entry_data(data) -> str | None:
    """session_entry.data 形如 {"modelSelection":{"providerId":...,"modelId":...,"options":{...}}}"""
    try:
        obj = json.loads(data) if isinstance(data, (str, bytes)) else data
    except Exception:
        return None
    sel = obj.get("modelSelection") if isinstance(obj, dict) else None
    return format_model_selection(sel)


def _session_models_bulk(session_ids: list[str]) -> dict[str, str]:
    """批量查 session_entry（type='runtime/model_selection'），每个会话取最新一条。"""
    ids = [s for s in session_ids if s]
    if not ids:
        return {}
    try:
        con = _connect_ro()
    except Exception:
        return {}
    try:
        q = (
            "SELECT session_id, data, time_created FROM session_entry "
            f"WHERE type = 'runtime/model_selection' AND session_id IN ({','.join('?' * len(ids))}) "
            "ORDER BY time_created ASC"
        )
        out: dict[str, str] = {}
        for row in con.execute(q, ids):
            m = _model_from_entry_data(row["data"])
            if m:
                out[str(row["session_id"])] = m
        return out
    except Exception:
        return {}
    finally:
        con.close()


def session_model(session_id: str) -> str | None:
    """会话实际模型（provider/model[$level]）；DB 缺表/无记录返回 None。"""
    return _session_models_bulk([session_id]).get(session_id)


def presence_pids(session_id: str) -> list[dict]:
    """session_runtime_presence 中某会话的进程行 [{ownerId, processId, alive}]；表不存在返回 []。"""
    if not session_id:
        return []
    try:
        con = _connect_ro()
    except Exception:
        return []
    try:
        cols = [r[1] for r in con.execute("PRAGMA table_info(session_runtime_presence)").fetchall()]

        def pick(*cands: str) -> str | None:
            for c in cands:
                if c in cols:
                    return c
            return None

        scol = pick("session_id", "sessionId")
        pcol = pick("process_id", "processId", "pid")
        ocol = pick("owner_id", "ownerId", "owner")
        if not scol or not pcol:
            return []
        sel = f"{pcol} AS process_id" + (f", {ocol} AS owner_id" if ocol else "")
        rows = con.execute(
            f"SELECT {sel} FROM session_runtime_presence WHERE {scol} = ?", (session_id,)
        ).fetchall()
    except Exception:
        return []
    finally:
        con.close()
    out = []
    for r in rows:
        pid = int(r["process_id"] or 0)
        out.append(
            {
                "ownerId": r["owner_id"] if ocol else None,
                "processId": pid,
                "alive": pid_alive(pid),
            }
        )
    return out


def format_model_selection(sel: dict) -> str | None:
    """{"providerId","modelId","options":{"reasoningLevel"}} → provider/model[$level]。"""
    if not isinstance(sel, dict):
        return None
    p, m = sel.get("providerId"), sel.get("modelId")
    if not p or not m:
        return None
    s = f"{p}/{m}"
    opts = sel.get("options")
    level = opts.get("reasoningLevel") if isinstance(opts, dict) else sel.get("reasoningLevel")
    return f"{s}${level}" if level else s


def parse_model_spec(spec: str) -> dict:
    """"p/m$max" → {"providerId","modelId","reasoningLevel"}。"""
    if not spec or "/" not in spec:
        raise LoopError(f"--model 需要 provider/model[$level] 形式，收到：{spec!r}")
    base, _, level = spec.partition("$")
    provider, _, model = base.partition("/")
    if not provider or not model:
        raise LoopError(f"--model 需要 provider/model[$level] 形式，收到：{spec!r}")
    return {"providerId": provider, "modelId": model, "reasoningLevel": level or None}


def model_matches(actual: str | None, expected: str) -> bool:
    """expected 中给出的维度（provider/model/level）必须与 actual 一致；actual 缺失视为不符。"""
    if not actual:
        return False
    try:
        a = parse_model_spec(actual)
        e = parse_model_spec(expected)
    except LoopError:
        return False
    return all(a.get(k) == e[k] for k in ("providerId", "modelId", "reasoningLevel") if e.get(k))


def _load_json_dict(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def provider_display_name(provider_id: str | None) -> str | None:
    """尽力把 providerId 映射成可读名称（个人 provider 规则 → 桌面端配置 → 内置模板/账号 provider）。"""
    pid = (provider_id or "").strip()
    if not pid:
        return None
    home = zcode_home()
    # 1) 个人 provider 规则（~/.zcode/v2/provider_config.json）
    cfg = _load_json_dict(os.path.join(home, "v2", "provider_config.json")).get("config") or {}
    rules = ((cfg.get("providerConfigRules") or {}).get("providerRules")) or []
    if isinstance(rules, list):
        for r in rules:
            if isinstance(r, dict) and r.get("providerId") == pid and r.get("providerName"):
                return str(r["providerName"])
    # 2) 桌面端 config.json 的 provider 段（builtin:xxx / 自定义）
    desk = _load_json_dict(os.path.join(home, "v2", "config.json")).get("provider") or {}
    if isinstance(desk, dict):
        for key in (pid, f"builtin:{pid}"):
            ent = desk.get(key)
            if isinstance(ent, dict) and ent.get("name"):
                return str(ent["name"])
    # 3) ZCode 内置 provider 定义（模板 / 账号型 provider）
    builtin_paths = [
        os.environ.get("ZCODE_BUILTIN_CONFIG_FILE") or "",
        "/Applications/ZCode.app/Contents/Resources/config/provider/zcode-builtin.json",
    ]
    for bp in builtin_paths:
        if not bp:
            continue
        b = _load_json_dict(bp).get("config") or {}
        prules = b.get("providerConfigRules") or {}
        for r in prules.get("providerRules") or []:
            if isinstance(r, dict) and r.get("providerId") == pid and r.get("providerName"):
                return str(r["providerName"])
        for t in prules.get("templateRules") or []:
            if isinstance(t, dict) and t.get("templateId") == pid:
                names = t.get("templateNameMap") or {}
                nm = names.get("zh-CN") or names.get("en-US") or t.get("templateName")
                if nm:
                    return str(nm)
    return None


def format_model_info(raw: str | None) -> dict:
    """provider/model[$level] → 结构化模型信息（汇报模型服务商/模型/强度用）；缺失字段为 None，不编造。"""
    raw_s = (raw or "").strip() or None
    info = {
        "raw": raw_s,
        "providerId": None,
        "providerName": None,
        "modelId": None,
        "reasoningLevel": None,
        "display": None,
    }
    if not raw_s:
        info["display"] = "未知（尚未取得实际模型）"
        return info
    try:
        parsed = parse_model_spec(raw_s)
        info["providerId"] = parsed.get("providerId")
        info["modelId"] = parsed.get("modelId")
        info["reasoningLevel"] = parsed.get("reasoningLevel")
    except LoopError:
        info["modelId"] = raw_s
    if info["providerId"]:
        info["providerName"] = provider_display_name(info["providerId"])
    if info["providerName"] and info["providerId"]:
        prov_txt = f"{info['providerName']}（{info['providerId']}）"
    else:
        prov_txt = info["providerName"] or info["providerId"] or "未知服务商"
    model_txt = info["modelId"] or "未知模型"
    level_txt = info["reasoningLevel"] or "未指定/未知"
    info["display"] = f"{prov_txt} / {model_txt} / 强度 {level_txt}"
    return info


def default_model_selection() -> str | None:
    """~/.zcode/v2/provider_config.json 的默认模型选择（provider/model[$level]）；读不到返回 None。"""
    cfg = _load_json_dict(os.path.join(zcode_home(), "v2", "provider_config.json")).get("config") or {}
    sel = cfg.get("defaultModelSelection")
    return format_model_selection(sel) if isinstance(sel, dict) else None


def list_sessions(workspace: str, include_subagents: bool = False, include_archived: bool = False) -> list[dict]:
    ws = os.path.realpath(workspace)
    con = _connect_ro()
    try:
        rows = con.execute(
            """
            SELECT id, title, directory, path, owner_project_path,
                   time_created, time_updated, last_outcome, time_archived
            FROM session
            WHERE time_deleted IS NULL
            ORDER BY time_updated DESC
            """
        ).fetchall()
    finally:
        con.close()
    out = []
    for row in rows:
        d = dict(row)
        sid = str(d.get("id") or "")
        if not include_subagents and "_subagent_agent_" in sid:
            continue
        if not include_archived and d.get("time_archived"):
            continue
        paths = [d.get("directory"), d.get("path"), d.get("owner_project_path")]
        if any(p and os.path.realpath(p) == ws for p in paths):
            out.append(d)
    models = _session_models_bulk([str(d.get("id") or "") for d in out])
    for d in out:
        d["model"] = models.get(str(d.get("id") or ""))
    return out


def session_info(session_id: str) -> dict:
    if not re.match(r"^sess_[A-Za-z0-9-]+$", session_id or ""):
        raise LoopError(f"非法 session id：{session_id!r}")
    con = _connect_ro()
    try:
        row = con.execute(
            """
            SELECT id, title, directory, path, owner_project_path,
                   time_created, time_updated, last_outcome, time_archived
            FROM session WHERE id = ? AND time_deleted IS NULL
            """,
            (session_id,),
        ).fetchone()
    finally:
        con.close()
    if not row:
        raise LoopError(f"ZCode 中未找到会话：{session_id}")
    d = dict(row)
    d["rolloutPath"] = rollout_path_for(session_id)
    d["model"] = session_model(session_id)
    return d


def rollout_path_for(session_id: str) -> str:
    return os.path.join(zcode_rollout_dir(), f"model-io-{session_id}.jsonl")


def marker_delivered(session_id: str, marker: str, since_ms: int | None = None) -> dict | None:
    """在 ZCode 消息表中确认 user 消息包含唯一 marker（即指令确实发进了目标会话）。"""
    if not marker:
        return None
    con = _connect_ro()
    try:
        if since_ms is None:
            row = con.execute(
                """
                SELECT id, time_created FROM message
                WHERE session_id = ?
                  AND json_extract(data, '$.role') = 'user'
                  AND instr(data, ?) > 0
                ORDER BY time_created DESC LIMIT 1
                """,
                (session_id, marker),
            ).fetchone()
        else:
            row = con.execute(
                """
                SELECT id, time_created FROM message
                WHERE session_id = ?
                  AND json_extract(data, '$.role') = 'user'
                  AND instr(data, ?) > 0
                  AND time_created >= ?
                ORDER BY time_created DESC LIMIT 1
                """,
                (session_id, marker, int(since_ms)),
            ).fetchone()
    finally:
        con.close()
    return dict(row) if row else None


def wait_marker_delivered(
    session_id: str,
    marker: str,
    since_ms: int | None = None,
    timeout_sec: float = 30.0,
    poll_sec: float = 0.5,
) -> tuple[dict | None, float]:
    deadline = time.time() + timeout_sec
    start = time.time()
    while True:
        found = marker_delivered(session_id, marker, since_ms)
        if found:
            return found, time.time() - start
        if time.time() >= deadline:
            return None, time.time() - start
        time.sleep(poll_sec)


# ---------------------------------------------------------------------------
# Rollout parsing
# ---------------------------------------------------------------------------

def _entry_summary(obj: dict) -> dict:
    resp = obj.get("response") or {}
    req = obj.get("request") or {}
    return {
        "requestId": obj.get("requestId"),
        "sessionId": obj.get("sessionId"),
        "finishReason": resp.get("finishReason"),
        "completedAt": obj.get("completedAt"),
        "startedAt": obj.get("startedAt"),
        "text": resp.get("text") if isinstance(resp.get("text"), str) else "",
        "hasResponse": bool(obj.get("response")),
        "responseId": resp.get("responseId"),
        "messageCount": req.get("messageCount"),
    }


def _line_contains_marker(line: bytes, marker: bytes) -> bool:
    return marker in line


def _entry_request_has_marker(obj: dict, marker: str) -> bool:
    msgs = (obj.get("request") or {}).get("messages")
    if not msgs:
        return False
    try:
        return marker in json.dumps(msgs, ensure_ascii=False)
    except Exception:
        return False


def find_latest_marker_entry(rollout_path: str, marker: str, tail_bytes: int = 8 * 1024 * 1024) -> dict | None:
    """反向扫描 rollout，返回最近一次包含 marker 的模型调用条目摘要。"""
    if not marker:
        return None
    if not os.path.exists(rollout_path):
        return None
    mb = marker.encode("utf-8")
    try:
        size = os.path.getsize(rollout_path)
    except OSError:
        return None

    def scan_lines_reversed(raw_lines: list[bytes]):
        for raw in reversed(raw_lines):
            if not _line_contains_marker(raw, mb):
                continue
            try:
                obj = json.loads(raw.decode("utf-8", errors="replace"))
            except Exception:
                continue
            if not _entry_request_has_marker(obj, marker):
                continue
            return obj
        return None

    if size > 0:
        read_size = min(size, tail_bytes)
        with open(rollout_path, "rb") as f:
            f.seek(size - read_size)
            data = f.read(read_size)
        lines = data.split(b"\n")
        if read_size < size and lines:
            lines = lines[1:]  # 首行可能被截断
        obj = scan_lines_reversed(lines)
        if obj is not None:
            return _entry_summary(obj)

        if tail_bytes < size:
            last_obj = None
            with open(rollout_path, "rb") as f:
                for raw in f:
                    if not _line_contains_marker(raw, mb):
                        continue
                    try:
                        o = json.loads(raw.decode("utf-8", errors="replace"))
                    except Exception:
                        continue
                    if _entry_request_has_marker(o, marker):
                        last_obj = o
            if last_obj is not None:
                return _entry_summary(last_obj)
    return None


def rollout_mtime(rollout_path: str) -> float:
    try:
        return os.path.getmtime(rollout_path)
    except OSError:
        return 0.0


# ---------------------------------------------------------------------------
# ZCode headless CLI helpers (bundled zcode.cjs / standalone zcode)
# ---------------------------------------------------------------------------

# 宿主会话变量：不清洗的话，派出去的 ZCode 子进程可能认为自己在宿主会话里而拒绝/误判
HOST_SESSION_VARS: tuple[str, ...] = (
    "ANTIGRAVITY_AGENT",
    "ANTIGRAVITY_CONVERSATION_ID",
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CODEX_THREAD_ID",
    "CODEX_CI",
    "CODEX_SANDBOX",
)
AUTH_ERROR_RE = re.compile(
    r"login|sign.?in|登录|authenticat|unauthori[sz]ed|api.?key|not logged in",
    re.I,
)
SESSION_ID_RE = re.compile(r"^sess_[A-Za-z0-9-]+$")
# ZCode CLI 启动时可能被 ~/.zcode 下的文件锁目录卡住（桌面端在跑/刷新残留）：
#   Timed out after 8007ms waiting for the ZCode file lock: .../marketplace.json.lock
LOCK_TIMEOUT_RE = re.compile(
    r"Timed out\b[^\n]{0,200}lock|Timed out acquiring[^\n]{0,200}lock"
    r"|zcode-builtin-refresh\.json\.lock|marketplace\.json\.lock",
    re.I,
)
# 运行中错误分类（D6）：quota 只认强短语/结构化 error；429 必须带限流语境
QUOTA_ERROR_RE = re.compile(
    r"insufficient[_ ]?(user[_ ])?quota|insufficient[_ ]?balance|预扣费额度|剩余额度|余额不足|欠费"
    r"|exceeded your current quota|payment[_ ]?required",
    re.I,
)
RATE_LIMIT_RE = re.compile(
    r"rate[_ -]?limit|too many requests|请求过于频繁|限流"
    r"|(?:http|status|code)[^\n]{0,12}\b429\b|\b429\s+too\s+many",
    re.I,
)
RUNTIME_AUTH_RE = re.compile(r"invalid[_ ]?api[_ ]?key|unauthori[sz]ed|\b401\b|not logged in", re.I)


def classify_runtime_error(text: str) -> str | None:
    """运行中/退出后错误分类；优先级 quota_exceeded > login_required > rate_limited。"""
    t = text or ""
    if QUOTA_ERROR_RE.search(t):
        return "quota_exceeded"
    if RUNTIME_AUTH_RE.search(t):
        return "login_required"
    if RATE_LIMIT_RE.search(t):
        return "rate_limited"
    return None


# CLI 启动锁判定（D1）：阻断 = isDir and empty 且 rel 命中以下 glob；0 字节文件自动不阻断
CLI_STARTUP_LOCK_GLOBS = (
    "cli/plugins/marketplaces/*/*.json.lock",
    "v2/runtime/provider/*/*/endpoint-*/zcode-builtin*.json.lock",
    "v2/credentials.json.keyring.lock",
    "agents/*.md.lock",
    "*.json.lock",
    "cli/*.json.lock",
    "v2/*.json.lock",
)
IGNORE_LOCK_PREFIXES = ("v2/bots-runtime-locks/",)


def scan_zcode_locks(extra_dirs: list[str] | None = None) -> list[dict]:
    """只读扫描 ZCODE_HOME（深度<=8）与 extra_dirs 下的 *.lock；绝不删除。

    每项：{path, rel, isDir, empty, ageSec, blocking, live}
    - empty：目录看 listdir；文件看 size==0
    - blocking = isDir and empty and rel 命中 CLI_STARTUP_LOCK_GLOBS（非空锁=活锁只报告；0 字节文件不阻断）
    - live = isDir and not empty
    """
    home = zcode_home()
    out: list[dict] = []
    seen: set[str] = set()

    def rel_of(path: str) -> str:
        try:
            return os.path.relpath(path, home).replace(os.sep, "/")
        except ValueError:
            return os.path.basename(path)

    def describe(path: str) -> dict:
        rel = rel_of(path) if path.startswith(home) else os.path.basename(path)
        is_dir = os.path.isdir(path)
        if is_dir:
            try:
                empty = len(os.listdir(path)) == 0
            except OSError:
                empty = False
        else:
            try:
                empty = os.path.getsize(path) == 0
            except OSError:
                empty = False
        try:
            age = round(max(0.0, time.time() - os.path.getmtime(path)), 1)
        except OSError:
            age = None
        return {
            "path": path,
            "rel": rel,
            "isDir": is_dir,
            "empty": empty,
            "ageSec": age,
            "blocking": is_dir and empty and matches_any(rel, CLI_STARTUP_LOCK_GLOBS),
            "live": is_dir and not empty,
        }

    if os.path.isdir(home):
        base_depth = home.rstrip(os.sep).count(os.sep)
        for dirpath, dirnames, filenames in os.walk(home):
            rel_dir = os.path.relpath(dirpath, home).replace(os.sep, "/")
            if rel_dir != "." and any(rel_dir == p.rstrip("/") or rel_dir.startswith(p) for p in IGNORE_LOCK_PREFIXES):
                dirnames[:] = []
                continue
            if dirpath.rstrip(os.sep).count(os.sep) - base_depth >= 8:
                dirnames[:] = []
            for name in list(dirnames) + filenames:
                if not name.endswith(".lock"):
                    continue
                path = os.path.join(dirpath, name)
                if path not in seen:
                    seen.add(path)
                    out.append(describe(path))
    for d in extra_dirs or []:
        if not d or not os.path.isdir(d):
            continue
        for name in sorted(os.listdir(d)):
            if not name.endswith(".lock"):
                continue
            path = os.path.join(d, name)
            if path in seen:
                continue
            seen.add(path)
            item = describe(path)
            item["rel"] = name
            out.append(item)
    return out


def find_stale_zcode_locks(extra_dirs: list[str] | None = None) -> list[dict]:
    """兼容包装：返回 scan_zcode_locks 全量（含 blocking/live 字段）。"""
    return scan_zcode_locks(extra_dirs)


def desktop_zcode_processes() -> dict:
    """pgrep -x ZCode 探测桌面端主进程；只报告不处理。

    pgrep 缺失/失败返回 ok=False；不匹配 zcode-mcp-* / zcode-cli / Helper。
    """
    try:
        proc = subprocess.run(["pgrep", "-x", "ZCode"], capture_output=True, text=True, timeout=10)
    except Exception:
        return {"ok": False, "running": None, "pids": []}
    if proc.returncode not in (0, 1):
        return {"ok": False, "running": None, "pids": []}
    pids = [int(ln.strip()) for ln in (proc.stdout or "").splitlines() if ln.strip().isdigit()]
    return {"ok": True, "running": bool(pids), "pids": pids}


def zcode_cli_processes() -> dict:
    """pgrep -f 探测仍存活的 headless/桌面端 zcode CLI 进程；只报告不处理。"""
    pids: list[int] = []
    matched: list[str] = []
    ok = True
    for pat in ("zcode.cjs", "zcode-cli"):
        try:
            proc = subprocess.run(["pgrep", "-f", pat], capture_output=True, text=True, timeout=10)
        except Exception:
            ok = False
            continue
        if proc.returncode not in (0, 1):
            ok = False
            continue
        for ln in (proc.stdout or "").splitlines():
            ln = ln.strip()
            if ln.isdigit():
                pid = int(ln)
                if pid not in pids:
                    pids.append(pid)
                    matched.append(pat)
    return {"ok": ok, "running": bool(pids), "pids": pids, "patterns": matched}


def headless_zcode_processes() -> dict:
    """pgrep -f 探测 headless CLI（node .../zcode.cjs）进程；桌面端常驻的 zcode-cli 辅助进程不算。

    桌面端运行时自身会常驻 `zcode-cli` / `zcode-host-local-*` 等进程（实测），所以桌面端场景下
    `zcode_cli_processes()` 恒为 running，不能作为「有 headless 回合在跑」的判据；改看 zcode.cjs。
    已知局限：独立安装、直接以 `zcode`/`zcode-cli` 二进制跑 headless 的进程匹配不到（loop 默认走 zcode.cjs）。
    """
    try:
        proc = subprocess.run(["pgrep", "-f", "zcode.cjs"], capture_output=True, text=True, timeout=10)
    except Exception:
        return {"ok": False, "running": None, "pids": []}
    if proc.returncode not in (0, 1):
        return {"ok": False, "running": None, "pids": []}
    pids = [int(ln.strip()) for ln in (proc.stdout or "").splitlines() if ln.strip().isdigit()]
    return {"ok": True, "running": bool(pids), "pids": pids}


def live_presence_pids() -> list[dict]:
    """session_runtime_presence 中所有仍存活 pid（全局）；DB 缺表/无记录返回 []。"""
    try:
        con = _connect_ro()
    except Exception:
        return []
    try:
        cols = [r[1] for r in con.execute("PRAGMA table_info(session_runtime_presence)").fetchall()]

        def pick(*cands: str) -> str | None:
            for c in cands:
                if c in cols:
                    return c
            return None

        scol = pick("session_id", "sessionId")
        pcol = pick("process_id", "processId", "pid")
        ocol = pick("owner_id", "ownerId", "owner")
        if not pcol:
            return []
        sel = f"{pcol} AS process_id"
        if scol:
            sel += f", {scol} AS session_id"
        if ocol:
            sel += f", {ocol} AS owner_id"
        rows = con.execute(f"SELECT {sel} FROM session_runtime_presence").fetchall()
    except Exception:
        return []
    finally:
        con.close()
    out = []
    for r in rows:
        pid = int(r["process_id"] or 0)
        if pid_alive(pid):
            out.append(
                {
                    "sessionId": r["session_id"] if scol else None,
                    "ownerId": r["owner_id"] if ocol else None,
                    "processId": pid,
                }
            )
    return out


AUTO_CLEAN_REASONS = {
    "desktop_running": "ZCode 桌面端正在运行",
    "desktop_probe_unavailable": "无法确认桌面端进程状态（pgrep 不可用）",
    "cli_process_running": "仍有 zcode CLI 进程在运行",
    "headless_process_running": "仍有 headless ZCode CLI 进程（zcode.cjs）在运行",
    "process_probe_unavailable": "无法确认 zcode CLI 进程状态（pgrep 不可用）",
    "session_alive": "仍有活跃会话进程（session_runtime_presence）",
}


def clean_stale_zcode_locks(
    extra_dirs: list[str] | None = None,
    min_age_sec: float = 0.0,
    dry_run: bool = False,
    allow_desktop: bool = False,
    desktop_min_age_sec: float = 15.0,
) -> dict:
    """受控清理残留空锁：默认仅在桌面端未运行、无存活 zcode 进程/会话时 rmdir 空锁目录。

    安全闸门（任一不满足即不删，返回 reason）：
      - desktop_zcode_processes().ok 且 running=False（allow_desktop=True 时放行，改看下一条）
      - allow_desktop=True 且桌面端在跑：无 headless zcode.cjs 进程（桌面端常驻的 zcode-cli 辅助进程不算）、
        live_presence_pids() 为空、锁年龄 ≥ max(min_age_sec, desktop_min_age_sec)（默认 15s，避开桌面端瞬态持锁）
      - 桌面端未运行：zcode_cli_processes().ok 且 running=False、live_presence_pids() 为空
      - 只删 zcode_home 内、命中 CLI_STARTUP_LOCK_GLOBS 的空目录，且 ageSec >= 生效阈值
    """
    home = os.path.realpath(zcode_home())
    info: dict = {
        "ok": False,
        "attempted": False,
        "reason": None,
        "cleaned": [],
        "wouldClean": [],
        "skipped": [],
        "remainingBlocking": [],
    }
    desktop = desktop_zcode_processes()
    procs = zcode_cli_processes()
    live_sessions = live_presence_pids()
    headless = headless_zcode_processes() if allow_desktop else None
    info["gate"] = {"desktop": desktop, "cliProcesses": procs, "liveSessions": live_sessions}
    if headless is not None:
        info["gate"]["headless"] = headless
    effective_min_age = float(min_age_sec or 0.0)
    reason = None
    if not desktop.get("ok"):
        reason = "desktop_probe_unavailable"
    elif desktop.get("running"):
        if not allow_desktop:
            reason = "desktop_running"
        elif not headless.get("ok"):
            reason = "process_probe_unavailable"
        elif headless.get("running"):
            reason = "headless_process_running"
        else:
            # 桌面端运行时它自己的会话常驻 session_runtime_presence（实测 2+ 行），不能当「有 headless 回合在飞」；
            # 只保留 headless zcode.cjs 进程闸门（+ 调用方持有全局锁 + 锁年龄阈值）
            effective_min_age = max(effective_min_age, float(desktop_min_age_sec or 0.0))
    elif not procs.get("ok"):
        reason = "process_probe_unavailable"
    elif procs.get("running"):
        reason = "cli_process_running"
    elif live_sessions:
        reason = "session_alive"
    if reason:
        info["reason"] = reason
        info["remainingBlocking"] = [l["path"] for l in scan_zcode_locks(extra_dirs) if l.get("blocking")]
        return info
    info["attempted"] = True
    info["ok"] = True
    info["effectiveMinAgeSec"] = effective_min_age
    for l in scan_zcode_locks(extra_dirs):
        if not l.get("blocking"):
            continue
        path = l["path"]
        real = os.path.realpath(path)
        if not (real == home or real.startswith(home + os.sep)):
            info["skipped"].append({"path": path, "reason": "outside_zcode_home"})
            continue
        age = l.get("ageSec")
        if age is None:
            info["skipped"].append({"path": path, "reason": "age_unknown"})
            continue
        if age < effective_min_age:
            info["skipped"].append({"path": path, "reason": f"too_young:{age}s<{effective_min_age}s"})
            continue
        if dry_run:
            info["wouldClean"].append(path)
            continue
        try:
            os.rmdir(path)
            info["cleaned"].append(path)
        except OSError as exc:
            # 受限沙箱里 os.rmdir 可能被 broker 拦截（EISDIR/EPERM）；空目录先原子 rename 出 zcode_home 再删除
            tmp_root = None
            moved_to = None
            try:
                tmp_root = tempfile.mkdtemp(prefix="zcode-stale-lock-")
                moved_to = os.path.join(tmp_root, os.path.basename(path))
                os.rename(path, moved_to)
                try:
                    os.rmdir(moved_to)
                except OSError:
                    pass
                try:
                    os.rmdir(tmp_root)
                except OSError:
                    pass
                info["cleaned"].append(path)
            except OSError:
                if moved_to and os.path.isdir(moved_to) and not os.path.exists(path):
                    try:
                        os.rename(moved_to, path)
                    except OSError:
                        pass
                if tmp_root and os.path.isdir(tmp_root):
                    try:
                        os.rmdir(tmp_root)
                    except OSError:
                        pass
                info["skipped"].append({"path": path, "reason": f"rmdir_failed:{exc.strerror or exc}"})
    info["remainingBlocking"] = [l["path"] for l in scan_zcode_locks(extra_dirs) if l.get("blocking")]
    return info


def global_lock_path() -> str:
    """跨仓库全局排队锁文件路径；ZCODE_LOOP_GLOBAL_LOCK 可覆盖（测试/隔离用）。"""
    override = os.environ.get(GLOBAL_LOCK_ENV)
    if override:
        return os.path.abspath(os.path.expanduser(override))
    return os.path.join(os.path.expanduser("~"), ".zcode-review-loop", "global.lock")


def prepare_cli_prompt(prompt: str, max_bytes: int | None = None) -> tuple[str, str | None, dict]:
    """命令行 prompt 长度保护（D10）：超过上限时写入临时文件，只把文件路径指针传给 CLI。

    返回 (arg_text, temp_path, meta)；meta = {mode: "inline"|"file", bytes, maxBytes[, path]}。
    上限取 max_bytes → 环境变量 ZCODE_LOOP_MAX_PROMPT_BYTES → MAX_CLI_PROMPT_BYTES；<=0 关闭保护。
    """
    if max_bytes is None:
        env = os.environ.get("ZCODE_LOOP_MAX_PROMPT_BYTES")
        try:
            limit = int(env) if env not in (None, "") else MAX_CLI_PROMPT_BYTES
        except ValueError:
            limit = MAX_CLI_PROMPT_BYTES
    else:
        limit = int(max_bytes)
    raw = prompt or ""
    size = len(raw.encode("utf-8"))
    meta: dict = {"mode": "inline", "bytes": size, "maxBytes": limit}
    if limit <= 0 or size <= limit:
        return raw, None, meta
    fd, path = tempfile.mkstemp(prefix="zcode-loop-prompt-", suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(raw)
    meta.update({"mode": "file", "path": path})
    arg = (
        f"完整任务内容较长（{size} 字节，超过命令行上限 {limit} 字节），已写入文件 {path}。"
        "请先完整读取该文件，并严格按其中的全部要求执行；不要修改或删除该文件。"
    )
    return arg, path, meta


def failure_cooldown_sec(state: dict) -> float:
    """失败冷却时长（秒）：环境变量 ZCODE_LOOP_FAILURE_COOLDOWN_SEC → state.limits.failureCooldownSec → 300s。"""
    env = os.environ.get("ZCODE_LOOP_FAILURE_COOLDOWN_SEC")
    if env not in (None, ""):
        try:
            return max(0.0, float(env))
        except ValueError:
            pass
    limits = (state or {}).get("limits") or {}
    try:
        return max(0.0, float(limits.get("failureCooldownSec", DEFAULT_FAILURE_COOLDOWN_SEC)))
    except (TypeError, ValueError):
        return DEFAULT_FAILURE_COOLDOWN_SEC


def active_failure_cooldown(state: dict, now: int | None = None) -> dict | None:
    """仍在生效的失败冷却记录（附 remainingSec）；没有或已过期返回 None。"""
    fc = (state or {}).get("failureCooldown")
    if not isinstance(fc, dict):
        return None
    try:
        until = int(fc.get("untilMs") or 0)
    except (TypeError, ValueError):
        return None
    cur = int(now if now is not None else now_ms())
    if until <= cur:
        return None
    return {**fc, "remainingSec": round((until - cur) / 1000.0, 1)}


def default_cli_path() -> str | None:
    if sys.platform == "darwin":
        cand = "/Applications/ZCode.app/Contents/Resources/glm/zcode.cjs"
    elif sys.platform == "win32":
        cand = os.path.expanduser("~/AppData/Local/Programs/ZCode/resources/glm/zcode.cjs")
    else:
        return None
    return cand if os.path.isfile(cand) else None


def resolve_cli_path() -> str:
    """ZCODE_CLI_PATH → PATH 里的 zcode → 平台默认桌面应用内置路径。"""
    env = os.environ.get("ZCODE_CLI_PATH")
    if env:
        if os.path.isfile(env):
            return os.path.realpath(env)
        raise LoopError(f"ZCODE_CLI_PATH 指向的文件不存在：{env}")
    which = shutil.which("zcode")
    if which:
        return os.path.realpath(which)
    cand = default_cli_path()
    if cand:
        return cand
    raise LoopError(
        "未找到 ZCode CLI：设置 ZCODE_CLI_PATH、把 zcode 放进 PATH，或安装 ZCode 桌面应用"
        "（macOS /Applications/ZCode.app）"
    )


def provider_config_for(cli_path: str) -> str | None:
    cand = os.path.join(os.path.dirname(os.path.realpath(cli_path)), "..", "config", "provider", "zcode-builtin.json")
    cand = os.path.realpath(cand)
    return cand if os.path.isfile(cand) else None


def cli_base_cmd(cli_path: str) -> list[str]:
    if cli_path.endswith((".cjs", ".js", ".mjs")):
        node = shutil.which("node")
        if not node:
            raise LoopError("找不到 node：zcode.cjs 需要 node 在 PATH 中（先安装 Node.js）")
        return [node, cli_path]
    return [cli_path]


def cli_version(cli_path: str) -> str | None:
    try:
        proc = subprocess.run(
            cli_base_cmd(cli_path) + ["--version"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or proc.stderr.strip() or None


def build_cli_env(cli_path: str) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in HOST_SESSION_VARS}
    provider = provider_config_for(cli_path)
    if provider:
        # 应用内置 CLI 找不到与自己同级的 provider 列表，需要显式指路（见 agent-cast cast.py call_zcode）
        env["ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"] = provider
    env["ZCODE_LOOP_ACTIVE"] = "1"
    return env


def extract_json_object(text: str) -> dict:
    """解析 stdout 里的顶层 JSON 对象，容忍前后噪声。

    优先返回含 response/sessionId 键的对象（真实 --json 输出是 pretty-print 嵌套对象，
    从尾部反向扫会误取最内层如 projection）；找不到时退回扫到的第一个 dict。
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return {}
    decoder = json.JSONDecoder()
    fallback: dict | None = None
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
            if "response" in obj or "sessionId" in obj:
                return obj
            if fallback is None:
                fallback = obj
            pos = max(end, idx + 1)
        else:
            pos = idx + 1
    return fallback or {}


def find_newest_rollout_with_marker(rollout_dir: str, marker: str, since_ts: float) -> str | None:
    """在 rollout 目录里找 mtime>=since_ts 且最新 marker 条目命中的 rollout 文件（首轮还不知道 sessionId 时用）。"""
    if not os.path.isdir(rollout_dir):
        return None
    best: tuple[float, str] | None = None
    try:
        names = os.listdir(rollout_dir)
    except OSError:
        return None
    for name in names:
        if not name.startswith("model-io-") or not name.endswith(".jsonl"):
            continue
        path = os.path.join(rollout_dir, name)
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if mtime < since_ts:
            continue
        if not find_latest_marker_entry(path, marker):
            continue
        if best is None or mtime > best[0]:
            best = (mtime, path)
    return best[1] if best else None


def cli_process_lines() -> list[str]:
    """当前所有 zcode.cjs / zcode CLI 进程的命令行（ps 扫描；供并发检测与 recover 用）。

    fail-closed：ps 不可用/失败时抛 LoopError，由调用方决定拒绝并发或拒绝下结论，
    绝不把「扫不到」当成「没有进程」。
    """
    try:
        proc = subprocess.run(["ps", "-axo", "command="], capture_output=True, text=True, timeout=10)
    except Exception as exc:
        raise LoopError(f"进程扫描不可用（{type(exc).__name__}: {exc}），无法确认是否有并发 zcode 进程") from exc
    if proc.returncode != 0:
        raise LoopError(f"ps 退出码 {proc.returncode}：进程扫描不可用，无法确认是否有并发 zcode 进程")
    return [ln.strip() for ln in proc.stdout.splitlines() if "zcode.cjs" in ln or "zcode-cli" in ln]


def marker_process_alive(marker: str) -> bool:
    return any(marker in ln for ln in cli_process_lines())


def truncate_text(text: str, max_len: int = 2000) -> str:
    if text is None:
        return ""
    return text if len(text) <= max_len else text[:max_len] + "\n…(truncated)"


# ---------------------------------------------------------------------------
# 回合运行期产物：run.pid / stop.requested / 增量扫描器 / 残留检查
# ---------------------------------------------------------------------------

def _atomic_write_json(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def pid_alive(pid: int) -> bool:
    if not pid or int(pid) <= 0:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def pgid_alive(pgid: int) -> bool:
    if not pgid or int(pgid) <= 0:
        return False
    try:
        os.killpg(int(pgid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def pid_file_path(repo: str) -> str:
    return os.path.join(state_dir(repo), "run.pid")


def read_pid_file(repo: str) -> dict | None:
    """读 <state>/run.pid；缺失/坏 JSON 返回 None。"""
    try:
        with open(pid_file_path(repo), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def write_pid_file(repo: str, data: dict) -> None:
    _atomic_write_json(pid_file_path(repo), data)


def update_pid_file(repo: str, **fields) -> None:
    """读-改-写 run.pid（endedAt/endResult）；文件不存在时是 no-op。"""
    data = read_pid_file(repo)
    if data is None:
        return
    data.update(fields)
    _atomic_write_json(pid_file_path(repo), data)


def stop_flag_path(repo: str) -> str:
    return os.path.join(state_dir(repo), "stop.requested")


def write_stop_flag(repo: str) -> None:
    _atomic_write_json(stop_flag_path(repo), {"requestedAtMs": now_ms(), "requestedAt": iso_now()})


def stop_requested(repo: str) -> bool:
    return os.path.exists(stop_flag_path(repo))


def clear_stop_flag(repo: str) -> None:
    try:
        os.remove(stop_flag_path(repo))
    except OSError:
        pass


def runtime_residue(repo: str) -> dict:
    """run-round 残留检查：run.pid 内容、进程是否仍活、presence 活 pid。"""
    pidf = read_pid_file(repo)
    alive = False
    if pidf and pidf.get("endedAt") is None:
        alive = (
            pid_alive(int(pidf.get("pythonPid") or 0))
            or pid_alive(int(pidf.get("childPid") or 0))
            or pgid_alive(int(pidf.get("childPgid") or 0))
        )
    pres: list[dict] = []
    try:
        state = load_state(repo)
        sid = (state.get("session") or {}).get("id")
        if sid:
            pres = [p for p in presence_pids(sid) if p.get("alive")]
    except Exception:
        pass
    return {"runPid": pidf, "runPidAlive": alive, "presencePidsAlive": pres}


def diff_snapshots(before: dict, after: dict) -> dict:
    """两个 workspace 快照（path → {status, sha256}）的差异：added/modified/removed。"""
    return {
        "added": sorted(p for p in after if p not in before),
        "modified": sorted(
            p for p in after if p in before and after[p].get("sha256") != before[p].get("sha256")
        ),
        "removed": sorted(p for p in before if p not in after),
    }


def git_tracked_files(repo: str, paths: list[str]) -> set[str]:
    """paths 中被 git 跟踪的子集（用于把「本轮才变脏的已跟踪文件」从 added 归位到 modified）。"""
    if not paths:
        return set()
    proc = git(repo, "ls-files", "--", *paths, check=False)
    if proc.returncode != 0:
        return set()
    return {ln for ln in proc.stdout.splitlines() if ln}


class RolloutTail:
    """按字节 offset 增量读 rollout jsonl；跨轮询保留不完整行缓冲（单行 >1MB 不卡死）；文件变小则从头重读。"""

    def __init__(self, path: str):
        self.path = path
        self.offset = 0
        self.lines = 0
        self.tool_calls = 0
        self.model: str | None = None
        self.last_finish: str | None = None
        self.errors: list[dict] = []
        self._buf = b""

    def _handle(self, obj: dict) -> None:
        t = obj.get("type")
        if t is not None and t != "model_io":
            return  # 标题生成等非 model_io 条目不计入 turns/统计
        self.lines += 1
        resp = obj.get("response") or {}
        finish = resp.get("finishReason")
        if finish:
            self.last_finish = finish
        tc = resp.get("toolCalls")
        if isinstance(tc, list) and tc:
            self.tool_calls += len(tc)
        elif finish == "tool-calls":
            self.tool_calls += 1
        # 真实 rollout 的模型在顶层 model 字段（{providerId, modelId[, options]}）；旧字段作回退
        model = (
            format_model_selection(obj.get("model"))
            or format_model_selection((obj.get("request") or {}).get("modelSelection"))
            or format_model_selection(obj.get("modelSelection"))
        )
        if model:
            self.model = model
        err = obj.get("error")
        if isinstance(err, dict) and err.get("message"):
            msg = str(err["message"])
            self.errors.append({"kind": classify_runtime_error(msg), "message": msg[:300], "at": iso_now()})

    def poll(self) -> list[dict]:
        """返回本轮新增的条目（已解析的 dict）。"""
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return []
        if size < self.offset:
            self.offset = 0
            self._buf = b""
        if size == self.offset:
            return []
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                data = f.read(min(size - self.offset, 1 << 20))
        except OSError:
            return []
        if not data:
            return []
        self.offset += len(data)
        self._buf += data
        end = self._buf.rfind(b"\n")
        if end == -1:
            return []  # 整行尚未写完（单行可超 1MB）：缓冲留到下次，offset 已前移不重复读
        chunk = self._buf[: end + 1]
        self._buf = self._buf[end + 1:]
        new: list[dict] = []
        for raw in chunk.split(b"\n"):
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw.decode("utf-8", errors="replace"))
            except Exception:
                continue
            if isinstance(obj, dict):
                self._handle(obj)
                new.append(obj)
        return new

    def summary(self) -> dict:
        try:
            size = os.path.getsize(self.path)
        except OSError:
            size = self.offset
        return {
            "path": self.path,
            "bytes": size,
            "lines": self.lines,
            "toolCalls": self.tool_calls,
            "lastFinishReason": self.last_finish,
            "errors": self.errors[-5:],
        }


class StderrTail:
    """按 offset 增量读 err 日志；按 \\n 切行，尾部不完整行保留；bytes 累计。"""

    def __init__(self, path: str):
        self.path = path
        self.offset = 0
        self.bytes = 0
        self.errors_by_type: dict[str, int] = {}
        self.last_error: str | None = None
        self._buf = b""

    def note(self, kind: str | None, line: str) -> None:
        if kind:
            self.errors_by_type[kind] = self.errors_by_type.get(kind, 0) + 1
            self.last_error = line

    def poll(self) -> list[str]:
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return []
        if size < self.offset:
            self.offset = 0
            self._buf = b""
        if size == self.offset:
            return []
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                data = f.read(min(size - self.offset, 1 << 20))
        except OSError:
            return []
        if not data:
            return []
        self.offset += len(data)
        self.bytes += len(data)
        self._buf += data
        lines = self._buf.split(b"\n")
        self._buf = lines.pop()  # 尾部不完整行保留
        out = []
        for raw in lines:
            s = raw.decode("utf-8", errors="replace").strip()
            if s:
                out.append(s)
        return out

    def summary(self) -> dict:
        return {"bytes": self.bytes, "errorsByType": dict(self.errors_by_type), "lastError": self.last_error}
