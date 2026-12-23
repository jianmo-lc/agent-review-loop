#!/usr/bin/env python3
"""Offline checks for the agy adapter + driver (fake agy CLI + synthetic history/DB files)."""
from __future__ import annotations

import json
import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from adapters import agy as ag  # noqa: E402
from common import load_state, now_ms  # noqa: E402
import driver  # noqa: E402
import loop_state  # noqa: E402
from tests import harness  # noqa: E402
from tests.harness import (  # noqa: E402
    del_env,
    do_init,
    expect_loop_error,
    make_repo,
    ns,
    set_env,
)

FAKE_AGY = r'''#!/usr/bin/env python3
import json, os, subprocess, sys, time

if "--version" in sys.argv:
    print("1.6.3-fake")
    sys.exit(0)

argv = sys.argv[1:]
opts = {"prompt": None, "sid": None, "model": None, "effort": None, "mode": None, "danger": False, "no_slash": False}
i = 0
while i < len(argv):
    a = argv[i]
    if a == "-p":
        opts["prompt"] = argv[i + 1]
        i += 2
    elif a in ("--conversation", "--model", "--effort", "--mode", "--output-format"):
        v = argv[i + 1]
        i += 2
        if a == "--conversation": opts["sid"] = v
        elif a == "--model": opts["model"] = v
        elif a == "--effort": opts["effort"] = v
        elif a == "--mode": opts["mode"] = v
    elif a == "--dangerously-skip-permissions":
        opts["danger"] = True
        i += 1
    elif a == "--disable-slash-commands":
        opts["no_slash"] = True
        i += 1
    else:
        i += 1
prompt = opts["prompt"] or ""
cwd = os.getcwd()
marker = prompt.splitlines()[0] if prompt else ""

if os.environ.get("AGY_FAKE_LOG"):
    with open(os.environ["AGY_FAKE_LOG"], "a", encoding="utf-8") as f:
        f.write(json.dumps({"sid": opts["sid"], "opts": opts, "marker": marker, "prompt": prompt, "cwd": cwd}, ensure_ascii=False) + "\n")

mode = os.environ.get("AGY_FAKE_MODE", "ok")
new_sid = os.environ.get("AGY_FAKE_NEW_SESSION_ID") or "11111111-2222-4333-8444-555555555555"
final_sid = opts["sid"] or new_sid

def emit(obj, code=0):
    print(json.dumps(obj, ensure_ascii=False), flush=True)
    sys.exit(code)

def touch_conv(session_id):
    home = os.environ.get("AGY_HOME") or os.path.expanduser("~/.gemini/antigravity-cli")
    d = os.path.join(home, "conversations")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f"{session_id}.db"), "wb") as f:
        f.write(b"fake-db")

if mode == "auth_error":
    sys.stderr.write("Authentication required. Please visit the URL to log in:\n  https://accounts.google.com/o/oauth2/auth?x=1\n")
    sys.stderr.flush()
    time.sleep(600)

if mode == "error_json":
    emit({"conversation_id": "", "status": "ERROR", "response": "", "error": "authentication failed or timed out"}, code=1)

if mode == "quota_json":
    emit({"conversation_id": final_sid, "status": "ERROR", "response": "", "error": "RESOURCE_EXHAUSTED: Individual quota reached. Please upgrade."}, code=1)

if mode == "exit_fail":
    sys.stderr.write("boom: subprocess failed\n")
    sys.exit(7)

if mode == "bad_json":
    print("not-json {{{")
    sys.exit(0)

if mode == "print_timeout":
    emit({"conversation_id": final_sid, "status": "SUCCESS", "response": "partial answer", "finished_reason": "print_timeout"})

if mode == "interrupted":
    emit({"conversation_id": final_sid, "status": "SUCCESS", "response": "partial answer", "finished_reason": "interrupted"})

if mode == "mismatch":
    emit({"conversation_id": "99999999-8888-4777-8666-555555555555", "status": "SUCCESS", "response": "实现完成\n测试通过"})

if mode == "no_session_id":
    emit({"status": "SUCCESS", "response": "done"})

if mode == "rate_limit_3":
    for i in range(3):
        sys.stderr.write(f"429 too many requests (attempt {i + 1})\n")
        sys.stderr.flush()
        time.sleep(0.4)
    time.sleep(600)

if mode == "hang":
    time.sleep(600)

if mode == "commit":
    with open(os.path.join(cwd, "committed-by-fake.txt"), "w") as f:
        f.write("committed\n")
    for cmd in (["add", "-A"], ["commit", "-qm", "fake commit"]):
        subprocess.run(["git", "-c", "user.email=f@x", "-c", "user.name=f"] + cmd, cwd=cwd, capture_output=True)

if mode == "write_files":
    with open(os.path.join(cwd, "fake-new.txt"), "w") as f:
        f.write("new file\n")
    with open(os.path.join(cwd, "app.ts"), "a") as f:
        f.write("\n// touched by fake agy\n")

if "probe.txt" in prompt:
    with open(os.path.join(cwd, "probe.txt"), "w") as f:
        f.write("ok\n")
else:
    with open(os.path.join(cwd, "fake-done.txt"), "w") as f:
        f.write("work done\n")
touch_conv(final_sid)
emit({"conversation_id": final_sid, "status": "SUCCESS", "response": "实现完成\n测试通过"})
'''


