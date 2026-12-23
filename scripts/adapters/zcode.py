#!/usr/bin/env python3
"""ZCode executor adapter for agent-review-loop.

Native ZCode CLI integration: zcode.cjs -p --json [--resume], rollout parsing, session DB,
~/.zcode lock preflight/cleanup, desktop/presence probes, model introspection and manual mode.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from adapters import LogMonitor, base_env  # noqa: E402
from common import (  # noqa: E402
    AUTH_ERROR_RE,
    HOST_SESSION_VARS,
    LoopError,
    StderrTail,
    _load_json_dict,
    classify_runtime_error,
    clear_stop_flag,
    extract_json_object,
    format_model_info,
    format_model_selection,
    global_lock_path,
    iso_now,
    load_state,
    matches_any,
    now_ms,
    pid_alive,
    save_state,
    state_dir,
    state_path,
    truncate_text,
    zcode_db_path,
    zcode_home,
    zcode_rollout_dir,
)

PROBE_PROMPT = "请在当前目录新建文件 probe.txt，内容写 ok；然后只回复：完成"
# 进程扫描不可用时的兜底阈值：rollout 近期有写入就视为「有在飞回合」
BUSY_ROLLOUT_RECENT_SEC = 120.0
# 剔除「上一轮自己刚结束」写入的宽限：mtime 落在上一轮完成时间 + 宽限内视为自己的产物
BUSY_OWN_WRITE_GRACE_MS = 60_000
# 看门狗 stall 提示里的主语
STALL_SUBJECT = "rollout "

EXECUTOR = "zcode"
LABEL = "ZCode"
CAPABILITIES = {
    "session": True,
    "rollout": True,
    "lockPreflight": True,
    "presence": True,
    "manual": True,
    "globalLock": True,
    "errorClassification": True,
    "modelActual": True,
}


def _lock_content(f) -> str:
    try:
        f.seek(0)
        return f.read().strip()
    except OSError:
        return ""


@contextlib.contextmanager
def global_lock(repo: str, marker: str, wait_sec: float = 0.0, poll_sec: float = 0.5):
    """跨仓库全局排队锁（D9）：ZCode CLI 的 ~/.zcode 文件锁是全局串行的，多项目并行会撞 8s 锁超时。

    wait_sec<=0：拿不到立刻抛 global_lock_busy；wait_sec>0：轮询排队直到拿到或超时（global_lock_timeout）。
    锁内容只写本回合 {pid, repo, marker, startedAt}，释放时清空，方便其他项目看到谁在跑。
    """
    if fcntl is None:
        raise LoopError("当前平台不支持 fcntl 文件锁，无法保证全局排队")
    path = global_lock_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    f = open(path, "a+")
    acquired = False
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError:
            holder = _lock_content(f)
            if wait_sec <= 0:
                raise LoopError(
                    "global_lock_busy: 另一个项目的 ZCode 回合正在运行"
                    + (f"（{holder}）" if holder else "")
                    + "；ZCode CLI 的 ~/.zcode 锁是全局的，不能并发。稍后重试，或加 --wait-lock-sec <秒> 排队等待"
                )
            print(
                time.strftime("%H:%M:%S"),
                f"global lock busy; waiting up to {wait_sec:g}s ..."
                + (f" holder={holder}" if holder else ""),
                flush=True,
            )
            deadline = time.time() + wait_sec
            last_note = time.time()
            while True:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError:
                    now = time.time()
                    if now >= deadline:
                        holder = _lock_content(f)
                        raise LoopError(
                            f"global_lock_timeout: 等待全局 ZCode 锁超过 {wait_sec:g}s 仍未获得"
                            + (f"（当前持有者：{holder}）" if holder else "")
                            + "；pendingSend 尚未发送，稍后重新运行 run-round 即可（无需重新 prepare-send）"
                        )
                    if now - last_note >= 15.0:
                        print(
                            time.strftime("%H:%M:%S"),
                            f"still waiting for global ZCode lock ({int(now - (deadline - wait_sec))}s/{wait_sec:g}s) ...",
                            flush=True,
                        )
                        last_note = now
                    time.sleep(min(poll_sec, max(0.05, deadline - now)))
        f.seek(0)
        f.truncate()
        f.write(
            json.dumps(
                {"pid": os.getpid(), "repo": repo, "marker": marker, "startedAt": iso_now()},
                ensure_ascii=False,
            )
            + "\n"
        )
        f.flush()
        yield
    finally:
        try:
            if acquired:
                f.seek(0)
                f.truncate()
                f.flush()
                fcntl.flock(f, fcntl.LOCK_UN)
        except OSError:
            pass
        f.close()


def global_lock_info() -> dict:
    """doctor 用：全局排队锁当前是否被占用、持有者是谁。"""
    info: dict = {"path": global_lock_path(), "held": False, "holder": None}
    if fcntl is None or not os.path.exists(info["path"]):
        return info
    try:
        f = open(info["path"], "a+")
    except OSError:
        return info
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            info["held"] = True
            info["holder"] = _lock_content(f) or "locked"
            return info
        fcntl.flock(f, fcntl.LOCK_UN)
        return info
    finally:
        f.close()



def lock_preflight(repo: str, cli_path: str, args: argparse.Namespace) -> tuple[bool, str, dict]:
    """mark_sent 前的锁 preflight（D1/D2）：只对「空且命中启动锁 glob」的锁目录阻断。

    非空锁目录=其他进程持有的活锁，只报告不阻断；0 字节文件自动不阻断。
    桌面端进程默认只记入 info；--require-no-desktop 时运行中即阻断。
    受控自清理：默认对满足安全闸门的残留空锁自动 rmdir（--no-auto-clean-locks 关闭）。
    """
    info: dict = {}
    provider = provider_config_for(cli_path)
    extra = [os.path.dirname(provider)] if provider else []

    def _scan() -> list[dict]:
        return [l for l in scan_zcode_locks(extra) if l.get("blocking")]

    blocking = _scan()
    if blocking and args.lock_grace_sec > 0 and all(
        (l.get("ageSec") or 0) < args.lock_grace_sec for l in blocking
    ):
        time.sleep(args.lock_grace_sec)
        blocking = _scan()
    allow_desktop_clean = bool(getattr(args, "allow_desktop_clean", False))
    desktop_min_age = float(getattr(args, "desktop_lock_min_age_sec", 15.0) or 0.0)
    min_age = float(getattr(args, "lock_min_age_sec", 1.0) or 0.0)
    if blocking and not getattr(args, "no_auto_clean_locks", False):
        clean = clean_stale_zcode_locks(
            extra,
            min_age_sec=min_age,
            allow_desktop=allow_desktop_clean,
            desktop_min_age_sec=desktop_min_age,
        )
        info["autoClean"] = clean
        if clean.get("cleaned"):
            info["cleanedLocks"] = clean["cleaned"]
            blocking = _scan()
        # 桌面端运行 + --allow-desktop-clean：刚生成的空锁（< desktop_min_age）等到年龄阈值后再清一次
        skipped = clean.get("skipped") or []
        if (
            blocking
            and allow_desktop_clean
            and clean.get("attempted")
            and skipped
            and all(str(s.get("reason", "")).startswith("too_young:") for s in skipped)
        ):
            youngest = min((l.get("ageSec") or 0.0) for l in blocking)
            target_age = max(min_age, desktop_min_age)
            wait = min(max(0.0, target_age - youngest), max(0.0, target_age))
            if wait > 0:
                print(
                    time.strftime("%H:%M:%S"),
                    f"waiting {wait:.1f}s for fresh stale locks to age before cleanup ...",
                    flush=True,
                )
                time.sleep(wait + 0.2)
                clean2 = clean_stale_zcode_locks(
                    extra,
                    min_age_sec=min_age,
                    allow_desktop=allow_desktop_clean,
                    desktop_min_age_sec=desktop_min_age,
                )
                info["autoCleanWait"] = {"waitedSec": round(wait + 0.2, 1), "clean": clean2}
                if clean2.get("cleaned"):
                    info["cleanedLocks"] = (info.get("cleanedLocks") or []) + clean2["cleaned"]
                    blocking = _scan()
    info["locksBlocking"] = [l["path"] for l in blocking]
    if blocking:
        lines = []
        for l in blocking:
            lines.append(
                f"- {l['path']}（空锁目录，残留 {int(l.get('ageSec') or 0)}s）→ `rmdir '{l['path']}'`"
            )
        detail = (
            "检测到残留 ZCode 启动锁（CLI 可能卡 Timed out ... lock）；"
            "退出 ZCode 桌面端后执行清理：\n" + "\n".join(lines)
        )
        ac = info.get("autoClean")
        if ac:
            if ac.get("reason"):
                detail += f"\n自动清理未执行：{AUTO_CLEAN_REASONS.get(ac['reason'], ac['reason'])}"
                if ac.get("reason") == "desktop_running":
                    detail += "（桌面端在跑时若确认安全，可加 --allow-desktop-clean 允许清理陈旧空锁后继续）"
            elif ac.get("skipped"):
                detail += "\n自动清理跳过：" + "；".join(
                    f"{os.path.basename(s.get('path', ''))}({s.get('reason')})" for s in ac["skipped"][:5]
                )
            elif ac.get("cleaned"):
                detail += f"\n已自动清理 {len(ac['cleaned'])} 个，但仍有残留锁"
        return False, detail, info
    desktop = desktop_zcode_processes()
    info["desktop"] = desktop
    if args.require_no_desktop and desktop.get("running"):
        detail = (
            f"ZCode 桌面端正在运行（pid: {', '.join(map(str, desktop.get('pids') or []))}）；"
            "--require-no-desktop 要求退出 ZCode 桌面端后执行"
        )
        return False, detail, info
    return True, "", info



# ===========================================================================
# ZCode-specific helpers (moved from zcode_common.py)
# ===========================================================================

def zcode_db_path() -> str:
    return os.environ.get("ZCODE_DB_PATH", os.path.join(zcode_home(), "cli", "db", "db.sqlite"))


def zcode_rollout_dir() -> str:
    return os.environ.get("ZCODE_ROLLOUT_DIR", os.path.join(zcode_home(), "cli", "rollout"))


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


# ===========================================================================
# Adapter interface (consumed by driver.py / loop_state.py)
# ===========================================================================

SESSION_ID_RE = re.compile(r"^sess_[A-Za-z0-9-]+$")


def resolve_binary() -> str:
    return resolve_cli_path()


def binary_version(cli_path: str) -> str | None:
    return cli_version(cli_path)


def build_env(cli_path: str) -> dict:
    return build_cli_env(cli_path)


def build_command(*, cli, repo, prompt_arg, prompt_meta=None, sid=None, mode="yolo", marker=None, attach_paths=None, state=None, out_log=None, err_log=None):
    """argv for one headless zcode turn; --disallowed-tools Skill prevents ZCode from loading this skill."""
    cmd = cli_base_cmd(cli) + [
        "-p", prompt_arg, "--cwd", repo, "--json", "--mode", mode,
        "--disallowed-tools", "Skill",
    ]
    if sid:
        cmd += ["--resume", sid]
    for abs_att in attach_paths or []:
        cmd += ["--attach", abs_att]
    return cmd


def parse_output(*, out_text, err_text, returncode, marker=None, sid=None, monitor=None):
    """Normalize zcode.cjs --json stdout/stderr into the driver result dict."""
    data = extract_json_object(out_text)
    response = str(data.get("response") or "").strip()
    returned_sid = data.get("sessionId")
    # err 日志只有 stderr 正文（头部在 .meta），可直接用于鉴权/错误关键词匹配
    tail = (out_text.strip() + "\n" + err_text.strip())[-500:]
    if returncode != 0 or not response:
        m = LOCK_TIMEOUT_RE.search(tail)
        if m:
            return {
                "ok": False,
                "response": "",
                "session_id": returned_sid,
                "error_kind": "lock_timeout",
                "error_detail": (
                    "ZCode CLI 启动被 ~/.zcode 文件锁超时卡住（常见于另一个 ZCode 回合/项目正在运行，"
                    "或桌面端刷新残留的 *.lock 目录）：" + m.group(0)
                ),
            }
        if AUTH_ERROR_RE.search(tail):
            return {
                "ok": False,
                "response": "",
                "session_id": returned_sid,
                "error_kind": "login_required",
                "error_detail": "ZCode 未登录或鉴权失败：" + tail[-300:],
            }
        # 退出后补分类（D6）：快速失败场景优先 rollout 结构化 error，再兜 stderr 关键词
        rollout_errors = getattr(monitor, "rollout_errors", None) or []
        rt = (rollout_errors[-1].get("kind") if rollout_errors else None) or classify_runtime_error(
            err_text[-4000:]
        )
        if rt in ("quota_exceeded", "rate_limited", "login_required"):
            src = "rollout error" if (rollout_errors and rollout_errors[-1].get("kind") == rt) else "stderr"
            msg = (
                (rollout_errors[-1].get("message") if rollout_errors else None)
                or getattr(monitor, "last_error", None)
                or tail[-300:]
            )
            return {
                "ok": False,
                "response": "",
                "session_id": returned_sid,
                "error_kind": rt,
                "error_detail": f"CLI 退出（code={returncode}）前报 {rt}（{src}）：{msg}",
            }
        res = "cli_failed" if returncode != 0 else "bad_json"
        return {
            "ok": False,
            "response": "",
            "session_id": returned_sid,
            "error_kind": res,
            "error_detail": tail[-400:] or "CLI 无有效输出",
        }
    return {"ok": True, "response": response, "session_id": returned_sid}


def session_id_valid(sid) -> bool:
    return isinstance(sid, str) and bool(SESSION_ID_RE.match(sid))


def bind_session(fresh: dict, sid: str, repo: str) -> None:
    sess = fresh.setdefault("session", {})
    sess["id"] = sid
    sess["directory"] = repo
    sess["ownedByLoop"] = True
    sess["rolloutPath"] = rollout_path_for(sid)


def find_session_by_marker(marker: str, since_ms: int) -> str | None:
    con = _connect_ro()
    try:
        row = con.execute(
            """
            SELECT session_id FROM message
            WHERE instr(data, ?) > 0 AND time_created >= ?
            ORDER BY time_created DESC LIMIT 1
            """,
            (marker, int(since_ms) - 60_000),
        ).fetchone()
    finally:
        con.close()
    return row["session_id"] if row else None


def latest_marker_entry(rollout: str, marker: str) -> dict | None:
    return find_latest_marker_entry(rollout, marker)


def manual_next_step(state: dict, marker: str | None) -> str:
    session = state.get("session") or {}
    target = session.get("title") or session.get("id") or "(未知会话)"
    return (
        f"请用户确认目标会话「{target}」后手动粘贴发送；发送后运行 "
        "zcode_session.py delivered --session <sid> --marker <marker> --wait 10 确认送达，"
        "再 loop_state.py mark-sent --via manual 与 mark-delivered，最后后台运行 driver.py wait-round"
    )


class ZcodeMonitor:
    """Watchdog monitor for zcode: rollout jsonl + stderr log."""

    def __init__(self, *, marker: str, rollout: str | None, started: float, err_log: str):
        self.marker = marker
        self.rollout = rollout
        self.started = started
        self.rollout_tail = RolloutTail(rollout) if rollout else None
        self.stderr_tail = StderrTail(err_log)
        self.model: str | None = None
        self.rollout_errors: list[dict] = []
        self.errors: list[dict] = []
        self.last_error: str | None = None
        self._buf_err: dict[str, int] = {}

    def _note(self, kind: str, msg: str) -> None:
        self.errors.append({"kind": kind, "message": msg[:300], "at": iso_now()})
        self.last_error = msg[:300]
        self.stderr_tail.note(kind, msg[:300])

    def poll(self) -> list[dict]:
        events: list[dict] = []
        if self.rollout_tail is None:
            found = find_newest_rollout_with_marker(zcode_rollout_dir(), self.marker, self.started - 2)
            if found:
                self.rollout = found
                self.rollout_tail = RolloutTail(found)
        if self.rollout_tail is not None:
            for entry in self.rollout_tail.poll():
                err_obj = entry.get("error")
                msg = err_obj.get("message") if isinstance(err_obj, dict) else None
                if not msg:
                    continue
                msg_s = str(msg)[:300]
                rt = classify_runtime_error(msg_s)
                self.rollout_errors.append({"kind": rt, "message": msg_s, "at": iso_now()})
                if rt:
                    self._note(rt, msg_s)
                    events.append({"kind": rt, "message": msg_s, "source": "rollout"})
            if self.rollout_tail.model:
                self.model = self.rollout_tail.model
        for line in self.stderr_tail.poll():
            rt = classify_runtime_error(line)
            if not rt:
                continue
            self._note(rt, line[:300])
            events.append({"kind": rt, "message": line[:300], "source": "stderr"})
        return events

    def mtime(self) -> float:
        return rollout_mtime(self.rollout) if self.rollout else 0.0

    def summary(self) -> dict:
        return self.rollout_tail.summary() if self.rollout_tail is not None else {"path": None, "bytes": 0, "lines": 0}

    def stderr_summary(self) -> dict:
        return self.stderr_tail.summary()


def make_monitor(*, repo, marker, sid, out_log, err_log, started, cli=None, state=None, session=None):
    session = session or {}
    rollout = session.get("rolloutPath") if sid else None
    return ZcodeMonitor(marker=marker, rollout=rollout, started=started, err_log=err_log)


def post_round_clean(cli: str, args, pf_info: dict) -> None:
    provider = provider_config_for(cli)
    extra = [os.path.dirname(provider)] if provider else []
    pf_info["postClean"] = clean_stale_zcode_locks(
        extra,
        min_age_sec=0.0,
        allow_desktop=bool(getattr(args, "allow_desktop_clean", False)),
        desktop_min_age_sec=float(getattr(args, "desktop_lock_min_age_sec", 15.0) or 0.0),
    )


def doctor_details(repo: str, cli: str, args, out: dict) -> bool:
    """Fill zcode-specific doctor fields; returns out["ok"]."""
    out.setdefault("warnings", [])
    out["providerConfig"] = provider_config_for(cli)
    if not out["providerConfig"]:
        out["warnings"].append("未找到 zcode-builtin.json：独立安装的 CLI 通常自带配置可忽略；应用内置 CLI 必需")
    # 仅脚本型 CLI（.cjs/.js/.mjs）需要 node；原生/包装二进制不要求
    need_node = cli.endswith((".cjs", ".js", ".mjs"))
    node = shutil.which("node") if need_node else None
    out["nodePath"] = node
    if need_node and not node:
        out["reason"] = "node 不在 PATH：zcode.cjs 需要 node 才能运行（先安装 Node.js）"
        return False
    ver = cli_version(cli)
    out["cliVersion"] = ver
    if not ver:
        out["reason"] = "`zcode --version` 运行失败：CLI（或 node）环境异常"
        return False
    out["dbPath"] = zcode_db_path()
    out["dbExists"] = os.path.isfile(out["dbPath"])
    try:
        cli_process_lines()
        out["processScanOk"] = True
    except LoopError as exc:
        out["processScanOk"] = False
        out["warnings"].append(
            f"{exc}；--session new 首轮不受影响，attach/resume 轮回退为 rollout 活跃度判断"
            f"（{int(BUSY_ROLLOUT_RECENT_SEC)}s 内有写入视为在飞），recover 在 rollout 静默时按中断处理"
        )
    if not out["dbExists"]:
        out["warnings"].append("ZCode DB 不存在：attach 模式、manual 模式与 recover 不可用（--session new 不受影响）")
    extra_dirs = [os.path.dirname(out["providerConfig"])] if out["providerConfig"] else []
    desktop = desktop_zcode_processes()
    out["desktopRunning"] = desktop
    out["pgrepOk"] = bool(desktop.get("ok"))
    out["cleanedLocks"] = []
    if getattr(args, "fix", False):
        cleaned = clean_stale_zcode_locks(
            extra_dirs,
            min_age_sec=float(getattr(args, "lock_min_age_sec", 1.0) or 0.0),
            allow_desktop=bool(getattr(args, "allow_desktop_clean", False)),
            desktop_min_age_sec=float(getattr(args, "desktop_lock_min_age_sec", 15.0) or 0.0),
        )
        out["autoClean"] = cleaned
        out["cleanedLocks"] = cleaned.get("cleaned") or []
        if out["cleanedLocks"]:
            out["warnings"].append(f"已自动清理 {len(out['cleanedLocks'])} 个残留空锁目录")
    locks = scan_zcode_locks(extra_dirs)
    out["staleLocks"] = locks
    blocking = [l for l in locks if l.get("blocking")]
    out["locksBlocking"] = bool(blocking)
    if blocking:
        shown = "；".join(l["path"] for l in blocking[:3])
        out["warnings"].append(
            f"发现 {len(blocking)} 个阻断性残留锁（空目录，CLI 启动会卡 Timed out ... lock）：{shown}；"
            "退出 ZCode 桌面端后执行清理"
        )
        for l in blocking[:5]:
            out["warnings"].append(f"`rmdir '{l['path']}'`（空锁目录；退出 ZCode 桌面端后执行）")
        if not getattr(args, "fix", False):
            out["warnings"].append(
                "可运行 `driver.py doctor --fix` 受控自动清理（需桌面端未运行且无存活 zcode 进程）"
            )
    live = [l for l in locks if l.get("live")]
    if live:
        out["warnings"].append(
            f"发现 {len(live)} 个活跃锁（非空目录=其他进程持有，只报告不处理）："
            + "；".join(l["path"] for l in live[:3])
        )
    if desktop.get("running"):
        out["warnings"].append(
            f"ZCode 桌面端正在运行（pid: {', '.join(map(str, desktop.get('pids') or []))}）；"
            "与 CLI 回合并发可能抢 ~/.zcode 锁，运行回合期间建议退出桌面端"
        )
    gl = global_lock_info()
    out["globalLock"] = gl
    if gl.get("held"):
        out["warnings"].append(
            f"另一个项目的 ZCode 回合正在运行（全局锁持有者：{gl.get('holder')}）；"
            "ZCode CLI 的 ~/.zcode 锁全局串行，多项目并行请给 run-round 加 --wait-lock-sec 排队"
        )
    out["ok"] = True
    return True

