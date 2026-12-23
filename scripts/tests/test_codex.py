#!/usr/bin/env python3
"""Offline checks for the codex adapter + driver (fake codex CLI + synthetic session files)."""
from __future__ import annotations

import json
import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from adapters import codex as cx  # noqa: E402
from common import LoopError, load_state  # noqa: E402
import driver  # noqa: E402
import loop_state  # noqa: E402
from tests import harness  # noqa: E402
from tests.harness import (  # noqa: E402
    del_env,
    do_init,
    expect_loop_error,
    make_repo,
    ns,
    run,
    set_env,
)

FAKE_CODEX = r'''#!/usr/bin/env python3
import json, os, subprocess, sys, time

if "--version" in sys.argv:
    print("codex-cli 0.180.0-fake")
    sys.exit(0)

argv = sys.argv[1:]
assert argv and argv[0] == "exec", argv
rest = argv[1:]
sid = None
if rest and rest[0] == "resume":
    sid = rest[1]
    rest = rest[2:]
opts = {"out": None, "cd": None, "model": None, "effort": None, "config": None}
i = 0
while i < len(rest):
    a = rest[i]
    if a in ("-o", "-c", "-C", "--model", "--effort"):
        v = rest[i + 1]
        i += 2
        if a == "-o": opts["out"] = v
        elif a == "-C": opts["cd"] = v
        elif a == "--model": opts["model"] = v
        elif a == "--effort": opts["effort"] = v
        elif a == "-c": opts["config"] = v
    else:
        i += 1
prompt = sys.stdin.read()
cwd = opts["cd"] or os.getcwd()
marker = prompt.splitlines()[0] if prompt else ""

if os.environ.get("CODEX_FAKE_LOG"):
    with open(os.environ["CODEX_FAKE_LOG"], "a", encoding="utf-8") as f:
        f.write(json.dumps({"sid": sid, "opts": opts, "marker": marker, "prompt": prompt}, ensure_ascii=False) + "\n")

mode = os.environ.get("CODEX_FAKE_MODE", "ok")
new_sid = os.environ.get("CODEX_FAKE_NEW_SESSION_ID") or "11111111-2222-4333-8444-555555555555"
final_sid = sid or new_sid

def emit(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)

def write_session(session_id, complete=True, text="实现完成\n测试通过"):
    home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    d = os.path.join(home, "sessions", "2026", "12", "23")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"rollout-2026-12-23T00-00-00-{session_id}.jsonl")
    model = os.environ.get("CODEX_FAKE_ACTUAL_MODEL") or opts["model"] or "gpt-5.3-codex"
    effort = os.environ.get("CODEX_FAKE_ACTUAL_EFFORT") or opts["effort"] or "medium"
    lines = [
        {"type": "session_meta", "payload": {"id": session_id, "cwd": cwd}},
        {"type": "turn_context", "payload": {"model": model, "effort": effort}},
        {"type": "response_item", "payload": {"role": "user", "content": [{"type": "input_text", "text": prompt}]}},
        {"type": "response_item", "payload": {"role": "assistant", "content": [{"type": "output_text", "text": text}]}},
    ]
    if complete:
        lines.append({"type": "event_msg", "payload": {"type": "task_complete"}})
    with open(path, "a", encoding="utf-8") as f:
        for o in lines:
            f.write(json.dumps(o, ensure_ascii=False) + "\n")
    return path

def finish(session_id, text="实现完成\n测试通过"):
    emit({"type": "thread.started", "thread_id": session_id})
    emit({"type": "turn.started"})
    emit({"type": "item.completed", "item": {"id": "item_1", "type": "reasoning", "text": "thinking"}})
    emit({"type": "item.completed", "item": {"id": "item_2", "type": "agent_message", "text": text}})
    emit({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}})
    if opts["out"]:
        with open(opts["out"], "w", encoding="utf-8") as f:
            f.write(text)
    sys.exit(0)

if mode == "auth_error":
    sys.stderr.write("Error: Not logged in. Please run `codex login`.\n")
    sys.exit(1)

if mode == "exit_fail":
    sys.stderr.write("boom: subprocess failed\n")
    sys.exit(7)

if mode == "bad_json":
    print("not-json {{{")
    sys.exit(0)

if mode == "mismatch":
    finish("99999999-8888-4777-8666-555555555555")

if mode == "no_session_id":
    emit({"type": "thread.started"})
    emit({"type": "item.completed", "item": {"type": "agent_message", "text": "done"}})
    emit({"type": "turn.completed", "usage": {}})
    sys.exit(0)

if mode == "quota_stderr":
    sys.stderr.write("Error: insufficient_user_quota: 余额不足\n")
    sys.stderr.flush()
    time.sleep(600)

if mode == "rate_limit_3":
    for i in range(3):
        sys.stderr.write(f"ERROR rate limit exceeded 429 (attempt {i + 1})\n")
        sys.stderr.flush()
        time.sleep(0.4)
    time.sleep(600)

if mode == "hang":
    emit({"type": "thread.started", "thread_id": final_sid})
    time.sleep(600)

if mode == "commit":
    with open(os.path.join(cwd, "committed-by-fake.txt"), "w") as f:
        f.write("committed\n")
    for cmd in (["add", "-A"], ["commit", "-qm", "fake commit"]):
        subprocess.run(["git", "-c", "user.email=f@x", "-c", "user.name=f"] + cmd, cwd=cwd, capture_output=True)

if mode == "noise_auth":
    sys.stderr.write("ERROR codex_login::auth::manager: Failed to refresh token status=403 Forbidden\n")
    sys.stderr.flush()

if mode == "write_files":
    with open(os.path.join(cwd, "fake-new.txt"), "w") as f:
        f.write("new file\n")
    with open(os.path.join(cwd, "app.ts"), "a") as f:
        f.write("\n// touched by fake codex\n")

if mode in ("sleep_then_ok",):
    time.sleep(float(os.environ.get("CODEX_FAKE_SLEEP_SEC", "2")))

with open(os.path.join(cwd, "fake-done.txt"), "w") as f:
    f.write("work done\n")
write_session(final_sid)
finish(final_sid)
'''