def run_checks(check, root):
    fake_cli = os.path.join(root, "fake_agy.py")
    with open(fake_cli, "w", encoding="utf-8") as f:
        f.write(FAKE_AGY)
    os.chmod(fake_cli, 0o755)
    agy_home = os.path.join(root, "agy-home")
    os.makedirs(os.path.join(agy_home, "conversations"), exist_ok=True)
    with open(os.path.join(agy_home, "history.jsonl"), "w") as f:
        f.write("")
    log_path = os.path.join(root, "agy-invocations.jsonl")
    set_env(
        AGY_CLI_PATH=fake_cli,
        AGY_HOME=agy_home,
        AGY_FAKE_LOG=log_path,
        AGY_FAKE_MODE="ok",
    )
    del_env("AGY_FAKE_NEW_SESSION_ID")
    harness.TASK = os.path.join(root, "plan.md")
    with open(harness.TASK, "w", encoding="utf-8") as f:
        f.write("# Task\nImplement feature X\n")

    def invocations():
        if not os.path.isfile(log_path):
            return []
        return [json.loads(l) for l in open(log_path, encoding="utf-8") if l.strip()]

    # ---- doctor / init ----
    r0 = make_repo(os.path.join(root, "repo-doc"))
    doc = driver.cmd_doctor(ns(repo=r0, executor="agy"))
    check(
        "doctor --executor agy reports binary/capabilities",
        doc["ok"] is True
        and doc["executor"] == "agy"
        and doc["executorLabel"] == "Antigravity CLI"
        and doc["cliVersion"] == "1.6.3-fake"
        and doc["capabilities"]["manual"] is False
        and doc["capabilities"]["rollout"] is False
        and doc["capabilities"]["modelActual"] is False,
    )

    repo = make_repo(os.path.join(root, "repo-agy"))
    init = do_init(ns(repo=repo, executor="agy", session="new", mode="auto", model="agy/gemini-2.5-pro$high"))
    st = load_state(repo)
    check(
        "init --executor agy persists executor/modelSelection/modelExpected",
        init["executor"] == "agy"
        and st["executor"] == "agy"
        and st["modelSelection"] == "agy/gemini-2.5-pro$high"
        and st["session"]["modelExpected"] == "agy/gemini-2.5-pro$high"
        and init["cliPath"] == os.path.abspath(fake_cli),
    )
    check(
        "init agy rejects attach session",
        "不支持 attach" in expect_loop_error(lambda: do_init(ns(repo=repo, executor="agy", session="sess_abc", force=True))),
    )
    check(
        "init agy rejects manual mode",
        "manual 模式仅 ZCode 支持" in expect_loop_error(lambda: do_init(ns(repo=repo, executor="agy", mode="manual", force=True))),
    )

    # ---- prepare-send: declared model info ----
    ps = loop_state.cmd_prepare_send(ns(repo=repo, kind="initial"))
    mi = ps["modelInfo"]
    check(
        "prepare-send modelInfo is declared/unverified for agy --model",
        mi["source"] == "declared"
        and mi["verified"] is False
        and mi["providerName"] == "Antigravity CLI"
        and mi["modelId"] == "gemini-2.5-pro"
        and mi["reasoningLevel"] == "high"
        and "（执行方声明，未实测）" in mi["display"],
    )

    # ---- first round happy path ----
    set_env(AGY_FAKE_NEW_SESSION_ID="11111111-2222-4333-8444-555555555555")
    r = driver.cmd_run_round(ns(repo=repo))
    inv = invocations()
    check(
        "agy first round done with session write-back",
        r["result"] == "done"
        and (load_state(repo).get("initial") or {}).get("sessionIdReturned") == "11111111-2222-4333-8444-555555555555"
        and load_state(repo)["session"]["id"] == "11111111-2222-4333-8444-555555555555"
        and load_state(repo)["phase"] == "review_pending",
    )
    check(
        "agy first round invoked -p <prompt> --output-format json with model/effort/mode/flags",
        inv
        and inv[0]["sid"] is None
        and inv[0]["opts"]["model"] == "gemini-2.5-pro"
        and inv[0]["opts"]["effort"] == "high"
        and inv[0]["opts"]["mode"] == "accept-edits"
        and inv[0]["opts"]["danger"] is True
        and inv[0]["opts"]["no_slash"] is True
        and inv[0]["marker"] == ps["marker"]
        and ps["marker"] in inv[0]["prompt"]
        and inv[0]["cwd"] == os.path.realpath(repo),
    )
    check(
        "agy first round records declared model (no actual model introspection)",
        r["modelInfo"]["source"] == "declared"
        and r["modelInfo"]["providerName"] == "Antigravity CLI"
        and r["modelInfo"]["modelId"] == "gemini-2.5-pro"
        and r["modelInfo"]["verified"] is False,
    )
    st = load_state(repo)
    check(
        "agy session conversation DB recorded and changedFiles tracked",
        bool(st["session"].get("rolloutPath"))
        and os.path.isfile(st["session"]["rolloutPath"])
        and "fake-done.txt" in (r.get("changedFiles") or {}).get("added", []),
    )

    # ---- second round resumes same conversation ----
    os.makedirs(os.path.join(repo, ".review-loop", "reviews"), exist_ok=True)
    with open(os.path.join(repo, ".review-loop", "reviews", "round-1.md"), "w") as f:
        f.write("# Round 1\n")
    loop_state.cmd_record_review(ns(repo=repo, round=1, must=1, should=0, nice=0, review_file=".review-loop/reviews/round-1.md"))
    ps2 = loop_state.cmd_prepare_send(ns(repo=repo, kind="review", round=1))
    set_env(AGY_FAKE_MODE="write_files")
    r2 = driver.cmd_run_round(ns(repo=repo))
    inv = invocations()
    check(
        "agy second round uses --conversation <sid>",
        r2["result"] == "done"
        and inv[-1]["sid"] == "11111111-2222-4333-8444-555555555555"
        and inv[-1]["marker"] == ps2["marker"]
        and "app.ts" in (r2.get("changedFiles") or {}).get("modified", [])
        and "fake-new.txt" in (r2.get("changedFiles") or {}).get("added", []),
    )

    # ---- failure paths ----
    def fresh_repo(name, **init_kw):
        rp = make_repo(os.path.join(root, name))
        do_init(ns(repo=rp, executor="agy", session="new", mode="auto", **init_kw))
        loop_state.cmd_prepare_send(ns(repo=rp, kind="initial"))
        return rp

    set_env(AGY_FAKE_MODE="auth_error")
    ra = fresh_repo("repo-auth")
    r = driver.cmd_run_round(ns(repo=ra, poll=0.2))
    check("agy auth prompt on stderr kills turn -> login_required", r["result"] == "login_required")

    set_env(AGY_FAKE_MODE="error_json")
    rej = fresh_repo("repo-errjson")
    r = driver.cmd_run_round(ns(repo=rej))
    check("agy ERROR json with authentication failed -> login_required", r["result"] == "login_required")

    set_env(AGY_FAKE_MODE="quota_json")
    rqj = fresh_repo("repo-quotajson")
    r = driver.cmd_run_round(ns(repo=rqj))
    check(
        "agy RESOURCE_EXHAUSTED quota json -> quota_exceeded + cooldown",
        r["result"] == "quota_exceeded" and load_state(rqj).get("failureCooldown") is not None,
    )

    set_env(AGY_FAKE_MODE="exit_fail")
    re_ = fresh_repo("repo-exit")
    r = driver.cmd_run_round(ns(repo=re_))
    check("agy non-zero exit without auth/quota -> cli_failed", r["result"] == "cli_failed" and "boom" in r["detail"])

    set_env(AGY_FAKE_MODE="bad_json")
    rb = fresh_repo("repo-badjson")
    r = driver.cmd_run_round(ns(repo=rb))
    check("agy empty/garbled output -> bad_json", r["result"] == "bad_json")

    set_env(AGY_FAKE_MODE="print_timeout")
    rpt = fresh_repo("repo-ptimeout")
    r = driver.cmd_run_round(ns(repo=rpt))
    check("agy finished_reason=print_timeout -> timeout", r["result"] == "timeout")

    set_env(AGY_FAKE_MODE="interrupted")
    ri = fresh_repo("repo-intr")
    r = driver.cmd_run_round(ns(repo=ri))
    check("agy finished_reason=interrupted -> interrupted", r["result"] == "interrupted")

    set_env(AGY_FAKE_MODE="mismatch")
    with open(os.path.join(repo, ".review-loop", "reviews", "round-2.md"), "w") as f:
        f.write("# Round 2\n")
    loop_state.cmd_record_review(ns(repo=repo, round=2, must=1, should=0, nice=0, review_file=".review-loop/reviews/round-2.md"))
    loop_state.cmd_prepare_send(ns(repo=repo, kind="review", round=2))
    r = driver.cmd_run_round(ns(repo=repo))
    check("agy second-turn conversation mismatch -> session_mismatch", r["result"] == "session_mismatch")

    set_env(AGY_FAKE_MODE="no_session_id")
    rn2 = fresh_repo("repo-nosid")
    r = driver.cmd_run_round(ns(repo=rn2))
    check("agy first round missing conversation_id -> no_session_id", r["result"] == "no_session_id")

    set_env(AGY_FAKE_MODE="commit")
    rc = fresh_repo("repo-commit")
    r = driver.cmd_run_round(ns(repo=rc))
    check("agy self-commit -> head_changed", r["result"] == "head_changed")

    set_env(AGY_FAKE_MODE="rate_limit_3")
    rl = fresh_repo("repo-ratelimit")
    r = driver.cmd_run_round(ns(repo=rl, poll=0.2))
    check("agy repeated rate limit kills turn -> rate_limited", r["result"] == "rate_limited")

    # ---- attach/manual unsupported ----
    ra2 = fresh_repo("repo-attach")
    check(
        "agy run-round rejects --attach",
        "--attach 仅 ZCode" in expect_loop_error(lambda: driver.cmd_run_round(ns(repo=ra2, attach=["/tmp/x"]))),
    )
    check(
        "agy manual-copy rejected (manual not supported)",
        "不支持 manual" in expect_loop_error(lambda: driver.cmd_manual_copy(ns(repo=repo))),
    )
    check(
        "agy wait-round rejected (auto mode)",
        "仅用于 manual" in expect_loop_error(lambda: driver.cmd_wait_round(ns(repo=repo))),
    )

    # ---- probe ----
    set_env(AGY_FAKE_MODE="ok")
    set_env(AGY_FAKE_NEW_SESSION_ID="33333333-2222-4333-8444-555555555555")
    probe_repo = make_repo(os.path.join(root, "repo-probe"))
    pr = driver.cmd_probe(ns(repo=probe_repo, executor="agy", timeout_sec=30))
    check(
        "agy probe succeeds (writes probe.txt, captures response)",
        pr["ok"] is True and pr["wroteProbeFile"] is True and pr["response"] == "实现完成\n测试通过",
    )

    set_env(AGY_FAKE_MODE="auth_error")
    pa = driver.cmd_probe(ns(repo=probe_repo, executor="agy", timeout_sec=15))
    check(
        "agy probe detects auth prompt early -> login_required (not timeout)",
        pa["ok"] is False and (pa.get("reason") or "").startswith("login_required"),
    )

    # ---- recover: history.jsonl lookup (no transcript upgrade for agy) ----
    rec_repo = make_repo(os.path.join(root, "repo-recover"))
    do_init(ns(repo=rec_repo, executor="agy", session="new", mode="auto"))
    psr = loop_state.cmd_prepare_send(ns(repo=rec_repo, kind="initial"))
    marker_r = psr["marker"]
    sid_r = "44444444-2222-4333-8444-555555555555"
    with open(os.path.join(agy_home, "history.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps({"display": marker_r + "\nwork", "timestamp": now_ms(), "workspace": rec_repo, "conversationId": sid_r}, ensure_ascii=False) + "\n")
    st = load_state(rec_repo)
    st["pendingSend"]["sentAtMs"] = now_ms() - 1000
    st["pendingSend"]["result"] = "interrupted"
    loop_state.save_state(rec_repo, st)
    rrec = driver.cmd_recover(ns(repo=rec_repo))
    check(
        "agy recover finds session by marker in history.jsonl and keeps interrupted",
        load_state(rec_repo)["session"]["id"] == sid_r and rrec.get("result") == "interrupted",
    )
