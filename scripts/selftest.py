#!/usr/bin/env python3
"""Offline self-test for the headless zcode-review-loop scripts.

Uses a configurable fake CLI (ZCODE_CLI_PATH -> fake_zcode_cli.py) plus synthetic
DBs/rollouts to cover: first-round session creation/write-back, --resume assertion,
auth/exit/bad-json/session-mismatch/head-changed/timeout/stalled failures, the
single-flight lock, recover (done/interrupted/session_unknown/still-running), the
manual path (manual-copy, delivered, mark-sent/mark-delivered, wait-round
done/stalled/timeout), init guards, and prepare-send/record-review happy path.
Never touches real ZCode, the real ~/.zcode DB, or any model backend.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

from zcode_common import (  # noqa: E402
    LoopError,
    find_latest_marker_entry,
    iso_now,
    list_sessions,
    load_state,
    now_ms,
    pgid_alive,
    read_pid_file,
    save_state,
    stop_flag_path,
    write_pid_file,
)
import zcode_common  # noqa: E402
import loop_state  # noqa: E402
import zcode_cli  # noqa: E402
import zcode_session  # noqa: E402

FAKE_CLI = r'''#!/usr/bin/env python3
import argparse, json, os, subprocess, sys, time

if "--version" in sys.argv:
    print("fake-1.0")
    sys.exit(0)

ap = argparse.ArgumentParser()
ap.add_argument("-p", "--prompt", default="")
ap.add_argument("--cwd", default=".")
ap.add_argument("--json", action="store_true")
ap.add_argument("--mode", default=None)
ap.add_argument("--resume", default=None)
ap.add_argument("--attach", action="append", default=[])
args, _unknown = ap.parse_known_args()

if os.environ.get("ZCODE_FAKE_PROMPT_OUT"):
    with open(os.environ["ZCODE_FAKE_PROMPT_OUT"], "w", encoding="utf-8") as f:
        f.write(args.prompt)

mode = os.environ.get("ZCODE_FAKE_CLI_MODE", "ok")
expect_resume = os.environ.get("ZCODE_FAKE_EXPECT_RESUME")
marker = args.prompt.splitlines()[0] if args.prompt else ""

def emit(session_id, response):
    # 模拟真实 --json 输出：pretty-print 嵌套对象（含 usage/projection）
    print(json.dumps({
        "sessionId": session_id,
        "traceId": "tr-1",
        "turnId": "turn-1",
        "response": response,
        "usage": {"source": "provider", "modelRequestCount": 1, "inputTokens": 10, "outputTokens": 2, "totalTokens": 12},
        "eventCount": 3,
        "projection": {"status": "idle", "turnCount": 1, "totalTokenCount": 12, "contextUsed": 12, "contextWindow": 200000},
    }, ensure_ascii=False, indent=2))

if mode in ("auth_error", "session_not_found", "exit_fail", "lock_timeout"):
    msg = {
        "auth_error": "Error: Not logged in. Please run `zcode login`.",
        "session_not_found": f"Error: Session not found: {expect_resume or args.resume}",
        "exit_fail": "boom: subprocess failed",
        "lock_timeout": "Error: Timed out after 8007ms waiting for the ZCode file lock: /tmp/z/marketplace.json.lock",
    }[mode]
    print(msg, file=sys.stderr)
    sys.exit(7 if mode == "exit_fail" else 1)

if mode == "mismatch":
    emit("sess_other-99", "done")
    sys.exit(0)

if mode == "no_session_id":
    emit(None, "done")
    sys.exit(0)

if mode == "bad_json":
    print("not-json {{{")
    sys.exit(0)

if mode == "quota_stderr":
    sys.stderr.write("Error: request failed: 预扣费额度失败 (insufficient_user_quota)，剩余额度不足\n")
    sys.stderr.flush()
    if os.environ.get("ZCODE_FAKE_PIDFILE"):
        with open(os.environ["ZCODE_FAKE_PIDFILE"], "w") as f:
            f.write(str(os.getpid()))
    time.sleep(600)

if mode == "quota_exit":
    sys.stderr.write("Error: 预扣费额度失败：insufficient_user_quota\n")
    sys.stderr.flush()
    sys.exit(1)

if mode == "quota_rollout":
    rollout = os.environ.get("ZCODE_FAKE_ROLLOUT")
    os.makedirs(os.path.dirname(rollout), exist_ok=True)
    entry = {
        "requestId": "req-quota", "sessionId": args.resume or "sess_fake-new-1",
        "completedAt": "now",
        "request": {"messages": [{"role": "user", "content": marker + "\nwork"}], "messageCount": 1},
        "response": {"finishReason": "error", "text": ""},
        "error": {"message": "预扣费额度失败：insufficient_user_quota"},
    }
    with open(rollout, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    if os.environ.get("ZCODE_FAKE_PIDFILE"):
        with open(os.environ["ZCODE_FAKE_PIDFILE"], "w") as f:
            f.write(str(os.getpid()))
    time.sleep(600)

if mode in ("rate_limit_1", "rate_limit_3"):
    n = 3 if mode == "rate_limit_3" else 1
    if n == 3 and os.environ.get("ZCODE_FAKE_PIDFILE"):
        with open(os.environ["ZCODE_FAKE_PIDFILE"], "w") as f:
            f.write(str(os.getpid()))
    for i in range(n):
        sys.stderr.write(f"Error: 429 too many requests, rate limit backoff ({i + 1})\n")
        sys.stderr.flush()
        time.sleep(0.6)
    if n == 3:
        time.sleep(600)

if mode == "quota_rollout_exit":
    # 额度错误只写 rollout 结构化 error（stderr 为空）后立刻退出：验证退出后分类的 rollout 路径
    rollout = os.environ.get("ZCODE_FAKE_ROLLOUT")
    os.makedirs(os.path.dirname(rollout), exist_ok=True)
    base_sid = args.resume or "sess_fake-new-1"
    with open(rollout, "a", encoding="utf-8") as f:
        f.write(json.dumps({
            "type": "model_io", "requestId": "req-qe1", "sessionId": base_sid,
            "request": {"messages": [{"role": "user", "content": marker + "\nwork"}], "messageCount": 1},
            "response": {"finishReason": "tool-calls", "text": ""},
        }, ensure_ascii=False) + "\n")
    time.sleep(0.8)
    with open(rollout, "a", encoding="utf-8") as f:
        f.write(json.dumps({
            "type": "model_io", "requestId": "req-qe2", "sessionId": base_sid,
            "request": {"messages": [{"role": "user", "content": marker + "\nwork"}], "messageCount": 1},
            "response": {"finishReason": "error", "text": ""},
            "error": {"message": "预扣费额度失败：insufficient_user_quota"},
        }, ensure_ascii=False) + "\n")
    sys.exit(1)

if mode == "auth_runtime":
    sys.stderr.write("Error: 401 unauthorized: invalid api key\n")
    sys.stderr.flush()
    if os.environ.get("ZCODE_FAKE_PIDFILE"):
        with open(os.environ["ZCODE_FAKE_PIDFILE"], "w") as f:
            f.write(str(os.getpid()))
    time.sleep(600)

if mode == "long_sleep":
    if os.environ.get("ZCODE_FAKE_PIDFILE"):
        with open(os.environ["ZCODE_FAKE_PIDFILE"], "w") as f:
            f.write(str(os.getpid()))
    time.sleep(600)

if mode in ("sleep_then_ok", "write_files"):
    rollout = os.environ.get("ZCODE_FAKE_ROLLOUT")
    if rollout:
        os.makedirs(os.path.dirname(rollout), exist_ok=True)
        base_sid = args.resume or "sess_fake-new-1"
        ms = {"providerId": "prov-a", "modelId": "model-a", "options": {"reasoningLevel": "max"}}
        with open(rollout, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "type": "model_io", "requestId": "req-t1", "sessionId": base_sid, "completedAt": "now",
                "model": ms,
                "request": {"messages": [{"role": "user", "content": marker + "\nwork"}], "messageCount": 1},
                "response": {"finishReason": "tool-calls", "text": "", "toolCalls": [{"name": "write"}]},
            }, ensure_ascii=False) + "\n")
            time.sleep(0.3)
            f.write(json.dumps({
                "type": "model_io", "requestId": "req-t2", "sessionId": base_sid, "completedAt": "now",
                "model": ms,
                "request": {"messages": [{"role": "user", "content": marker + "\nwork"}], "messageCount": 1},
                "response": {"finishReason": "stop", "text": "done"},
            }, ensure_ascii=False) + "\n")
    if mode == "write_files":
        with open(os.path.join(args.cwd, "fake-new.txt"), "w") as f:
            f.write("new file\n")
        with open(os.path.join(args.cwd, "app.ts"), "a") as f:
            f.write("\n// touched by fake\n")
        if os.environ.get("ZCODE_FAKE_STALL"):
            if os.environ.get("ZCODE_FAKE_PIDFILE"):
                with open(os.environ["ZCODE_FAKE_PIDFILE"], "w") as f:
                    f.write(str(os.getpid()))
            time.sleep(600)
    time.sleep(float(os.environ.get("ZCODE_FAKE_SLEEP_SEC", "3")))

if mode == "make_locks":
    zh = os.environ.get("ZCODE_HOME")
    if zh:
        for rel in ("agents/codereview.md.lock", "v2/credentials.json.keyring.lock"):
            os.makedirs(os.path.join(zh, rel), exist_ok=True)

if mode == "hang":
    rollout = os.environ.get("ZCODE_FAKE_ROLLOUT")
    if rollout:
        os.makedirs(os.path.dirname(rollout), exist_ok=True)
        entry = {
            "requestId": "req-hang", "sessionId": args.resume or "sess_fake-new-1",
            "completedAt": "now",
            "request": {"messages": [{"role": "user", "content": marker + "\nwork"}], "messageCount": 1},
            "response": {"finishReason": "tool-calls", "text": "working"},
        }
        with open(rollout, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    if os.environ.get("ZCODE_FAKE_PIDFILE"):
        with open(os.environ["ZCODE_FAKE_PIDFILE"], "w") as f:
            f.write(str(os.getpid()))
    time.sleep(600)

if mode == "commit":
    with open(os.path.join(args.cwd, "committed-by-fake.txt"), "w") as f:
        f.write("committed by fake zcode\n")
    for cmd in (["add", "-A"], ["commit", "-qm", "fake commit by zcode"]):
        subprocess.run(
            ["git", "-c", "user.email=fake@x", "-c", "user.name=fake"] + cmd,
            cwd=args.cwd, capture_output=True,
        )

if expect_resume is not None and args.resume != expect_resume:
    print(f"Error: Session not found: {args.resume} (expected resume={expect_resume})", file=sys.stderr)
    sys.exit(1)

with open(os.path.join(args.cwd, "fake-done.txt"), "w") as f:
    f.write("work done\n")
sid = args.resume or os.environ.get("ZCODE_FAKE_NEW_SESSION_ID") or "sess_fake-new-1"
emit(sid, "实现完成\n测试通过")
'''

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
    rd = os.path.join(repo, ".zcode-review-loop", "reviews")
    os.makedirs(rd, exist_ok=True)
    st = load_state(repo)
    nxt = max([int(x.get("round") or 0) for x in st.get("rounds") or []] + [0]) + 1
    path = os.path.join(rd, f"round-{nxt}.md")
    with open(path, "w") as f:
        f.write(f"# Round {nxt}\n")
    loop_state.cmd_record_review(
        ns(repo=repo, round=nxt, must=must, should=0, nice=0, review_file=f".zcode-review-loop/reviews/round-{nxt}.md")
    )
    return loop_state.cmd_prepare_send(ns(repo=repo, kind="review", round=nxt))


TASK: str | None = None  # main() 里赋值；prepare-send --kind initial 需要任务文件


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
        "only": None, "since": None,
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


def main() -> int:
    checks = []

    def check(name, cond):
        if not cond:
            raise AssertionError(f"check failed: {name}")
        checks.append(name)

    with tempfile.TemporaryDirectory(prefix="zcl-selftest-") as root:
        fake_cli = os.path.join(root, "fake_zcode_cli.py")
        with open(fake_cli, "w") as f:
            f.write(FAKE_CLI)
        os.chmod(fake_cli, 0o755)

        db_path = os.path.join(root, "zcode", "cli", "db", "db.sqlite")
        rollout_dir = os.path.join(root, "zcode", "cli", "rollout")
        make_db(db_path)
        global TASK
        TASK = os.path.join(root, "plan.md")
        with open(TASK, "w") as f:
            f.write("# Task\nImplement feature X\n")
        set_env(
            ZCODE_CLI_PATH=fake_cli,
            ZCODE_DB_PATH=db_path,
            ZCODE_ROLLOUT_DIR=rollout_dir,
        )
        del_env("ZCODE_FAKE_EXPECT_RESUME", "ZCODE_FAKE_CLI_MODE")
        set_env(ZCODE_FAKE_CLI_MODE="ok")
        del_env("ZCODE_FAKE_ROLLOUT", "ZCODE_FAKE_PIDFILE", "ZCODE_FAKE_NEW_SESSION_ID")

        # 锁扫描/doctor 全程指向 fake home：selftest 不读真实 ~/.zcode
        fake_home = os.path.join(root, "zhome")
        os.makedirs(os.path.join(fake_home, "v2", "bots-runtime-locks", "weixin-polling"), exist_ok=True)
        set_env(ZCODE_HOME=fake_home)
        # 全局排队锁指向临时文件：selftest 不碰真实 ~/.zcode-review-loop/global.lock
        global_lock = os.path.join(root, "global.lock")
        set_env(ZCODE_LOOP_GLOBAL_LOCK=global_lock)
        del_env("ZCODE_LOOP_MAX_PROMPT_BYTES", "ZCODE_LOOP_FAILURE_COOLDOWN_SEC", "ZCODE_FAKE_PROMPT_OUT")
        # 桌面进程探测 stub：selftest 不依赖宿主是否真的跑着 ZCode 桌面端（pgrep 专项用例临时还原）
        orig_desktop = zcode_common.desktop_zcode_processes

        def desktop_stub():
            return {"ok": True, "running": False, "pids": []}

        zcode_common.desktop_zcode_processes = desktop_stub
        zcode_cli.desktop_zcode_processes = desktop_stub

        # 全程 mock 进程扫描：selftest 必须在 ps 不可用的受限宿主里也能跑；
        # 只有进程扫描专项用例才临时注入其他行为
        zcode_cli.cli_process_lines = lambda: []
        zcode_common.cli_process_lines = lambda: []
        # 锁自清理的额外闸门默认 stub 为「无存活 CLI 进程 / 无活跃会话」，专项用例再临时覆盖
        orig_cli_procs = zcode_common.zcode_cli_processes
        orig_live_presence = zcode_common.live_presence_pids
        orig_headless = zcode_common.headless_zcode_processes
        headless_stub = lambda: {"ok": True, "running": False, "pids": []}
        cli_procs_stub = lambda: {"ok": True, "running": False, "pids": [], "patterns": []}
        zcode_common.zcode_cli_processes = cli_procs_stub
        zcode_common.live_presence_pids = lambda: []
        zcode_common.headless_zcode_processes = headless_stub

        # ============ 解析器：头部噪声 + pretty 嵌套 JSON（真实 --json 形态） ============
        fixture = (
            "# run-round initial r0 marker=[zcode-loop:x:init:r0:y]\n# cmd: node zcode.cjs -p '...' --cwd /repo --json\n\n"
            + json.dumps(
                {
                    "sessionId": "sess_fixture-1",
                    "response": "ok",
                    "usage": {"source": "provider", "inputTokens": 1, "totalTokens": 2},
                    "projection": {"status": "idle", "turnCount": 1, "contextUsed": 2, "contextWindow": 200000},
                },
                indent=2,
            )
            + "\n"
        )
        parsed = zcode_common.extract_json_object(fixture)
        check(
            "parser returns top-level object from noisy pretty json",
            parsed.get("response") == "ok" and parsed.get("sessionId") == "sess_fixture-1",
        )

        # ============ A: auto/new 模式 happy path（首轮建会话 + 次轮 --resume 断言） ============
        repo = make_repo(os.path.join(root, "repo"))
        init = do_init(ns(repo=repo, session="new", mode="auto", verify=["pnpm test"], task_file=None))
        check("init new: session.id None ownedByLoop", init["session"]["id"] is None and init["session"]["ownedByLoop"] is True)
        check("init new: cliPath cached", init["cliPath"] == os.path.realpath(fake_cli))
        check("init transport cli", init["transport"] == "cli")

        ps = loop_state.cmd_prepare_send(ns(repo=repo, kind="initial"))
        marker0 = ps["marker"]
        check(
            "initial prompt declares implementer role and forbids loop scripts",
            "实现方角色声明" in ps["messageText"]
            and "禁止调用 Skill 工具" in ps["messageText"]
            and "loop_state.py" in ps["messageText"],
        )
        r = zcode_cli.cmd_run_round(ns(repo=repo))
        check("run-round first round done", r["result"] == "done")
        meta_files = [f for f in os.listdir(os.path.join(repo, ".zcode-review-loop", "logs")) if f.endswith(".meta")]
        meta_text = open(os.path.join(repo, ".zcode-review-loop", "logs", meta_files[0]), encoding="utf-8").read() if meta_files else ""
        check("run-round disallows Skill tool", "--disallowed-tools Skill" in meta_text)
        st = load_state(repo)
        check("first round writes back sessionId", st["session"]["id"] == "sess_fake-new-1" and st["session"]["ownedByLoop"] is True)
        check("first round phase review_pending", st["phase"] == "review_pending")
        check("pendingSend result/runLogFile recorded", st["pendingSend"]["result"] == "done" and bool(st["pendingSend"]["runLogFile"]))
        check("summary file written", bool(st["pendingSend"].get("zcodeSummaryFile")) and os.path.isfile(os.path.join(repo, st["pendingSend"]["zcodeSummaryFile"])))
        check("fake cli wrote file in repo", os.path.isfile(os.path.join(repo, "fake-done.txt")))
        check("rounds entry has durationMs/sid", st["rounds"] == [] and (st.get("initial") or {}).get("sessionIdReturned") == "sess_fake-new-1")
        check("initial entry result done", (st.get("initial") or {}).get("result") == "done")

        # 负路径：上一次发送「结果未知」（崩溃/在飞）且 session.id 为空 → 拒绝再次新建，先 recover
        st["session"]["id"] = None
        st["initial"]["result"] = None
        save_state(repo, st)
        ps_next = next_review_round(repo, must=1)
        err = expect_loop_error(lambda: zcode_cli.cmd_run_round(ns(repo=repo)))
        check("refuses retry while may have created session", "可能已创建会话" in err and "recover" in err)
        check("review nextAction mentions run-round", "run-round" in ps_next["nextAction"])
        check(
            "review prompt declares implementer role, no skill-name bait",
            "实现方角色声明" in ps_next["messageText"] and "zcode-review-loop 第" not in ps_next["messageText"],
        )
        st = load_state(repo)
        st["session"]["id"] = "sess_fake-new-1"
        st["initial"]["result"] = "done"
        save_state(repo, st)

        set_env(ZCODE_FAKE_EXPECT_RESUME="sess_fake-new-1")
        r = zcode_cli.cmd_run_round(ns(repo=repo))
        check("run-round resume round done", r["result"] == "done")
        st = load_state(repo)
        check("resume round kept same session", st["session"]["id"] == "sess_fake-new-1")
        check("round entry recorded", any(x.get("round") == 1 and x.get("result") == "done" for x in st["rounds"]))
        del_env("ZCODE_FAKE_EXPECT_RESUME")

        with open(os.path.join(repo, ".zcode-review-loop", "reviews", "round-2.md"), "w") as f:
            f.write("# Round 2\n")
        rec2 = loop_state.cmd_record_review(
            ns(repo=repo, round=2, must=0, should=0, nice=2, review_file=".zcode-review-loop/reviews/round-2.md")
        )
        check("record review pass", rec2["verdict"] == "pass" and rec2["phase"] == "passed")

        paused = loop_state.cmd_pause(ns(repo=repo, reason="测试暂停", next_action=None))
        resumed = loop_state.cmd_resume(ns(repo=repo))
        check("pause/resume round-trip", paused["phase"] == "paused" and resumed["phase"] == "passed")

        # ============ B: 失败路径（每个场景独立 repo） ============
        def fresh_repo(name: str) -> str:
            del_env("ZCODE_FAKE_EXPECT_RESUME")
            r = make_repo(os.path.join(root, name))
            do_init(ns(repo=r, session="new", mode="auto"))
            loop_state.cmd_prepare_send(ns(repo=r, kind="initial"))
            return r

        set_env(ZCODE_FAKE_CLI_MODE="auth_error")
        repo_b = fresh_repo("repo-auth")
        r = zcode_cli.cmd_run_round(ns(repo=repo_b))
        check("auth_error -> login_required pause", r["result"] == "login_required" and load_state(repo_b)["phase"] == "paused")
        # 首轮建会话前失败：登录修复后 resume → 重新 prepare → 可重试首轮（无需 recover/重新 init）
        loop_state.cmd_resume(ns(repo=repo_b))
        loop_state.cmd_prepare_send(ns(repo=repo_b, kind="initial"))
        set_env(ZCODE_FAKE_CLI_MODE="ok")
        r = zcode_cli.cmd_run_round(ns(repo=repo_b))
        check(
            "retry first round after login_required ok",
            r["result"] == "done" and load_state(repo_b)["session"]["id"] == "sess_fake-new-1",
        )

        set_env(ZCODE_FAKE_CLI_MODE="lock_timeout")
        repo_b = fresh_repo("repo-locktimeout")
        r = zcode_cli.cmd_run_round(ns(repo=repo_b))
        check(
            "lock_timeout -> lock_timeout pause with cleanup guidance",
            r["result"] == "lock_timeout"
            and load_state(repo_b)["phase"] == "paused"
            and "桌面端" in (load_state(repo_b)["nextAction"] or ""),
        )

        set_env(ZCODE_FAKE_CLI_MODE="exit_fail")
        # 仓库路径含 "login"：err 头部（prompt 续行）不得污染鉴权关键词匹配（meta 已分文件）
        repo_b = fresh_repo("repo-login-svc")
        r = zcode_cli.cmd_run_round(ns(repo=repo_b))
        check("exit_fail -> cli_failed (no login false positive)", r["result"] == "cli_failed")

        set_env(ZCODE_FAKE_CLI_MODE="bad_json")
        repo_b = fresh_repo("repo-badjson")
        r = zcode_cli.cmd_run_round(ns(repo=repo_b))
        check("bad_json -> bad_json pause", r["result"] == "bad_json")
        # bad_json 可能已建会话：拒绝直接重试 → recover 反查（marker 回退）无果 → session_unknown=已确认未建 → 重试闭环
        loop_state.cmd_resume(ns(repo=repo_b))
        check(
            "resume directs to recover before re-prepare",
            "recover" in load_state(repo_b)["nextAction"] and "不要先重新 prepare-send" in load_state(repo_b)["nextAction"],
        )
        # 用户先 prepare 也会被守卫拦住
        loop_state.cmd_prepare_send(ns(repo=repo_b, kind="initial"))
        err = expect_loop_error(lambda: zcode_cli.cmd_run_round(ns(repo=repo_b)))
        check("bad_json -> direct retry refused", "可能已创建会话" in err)
        # recover 对未发送的新 pending 回退用旧 marker 反查
        r = zcode_cli.cmd_recover(ns(repo=repo_b))
        check("recover no DB entry -> session_unknown", r["result"] == "session_unknown")
        loop_state.cmd_resume(ns(repo=repo_b))
        check(
            "resume after session_unknown says retry allowed",
            "重新 prepare-send" in load_state(repo_b)["nextAction"],
        )
        loop_state.cmd_prepare_send(ns(repo=repo_b, kind="initial"))
        set_env(ZCODE_FAKE_CLI_MODE="ok")
        r = zcode_cli.cmd_run_round(ns(repo=repo_b))
        check(
            "retry allowed after session_unknown (verified no session)",
            r["result"] == "done" and load_state(repo_b)["session"]["id"] == "sess_fake-new-1",
        )

        set_env(ZCODE_FAKE_CLI_MODE="no_session_id")
        repo_b = fresh_repo("repo-nosid")
        r = zcode_cli.cmd_run_round(ns(repo=repo_b))
        check("no sessionId -> no_session_id pause, sid stays None", r["result"] == "no_session_id" and load_state(repo_b)["session"]["id"] is None)
        # no_session_id 后 recover 反查：DB 有消息 + rollout 已 stop → done 并回写 sessionId
        b_marker = load_state(repo_b)["pendingSend"]["marker"]
        add_message(db_path, "sess_rec-nosid", "msg-nosid", b_marker, now_ms())
        append_rollout(rollout_dir, "sess_rec-nosid", "req-nosid", b_marker, "stop", "找回的会话完成")
        r = zcode_cli.cmd_recover(ns(repo=repo_b))
        check(
            "recover no_session_id -> done via DB reverse lookup",
            r["result"] == "done" and load_state(repo_b)["session"]["id"] == "sess_rec-nosid",
        )

        set_env(ZCODE_FAKE_CLI_MODE="commit")
        repo_b = fresh_repo("repo-commit")
        r = zcode_cli.cmd_run_round(ns(repo=repo_b))
        check("zcode commit -> head_changed pause", r["result"] == "head_changed")

        set_env(ZCODE_FAKE_CLI_MODE="session_not_found")
        repo_b = fresh_repo("repo-notfound")
        r = zcode_cli.cmd_run_round(ns(repo=repo_b))
        check("session not found -> cli_failed pause", r["result"] == "cli_failed" and "Session not found" in r["detail"])

        # session_mismatch：先首轮 ok，再让次轮回别的 sid
        set_env(ZCODE_FAKE_CLI_MODE="ok")
        repo_b = fresh_repo("repo-mismatch")
        zcode_cli.cmd_run_round(ns(repo=repo_b))
        check("mismatch setup sid", load_state(repo_b)["session"]["id"] == "sess_fake-new-1")
        set_env(ZCODE_FAKE_CLI_MODE="mismatch", ZCODE_FAKE_EXPECT_RESUME="sess_fake-new-1")
        next_review_round(repo_b)
        r = zcode_cli.cmd_run_round(ns(repo=repo_b))
        check("mismatch -> session_mismatch pause", r["result"] == "session_mismatch")

        # stalled：hang 模式写 rollout 后挂住，看门狗杀进程组
        repo_b = fresh_repo("repo-stall")
        set_limits(repo_b, stallQuietSec=2, roundTimeoutSec=600)
        pidfile = os.path.join(root, "hang.pid")
        set_env(ZCODE_FAKE_CLI_MODE="hang", ZCODE_FAKE_ROLLOUT=os.path.join(rollout_dir, "model-io-sess_fake-new-1.jsonl"), ZCODE_FAKE_PIDFILE=pidfile)
        r = zcode_cli.cmd_run_round(ns(repo=repo_b))
        check("hang -> stalled pause", r["result"] == "stalled")
        hang_pid = int(open(pidfile).read().strip())
        dead = False
        for _ in range(40):
            try:
                os.kill(hang_pid, 0)
                time.sleep(0.25)
            except ProcessLookupError:
                dead = True
                break
        check("watchdog killed hung process group", dead)
        del_env("ZCODE_FAKE_ROLLOUT", "ZCODE_FAKE_PIDFILE")

        # timeout：--timeout-sec 覆盖，进程组被杀
        repo_b = fresh_repo("repo-timeout")
        set_limits(repo_b, stallQuietSec=600)
        pidfile = os.path.join(root, "hang2.pid")
        set_env(ZCODE_FAKE_CLI_MODE="hang", ZCODE_FAKE_ROLLOUT=os.path.join(rollout_dir, "model-io-sess_fake-new-1.jsonl"), ZCODE_FAKE_PIDFILE=pidfile)
        r = zcode_cli.cmd_run_round(ns(repo=repo_b, timeout_sec=3))
        check("timeout pause via --timeout-sec", r["result"] == "timeout")
        hang_pid = int(open(pidfile).read().strip())
        dead = False
        for _ in range(40):
            try:
                os.kill(hang_pid, 0)
                time.sleep(0.25)
            except ProcessLookupError:
                dead = True
                break
        check("timeout killed process group", dead)
        del_env("ZCODE_FAKE_ROLLOUT", "ZCODE_FAKE_PIDFILE")

        # 单飞锁
        set_env(ZCODE_FAKE_CLI_MODE="ok")
        repo_b = fresh_repo("repo-lock")
        lockpath = os.path.join(repo_b, ".zcode-review-loop", "run.lock")
        locker = subprocess.Popen([sys.executable, "-c", FAKE_LOCKER, lockpath], stderr=subprocess.PIPE)
        try:
            locker.stderr.readline()  # 等 'locked'
            # 抢锁失败的一方不得改写正在运行那一轮的 state：直接报错，round 归持锁方所有
            err = expect_loop_error(lambda: zcode_cli.cmd_run_round(ns(repo=repo_b)))
            st_l = load_state(repo_b)
            check(
                "lock busy -> error and state untouched",
                "round_already_running" in err
                and st_l["phase"] == "send_prepared"
                and (st_l["pendingSend"] or {}).get("sentAtMs") is None,
            )
        finally:
            locker.kill()
            locker.wait()

        # ============ C: recover ============
        del_env("ZCODE_FAKE_EXPECT_RESUME")
        repo_c = make_repo(os.path.join(root, "repo-rec"))
        do_init(ns(repo=repo_c, session="new", mode="auto"))
        pc = loop_state.cmd_prepare_send(ns(repo=repo_c, kind="initial"))
        st = load_state(repo_c)
        st["pendingSend"]["sentAtMs"] = now_ms() - 5000
        st["phase"] = "zcode_working"
        save_state(repo_c, st)
        rec_sid = "sess_rec-1"
        add_message(db_path, rec_sid, "msg_rec1", pc["marker"], now_ms())
        append_rollout(rollout_dir, rec_sid, "req-rec1", pc["marker"], "stop", "recover 完成\n一切正常")
        r = zcode_cli.cmd_recover(ns(repo=repo_c))
        check("recover done from rollout stop", r["result"] == "done")
        st = load_state(repo_c)
        check("recover wrote back first-round sessionId", st["session"]["id"] == rec_sid)
        check("recover -> review_pending", st["phase"] == "review_pending")
        check("recover again no-op", zcode_cli.cmd_recover(ns(repo=repo_c))["noActionNeeded"] is True)

        repo_c = make_repo(os.path.join(root, "repo-rec2"))
        do_init(ns(repo=repo_c, session="new", mode="auto"))
        pc = loop_state.cmd_prepare_send(ns(repo=repo_c, kind="initial"))
        st = load_state(repo_c)
        st["pendingSend"]["sentAtMs"] = now_ms() - 5000
        st["phase"] = "zcode_working"
        st["session"]["id"] = "sess_rec-2"
        st["session"]["rolloutPath"] = os.path.join(rollout_dir, "model-io-sess_rec-2.jsonl")
        save_state(repo_c, st)
        append_rollout(rollout_dir, "sess_rec-2", "req-rec2", pc["marker"], "tool-calls", "working")
        r = zcode_cli.cmd_recover(ns(repo=repo_c))
        check("recover interrupted (entry not stop)", r["result"] == "interrupted" and load_state(repo_c)["phase"] == "paused")

        repo_c = make_repo(os.path.join(root, "repo-rec3"))
        do_init(ns(repo=repo_c, session="new", mode="auto"))
        pc = loop_state.cmd_prepare_send(ns(repo=repo_c, kind="initial"))
        st = load_state(repo_c)
        st["pendingSend"]["sentAtMs"] = now_ms() - 5000
        st["phase"] = "zcode_working"
        save_state(repo_c, st)
        r = zcode_cli.cmd_recover(ns(repo=repo_c))
        check("recover session_unknown (no DB/rollout)", r["result"] == "session_unknown" and load_state(repo_c)["phase"] == "paused")

        repo_c = make_repo(os.path.join(root, "repo-rec4"))
        do_init(ns(repo=repo_c, session="new", mode="auto"))
        pc = loop_state.cmd_prepare_send(ns(repo=repo_c, kind="initial"))
        st = load_state(repo_c)
        st["pendingSend"]["sentAtMs"] = now_ms() - 5000
        st["phase"] = "zcode_working"
        save_state(repo_c, st)
        orig_lines = zcode_common.cli_process_lines
        zcode_common.cli_process_lines = lambda: [f"node zcode.cjs -p {pc['marker']} --cwd x --json"]
        try:
            r = zcode_cli.cmd_recover(ns(repo=repo_c))
        finally:
            zcode_common.cli_process_lines = orig_lines
        check("recover stillRunning keeps state", r.get("stillRunning") is True and load_state(repo_c)["phase"] == "zcode_working")

        # 进程扫描降级矩阵：new 首轮跳过扫描；存活进程 → busy；扫描不可用时按 rollout 活跃度兜底
        repo_c = make_repo(os.path.join(root, "repo-rec5"))
        do_init(ns(repo=repo_c, session="new", mode="auto"))
        pc = loop_state.cmd_prepare_send(ns(repo=repo_c, kind="initial"))
        st = load_state(repo_c)
        st["pendingSend"]["sentAtMs"] = now_ms() - 5000
        st["phase"] = "zcode_working"
        st["session"]["id"] = "sess_rec-5"
        st["session"]["rolloutPath"] = os.path.join(rollout_dir, "model-io-sess_rec-5.jsonl")
        save_state(repo_c, st)
        rollout5 = append_rollout(rollout_dir, "sess_rec-5", "req-rec5", pc["marker"], "tool-calls", "working")

        def _ps_boom():
            raise LoopError("ps 不可用（模拟受限沙箱）")

        # new 首轮（sid 空）完全跳过扫描：即使 ps 抛错也放行
        st["session"]["id"] = None
        save_state(repo_c, st)
        orig_cli_scan = zcode_cli.cli_process_lines
        zcode_cli.cli_process_lines = _ps_boom
        try:
            zcode_cli._assert_session_idle(load_state(repo_c), repo_c)
            check("new first round skips process scan even when ps unavailable", True)
        finally:
            st["session"]["id"] = "sess_rec-5"
            save_state(repo_c, st)

        # 扫描可用且发现存活进程 → session_busy
        zcode_cli.cli_process_lines = lambda: ["node zcode.cjs -p x --resume sess_rec-5 --json"]
        try:
            err = expect_loop_error(lambda: zcode_cli._assert_session_idle(load_state(repo_c), repo_c))
        finally:
            zcode_cli.cli_process_lines = orig_cli_scan  # 回到全程空 mock
        check("live process on session -> session_busy", "session_busy" in err)

        # 扫描不可用 + rollout 新鲜 → 拒发；rollout 静默 → 放行（不阻塞主链路）
        zcode_cli.cli_process_lines = _ps_boom
        try:
            err = expect_loop_error(lambda: zcode_cli._assert_session_idle(load_state(repo_c), repo_c))
            check("scan unavailable + fresh rollout -> busy", "session_busy" in err)
            os.utime(rollout5, (time.time() - 600, time.time() - 600))
            zcode_cli._assert_session_idle(load_state(repo_c), repo_c)
            check("scan unavailable + stale rollout -> allowed", True)
        finally:
            zcode_cli.cli_process_lines = orig_cli_scan

        # recover：扫描不可用 + rollout 新鲜 → unknown 不落盘；静默 → interrupted
        orig_common_scan = zcode_common.cli_process_lines
        zcode_common.cli_process_lines = _ps_boom
        try:
            os.utime(rollout5, (time.time(), time.time()))
            r = zcode_cli.cmd_recover(ns(repo=repo_c))
            check(
                "recover unknown when ps unavailable and rollout fresh",
                r.get("unknown") is True and load_state(repo_c)["phase"] == "zcode_working",
            )
            os.utime(rollout5, (time.time() - 600, time.time() - 600))
            r = zcode_cli.cmd_recover(ns(repo=repo_c))
            check(
                "recover interrupted when ps unavailable and rollout stale",
                r["result"] == "interrupted" and load_state(repo_c)["phase"] == "paused",
            )
        finally:
            zcode_common.cli_process_lines = orig_common_scan

        # 快审场景：上一轮刚结束（mtime 新鲜）在扫描不可用时不误判 busy
        repo_c = make_repo(os.path.join(root, "repo-rec6"))
        do_init(ns(repo=repo_c, session="new", mode="auto"))
        pc = loop_state.cmd_prepare_send(ns(repo=repo_c, kind="initial"))
        st = load_state(repo_c)
        st["pendingSend"]["sentAtMs"] = now_ms() - 30_000
        st["pendingSend"]["completedAtMs"] = now_ms() - 20_000
        st["pendingSend"]["result"] = "done"
        st["phase"] = "review_pending"
        st["session"]["id"] = "sess_rec-6"
        st["session"]["rolloutPath"] = os.path.join(rollout_dir, "model-io-sess_rec-6.jsonl")
        st["initial"] = {
            "round": 0,
            "marker": pc["marker"],
            "sentAtMs": now_ms() - 30_000,
            "completedAtMs": now_ms() - 20_000,
            "result": "done",
        }
        save_state(repo_c, st)
        append_rollout(rollout_dir, "sess_rec-6", "req-rec6", pc["marker"], "stop", "完成")
        zcode_cli.cli_process_lines = _ps_boom
        try:
            zcode_cli._assert_session_idle(load_state(repo_c), repo_c)
            check("degraded idle allows right after own round finished (stop entry)", True)
            # 最新条目不是 stop，但 mtime 落在上一轮完成宽限内 → 仍放行
            append_rollout(rollout_dir, "sess_rec-6", "req-rec6b", pc["marker"], "tool-calls", "working")
            zcode_cli._assert_session_idle(load_state(repo_c), repo_c)
            check("degraded idle allows own-write within grace", True)
            # 超出完成宽限且未见 stop → busy
            st["initial"]["completedAtMs"] = now_ms() - 300_000
            save_state(repo_c, st)
            err = expect_loop_error(lambda: zcode_cli._assert_session_idle(load_state(repo_c), repo_c))
            check("degraded idle busy beyond grace without stop", "session_busy" in err)
        finally:
            zcode_cli.cli_process_lines = orig_cli_scan

        # doctor：非 .cjs 假 CLI 无需 node（node 缺失不应误报）；进程扫描能力上报
        orig_which = shutil.which
        shutil.which = lambda name: None if name == "node" else orig_which(name)
        try:
            d = zcode_cli.cmd_doctor(ns(repo=root))
        finally:
            shutil.which = orig_which
        check(
            "doctor ok for non-cjs fake cli without node",
            d["ok"] is True and d["nodePath"] is None and d["cliVersion"] == "fake-1.0" and d["processScanOk"] is True,
        )
        # doctor 列出残留 .json.lock 目录（只读扫描，不删除；用完清掉避免阻断后续 run-round）
        fake_home = os.path.join(root, "zhome")
        lock_dir = os.path.join(fake_home, "cli", "plugins", "marketplaces", "zcode-plugins-official", "marketplace.json.lock")
        os.makedirs(lock_dir, exist_ok=True)
        try:
            d2 = zcode_cli.cmd_doctor(ns(repo=root))
        finally:
            os.rmdir(lock_dir)
            os.rmdir(os.path.dirname(lock_dir))
            os.rmdir(os.path.dirname(os.path.dirname(lock_dir)))
        check(
            "doctor reports stale .json.lock dirs",
            any("marketplace.json.lock" in l["path"] for l in d2.get("staleLocks", []))
            and any("锁" in w for w in d2.get("warnings", []))
            and d2.get("locksBlocking") is True,
        )
        # doctor --fix：受控清理年龄达标的空锁，清理后 locksBlocking=false
        os.makedirs(lock_dir, exist_ok=True)
        old_ts = time.time() - 10
        os.utime(lock_dir, (old_ts, old_ts))
        d3 = zcode_cli.cmd_doctor(ns(repo=root, fix=True))
        check(
            "doctor --fix cleans stale locks",
            d3.get("locksBlocking") is False
            and lock_dir in (d3.get("cleanedLocks") or [])
            and not os.path.exists(lock_dir),
        )
        for p in (
            lock_dir,
            os.path.dirname(lock_dir),
            os.path.dirname(os.path.dirname(lock_dir)),
            os.path.dirname(os.path.dirname(os.path.dirname(lock_dir))),
        ):
            try:
                os.rmdir(p)
            except OSError:
                pass
        # 被派工的 ZCode 进程（ZCODE_LOOP_ACTIVE=1）不得调用 loop 脚本改状态
        repo_g = make_repo(os.path.join(root, "repo-worker-guard"))
        do_init(ns(repo=repo_g, session="new", mode="auto"))
        before = open(os.path.join(repo_g, ".zcode-review-loop", "state.json"), encoding="utf-8").read()
        wenv = {**os.environ, "ZCODE_LOOP_ACTIVE": "1"}
        pv = subprocess.run(
            [sys.executable, os.path.join(SCRIPT_DIR, "loop_state.py"), "pause", "--repo", repo_g, "--reason", "worker tried"],
            env=wenv, capture_output=True, text=True,
        )
        after = open(os.path.join(repo_g, ".zcode-review-loop", "state.json"), encoding="utf-8").read()
        check(
            "worker env cannot call loop_state.py pause",
            pv.returncode != 0 and "禁止" in pv.stdout and before == after,
        )

        # ============ D: manual 模式（降级通道） ============
        repo_m = make_repo(os.path.join(root, "repo-manual"))
        m_sid = "sess_m-1"
        add_session(db_path, repo_m, m_sid, "人工降级会话")
        err = expect_loop_error(lambda: do_init(ns(repo=repo_m, session="new", mode="manual")))
        check("init manual+new rejected", "sess_xxx" in err)
        err = expect_loop_error(lambda: do_init(ns(repo=repo_m, session="auto", mode="manual")))
        check("init manual+auto rejected", "sess_xxx" in err)
        init_m = do_init(ns(repo=repo_m, session=m_sid, mode="manual"))
        check("init manual attach ok", init_m["session"]["id"] == m_sid and init_m["transport"] == "manual")

        pm = loop_state.cmd_prepare_send(ns(repo=repo_m, kind="initial"))
        mc = zcode_cli.cmd_manual_copy(ns(repo=repo_m))
        check("manual-copy outputs full text", pm["marker"] in mc["messageText"] and mc["session"]["id"] == m_sid)
        err = expect_loop_error(lambda: zcode_cli.cmd_run_round(ns(repo=repo_m)))
        check("run-round refuses manual mode", "manual" in err)

        add_message(db_path, m_sid, "msg_m1", pm["marker"], now_ms())
        dv = zcode_session.cmd_delivered(ns(session=m_sid, marker=pm["marker"], since_ms=None, wait=0))
        check("delivered confirmed via DB", dv["delivered"] is True)

        loop_state.cmd_mark_sent(ns(repo=repo_m, marker=pm["marker"], via="manual", sent_at_ms=now_ms() - 500))
        loop_state.cmd_mark_delivered(ns(repo=repo_m, marker=pm["marker"], message_id="msg_m1", time_created=now_ms()))
        check("mark-sent via manual -> zcode_working", load_state(repo_m)["phase"] == "zcode_working")

        append_rollout(rollout_dir, m_sid, "req-m1", pm["marker"], "stop", "manual 轮完成\n第二行")
        set_limits(repo_m, doneQuietSec=0, wsQuietSec=0, stallQuietSec=60, roundTimeoutSec=600)
        r = zcode_cli.cmd_wait_round(ns(repo=repo_m))
        check("wait-round done", r["result"] == "done" and load_state(repo_m)["phase"] == "review_pending")
        check("wait-round summary saved", bool((load_state(repo_m)["pendingSend"] or {}).get("zcodeSummaryFile")))

        repo_m2 = make_repo(os.path.join(root, "repo-manual2"))
        add_session(db_path, repo_m2, "sess_m-2", "降级会话2")
        do_init(ns(repo=repo_m2, session="sess_m-2", mode="manual"))
        pm2 = loop_state.cmd_prepare_send(ns(repo=repo_m2, kind="initial"))
        loop_state.cmd_mark_sent(ns(repo=repo_m2, marker=pm2["marker"], via="manual", sent_at_ms=now_ms() - 500))
        loop_state.cmd_mark_delivered(ns(repo=repo_m2, marker=pm2["marker"], message_id="msg_m2", time_created=now_ms()))
        set_limits(repo_m2, stallQuietSec=2, roundTimeoutSec=600, doneQuietSec=0, wsQuietSec=0)
        r = zcode_cli.cmd_wait_round(ns(repo=repo_m2))
        check("wait-round stalled (no rollout entry)", r["result"] == "stalled" and load_state(repo_m2)["phase"] == "paused")

        repo_m3 = make_repo(os.path.join(root, "repo-manual3"))
        add_session(db_path, repo_m3, "sess_m-3", "降级会话3")
        do_init(ns(repo=repo_m3, session="sess_m-3", mode="manual"))
        pm3 = loop_state.cmd_prepare_send(ns(repo=repo_m3, kind="initial"))
        loop_state.cmd_mark_sent(ns(repo=repo_m3, marker=pm3["marker"], via="manual", sent_at_ms=now_ms() - 500))
        loop_state.cmd_mark_delivered(ns(repo=repo_m3, marker=pm3["marker"], message_id="msg_m3", time_created=now_ms()))
        r = zcode_cli.cmd_wait_round(ns(repo=repo_m3, timeout_sec=2))
        check("wait-round timeout via --timeout-sec", r["result"] == "timeout" and load_state(repo_m3)["phase"] == "paused")

        err = expect_loop_error(lambda: zcode_cli.cmd_wait_round(ns(repo=repo)))
        check("wait-round refuses auto mode", "manual" in err)

        # ============ E: attach 模式 init 校验与 scope ============
        repo_e = make_repo(os.path.join(root, "repo-attach"))
        add_session(db_path, repo_e, "sess_e-1", "attach 会话A")
        add_session(db_path, repo_e, "sess_e-2", "attach 会话B", updated=5)
        err = expect_loop_error(lambda: do_init(ns(repo=repo_e, session="auto", mode="auto")))
        check("auto attach rejected on multiple sessions", "--session" in err and "sess_e-1" in err)
        init_e = do_init(ns(repo=repo_e, session="sess_e-1", mode="auto"))
        check("explicit attach ok, ownedByLoop False", init_e["session"]["id"] == "sess_e-1" and init_e["session"]["ownedByLoop"] is False)
        with open(os.path.join(repo_e, "extra.txt"), "w") as f:
            f.write("dirty\n")
        sc = loop_state.cmd_scope(ns(repo=repo_e))
        check("scope contains new untracked file", sc["files"] == ["extra.txt"])
        check("attach rollout path resolved", os.path.join("model-io-sess_e-1") in str(init_e["session"]["rolloutPath"]) or "sess_e-1" in str(init_e["session"]["rolloutPath"]))

        # ============ F: prepare-send 在飞守卫 ============
        repo_f = make_repo(os.path.join(root, "repo-guard"))
        do_init(ns(repo=repo_f, session="new", mode="auto"))
        pf = loop_state.cmd_prepare_send(ns(repo=repo_f, kind="initial"))
        st = load_state(repo_f)
        st["pendingSend"]["sentAtMs"] = now_ms()
        save_state(repo_f, st)
        err = expect_loop_error(lambda: loop_state.cmd_prepare_send(ns(repo=repo_f, kind="initial")))
        check("prepare-send blocks in-flight without --force", "--force" in err)

        # resume：send_prepared 阶段的指引必须是 CLI 版（无 preflight/monitor 措辞）
        st_f = load_state(repo_f)
        st_f["pendingSend"]["sentAtMs"] = None
        st_f["phase"] = "send_prepared"
        save_state(repo_f, st_f)
        rs = loop_state.cmd_resume(ns(repo=repo_f))
        check(
            "resume send_prepared mentions run-round not preflight",
            "run-round" in rs["nextAction"] and "preflight" not in rs["nextAction"],
        )

        # ============ G: 批1 加固（锁 preflight / 运行时错误分类 / stop / 模型记录） ============
        set_env(ZCODE_FAKE_CLI_MODE="ok")

        # G1: 空锁目录命中启动锁 glob → lock_preflight；fake CLI 未执行；sentAtMs 保持空
        pf_lock = os.path.join(fake_home, "cli", "plugins", "marketplaces", "official", "marketplace.json.lock")
        os.makedirs(pf_lock, exist_ok=True)
        repo_g1 = fresh_repo("repo-pf")
        r = zcode_cli.cmd_run_round(ns(repo=repo_g1))
        check(
            "empty startup lock -> lock_preflight with rmdir guidance",
            r["result"] == "lock_preflight" and "rmdir" in r["detail"] and "marketplace.json.lock" in r["detail"],
        )
        check(
            "lock_preflight keeps sentAtMs empty and no side-effect",
            (load_state(repo_g1)["pendingSend"] or {}).get("sentAtMs") is None
            and not os.path.isfile(os.path.join(repo_g1, "fake-done.txt")),
        )
        # G3: 清锁后直接重试（不 recover）→ done
        os.rmdir(pf_lock)
        r = zcode_cli.cmd_run_round(ns(repo=repo_g1))
        check("retry after clearing lock (no recover) -> done", r["result"] == "done")

        # G1b: 受控自清理（D8）：年龄达标的空锁在 preflight 自动清理后直接 done
        os.makedirs(pf_lock, exist_ok=True)
        old_ts = time.time() - 10
        os.utime(pf_lock, (old_ts, old_ts))
        repo_g1b = fresh_repo("repo-pf-autoclean")
        r = zcode_cli.cmd_run_round(ns(repo=repo_g1b))
        check(
            "stale empty lock auto-cleaned at preflight -> done",
            r["result"] == "done"
            and not os.path.exists(pf_lock)
            and pf_lock in ((r.get("preflight") or {}).get("cleanedLocks") or []),
        )
        # G1b2: rmdir 被拦截（受限沙箱）→ 退化为 rename 到临时目录再删
        fb_lock = os.path.join(fake_home, "v2", "credentials.json.keyring.lock")
        os.makedirs(fb_lock, exist_ok=True)
        os.utime(fb_lock, (old_ts, old_ts))
        real_rmdir = os.rmdir

        def _blocked_rmdir(p):
            if os.path.abspath(p).startswith(os.path.abspath(fake_home) + os.sep):
                raise PermissionError(1, "Operation not permitted", p)
            return real_rmdir(p)

        os.rmdir = _blocked_rmdir
        try:
            fb = zcode_common.clean_stale_zcode_locks([], min_age_sec=1.0)
        finally:
            os.rmdir = real_rmdir
        check(
            "cleanup falls back to rename when rmdir blocked",
            fb.get("ok") is True and fb_lock in (fb.get("cleaned") or []) and not os.path.exists(fb_lock),
        )
        # G1c: --no-auto-clean-locks 关闭自清理 → 仍 lock_preflight，锁保留
        os.makedirs(pf_lock, exist_ok=True)
        os.utime(pf_lock, (old_ts, old_ts))
        repo_g1c = fresh_repo("repo-pf-noclean")
        r = zcode_cli.cmd_run_round(ns(repo=repo_g1c, no_auto_clean_locks=True))
        check(
            "no-auto-clean-locks keeps lock_preflight",
            r["result"] == "lock_preflight" and os.path.isdir(pf_lock),
        )
        os.rmdir(pf_lock)
        # G1d: 桌面端在跑 → 不自动清理，仍 lock_preflight，detail 说明原因
        os.makedirs(pf_lock, exist_ok=True)
        os.utime(pf_lock, (old_ts, old_ts))
        zcode_common.desktop_zcode_processes = lambda: {"ok": True, "running": True, "pids": [12345]}
        zcode_cli.desktop_zcode_processes = zcode_common.desktop_zcode_processes
        try:
            repo_g1d = fresh_repo("repo-pf-desktop")
            r = zcode_cli.cmd_run_round(ns(repo=repo_g1d))
        finally:
            zcode_common.desktop_zcode_processes = desktop_stub
            zcode_cli.desktop_zcode_processes = desktop_stub
        check(
            "desktop running prevents auto-clean and reports reason",
            r["result"] == "lock_preflight"
            and os.path.isdir(pf_lock)
            and "自动清理未执行" in r["detail"]
            and "桌面端" in r["detail"],
        )
        os.rmdir(pf_lock)
        # G1d2..G1d5: --allow-desktop-clean（D12）：桌面端在跑时允许清理陈旧空锁（需年龄达标/无 headless 进程/无活跃会话）
        os.makedirs(pf_lock, exist_ok=True)
        os.utime(pf_lock, (old_ts, old_ts))
        desk_running = lambda: {"ok": True, "running": True, "pids": [12345]}
        zcode_common.desktop_zcode_processes = desk_running
        zcode_cli.desktop_zcode_processes = desk_running
        zcode_common.zcode_cli_processes = lambda: {"ok": True, "running": True, "pids": [23456], "patterns": ["zcode-cli"]}
        try:
            repo_g1d2 = fresh_repo("repo-pf-deskclean")
            r = zcode_cli.cmd_run_round(
                ns(repo=repo_g1d2, allow_desktop_clean=True, desktop_lock_min_age_sec=5.0)
            )
            check(
                "allow-desktop-clean cleans stale lock while desktop runs -> done",
                r["result"] == "done"
                and not os.path.exists(pf_lock)
                and pf_lock in ((r.get("preflight") or {}).get("cleanedLocks") or []),
            )
        finally:
            zcode_common.desktop_zcode_processes = desktop_stub
            zcode_cli.desktop_zcode_processes = desktop_stub
            zcode_common.zcode_cli_processes = cli_procs_stub
        # G1d3: 桌面端 + 刚生成的锁（< desktop_lock_min_age_sec）→ preflight 等年龄达标后清理
        os.makedirs(pf_lock, exist_ok=True)
        zcode_common.desktop_zcode_processes = desk_running
        zcode_cli.desktop_zcode_processes = desk_running
        zcode_common.zcode_cli_processes = lambda: {"ok": True, "running": True, "pids": [23456], "patterns": ["zcode-cli"]}
        try:
            repo_g1d3 = fresh_repo("repo-pf-deskwait")
            t0 = time.time()
            r = zcode_cli.cmd_run_round(
                ns(repo=repo_g1d3, allow_desktop_clean=True, desktop_lock_min_age_sec=0.4)
            )
            check(
                "allow-desktop-clean waits for fresh lock to age then cleans -> done",
                r["result"] == "done"
                and not os.path.exists(pf_lock)
                and time.time() - t0 >= 0.3
                and bool((r.get("preflight") or {}).get("autoCleanWait")),
            )
        finally:
            zcode_common.desktop_zcode_processes = desktop_stub
            zcode_cli.desktop_zcode_processes = desktop_stub
            zcode_common.zcode_cli_processes = cli_procs_stub
        # G1d4: 桌面端 + headless zcode.cjs 进程在跑 → 仍不清理
        os.makedirs(pf_lock, exist_ok=True)
        os.utime(pf_lock, (old_ts, old_ts))
        zcode_common.desktop_zcode_processes = desk_running
        zcode_cli.desktop_zcode_processes = desk_running
        zcode_common.zcode_cli_processes = lambda: {"ok": True, "running": True, "pids": [23456], "patterns": ["zcode-cli"]}
        zcode_common.headless_zcode_processes = lambda: {"ok": True, "running": True, "pids": [34567]}
        try:
            repo_g1d4 = fresh_repo("repo-pf-deskheadless")
            r = zcode_cli.cmd_run_round(ns(repo=repo_g1d4, allow_desktop_clean=True))
        finally:
            zcode_common.desktop_zcode_processes = desktop_stub
            zcode_cli.desktop_zcode_processes = desktop_stub
            zcode_common.zcode_cli_processes = cli_procs_stub
            zcode_common.headless_zcode_processes = headless_stub
        check(
            "desktop + headless zcode.cjs running still blocks cleanup",
            r["result"] == "lock_preflight" and os.path.isdir(pf_lock) and "headless" in r["detail"],
        )
        os.rmdir(pf_lock)
        # G1d5: 桌面端 + 其自身的 presence 行（桌面端常驻）→ allow-desktop-clean 仍可清理（只认 headless zcode.cjs）
        os.makedirs(pf_lock, exist_ok=True)
        os.utime(pf_lock, (old_ts, old_ts))
        zcode_common.desktop_zcode_processes = desk_running
        zcode_cli.desktop_zcode_processes = desk_running
        zcode_common.zcode_cli_processes = lambda: {"ok": True, "running": True, "pids": [23456], "patterns": ["zcode-cli"]}
        zcode_common.live_presence_pids = lambda: [{"sessionId": "sess_x", "ownerId": "o", "processId": os.getpid()}]
        try:
            repo_g1d5 = fresh_repo("repo-pf-desklive")
            r = zcode_cli.cmd_run_round(
                ns(repo=repo_g1d5, allow_desktop_clean=True, desktop_lock_min_age_sec=5.0)
            )
        finally:
            zcode_common.desktop_zcode_processes = desktop_stub
            zcode_cli.desktop_zcode_processes = desktop_stub
            zcode_common.zcode_cli_processes = cli_procs_stub
            zcode_common.live_presence_pids = orig_live_presence
        check(
            "allow-desktop-clean ignores desktop presence rows -> done",
            r["result"] == "done" and not os.path.exists(pf_lock),
        )
        os.rmdir(pf_lock) if os.path.isdir(pf_lock) else None
        # G1e: 活跃会话进程 → 不自动清理
        os.makedirs(pf_lock, exist_ok=True)
        os.utime(pf_lock, (old_ts, old_ts))
        zcode_common.live_presence_pids = lambda: [{"sessionId": "sess_x", "ownerId": "o", "processId": os.getpid()}]
        try:
            repo_g1e = fresh_repo("repo-pf-presence")
            r = zcode_cli.cmd_run_round(ns(repo=repo_g1e))
        finally:
            zcode_common.live_presence_pids = orig_live_presence
        check(
            "live presence prevents auto-clean",
            r["result"] == "lock_preflight" and os.path.isdir(pf_lock) and "活跃会话" in r["detail"],
        )
        os.rmdir(pf_lock)
        # G1f: 存活 CLI 进程 → 不自动清理
        os.makedirs(pf_lock, exist_ok=True)
        os.utime(pf_lock, (old_ts, old_ts))
        zcode_common.zcode_cli_processes = lambda: {"ok": True, "running": True, "pids": [23456], "patterns": ["zcode.cjs"]}
        try:
            repo_g1f = fresh_repo("repo-pf-cli")
            r = zcode_cli.cmd_run_round(ns(repo=repo_g1f))
        finally:
            zcode_common.zcode_cli_processes = cli_procs_stub
        check(
            "running zcode cli process prevents auto-clean",
            r["result"] == "lock_preflight" and os.path.isdir(pf_lock) and "CLI 进程" in r["detail"],
        )
        os.rmdir(pf_lock)
        # G1g: 回合结束后自动清理本轮 CLI 遗留的空锁（postClean）
        set_env(ZCODE_FAKE_CLI_MODE="make_locks")
        repo_g1g = fresh_repo("repo-pf-postclean")
        r = zcode_cli.cmd_run_round(ns(repo=repo_g1g))
        post = (r.get("preflight") or {}).get("postClean") or {}
        check(
            "post-round cleanup removes locks left by CLI",
            r["result"] == "done"
            and len(post.get("cleaned") or []) >= 2
            and not os.path.exists(os.path.join(fake_home, "agents", "codereview.md.lock"))
            and not os.path.exists(os.path.join(fake_home, "v2", "credentials.json.keyring.lock")),
        )
        set_env(ZCODE_FAKE_CLI_MODE="ok")

        # G1h: 全局排队锁（D9）：另一项目持有 → global_lock_busy 且不发送；--wait-lock-sec 排队成功；超时 global_lock_timeout
        locker_code = (
            "import fcntl, sys, time\n"
            "f = open(sys.argv[1], 'a+')\n"
            "fcntl.flock(f, fcntl.LOCK_EX)\n"
            "f.seek(0); f.truncate(); f.write('{\"repo\":\"/other\",\"marker\":\"other\"}\\n'); f.flush()\n"
            "print('locked', flush=True)\n"
            "time.sleep(float(sys.argv[2]))\n"
        )
        holder = subprocess.Popen(
            [sys.executable, "-c", locker_code, global_lock, "2.0"], stdout=subprocess.PIPE, text=True
        )
        try:
            holder.stdout.readline()
            repo_g1h = fresh_repo("repo-globalbusy")
            err = expect_loop_error(lambda: zcode_cli.cmd_run_round(ns(repo=repo_g1h)))
            check(
                "global lock held -> global_lock_busy, no send",
                "global_lock_busy" in err
                and (load_state(repo_g1h)["pendingSend"] or {}).get("sentAtMs") is None,
            )
            t0 = time.time()
            r = zcode_cli.cmd_run_round(ns(repo=repo_g1h, wait_lock_sec=15.0))
            check(
                "wait-lock-sec queues until global lock free -> done",
                r["result"] == "done" and time.time() - t0 >= 1.0,
            )
        finally:
            holder.kill()
            holder.wait()
        holder2 = subprocess.Popen(
            [sys.executable, "-c", locker_code, global_lock, "3.0"], stdout=subprocess.PIPE, text=True
        )
        try:
            holder2.stdout.readline()
            repo_g1h2 = fresh_repo("repo-globaltout")
            err = expect_loop_error(lambda: zcode_cli.cmd_run_round(ns(repo=repo_g1h2, wait_lock_sec=0.4)))
            check(
                "wait-lock-sec timeout -> global_lock_timeout, no send",
                "global_lock_timeout" in err
                and (load_state(repo_g1h2)["pendingSend"] or {}).get("sentAtMs") is None,
            )
        finally:
            holder2.kill()
            holder2.wait()
        gl = zcode_cli._global_lock_info()
        d_gl = zcode_cli.cmd_doctor(ns(repo=repo_g1h))
        check(
            "global lock released after round + doctor reports globalLock",
            gl.get("held") is False
            and d_gl.get("globalLock", {}).get("held") is False
            and d_gl["globalLock"]["path"] == global_lock,
        )

        # G1i: prompt 超长 → 落临时文件只传指针（marker 留首行）；回合结束后临时文件清理
        prompt_out = os.path.join(root, "fake-prompt.txt")
        set_env(ZCODE_LOOP_MAX_PROMPT_BYTES="200", ZCODE_FAKE_PROMPT_OUT=prompt_out)
        try:
            repo_g1i = fresh_repo("repo-promptfile")
            r = zcode_cli.cmd_run_round(ns(repo=repo_g1i))
            got_prompt = open(prompt_out, encoding="utf-8").read()
            meta_files_i = [
                f for f in os.listdir(os.path.join(repo_g1i, ".zcode-review-loop", "logs")) if f.endswith(".meta")
            ]
            meta_i = open(
                os.path.join(repo_g1i, ".zcode-review-loop", "logs", meta_files_i[0]), encoding="utf-8"
            ).read()
            tmp_path = got_prompt.split("已写入文件 ", 1)[1].split("。", 1)[0] if "已写入文件 " in got_prompt else ""
            marker_i = load_state(repo_g1i)["pendingSend"]["marker"]
            check(
                "long prompt -> temp file pointer, marker kept, temp cleaned",
                r["result"] == "done"
                and "已写入文件" in got_prompt
                and got_prompt.splitlines()[0] == marker_i
                and bool(tmp_path)
                and not os.path.exists(tmp_path)
                and '"mode": "file"' in meta_i,
            )
        finally:
            del_env("ZCODE_LOOP_MAX_PROMPT_BYTES", "ZCODE_FAKE_PROMPT_OUT")
        arg_inline, tmp_inline, meta_inline = zcode_common.prepare_cli_prompt("short", max_bytes=200)
        check(
            "short prompt stays inline",
            arg_inline == "short" and tmp_inline is None and meta_inline["mode"] == "inline",
        )

        # G1j: 失败冷却（D11）：quota_exceeded/rate_limited 后冷却期内拒绝 run-round；--force-cooldown 可立即重试并清除
        set_env(ZCODE_FAKE_CLI_MODE="quota_exit")
        repo_g1j = fresh_repo("repo-cooldown")
        r = zcode_cli.cmd_run_round(ns(repo=repo_g1j))
        st_j = load_state(repo_g1j)
        fc_j = st_j.get("failureCooldown") or {}
        check(
            "quota_exceeded sets failureCooldown and status exposes it",
            r["result"] == "quota_exceeded"
            and fc_j.get("result") == "quota_exceeded"
            and int(fc_j.get("untilMs") or 0) > now_ms()
            and (loop_state.cmd_status(ns(repo=repo_g1j)).get("failureCooldown") or {}).get("remainingSec", 0) > 0,
        )
        loop_state.cmd_resume(ns(repo=repo_g1j))
        check(
            "resume during cooldown mentions remaining cooldown",
            "冷却" in (load_state(repo_g1j)["nextAction"] or ""),
        )
        loop_state.cmd_prepare_send(ns(repo=repo_g1j, kind="initial"))
        set_env(ZCODE_FAKE_CLI_MODE="ok")
        err = expect_loop_error(lambda: zcode_cli.cmd_run_round(ns(repo=repo_g1j)))
        check(
            "run-round during cooldown refused (cooldown_active)",
            "cooldown_active" in err
            and (load_state(repo_g1j)["pendingSend"] or {}).get("sentAtMs") is None,
        )
        r = zcode_cli.cmd_run_round(ns(repo=repo_g1j, force_cooldown=True))
        st_j = load_state(repo_g1j)
        check(
            "force-cooldown retries and clears failureCooldown on done",
            r["result"] == "done" and "failureCooldown" not in st_j,
        )
        set_env(ZCODE_FAKE_CLI_MODE="rate_limit_3")
        repo_g1j2 = fresh_repo("repo-cooldown-rl")
        r = zcode_cli.cmd_run_round(ns(repo=repo_g1j2, poll=0.2))
        check(
            "rate_limited sets failureCooldown",
            r["result"] == "rate_limited"
            and (load_state(repo_g1j2).get("failureCooldown") or {}).get("result") == "rate_limited",
        )
        check(
            "expired cooldown ignored",
            zcode_common.active_failure_cooldown({"failureCooldown": {"untilMs": now_ms() - 1}}) is None,
        )
        set_env(ZCODE_FAKE_CLI_MODE="ok")

        # G2: 非空活锁 + 0 字节锁文件 → 不阻断，run 正常 done
        bot_lock = os.path.join(fake_home, "v2", "bots-runtime-locks", "weixin-polling", "abc123.lock")
        os.makedirs(bot_lock, exist_ok=True)
        with open(os.path.join(bot_lock, "owner.json"), "w") as f:
            f.write("{}")
        os.makedirs(os.path.join(fake_home, "computer-use"), exist_ok=True)
        open(os.path.join(fake_home, "computer-use", ".zcode-cua-helper-install.lock"), "w").close()
        repo_g2 = fresh_repo("repo-liveok")
        r = zcode_cli.cmd_run_round(ns(repo=repo_g2))
        check("live bot lock + 0-byte lock file do not block", r["result"] == "done")
        d_g2 = zcode_cli.cmd_doctor(ns(repo=repo_g2))
        check(
            "doctor locksBlocking false + new keys present",
            d_g2["locksBlocking"] is False
            and "desktopRunning" in d_g2 and "runtimeResidue" in d_g2 and "pgrepOk" in d_g2
            and d_g2["runtimeResidue"] is not None and d_g2["runtimeResidue"]["runPidAlive"] is False,
        )

        # G4: 假 pgrep（PATH 前置）→ 默认只 warning 仍 done；--require-no-desktop → lock_preflight
        bindir = os.path.join(root, "bin")
        os.makedirs(bindir, exist_ok=True)
        fake_pgrep = os.path.join(bindir, "pgrep")
        with open(fake_pgrep, "w") as f:
            f.write("#!/bin/sh\necho 12345\n")
        os.chmod(fake_pgrep, 0o755)
        old_path = os.environ.get("PATH")
        zcode_common.desktop_zcode_processes = orig_desktop
        zcode_cli.desktop_zcode_processes = orig_desktop
        os.environ["PATH"] = bindir + os.pathsep + (old_path or "")
        try:
            repo_g4 = fresh_repo("repo-desktop")
            r = zcode_cli.cmd_run_round(ns(repo=repo_g4))
            check(
                "desktop running only warns (round done)",
                r["result"] == "done" and (r.get("preflight") or {}).get("desktop", {}).get("running") is True,
            )
            repo_g4b = fresh_repo("repo-desktop2")
            r = zcode_cli.cmd_run_round(ns(repo=repo_g4b, require_no_desktop=True))
            check(
                "require-no-desktop -> lock_preflight",
                r["result"] == "lock_preflight" and "桌面端" in r["detail"],
            )
        finally:
            zcode_common.desktop_zcode_processes = desktop_stub
            zcode_cli.desktop_zcode_processes = desktop_stub
            if old_path is None:
                os.environ.pop("PATH", None)
            else:
                os.environ["PATH"] = old_path

        # G5: quota 经 stderr → 看门狗首击即杀，diag.lastError 含原文
        repo_g5 = fresh_repo("repo-quota")
        set_env(ZCODE_FAKE_CLI_MODE="quota_stderr")
        r = zcode_cli.cmd_run_round(ns(repo=repo_g5))
        check(
            "quota_stderr -> quota_exceeded quickly with diag",
            r["result"] == "quota_exceeded"
            and "预扣费额度" in ((r.get("diag") or {}).get("stderr") or {}).get("lastError", ""),
        )
        check(
            "quota pauseReason prefix + persisted diag",
            (load_state(repo_g5).get("pauseReason") or "").startswith("quota_exceeded")
            and "预扣费额度" in (((load_state(repo_g5)["pendingSend"] or {}).get("diag") or {}).get("stderr") or {}).get("lastError", ""),
        )

        # G6: quota 经 rollout 结构化 error → quota_exceeded
        repo_g6 = fresh_repo("repo-quotaroll")
        set_env(
            ZCODE_FAKE_CLI_MODE="quota_rollout",
            ZCODE_FAKE_ROLLOUT=os.path.join(rollout_dir, "model-io-sess_q-1.jsonl"),
        )
        r = zcode_cli.cmd_run_round(ns(repo=repo_g6))
        check("quota_rollout -> quota_exceeded", r["result"] == "quota_exceeded")
        del_env("ZCODE_FAKE_ROLLOUT")

        # G7: 单次限流放行；持续限流击杀
        set_env(ZCODE_FAKE_CLI_MODE="rate_limit_1")
        repo_g7 = fresh_repo("repo-rate1")
        r = zcode_cli.cmd_run_round(ns(repo=repo_g7))
        check("single rate-limit warning -> done", r["result"] == "done")
        pidfile_g7 = os.path.join(root, "r3.pid")
        set_env(ZCODE_FAKE_CLI_MODE="rate_limit_3", ZCODE_FAKE_PIDFILE=pidfile_g7)
        repo_g7b = fresh_repo("repo-rate3")
        r = zcode_cli.cmd_run_round(ns(repo=repo_g7b))
        check("sustained rate limit -> rate_limited", r["result"] == "rate_limited")
        r3pid = int(open(pidfile_g7).read().strip())
        dead = False
        for _ in range(40):
            try:
                os.kill(r3pid, 0)
                time.sleep(0.25)
            except ProcessLookupError:
                dead = True
                break
        check("rate_limited killed process group", dead)
        del_env("ZCODE_FAKE_PIDFILE")

        # G8: 运行中 401 → login_required；快速退出的 quota 走退出后分类
        set_env(ZCODE_FAKE_CLI_MODE="auth_runtime")
        repo_g8 = fresh_repo("repo-authrt")
        r = zcode_cli.cmd_run_round(ns(repo=repo_g8))
        check("auth_runtime -> login_required", r["result"] == "login_required")
        set_env(ZCODE_FAKE_CLI_MODE="quota_exit")
        repo_g8b = fresh_repo("repo-quotaexit")
        r = zcode_cli.cmd_run_round(ns(repo=repo_g8b))
        check("quota_exit fast fail classified after exit", r["result"] == "quota_exceeded")
        # 额度错误只在 rollout 结构化 error、stderr 为空、随后立刻退出 → 退出后分类走 rollout
        repo_g8c = fresh_repo("repo-quotarollexit")
        set_env(
            ZCODE_FAKE_CLI_MODE="quota_rollout_exit",
            ZCODE_FAKE_ROLLOUT=os.path.join(rollout_dir, "model-io-sess_qe-1.jsonl"),
        )
        r = zcode_cli.cmd_run_round(ns(repo=repo_g8c))
        check(
            "rollout-only quota error on fast exit -> quota_exceeded",
            r["result"] == "quota_exceeded"
            and ("rollout error" in r.get("detail", "") or "rollout 报告" in r.get("detail", "")),
        )
        del_env("ZCODE_FAKE_ROLLOUT")
        set_env(ZCODE_FAKE_CLI_MODE="ok")

        # RolloutTail 单元：单行 >1MB 不卡死增量扫描；type!=model_io 不计入 turns；顶层 model 字段生效
        big_roll = os.path.join(root, "big-roll.jsonl")
        with open(big_roll, "wb") as f:
            # 先写一条 1.2MB 的「未写完」行（无结尾换行），模拟大行跨多次轮询
            f.write(
                b'{"type":"model_io","requestId":"big1","model":{"providerId":"p","modelId":"m"},'
                b'"request":{"messages":[]},"response":{"finishReason":"tool-calls"},"pad":"'
                + b"x" * (1200 * 1024)
            )
        tail_big = zcode_common.RolloutTail(big_roll)
        check(
            "big line: polls before newline return empty",
            tail_big.poll() == [] and tail_big.poll() == [] and tail_big.lines == 0,
        )
        with open(big_roll, "a", encoding="utf-8") as f:
            f.write('"}\n')  # 补全大行
            f.write(
                json.dumps(
                    {"type": "model_io", "requestId": "big2", "error": {"message": "insufficient_user_quota: 预扣费额度失败"}}
                )
                + "\n"
            )
            f.write(json.dumps({"type": "title", "response": {"finishReason": "stop", "text": "标题"}}) + "\n")
        got = tail_big.poll()
        check(
            "big line drained + error captured + model field + title not counted",
            tail_big.lines == 2
            and tail_big.errors and tail_big.errors[-1]["kind"] == "quota_exceeded"
            and tail_big.model == "p/m"
            and len(got) == 3,
        )

        # G9: done 轮 diag 内容与 fake rollout 一致
        repo_g9 = fresh_repo("repo-diag")
        set_env(
            ZCODE_FAKE_CLI_MODE="sleep_then_ok",
            ZCODE_FAKE_ROLLOUT=os.path.join(rollout_dir, "model-io-sess_diag-1.jsonl"),
        )
        r = zcode_cli.cmd_run_round(ns(repo=repo_g9))
        diag = r.get("diag") or {}
        check(
            "diag rollout stats match fake rollout",
            r["result"] == "done"
            and (diag.get("rollout") or {}).get("lines") == 2
            and (diag.get("rollout") or {}).get("toolCalls") == 1
            and diag.get("model") == "prov-a/model-a$max",
        )
        check(
            "diag persisted to pendingSend",
            (((load_state(repo_g9)["pendingSend"] or {}).get("diag") or {}).get("rollout") or {}).get("lines") == 2,
        )
        del_env("ZCODE_FAKE_ROLLOUT")

        # G10: PAUSE_NEXT_ACTIONS 新枚举 + apply_round_result quota → paused
        for key in ("quota_exceeded", "rate_limited", "lock_preflight", "stopped", "model_mismatch"):
            check(f"PAUSE_NEXT_ACTIONS has {key}", key in loop_state.PAUSE_NEXT_ACTIONS)
        repo_g10 = fresh_repo("repo-applyq")
        r = loop_state.apply_round_result(repo_g10, load_state(repo_g10), result="quota_exceeded", detail="额度用尽")
        check(
            "apply_round_result quota_exceeded -> paused",
            r["phase"] == "paused" and (load_state(repo_g10).get("pauseReason") or "").startswith("quota_exceeded"),
        )

        # G11: 后台 run-round + stop → paused(stopped)、组死、run.pid ended、标志已清、只写一次结果
        repo_g11 = fresh_repo("repo-stop")
        set_limits(repo_g11, stallQuietSec=600, roundTimeoutSec=1200)
        pidfile_g11 = os.path.join(root, "stop.pid")
        set_env(ZCODE_FAKE_CLI_MODE="long_sleep", ZCODE_FAKE_PIDFILE=pidfile_g11)
        proc_g11 = subprocess.Popen(
            [sys.executable, os.path.join(SCRIPT_DIR, "zcode_cli.py"), "run-round", "--repo", repo_g11],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        started_g11 = time.time()
        for _ in range(60):
            if os.path.exists(pidfile_g11):
                break
            time.sleep(0.2)
        check("long_sleep child started", os.path.exists(pidfile_g11) and time.time() - started_g11 < 12)
        r = zcode_cli.cmd_stop(ns(repo=repo_g11, wait=10))
        rep = r.get("stopReport") or {}
        st = load_state(repo_g11)
        check(
            "stop -> paused(stopped) via run-round",
            r["ok"] is True and r.get("alreadyStopped") is False
            and st["phase"] == "paused" and (st["pendingSend"] or {}).get("result") == "stopped"
            and rep.get("runPidEnded") is True,
        )
        pidf_g11 = read_pid_file(repo_g11)
        check(
            "stop: child dead + run.pid ended + stop flag cleared",
            pidf_g11 and bool(pidf_g11.get("endedAt"))
            and not pgid_alive(int(pidf_g11.get("childPgid") or 0))
            and not os.path.exists(stop_flag_path(repo_g11)),
        )
        proc_g11.wait(timeout=30)
        round_logs_g11 = [
            f for f in os.listdir(os.path.join(repo_g11, ".zcode-review-loop", "logs"))
            if f.startswith("round-initial-r0-") and f.endswith(".json")
        ]
        check("single result written by original run-round", len(round_logs_g11) == 1)
        del_env("ZCODE_FAKE_PIDFILE")

        # G12: 手写 run.pid（python 已死、child 活）→ stop 杀组并兜底落 stopped
        repo_g12 = fresh_repo("repo-stop2")
        sleeper_g12 = subprocess.Popen(["sleep", "30"], start_new_session=True)
        dead_proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
        dead_pid = dead_proc.pid
        dead_proc.kill()
        dead_proc.wait()
        write_pid_file(
            repo_g12,
            {
                "pythonPid": dead_pid, "childPid": sleeper_g12.pid, "childPgid": sleeper_g12.pid,
                "marker": (load_state(repo_g12)["pendingSend"] or {}).get("marker"),
                "kind": "initial", "round": 0, "sessionId": None,
                "startedAt": iso_now(), "endedAt": None, "endResult": None,
            },
        )
        st = load_state(repo_g12)
        st["pendingSend"]["sentAtMs"] = now_ms() - 1000
        st["phase"] = "zcode_working"
        save_state(repo_g12, st)
        r = zcode_cli.cmd_stop(ns(repo=repo_g12, wait=3))
        rep = r.get("stopReport") or {}
        time.sleep(0.3)
        # 注意：被杀的 sleep 是本进程子进程，不 reap 会变僵尸令 kill(pid,0) 仍成功；用 poll() 收割后判定
        sleeper_g12.poll()
        time.sleep(0.2)
        st = load_state(repo_g12)
        check(
            "stop with dead python kills child group and finalizes stopped",
            sleeper_g12.poll() is not None and st["phase"] == "paused"
            and (st["pendingSend"] or {}).get("result") == "stopped"
            and sleeper_g12.pid in (rep.get("killedGroups") or []),
        )

        # G13: 空闲 stop → alreadyStopped，state 不动
        repo_g13 = fresh_repo("repo-stop3")
        state_file = os.path.join(repo_g13, ".zcode-review-loop", "state.json")
        before = open(state_file, "rb").read()
        r = zcode_cli.cmd_stop(ns(repo=repo_g13, wait=5))
        after = open(state_file, "rb").read()
        check("idle stop -> alreadyStopped, state untouched", r.get("alreadyStopped") is True and before == after)

        # G13b: 锁被占用但 run.pid 未就绪（run-round 启动窗口）→ pending 且不清除标志
        repo_g13b = fresh_repo("repo-stop4")
        lockpath_g13b = os.path.join(repo_g13b, ".zcode-review-loop", "run.lock")
        locker_g13b = subprocess.Popen([sys.executable, "-c", FAKE_LOCKER, lockpath_g13b], stderr=subprocess.PIPE)
        try:
            locker_g13b.stderr.readline()  # 等 'locked'
            r = zcode_cli.cmd_stop(ns(repo=repo_g13b, wait=3))
            check(
                "stop during startup window -> pending, flag kept for watchdog",
                r.get("pending") is True and os.path.exists(stop_flag_path(repo_g13b)),
            )
        finally:
            locker_g13b.kill()
            locker_g13b.wait()
            zcode_common.clear_stop_flag(repo_g13b)

        # G14: _assert_session_idle 新顺序（presence / run.pid）
        repo_g14 = fresh_repo("repo-presence")
        st = load_state(repo_g14)
        st["session"]["id"] = "sess_pres-1"
        st["session"]["rolloutPath"] = os.path.join(rollout_dir, "model-io-sess_pres-1.jsonl")
        save_state(repo_g14, st)
        add_presence(db_path, "sess_pres-1", "owner-self", os.getpid())
        err = expect_loop_error(lambda: zcode_cli._assert_session_idle(load_state(repo_g14), repo_g14))
        check("presence alive pid -> session_busy", "session_busy" in err)
        st["session"]["id"] = "sess_pres-2"
        save_state(repo_g14, st)
        add_presence(db_path, "sess_pres-2", "owner-dead", 999999)
        zcode_cli._assert_session_idle(load_state(repo_g14), repo_g14)
        check("presence dead pid does not block", True)
        sleeper_g14 = subprocess.Popen(["sleep", "20"], start_new_session=True)
        write_pid_file(
            repo_g14,
            {"pythonPid": 0, "childPid": sleeper_g14.pid, "childPgid": sleeper_g14.pid,
             "marker": "x", "kind": "initial", "round": 0, "sessionId": None,
             "startedAt": iso_now(), "endedAt": None, "endResult": None},
        )
        err = expect_loop_error(lambda: zcode_cli._assert_session_idle(load_state(repo_g14), repo_g14))
        check("live run.pid child -> session_busy with stop hint", "session_busy" in err and "stop" in err)
        sleeper_g14.kill()
        sleeper_g14.wait()

        # G16: init --model 校验
        repo_g16 = make_repo(os.path.join(root, "repo-model"))
        add_session(db_path, repo_g16, "sess_mdl-1", "模型会话")
        add_session_entry(db_path, "sess_mdl-1", "prov-a/model-a$max")
        err = expect_loop_error(lambda: do_init(ns(repo=repo_g16, session="new", mode="auto", model="prov-a/model-a")))
        check("init new + --model rejected", "--model" in err and "attach" in err)
        err = expect_loop_error(lambda: do_init(ns(repo=repo_g16, session="sess_mdl-1", mode="auto", model="other/x")))
        check("attach --model mismatch rejected", "不符" in err)
        err = expect_loop_error(lambda: do_init(ns(repo=repo_g16, session="sess_mdl-1", mode="auto", model="foo")))
        check("attach --model bad format rejected", "provider/model" in err)
        init_g16 = do_init(ns(repo=repo_g16, session="sess_mdl-1", mode="auto", model="prov-a/model-a"))
        check(
            "attach --model consistent ok, model captured",
            init_g16["session"]["modelExpected"] == "prov-a/model-a"
            and init_g16["session"]["model"] == "prov-a/model-a$max",
        )

        # G17: done 后记录实际模型；require-model 不符 → model_mismatch；不 require → warning
        repo_g17 = fresh_repo("repo-modelrec")
        set_env(
            ZCODE_FAKE_CLI_MODE="sleep_then_ok",
            ZCODE_FAKE_ROLLOUT=os.path.join(rollout_dir, "model-io-sess_modelrec-1.jsonl"),
        )
        r = zcode_cli.cmd_run_round(ns(repo=repo_g17))
        check(
            "actual model recorded on done",
            r["result"] == "done" and load_state(repo_g17)["session"]["model"] == "prov-a/model-a$max",
        )
        repo_g17b = make_repo(os.path.join(root, "repo-mm"))
        add_session(db_path, repo_g17b, "sess_mm-1", "模型不符会话")
        do_init(ns(repo=repo_g17b, session="sess_mm-1", mode="auto", model="other/x$high", require_model=True))
        loop_state.cmd_prepare_send(ns(repo=repo_g17b, kind="initial"))
        set_env(
            ZCODE_FAKE_EXPECT_RESUME="sess_mm-1",
            ZCODE_FAKE_ROLLOUT=os.path.join(rollout_dir, "model-io-sess_mm-1.jsonl"),
        )
        r = zcode_cli.cmd_run_round(ns(repo=repo_g17b))
        check(
            "require-model mismatch -> model_mismatch pause",
            r["result"] == "model_mismatch" and load_state(repo_g17b)["phase"] == "paused",
        )
        repo_g17c = make_repo(os.path.join(root, "repo-mw"))
        add_session(db_path, repo_g17c, "sess_mw-1", "模型告警会话")
        do_init(ns(repo=repo_g17c, session="sess_mw-1", mode="auto", model="other/x"))
        loop_state.cmd_prepare_send(ns(repo=repo_g17c, kind="initial"))
        set_env(
            ZCODE_FAKE_EXPECT_RESUME="sess_mw-1",
            ZCODE_FAKE_ROLLOUT=os.path.join(rollout_dir, "model-io-sess_mw-1.jsonl"),
        )
        r = zcode_cli.cmd_run_round(ns(repo=repo_g17c))
        st = load_state(repo_g17c)
        check(
            "model mismatch without require -> done + modelWarning",
            r["result"] == "done" and "不符" in ((st["pendingSend"] or {}).get("modelWarning") or ""),
        )
        del_env("ZCODE_FAKE_EXPECT_RESUME", "ZCODE_FAKE_ROLLOUT")
        set_env(ZCODE_FAKE_CLI_MODE="ok")

        # G18: sessions 输出 model
        sess_out = zcode_session.cmd_sessions(ns(workspace=repo_g16, all=False, model=None, since=None))
        row = next((s for s in sess_out["sessions"] if s["id"] == "sess_mdl-1"), None)
        check("sessions output model from session_entry", row is not None and row["model"] == "prov-a/model-a$max")
        filt = zcode_session.cmd_sessions(ns(workspace=repo_g16, all=False, model="prov-a", since=None))
        check("sessions --model filter", any(s["id"] == "sess_mdl-1" for s in filt["sessions"]))

        # ============ H: 批2（运维与归属） ============
        # H1: 已有 state 再 init 被拒；--force 覆盖且 reviews/logs 保留
        repo_h1 = fresh_repo("repo-initforce")
        err = expect_loop_error(lambda: do_init(ns(repo=repo_h1, session="new", mode="auto")))
        check("re-init refused without --force", "已有循环状态" in err and "reset" in err)
        with open(os.path.join(repo_h1, ".zcode-review-loop", "reviews", "keep.md"), "w") as f:
            f.write("# keep")
        with open(os.path.join(repo_h1, ".zcode-review-loop", "logs", "keep.log"), "w") as f:
            f.write("keep")
        init_h1 = do_init(ns(repo=repo_h1, session="new", mode="auto", force=True))
        check(
            "init --force keeps reviews/logs",
            init_h1["ok"]
            and os.path.isfile(os.path.join(repo_h1, ".zcode-review-loop", "reviews", "keep.md"))
            and os.path.isfile(os.path.join(repo_h1, ".zcode-review-loop", "logs", "keep.log")),
        )

        # H2: reset --archive 归档/清理/保留 initial-task-source.md；活 run.pid 拒绝
        repo_h2 = fresh_repo("repo-reset")
        write_pid_file(
            repo_h2,
            {"pythonPid": 0, "childPid": 0, "childPgid": 0, "marker": "x", "kind": "initial",
             "round": 0, "sessionId": None, "startedAt": iso_now(),
             "endedAt": "2026-12-22T00:00:00+0800", "endResult": "done"},
        )
        os.makedirs(os.path.join(repo_h2, ".zcode-review-loop", "prompts"), exist_ok=True)
        with open(os.path.join(repo_h2, ".zcode-review-loop", "prompts", "initial-task-source.md"), "w") as f:
            f.write("source-of-truth")
        loop_id_h2 = load_state(repo_h2)["loopId"]
        r = loop_state.cmd_reset(ns(repo=repo_h2, no_archive=False, force=False))
        hist = r.get("archivedTo")
        sd_h2 = os.path.join(repo_h2, ".zcode-review-loop")
        check(
            "reset archives state/reviews/logs/run.pid",
            bool(hist) and os.path.isfile(os.path.join(hist, "state.json"))
            and os.path.isdir(os.path.join(hist, "reviews"))
            and os.path.isfile(os.path.join(hist, "run.pid"))
            and loop_id_h2 in os.path.basename(hist),
        )
        check(
            "reset clears active files, preserves initial-task-source.md",
            not os.path.isfile(os.path.join(sd_h2, "state.json"))
            and not os.path.isfile(os.path.join(sd_h2, "run.pid"))
            and os.path.isfile(os.path.join(sd_h2, "prompts", "initial-task-source.md"))
            and r.get("preserved") == ["prompts/initial-task-source.md"],
        )
        init_h2 = do_init(ns(repo=repo_h2, session="new", mode="auto"))
        check("re-init after reset ok", init_h2["ok"] and init_h2["loopId"] != loop_id_h2)
        repo_h2b = fresh_repo("repo-reset2")
        sleeper_h2 = subprocess.Popen(["sleep", "15"], start_new_session=True)
        write_pid_file(
            repo_h2b,
            {"pythonPid": 0, "childPid": sleeper_h2.pid, "childPgid": sleeper_h2.pid, "marker": "x",
             "kind": "initial", "round": 0, "sessionId": None, "startedAt": iso_now(),
             "endedAt": None, "endResult": None},
        )
        err = expect_loop_error(lambda: loop_state.cmd_reset(ns(repo=repo_h2b, no_archive=False, force=False)))
        check("reset refuses while run.pid alive", "stop" in err)
        sleeper_h2.kill()
        sleeper_h2.wait()
        # --force 强行重置时保留 run.lock/run.pid（旧回合 flock 互斥仍有效，防双写 state）
        repo_h2c = fresh_repo("repo-reset3")
        sleeper_h2c = subprocess.Popen(["sleep", "15"], start_new_session=True)
        write_pid_file(
            repo_h2c,
            {"pythonPid": 0, "childPid": sleeper_h2c.pid, "childPgid": sleeper_h2c.pid, "marker": "x",
             "kind": "initial", "round": 0, "sessionId": None, "startedAt": iso_now(),
             "endedAt": None, "endResult": None},
        )
        open(os.path.join(repo_h2c, ".zcode-review-loop", "run.lock"), "w").close()
        r = loop_state.cmd_reset(ns(repo=repo_h2c, no_archive=False, force=True))
        sd_h2c = os.path.join(repo_h2c, ".zcode-review-loop")
        check(
            "reset --force while alive keeps run.lock/run.pid",
            r["ok"] and os.path.isfile(os.path.join(sd_h2c, "run.lock"))
            and os.path.isfile(os.path.join(sd_h2c, "run.pid"))
            and not os.path.isfile(os.path.join(sd_h2c, "state.json")),
        )
        sleeper_h2c.kill()
        sleeper_h2c.wait()

        # H3: write_files → done → rounds[0].changedFiles；基线脏文件不出现
        repo_h3 = make_repo(os.path.join(root, "repo-changes"))
        with open(os.path.join(repo_h3, "dirty.txt"), "w") as f:
            f.write("dirty-before\n")
        do_init(ns(repo=repo_h3, session="new", mode="auto", verify=["true"]))
        loop_state.cmd_prepare_send(ns(repo=repo_h3, kind="initial"))
        set_env(ZCODE_FAKE_CLI_MODE="ok")
        zcode_cli.cmd_run_round(ns(repo=repo_h3))
        next_review_round(repo_h3)
        set_env(ZCODE_FAKE_CLI_MODE="write_files")
        r = zcode_cli.cmd_run_round(ns(repo=repo_h3))
        st = load_state(repo_h3)
        cf = (st["rounds"][0] or {}).get("changedFiles") if st["rounds"] else None
        check(
            "changedFiles added/modified recorded",
            r["result"] == "done" and cf and cf.get("added") == ["fake-new.txt"] and cf.get("modified") == ["app.ts"],
        )
        check(
            "unchanged dirty baseline file not in changedFiles",
            bool(cf) and "dirty.txt" not in cf.get("added", []) and "dirty.txt" not in cf.get("modified", []),
        )

        # H4: write_files + stalled → pendingSend.changedFiles 非空、nextAction 提示半成品
        repo_h4 = fresh_repo("repo-changestall")
        set_limits(repo_h4, stallQuietSec=2, roundTimeoutSec=600)
        pidfile_h4 = os.path.join(root, "cs.pid")
        set_env(ZCODE_FAKE_CLI_MODE="write_files", ZCODE_FAKE_STALL="1", ZCODE_FAKE_PIDFILE=pidfile_h4)
        r = zcode_cli.cmd_run_round(ns(repo=repo_h4))
        st = load_state(repo_h4)
        cfp = (st["pendingSend"] or {}).get("changedFiles")
        check(
            "stalled with half-done changes recorded",
            r["result"] == "stalled" and bool(cfp) and (cfp.get("added") or cfp.get("modified"))
            and "changedFiles" in (st.get("nextAction") or ""),
        )
        del_env("ZCODE_FAKE_STALL", "ZCODE_FAKE_PIDFILE")
        set_env(ZCODE_FAKE_CLI_MODE="ok")

        # H5: sidecar 运行中有 elapsedSec>0 与 pid；结束含 endedAt（sidecar 间隔 ≥5s，故睡 6.5s）
        repo_h5 = fresh_repo("repo-sidecar")
        set_env(ZCODE_FAKE_CLI_MODE="sleep_then_ok", ZCODE_FAKE_SLEEP_SEC="6.5")
        proc_h5 = subprocess.Popen(
            [sys.executable, os.path.join(SCRIPT_DIR, "zcode_cli.py"), "run-round", "--repo", repo_h5, "--poll", "0.3"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        sd_dir_h5 = os.path.join(repo_h5, ".zcode-review-loop", "logs")
        sidecar_seen = False
        for _ in range(80):
            if os.path.isdir(sd_dir_h5):
                for name in os.listdir(sd_dir_h5):
                    if not name.endswith(".meta.json"):
                        continue
                    try:
                        with open(os.path.join(sd_dir_h5, name), encoding="utf-8") as f:
                            sd_data = json.load(f)
                    except Exception:
                        continue
                    if sd_data.get("endedAt") is None and (sd_data.get("elapsedSec") or 0) > 0 and sd_data.get("pid"):
                        sidecar_seen = True
            if sidecar_seen:
                break
            if proc_h5.poll() is not None:
                break
            time.sleep(0.2)
        proc_h5.wait(timeout=60)
        final_side = None
        for name in os.listdir(sd_dir_h5):
            if name.endswith(".meta.json"):
                with open(os.path.join(sd_dir_h5, name), encoding="utf-8") as f:
                    final_side = json.load(f)
        check("sidecar observed mid-run with elapsedSec>0 and pid", sidecar_seen)
        check("final sidecar has endedAt", bool(final_side) and bool(final_side.get("endedAt")))
        del_env("ZCODE_FAKE_SLEEP_SEC")
        set_env(ZCODE_FAKE_CLI_MODE="ok")

        # H6: status 有 lastRound/residue/runtime/dirtyPreview
        summ = loop_state.cmd_status(ns(repo=repo_h3))
        check(
            "status has lastRound/residue/runtime/dirtyPreview",
            (summ.get("lastRound") or {}).get("result") == "done"
            and isinstance(summ.get("residue"), dict) and "runtime" in summ
            and "dirtyPreview" in (summ.get("baseline") or {})
            and summ.get("lastChangedFiles") == (summ.get("lastRound") or {}).get("changedFiles"),
        )

        # H7: verify 命令逐条执行
        repo_h7 = make_repo(os.path.join(root, "repo-verify"))
        do_init(ns(repo=repo_h7, session="new", mode="auto", verify=["true", "false"]))
        loop_state.cmd_prepare_send(ns(repo=repo_h7, kind="initial"))
        r = loop_state.cmd_verify(ns(repo=repo_h7, timeout_sec=30, only=None))
        check(
            "verify runs commands and counts pass/fail",
            r["passed"] == 1 and r["total"] == 2
            and r["results"][0]["exitCode"] == 0 and r["results"][1]["exitCode"] == 1,
        )
        check("verify does not change phase", load_state(repo_h7)["phase"] == "send_prepared")
        check("verify writes log file", os.path.isfile(os.path.join(repo_h7, r["logFile"])))
        err = expect_loop_error(lambda: loop_state.cmd_verify(ns(repo=repo_h7, timeout_sec=30, only=5)))
        check("verify --only out of range -> LoopError", "超出范围" in err)

        # H8: recover --verify（kept 不改写 / 升级 done 并附 verify）
        repo_h8 = make_repo(os.path.join(root, "repo-recv"))
        do_init(ns(repo=repo_h8, session="new", mode="auto", verify=["true"]))
        pc_h8 = loop_state.cmd_prepare_send(ns(repo=repo_h8, kind="initial"))
        st = load_state(repo_h8)
        st["pendingSend"]["sentAtMs"] = now_ms() - 5000
        st["pendingSend"]["completedAtMs"] = now_ms() - 4000
        st["pendingSend"]["result"] = "stopped"
        st["phase"] = "paused"
        st["session"]["id"] = "sess_recv-1"
        st["session"]["rolloutPath"] = os.path.join(rollout_dir, "model-io-sess_recv-1.jsonl")
        save_state(repo_h8, st)
        append_rollout(rollout_dir, "sess_recv-1", "req-recv1", pc_h8["marker"], "tool-calls", "working")
        r = zcode_cli.cmd_recover(ns(repo=repo_h8, verify=True))
        check("recover kept stopped result (no downgrade)", r.get("kept") is True and r["result"] == "stopped")
        check(
            "recover --verify attached and persisted",
            "verify" in r and r["verify"]["passed"] == 1
            and bool((load_state(repo_h8)["pendingSend"] or {}).get("verify")),
        )
        repo_h8b = make_repo(os.path.join(root, "repo-recv2"))
        do_init(ns(repo=repo_h8b, session="new", mode="auto", verify=["true"]))
        pc_h8b = loop_state.cmd_prepare_send(ns(repo=repo_h8b, kind="initial"))
        st = load_state(repo_h8b)
        st["pendingSend"]["sentAtMs"] = now_ms() - 5000
        st["pendingSend"]["completedAtMs"] = now_ms() - 4000
        st["pendingSend"]["result"] = "interrupted"
        st["phase"] = "paused"
        st["session"]["id"] = "sess_recv-2"
        st["session"]["rolloutPath"] = os.path.join(rollout_dir, "model-io-sess_recv-2.jsonl")
        save_state(repo_h8b, st)
        append_rollout(rollout_dir, "sess_recv-2", "req-recv2", pc_h8b["marker"], "stop", "其实完成了")
        r = zcode_cli.cmd_recover(ns(repo=repo_h8b, verify=True))
        check(
            "recover upgrades to done when rollout finished",
            r["result"] == "done" and "verify" in r and "verify: 1/1" in r.get("detail", ""),
        )

        # H9: init --baseline-verify 写 baseline.verifyHealth
        repo_h9 = make_repo(os.path.join(root, "repo-bv"))
        do_init(ns(repo=repo_h9, session="new", mode="auto", verify=["true"], baseline_verify=True))
        st = load_state(repo_h9)
        check(
            "init --baseline-verify writes verifyHealth",
            (st["baseline"].get("verifyHealth") or {}).get("passed") == 1,
        )

        # H10: 模型汇报信息 modelInfo（服务商 / 模型 / 强度）
        os.makedirs(os.path.join(fake_home, "v2"), exist_ok=True)
        with open(os.path.join(fake_home, "v2", "provider_config.json"), "w", encoding="utf-8") as f:
            json.dump(
                {
                    "schemaVersion": 1,
                    "config": {
                        "providerConfigRules": {
                            "providerRules": [
                                {"providerId": "prov-a", "providerName": "测试服务商", "config": {}}
                            ]
                        },
                        "defaultModelSelection": {
                            "providerId": "prov-a",
                            "modelId": "model-a",
                            "options": {"reasoningLevel": "max"},
                        },
                    },
                },
                f,
                ensure_ascii=False,
            )
        mi = zcode_common.format_model_info("prov-a/model-a$max")
        check(
            "format_model_info parses provider/model/level + display name",
            mi["providerId"] == "prov-a"
            and mi["providerName"] == "测试服务商"
            and mi["modelId"] == "model-a"
            and mi["reasoningLevel"] == "max"
            and "测试服务商（prov-a）" in mi["display"]
            and "强度 max" in mi["display"],
        )
        mi_none = zcode_common.format_model_info(None)
        check(
            "format_model_info missing -> 未知 not fabricated",
            mi_none["raw"] is None
            and "未知" in mi_none["display"]
            and mi_none["providerId"] is None
            and mi_none["modelId"] is None
            and mi_none["reasoningLevel"] is None,
        )
        repo_h10 = make_repo(os.path.join(root, "repo-modelinfo"))
        do_init(ns(repo=repo_h10, session="new", mode="auto"))
        pc_h10 = loop_state.cmd_prepare_send(ns(repo=repo_h10, kind="initial"))
        check(
            "prepare-send modelInfo predicted from defaultModelSelection",
            pc_h10["modelInfo"]["source"] == "provider_config.defaultModelSelection"
            and pc_h10["modelInfo"]["providerName"] == "测试服务商"
            and pc_h10["modelInfo"]["modelId"] == "model-a"
            and pc_h10["modelInfo"]["reasoningLevel"] == "max",
        )
        set_env(
            ZCODE_FAKE_CLI_MODE="sleep_then_ok",
            ZCODE_FAKE_ROLLOUT=os.path.join(rollout_dir, "model-io-sess_mi-1.jsonl"),
        )
        r = zcode_cli.cmd_run_round(ns(repo=repo_h10))
        summ_mi = loop_state.cmd_status(ns(repo=repo_h10))
        check(
            "run-round/status expose actual modelInfo + per-round model",
            r["result"] == "done"
            and r["modelInfo"]["providerName"] == "测试服务商"
            and r["modelInfo"]["modelId"] == "model-a"
            and r["modelInfo"]["reasoningLevel"] == "max"
            and summ_mi["modelInfo"]["display"] == r["modelInfo"]["display"]
            and (summ_mi.get("initial") or {}).get("model") == "prov-a/model-a$max",
        )
        del_env("ZCODE_FAKE_ROLLOUT")
        set_env(ZCODE_FAKE_CLI_MODE="ok")

    print(json.dumps({"ok": True, "checks": len(checks), "names": checks}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
