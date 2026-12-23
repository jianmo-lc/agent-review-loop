#!/usr/bin/env python3
"""Shared offline test harness for agent-review-loop scripts.

Never touches real agent CLIs, real ~/.zcode DBs, or any model backend.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from common import LoopError, load_state, now_ms, save_state, state_dir, state_dir_name  # noqa: E402
import loop_state  # noqa: E402

FAKE_LOCKER = (
    "import fcntl, sys, time\n"
    "f = open(sys.argv[1], 'a+')\n"
    "fcntl.flock(f, fcntl.LOCK_EX)\n"
    "sys.stderr.write('locked\\n'); sys.stderr.flush()\n"
    "time.sleep(10)\n"
)


def run(cmd, cwd=None, check=True):
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise AssertionError(f"cmd failed: {cmd}\nstdout={proc.stdout}\nstderr={proc.stderr}")
    return proc


def make_repo(path: str, name: str = "app.ts") -> str:
    os.makedirs(path)
    run(["git", "init", "-q"], cwd=path)
    run(["git", "config", "user.email", "test@example.com"], cwd=path)
    run(["git", "config", "user.name", "test"], cwd=path)
    with open(os.path.join(path, name), "w") as f:
        f.write("export const v = 1;\n")
    run(["git", "add", "."], cwd=path)
    run(["git", "commit", "-q", "-m", "base"], cwd=path)
    return path


def make_db(db_path: str):
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    con = sqlite3.connect(db_path)
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS session (
          id TEXT PRIMARY KEY, title TEXT, directory TEXT, path TEXT, owner_project_path TEXT,
          time_created INTEGER, time_updated INTEGER, time_deleted INTEGER, time_archived INTEGER,
          last_outcome TEXT
        );
        CREATE TABLE IF NOT EXISTS message (
          id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, time_updated INTEGER,
          data TEXT, sequence INTEGER
        );
        CREATE TABLE IF NOT EXISTS session_entry (
          id TEXT PRIMARY KEY, session_id TEXT, type TEXT, data TEXT, time_created INTEGER
        );
        CREATE TABLE IF NOT EXISTS session_runtime_presence (
          id TEXT PRIMARY KEY, session_id TEXT, owner_id TEXT, process_id INTEGER, time_created INTEGER
        );
        """
    )
    con.commit()
    con.close()


def add_session_entry(db_path: str, session_id: str, model_spec: str, ts_ms: int | None = None):
    """按真实 schema 写一条 runtime/model_selection（data 列是 JSON）。"""
    base, _, level = model_spec.partition("$")
    provider, _, model = base.partition("/")
    data = json.dumps(
        {"modelSelection": {"providerId": provider, "modelId": model, "options": {"reasoningLevel": level or None}}}
    )
    ts = ts_ms or now_ms()
    con = sqlite3.connect(db_path)
    con.execute(
        "INSERT OR REPLACE INTO session_entry VALUES (?,?,?,?,?)",
        (f"se-{session_id}-{ts}", session_id, "runtime/model_selection", data, ts),
    )
    con.commit()
    con.close()


def add_presence(db_path: str, session_id: str, owner_id: str, pid: int, ts_ms: int | None = None):
    ts = ts_ms or now_ms()
    con = sqlite3.connect(db_path)
    con.execute(
        "INSERT OR REPLACE INTO session_runtime_presence VALUES (?,?,?,?,?)",
        (f"pr-{session_id}-{owner_id}", session_id, owner_id, pid, ts),
    )
    con.commit()
    con.close()


def add_session(db_path: str, workspace: str, session_id: str, title: str, updated: int = 2):
    con = sqlite3.connect(db_path)
    con.execute(
        "INSERT OR REPLACE INTO session VALUES (?,?,?,?,?,?,?,?,?,?)",
        (session_id, title, workspace, workspace, workspace, 1, updated, None, None, "completed"),
    )
    con.commit()
    con.close()


def add_message(db_path: str, session_id: str, msg_id: str, marker: str, ts_ms: int):
    con = sqlite3.connect(db_path)
    data = json.dumps({"role": "user", "time": {"created": ts_ms}, "content": f"{marker}\nhello"})
    con.execute(
        "INSERT OR REPLACE INTO message VALUES (?,?,?,?,?,?)",
        (msg_id, session_id, ts_ms, ts_ms, data, 1),
    )
    con.commit()
    con.close()


def append_rollout(rollout_dir: str, session_id: str, request_id: str, marker: str | None, finish: str, text: str):
    os.makedirs(rollout_dir, exist_ok=True)
    path = os.path.join(rollout_dir, f"model-io-{session_id}.jsonl")
    entry = {
        "requestId": request_id,
        "sessionId": session_id,
        "completedAt": "2026-12-22T00:00:00Z",
        "request": {"messages": [{"role": "user", "content": (marker or "no-marker") + "\nplease work"}], "messageCount": 1},
        "response": {"finishReason": finish, "text": text, "responseId": "r-" + request_id},
    }
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return path


def next_review_round(repo: str, must: int = 1):
    """写一份下一轮审核报告、record-review 并 prepare-send，返回 prepare 结果。"""
    sd_name = state_dir_name(repo)
    rd = os.path.join(state_dir(repo), "reviews")
    os.makedirs(rd, exist_ok=True)
    st = load_state(repo)
    nxt = max([int(x.get("round") or 0) for x in st.get("rounds") or []] + [0]) + 1
    path = os.path.join(rd, f"round-{nxt}.md")
    with open(path, "w") as f:
        f.write(f"# Round {nxt}\n")
    loop_state.cmd_record_review(
        ns(repo=repo, round=nxt, must=must, should=0, nice=0, review_file=f"{sd_name}/reviews/round-{nxt}.md")
    )
    return loop_state.cmd_prepare_send(ns(repo=repo, kind="review", round=nxt))


TASK: str | None = None  # run() 里赋值；prepare-send --kind initial 需要任务文件


def do_init(init_ns):
    init_ns.task_file = TASK
    return loop_state.cmd_init(init_ns)


def ns(**kwargs):
    defaults = {
        "repo": None, "session": "new", "mode": "auto", "max_rounds": 8,
        "verify": [], "exclude": [], "include_current": False, "task_file": None,
        "round": None, "must": 0, "should": 0, "nice": 0, "review_file": None,
        "verdict": None, "kind": None, "force": False, "marker": None,
        "via": "manual", "sent_at_ms": None, "message_id": None, "time_created": None,
        "reason": "x", "next_action": None, "timeout_sec": None, "poll": 0.2,
        "attach": [], "wait": 0, "since_ms": None, "workspace": None, "all": False,
        "lock_grace_sec": 0.0, "require_no_desktop": False, "ignore_presence_pids": False,
        "fix": False, "lock_min_age_sec": 1.0, "no_auto_clean_locks": False,
        "allow_desktop_clean": False, "desktop_lock_min_age_sec": 15.0,
        "wait_lock_sec": 0.0, "force_cooldown": False,
        "model": None, "require_model": False, "baseline_verify": False, "no_archive": False,
        "only": None, "since": None, "executor": None, "verify_": False,
    }
    defaults.update(kwargs)
    return type("A", (), defaults)()


def expect_loop_error(fn) -> str:
    try:
        fn()
    except LoopError as exc:
        return str(exc)
    raise AssertionError("expected LoopError but call succeeded")


def set_env(**kw):
    for k, v in kw.items():
        os.environ[k] = v


def del_env(*keys):
    for k in keys:
        os.environ.pop(k, None)


def set_limits(repo: str, **kw):
    st = load_state(repo)
    st["limits"].update(kw)
    save_state(repo, st)