def run_checks(check, root):
    fake_cli = os.path.join(root, "fake_codex.py")
    with open(fake_cli, "w", encoding="utf-8") as f:
        f.write(FAKE_CODEX)
    os.chmod(fake_cli, 0o755)
    codex_home = os.path.join(root, "codex-home")
    os.makedirs(os.path.join(codex_home, "sessions"), exist_ok=True)
    with open(os.path.join(codex_home, "auth.json"), "w") as f:
        f.write("{}")
    log_path = os.path.join(root, "codex-invocations.jsonl")
    set_env(
        CODEX_CLI_PATH=fake_cli,
        CODEX_HOME=codex_home,
        CODEX_FAKE_LOG=log_path,
        CODEX_FAKE_MODE="ok",
        ZCODE_CLI_PATH=fake_cli,  # 无关，仅保证环境干净
        ZCODE_LOOP_GLOBAL_LOCK=os.path.join(root, "global.lock"),
    )
    del_env("CODEX_FAKE_NEW_SESSION_ID", "CODEX_FAKE_SLEEP_SEC", "CODEX_FAKE_ACTUAL_MODEL", "CODEX_FAKE_ACTUAL_EFFORT")
    harness.TASK = os.path.join(root, "plan.md")
    with open(harness.TASK, "w", encoding="utf-8") as f:
        f.write("# Task\nImplement feature X\n")

    def invocations():
        if not os.path.isfile(log_path):
            return []
        return [json.loads(l) for l in open(log_path, encoding="utf-8") if l.strip()]

    # ---- doctor / init ----
    r0 = make_repo(os.path.join(root, "repo-doc"))
    doc = driver.cmd_doctor(ns(repo=r0, executor="codex"))
    check(
        "doctor --executor codex reports binary/auth/capabilities",
        doc["ok"] is True
        and doc["executor"] == "codex"
        and doc["executorLabel"] == "Codex CLI"
        and doc["cliVersion"] == "codex-cli 0.180.0-fake"
        and doc["authFileExists"] is True
        and doc["capabilities"]["manual"] is False
        and doc["capabilities"]["globalLock"] is False,
    )

    repo = make_repo(os.path.join(root, "repo-codex"))
    init = do_init(ns(repo=repo, executor="codex", session="new", mode="auto", model="codex/gpt-5.3-codex$high"))
    st = load_state(repo)
    check(
        "init --executor codex persists executor/modelSelection/modelExpected",
        init["executor"] == "codex"
        and st["executor"] == "codex"
        and st["modelSelection"] == "codex/gpt-5.3-codex$high"
        and st["session"]["modelExpected"] == "codex/gpt-5.3-codex$high"
        and init["cliPath"] == os.path.abspath(fake_cli),
    )
    check(
        "init codex rejects attach session",
        "不支持 attach" in expect_loop_error(lambda: do_init(ns(repo=repo, executor="codex", session="sess_abc", force=True))),
    )
    check(
        "init codex rejects manual mode",
        "manual 模式仅 ZCode 支持" in expect_loop_error(lambda: do_init(ns(repo=repo, executor="codex", mode="manual", force=True))),
    )

    # ---- prepare-send: declared model info ----
    ps = loop_state.cmd_prepare_send(ns(repo=repo, kind="initial"))
    mi = ps["modelInfo"]
    check(
        "prepare-send modelInfo is declared/unverified for codex --model",
        mi["source"] == "declared"
        and mi["verified"] is False
        and mi["providerName"] == "Codex CLI"
        and mi["modelId"] == "gpt-5.3-codex"
        and mi["reasoningLevel"] == "high"
        and "（执行方声明，未实测）" in mi["display"],
    )

    # ---- first round happy path ----
    set_env(CODEX_FAKE_NEW_SESSION_ID="11111111-2222-4333-8444-555555555555")
    r = driver.cmd_run_round(ns(repo=repo))
    inv = invocations()
    check(
        "codex first round done with session write-back",
        r["result"] == "done"
        and (load_state(repo).get("initial") or {}).get("sessionIdReturned") == "11111111-2222-4333-8444-555555555555"
        and load_state(repo)["session"]["id"] == "11111111-2222-4333-8444-555555555555"
        and load_state(repo)["phase"] == "review_pending",
    )
    check(
        "codex first round invoked exec with model/effort/cd and stdin prompt (marker first line)",
        inv
        and inv[0]["sid"] is None
        and inv[0]["opts"]["model"] == "gpt-5.3-codex"
        and inv[0]["opts"]["effort"] == "high"
        and inv[0]["opts"]["cd"] == repo
        and inv[0]["opts"]["config"] == 'sandbox_mode="workspace-write"'
        and inv[0]["marker"] == ps["marker"]
        and ps["marker"] in inv[0]["prompt"],
    )
    check(
        "codex first round records actual model from session transcript",
        r["modelInfo"]["source"] == "actual"
        and r["modelInfo"]["providerName"] == "Codex CLI"
        and r["modelInfo"]["modelId"] == "gpt-5.3-codex"
        and r["modelInfo"]["reasoningLevel"] == "high"
        and load_state(repo)["session"]["model"] == "codex/gpt-5.3-codex$high",
    )
    st = load_state(repo)
    check(
        "codex session rolloutPath recorded and changedFiles tracked",
        bool(st["session"].get("rolloutPath"))
        and os.path.isfile(st["session"]["rolloutPath"])
        and "fake-done.txt" in (r.get("changedFiles") or {}).get("added", []),
    )

    # ---- second round resumes same thread ----
    os.makedirs(os.path.join(repo, ".review-loop", "reviews"), exist_ok=True)
    with open(os.path.join(repo, ".review-loop", "reviews", "round-1.md"), "w") as f:
        f.write("# Round 1\n")
    loop_state.cmd_record_review(ns(repo=repo, round=1, must=1, should=0, nice=0, review_file=".review-loop/reviews/round-1.md"))
    ps2 = loop_state.cmd_prepare_send(ns(repo=repo, kind="review", round=1))
    set_env(CODEX_FAKE_MODE="write_files")
    r2 = driver.cmd_run_round(ns(repo=repo))
    inv = invocations()
    check(
        "codex second round uses exec resume <sid>",
        r2["result"] == "done"
        and inv[-1]["sid"] == "11111111-2222-4333-8444-555555555555"
        and inv[-1]["opts"]["cd"] is None
        and inv[-1]["marker"] == ps2["marker"]
        and "app.ts" in (r2.get("changedFiles") or {}).get("modified", [])
        and "fake-new.txt" in (r2.get("changedFiles") or {}).get("added", []),
    )

    # ---- failure paths ----
    def fresh_repo(name, **init_kw):
        rp = make_repo(os.path.join(root, name))
        do_init(ns(repo=rp, executor="codex", session="new", mode="auto", **init_kw))
        loop_state.cmd_prepare_send(ns(repo=rp, kind="initial"))
        return rp

    set_env(CODEX_FAKE_MODE="auth_error")
    ra = fresh_repo("repo-auth")
    r = driver.cmd_run_round(ns(repo=ra))
    check("codex auth error -> login_required", r["result"] == "login_required" and "login" in r["detail"].lower())

    set_env(CODEX_FAKE_MODE="noise_auth")
    rn = fresh_repo("repo-noise")
    r = driver.cmd_run_round(ns(repo=rn))
    check(
        "codex noisy codex_login refresh-token stderr is not misclassified as login_required",
        r["result"] == "done",
    )

    set_env(CODEX_FAKE_MODE="exit_fail")
    re_ = fresh_repo("repo-exit")
    r = driver.cmd_run_round(ns(repo=re_))
    check("codex non-zero exit without auth/quota -> cli_failed", r["result"] == "cli_failed" and "boom" in r["detail"])

    set_env(CODEX_FAKE_MODE="bad_json")
    rb = fresh_repo("repo-badjson")
    r = driver.cmd_run_round(ns(repo=rb))
    check("codex empty/garbled output -> bad_json", r["result"] == "bad_json")

    set_env(CODEX_FAKE_MODE="mismatch")
    with open(os.path.join(repo, ".review-loop", "reviews", "round-2.md"), "w") as f:
        f.write("# Round 2\n")
    loop_state.cmd_record_review(ns(repo=repo, round=2, must=1, should=0, nice=0, review_file=".review-loop/reviews/round-2.md"))
    loop_state.cmd_prepare_send(ns(repo=repo, kind="review", round=2))
    r = driver.cmd_run_round(ns(repo=repo))
    check(
        "codex second-turn thread mismatch -> session_mismatch",
        r["result"] == "session_mismatch",
    )

    set_env(CODEX_FAKE_MODE="no_session_id")
    rn2 = fresh_repo("repo-nosid")
    r = driver.cmd_run_round(ns(repo=rn2))
    check("codex first round missing thread_id -> no_session_id", r["result"] == "no_session_id")

    set_env(CODEX_FAKE_MODE="commit")
    rc = fresh_repo("repo-commit")
    r = driver.cmd_run_round(ns(repo=rc))
    check("codex self-commit -> head_changed", r["result"] == "head_changed")

    set_env(CODEX_FAKE_MODE="quota_stderr")
    rq = fresh_repo("repo-quota")
    r = driver.cmd_run_round(ns(repo=rq, poll=0.2))
    check(
        "codex quota error in stderr kills turn -> quota_exceeded + cooldown",
        r["result"] == "quota_exceeded" and load_state(rq).get("failureCooldown") is not None,
    )

    set_env(CODEX_FAKE_MODE="rate_limit_3")
    rl = fresh_repo("repo-ratelimit")
    r = driver.cmd_run_round(ns(repo=rl, poll=0.2))
    check("codex repeated rate limit kills turn -> rate_limited", r["result"] == "rate_limited")

    # ---- model mismatch ----
    set_env(CODEX_FAKE_MODE="ok")
    set_env(CODEX_FAKE_NEW_SESSION_ID="22222222-2222-4333-8444-555555555555")
    set_env(CODEX_FAKE_ACTUAL_MODEL="gpt-5.3-codex", CODEX_FAKE_ACTUAL_EFFORT="high")
    rmm = fresh_repo("repo-modelmm", model="codex/other-model$low", require_model=True)
    r = driver.cmd_run_round(ns(repo=rmm))
    del_env("CODEX_FAKE_ACTUAL_MODEL", "CODEX_FAKE_ACTUAL_EFFORT")
    check(
        "codex actual model != required --model -> model_mismatch",
        r["result"] == "model_mismatch" and "实际模型" in r["detail"],
    )

    # ---- attach/manual unsupported ----
    ra2 = fresh_repo("repo-attach")
    check(
        "codex run-round rejects --attach",
        "--attach 仅 ZCode" in expect_loop_error(lambda: driver.cmd_run_round(ns(repo=ra2, attach=["/tmp/x"]))),
    )
    check(
        "codex manual-copy rejected (manual not supported)",
        "不支持 manual" in expect_loop_error(lambda: driver.cmd_manual_copy(ns(repo=repo))),
    )
    check(
        "codex wait-round rejected (auto mode)",
        "仅用于 manual" in expect_loop_error(lambda: driver.cmd_wait_round(ns(repo=repo))),
    )

    # ---- probe ----
    set_env(CODEX_FAKE_MODE="ok")
    set_env(CODEX_FAKE_NEW_SESSION_ID="33333333-2222-4333-8444-555555555555")
    # fake writes probe.txt only when cwd is probe dir; make mode-specific: reuse write via env? simplest: probe requires fake-done.txt? No:
    probe_repo = make_repo(os.path.join(root, "repo-probe"))
    pr = driver.cmd_probe(ns(repo=probe_repo, executor="codex", timeout_sec=30))
    # fake codex writes fake-done.txt, not probe.txt -> probe fails with reason; ensure response captured
    check(
        "codex probe captures response and reports missing probe.txt",
        pr["ok"] is False and pr["response"] == "实现完成\n测试通过" and "probe.txt" in (pr["reason"] or ""),
    )

    # ---- recover: session file reverse lookup + upgrade ----
    rec_repo = make_repo(os.path.join(root, "repo-recover"))
    do_init(ns(repo=rec_repo, executor="codex", session="new", mode="auto"))
    psr = loop_state.cmd_prepare_send(ns(repo=rec_repo, kind="initial"))
    marker_r = psr["marker"]
    sid_r = "44444444-2222-4333-8444-555555555555"
    sess_path = os.path.join(codex_home, "sessions", "2026", "12", "23", f"rollout-2026-12-23T00-00-00-{sid_r}.jsonl")
    with open(sess_path, "w", encoding="utf-8") as f:
        for o in [
            {"type": "session_meta", "payload": {"id": sid_r, "cwd": rec_repo}},
            {"type": "turn_context", "payload": {"model": "gpt-5.3-codex", "effort": "high"}},
            {"type": "response_item", "payload": {"role": "user", "content": [{"type": "input_text", "text": marker_r + "\nwork"}]}},
            {"type": "response_item", "payload": {"role": "assistant", "content": [{"type": "output_text", "text": "recover done"}]}},
            {"type": "event_msg", "payload": {"type": "task_complete"}},
        ]:
            f.write(json.dumps(o, ensure_ascii=False) + "\n")
    st = load_state(rec_repo)
    st["pendingSend"]["sentAtMs"] = 1
    st["pendingSend"]["result"] = "interrupted"
    loop_state.save_state(rec_repo, st)
    rrec = driver.cmd_recover(ns(repo=rec_repo))
    check(
        "codex recover finds session by marker in session transcript and upgrades to done",
        rrec.get("result") == "done"
        and load_state(rec_repo)["session"]["id"] == sid_r
        and "recover done" in (rrec.get("summaryHead") or ""),
    )
    # incomplete turn -> interrupted
    rec2 = make_repo(os.path.join(root, "repo-recover2"))
    do_init(ns(repo=rec2, executor="codex", session="new", mode="auto"))
    psr2 = loop_state.cmd_prepare_send(ns(repo=rec2, kind="initial"))
    st = load_state(rec2)
    st["session"]["id"] = sid_r
    st["session"]["rolloutPath"] = sess_path
    st["pendingSend"]["sentAtMs"] = 1
    st["pendingSend"]["result"] = "no_session_id"
    st["pendingSend"]["marker"] = "marker-not-in-session"
    loop_state.save_state(rec2, st)
    rrec2 = driver.cmd_recover(ns(repo=rec2))
    check("codex recover without completed marker entry -> interrupted", rrec2.get("result") == "interrupted")
