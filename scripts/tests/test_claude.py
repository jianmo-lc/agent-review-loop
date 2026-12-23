#!/usr/bin/env python3
"""Offline checks for the claude adapter + driver (fake claude CLI + synthetic transcripts)."""
from __future__ import annotations

import json
import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from adapters import claude as cl  # noqa: E402
from common import load_state  # noqa: E402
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

FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, subprocess, sys, time

if "--version" in sys.argv:
    print("2.1.357 (Claude Code) (fake)")
    sys.exit(0)

argv = sys.argv[1:]
opts = {"resume": None, "model": None, "effort": None, "perm": None, "settings": None, "disallowed": None}
i = 0
while i < len(argv):
    a = argv[i]
    if a in ("--resume", "--model", "--effort", "--permission-mode", "--settings", "--disallowedTools"):
        v = argv[i + 1]
        i += 2
        if a == "--resume": opts["resume"] = v
        elif a == "--model": opts["model"] = v
        elif a == "--effort": opts["effort"] = v
        elif a == "--permission-mode": opts["perm"] = v
        elif a == "--settings": opts["settings"] = v
        elif a == "--disallowedTools": opts["disallowed"] = v
    else:
        i += 1
prompt = sys.stdin.read()
cwd = os.getcwd()
marker = prompt.splitlines()[0] if prompt else ""

if os.environ.get("CLAUDE_FAKE_LOG"):
    with open(os.environ["CLAUDE_FAKE_LOG"], "a", encoding="utf-8") as f:
        f.write(json.dumps({"sid": opts["resume"], "opts": opts, "marker": marker, "prompt": prompt, "cwd": cwd}, ensure_ascii=False) + "\n")

mode = os.environ.get("CLAUDE_FAKE_MODE", "ok")
new_sid = os.environ.get("CLAUDE_FAKE_NEW_SESSION_ID") or "11111111-2222-4333-8444-555555555555"
final_sid = opts["resume"] or new_sid
model = os.environ.get("CLAUDE_FAKE_ACTUAL_MODEL") or opts["model"] or "claude-sonnet-4-5"
effort = os.environ.get("CLAUDE_FAKE_ACTUAL_EFFORT") or opts["effort"] or "low"

def transcript_path(session_id):
    home = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    d = os.path.join(home, "projects", cwd.replace("/", "-"))
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f"{session_id}.jsonl")

def write_transcript(session_id, complete=True, text="实现完成\n测试通过"):
    path = transcript_path(session_id)
    lines = [
        {"type": "user", "sessionId": session_id, "cwd": cwd, "isSidechain": False,
         "message": {"role": "user", "content": prompt}},
        {"type": "assistant", "sessionId": session_id, "cwd": cwd, "isSidechain": False, "effort": effort,
         "message": {"role": "assistant", "model": model, "content": [{"type": "text", "text": text}],
                     "stop_reason": "end_turn" if complete else "tool_use"}},
    ]
    with open(path, "a", encoding="utf-8") as f:
        for o in lines:
            f.write(json.dumps(o, ensure_ascii=False) + "\n")
    return path

def finish(session_id, text="实现完成\n测试通过", is_error=False):
    print(json.dumps({
        "type": "result", "subtype": "success" if not is_error else "error_during_execution",
        "is_error": is_error, "result": text, "session_id": session_id,
        "modelUsage": {model: {"inputTokens": 10, "outputTokens": 2}},
        "usage": {"input_tokens": 10, "output_tokens": 2},
    }, ensure_ascii=False))
    sys.exit(0)

if mode == "auth_error":
    sys.stderr.write("Invalid API key · Please run /login\n")
    sys.exit(1)

if mode == "exit_fail":
    sys.stderr.write("boom: subprocess failed\n")
    sys.exit(7)

if mode == "bad_json":
    print("not-json {{{")
    sys.exit(0)

if mode == "is_error":
    finish(final_sid, "Invalid API key · Please run /login", is_error=True)

if mode == "mismatch":
    finish("99999999-8888-4777-8666-555555555555")

if mode == "no_session_id":
    print(json.dumps({"type": "result", "is_error": False, "result": "done"}))
    sys.exit(0)

if mode == "quota_stderr":
    sys.stderr.write("Error: insufficient balance 余额不足\n")
    sys.stderr.flush()
    time.sleep(600)

if mode == "rate_limit_3":
    for i in range(3):
        sys.stderr.write(f"429 usage exceeds frequency limit (attempt {i + 1})\n")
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

if mode == "noise_auth":
    sys.stderr.write('[claude-code:unrecognized_model] {"model":"claude-x","hint":"not logged in"}\n')
    sys.stderr.flush()

if mode == "write_files":
    with open(os.path.join(cwd, "fake-new.txt"), "w") as f:
        f.write("new file\n")
    with open(os.path.join(cwd, "app.ts"), "a") as f:
        f.write("\n// touched by fake claude\n")

if mode == "sleep_then_ok":
    time.sleep(float(os.environ.get("CLAUDE_FAKE_SLEEP_SEC", "2")))

if "probe.txt" in prompt:
    with open(os.path.join(cwd, "probe.txt"), "w") as f:
        f.write("ok\n")
else:
    with open(os.path.join(cwd, "fake-done.txt"), "w") as f:
        f.write("work done\n")
write_transcript(final_sid)
finish(final_sid)
'''


def run_checks(check, root):
    fake_cli = os.path.join(root, "fake_claude.py")
    with open(fake_cli, "w", encoding="utf-8") as f:
        f.write(FAKE_CLAUDE)
    os.chmod(fake_cli, 0o755)
    claude_home = os.path.join(root, "claude-home")
    os.makedirs(os.path.join(claude_home, "projects"), exist_ok=True)
    with open(os.path.join(claude_home, "settings.json"), "w") as f:
        f.write("{}")
    log_path = os.path.join(root, "claude-invocations.jsonl")
    set_env(
        CLAUDE_CLI_PATH=fake_cli,
        CLAUDE_CONFIG_DIR=claude_home,
        CLAUDE_FAKE_LOG=log_path,
        CLAUDE_FAKE_MODE="ok",
    )
    del_env("CLAUDE_FAKE_NEW_SESSION_ID", "CLAUDE_FAKE_SLEEP_SEC", "CLAUDE_FAKE_ACTUAL_MODEL", "CLAUDE_FAKE_ACTUAL_EFFORT")
    harness.TASK = os.path.join(root, "plan.md")
    with open(harness.TASK, "w", encoding="utf-8") as f:
        f.write("# Task\nImplement feature X\n")

    def invocations():
        if not os.path.isfile(log_path):
            return []
        return [json.loads(l) for l in open(log_path, encoding="utf-8") if l.strip()]

    # ---- doctor / init ----
    r0 = make_repo(os.path.join(root, "repo-doc"))
    doc = driver.cmd_doctor(ns(repo=r0, executor="claude"))
    check(
        "doctor --executor claude reports binary/auth/capabilities",
        doc["ok"] is True
        and doc["executor"] == "claude"
        and doc["executorLabel"] == "Claude Code"
        and doc["cliVersion"] == "2.1.357 (Claude Code) (fake)"
        and doc["authConfigured"] is True
        and doc["capabilities"]["manual"] is False
        and doc["capabilities"]["globalLock"] is False,
    )

    repo = make_repo(os.path.join(root, "repo-claude"))
    init = do_init(ns(repo=repo, executor="claude", session="new", mode="auto", model="claude/claude-sonnet-4-5$high"))
    st = load_state(repo)
    check(
        "init --executor claude persists executor/modelSelection/modelExpected",
        init["executor"] == "claude"
        and st["executor"] == "claude"
        and st["modelSelection"] == "claude/claude-sonnet-4-5$high"
        and st["session"]["modelExpected"] == "claude/claude-sonnet-4-5$high"
        and init["cliPath"] == os.path.abspath(fake_cli),
    )
    check(
        "init claude rejects attach session",
        "不支持 attach" in expect_loop_error(lambda: do_init(ns(repo=repo, executor="claude", session="sess_abc", force=True))),
    )
    check(
        "init claude rejects manual mode",
        "manual 模式仅 ZCode 支持" in expect_loop_error(lambda: do_init(ns(repo=repo, executor="claude", mode="manual", force=True))),
    )

    # ---- prepare-send: declared model info ----
    ps = loop_state.cmd_prepare_send(ns(repo=repo, kind="initial"))
    mi = ps["modelInfo"]
    check(
        "prepare-send modelInfo is declared/unverified for claude --model",
        mi["source"] == "declared"
        and mi["verified"] is False
        and mi["providerName"] == "Claude Code"
        and mi["modelId"] == "claude-sonnet-4-5"
        and mi["reasoningLevel"] == "high"
        and "（执行方声明，未实测）" in mi["display"],
    )

    # ---- first round happy path ----
    set_env(CLAUDE_FAKE_NEW_SESSION_ID="11111111-2222-4333-8444-555555555555")
    r = driver.cmd_run_round(ns(repo=repo))
    inv = invocations()
    check(
        "claude first round done with session write-back",
        r["result"] == "done"
        and (load_state(repo).get("initial") or {}).get("sessionIdReturned") == "11111111-2222-4333-8444-555555555555"
        and load_state(repo)["session"]["id"] == "11111111-2222-4333-8444-555555555555"
        and load_state(repo)["phase"] == "review_pending",
    )
    check(
        "claude first round invoked -p --output-format json with model/effort/sandbox/disallowed Skill",
        inv
        and inv[0]["sid"] is None
        and inv[0]["opts"]["model"] == "claude-sonnet-4-5"
        and inv[0]["opts"]["effort"] == "high"
        and inv[0]["opts"]["perm"] == "acceptEdits"
        and json.loads(inv[0]["opts"]["settings"])["sandbox"]["enabled"] is True
        and inv[0]["opts"]["disallowed"] == "Skill"
        and inv[0]["marker"] == ps["marker"]
        and ps["marker"] in inv[0]["prompt"]
        and inv[0]["cwd"] == os.path.realpath(repo),
    )
    check(
        "claude first round records actual model from transcript",
        r["modelInfo"]["source"] == "actual"
        and r["modelInfo"]["providerName"] == "Claude Code"
        and r["modelInfo"]["modelId"] == "claude-sonnet-4-5"
        and r["modelInfo"]["reasoningLevel"] == "high"
        and load_state(repo)["session"]["model"] == "claude/claude-sonnet-4-5$high",
    )
    st = load_state(repo)
    check(
        "claude session transcript recorded and changedFiles tracked",
        bool(st["session"].get("rolloutPath"))
        and os.path.isfile(st["session"]["rolloutPath"])
        and "fake-done.txt" in (r.get("changedFiles") or {}).get("added", []),
    )

    # ---- second round resumes same session ----
    os.makedirs(os.path.join(repo, ".review-loop", "reviews"), exist_ok=True)
    with open(os.path.join(repo, ".review-loop", "reviews", "round-1.md"), "w") as f:
        f.write("# Round 1\n")
    loop_state.cmd_record_review(ns(repo=repo, round=1, must=1, should=0, nice=0, review_file=".review-loop/reviews/round-1.md"))
    ps2 = loop_state.cmd_prepare_send(ns(repo=repo, kind="review", round=1))
    set_env(CLAUDE_FAKE_MODE="write_files")
    r2 = driver.cmd_run_round(ns(repo=repo))
    inv = invocations()
    check(
        "claude second round uses --resume <sid>",
        r2["result"] == "done"
        and inv[-1]["sid"] == "11111111-2222-4333-8444-555555555555"
        and inv[-1]["marker"] == ps2["marker"]
        and "app.ts" in (r2.get("changedFiles") or {}).get("modified", [])
        and "fake-new.txt" in (r2.get("changedFiles") or {}).get("added", []),
    )

    # ---- failure paths ----
    def fresh_repo(name, **init_kw):
        rp = make_repo(os.path.join(root, name))
        do_init(ns(repo=rp, executor="claude", session="new", mode="auto", **init_kw))
        loop_state.cmd_prepare_send(ns(repo=rp, kind="initial"))
        return rp

    set_env(CLAUDE_FAKE_MODE="auth_error")
    ra = fresh_repo("repo-auth")
    r = driver.cmd_run_round(ns(repo=ra))
    check("claude auth error -> login_required", r["result"] == "login_required" and "login" in r["detail"].lower())

    set_env(CLAUDE_FAKE_MODE="is_error")
    rie = fresh_repo("repo-iserr")
    r = driver.cmd_run_round(ns(repo=rie))
    check("claude is_error JSON with auth text -> login_required", r["result"] == "login_required")

    set_env(CLAUDE_FAKE_MODE="noise_auth")
    rn = fresh_repo("repo-noise")
    r = driver.cmd_run_round(ns(repo=rn))
    check(
        "claude unrecognized_model stderr noise is not misclassified as login_required",
        r["result"] == "done",
    )

    set_env(CLAUDE_FAKE_MODE="exit_fail")
    re_ = fresh_repo("repo-exit")
    r = driver.cmd_run_round(ns(repo=re_))
    check("claude non-zero exit without auth/quota -> cli_failed", r["result"] == "cli_failed" and "boom" in r["detail"])

    set_env(CLAUDE_FAKE_MODE="bad_json")
    rb = fresh_repo("repo-badjson")
    r = driver.cmd_run_round(ns(repo=rb))
    check("claude empty/garbled output -> bad_json", r["result"] == "bad_json")

    set_env(CLAUDE_FAKE_MODE="mismatch")
    with open(os.path.join(repo, ".review-loop", "reviews", "round-2.md"), "w") as f:
        f.write("# Round 2\n")
    loop_state.cmd_record_review(ns(repo=repo, round=2, must=1, should=0, nice=0, review_file=".review-loop/reviews/round-2.md"))
    loop_state.cmd_prepare_send(ns(repo=repo, kind="review", round=2))
    r = driver.cmd_run_round(ns(repo=repo))
    check("claude second-turn session mismatch -> session_mismatch", r["result"] == "session_mismatch")

    set_env(CLAUDE_FAKE_MODE="no_session_id")
    rn2 = fresh_repo("repo-nosid")
    r = driver.cmd_run_round(ns(repo=rn2))
    check("claude first round missing session_id -> no_session_id", r["result"] == "no_session_id")

    set_env(CLAUDE_FAKE_MODE="commit")
    rc = fresh_repo("repo-commit")
    r = driver.cmd_run_round(ns(repo=rc))
    check("claude self-commit -> head_changed", r["result"] == "head_changed")

    set_env(CLAUDE_FAKE_MODE="quota_stderr")
    rq = fresh_repo("repo-quota")
    r = driver.cmd_run_round(ns(repo=rq, poll=0.2))
    check(
        "claude quota error in stderr kills turn -> quota_exceeded + cooldown",
        r["result"] == "quota_exceeded" and load_state(rq).get("failureCooldown") is not None,
    )

    set_env(CLAUDE_FAKE_MODE="rate_limit_3")
    rl = fresh_repo("repo-ratelimit")
    r = driver.cmd_run_round(ns(repo=rl, poll=0.2))
    check("claude repeated rate limit kills turn -> rate_limited", r["result"] == "rate_limited")

    # ---- model mismatch ----
    set_env(CLAUDE_FAKE_MODE="ok")
    set_env(CLAUDE_FAKE_NEW_SESSION_ID="22222222-2222-4333-8444-555555555555")
    set_env(CLAUDE_FAKE_ACTUAL_MODEL="claude-sonnet-4-5", CLAUDE_FAKE_ACTUAL_EFFORT="high")
    rmm = fresh_repo("repo-modelmm", model="claude/other-model$low", require_model=True)
    r = driver.cmd_run_round(ns(repo=rmm))
    del_env("CLAUDE_FAKE_ACTUAL_MODEL", "CLAUDE_FAKE_ACTUAL_EFFORT")
    check(
        "claude actual model != required --model -> model_mismatch",
        r["result"] == "model_mismatch" and "实际模型" in r["detail"],
    )

    # ---- attach/manual unsupported ----
    ra2 = fresh_repo("repo-attach")
    check(
        "claude run-round rejects --attach",
        "--attach 仅 ZCode" in expect_loop_error(lambda: driver.cmd_run_round(ns(repo=ra2, attach=["/tmp/x"]))),
    )
    check(
        "claude manual-copy rejected (manual not supported)",
        "不支持 manual" in expect_loop_error(lambda: driver.cmd_manual_copy(ns(repo=repo))),
    )
    check(
        "claude wait-round rejected (auto mode)",
        "仅用于 manual" in expect_loop_error(lambda: driver.cmd_wait_round(ns(repo=repo))),
    )

    # ---- probe ----
    set_env(CLAUDE_FAKE_MODE="ok")
    set_env(CLAUDE_FAKE_NEW_SESSION_ID="33333333-2222-4333-8444-555555555555")
    probe_repo = make_repo(os.path.join(root, "repo-probe"))
    pr = driver.cmd_probe(ns(repo=probe_repo, executor="claude", timeout_sec=30))
    check(
        "claude probe succeeds (writes probe.txt, captures response)",
        pr["ok"] is True and pr["wroteProbeFile"] is True and pr["response"] == "实现完成\n测试通过",
    )

    # ---- recover: transcript reverse lookup + upgrade ----
    rec_repo = make_repo(os.path.join(root, "repo-recover"))
    do_init(ns(repo=rec_repo, executor="claude", session="new", mode="auto"))
    psr = loop_state.cmd_prepare_send(ns(repo=rec_repo, kind="initial"))
    marker_r = psr["marker"]
    sid_r = "44444444-2222-4333-8444-555555555555"
    proj_dir = os.path.join(claude_home, "projects", rec_repo.replace("/", "-"))
    os.makedirs(proj_dir, exist_ok=True)
    sess_path = os.path.join(proj_dir, f"{sid_r}.jsonl")
    with open(sess_path, "w", encoding="utf-8") as f:
        for o in [
            {"type": "user", "sessionId": sid_r, "cwd": rec_repo, "isSidechain": False,
             "message": {"role": "user", "content": marker_r + "\nwork"}},
            {"type": "assistant", "sessionId": sid_r, "cwd": rec_repo, "isSidechain": False, "effort": "high",
             "message": {"role": "assistant", "model": "claude-sonnet-4-5",
                         "content": [{"type": "text", "text": "recover done"}], "stop_reason": "end_turn"}},
        ]:
            f.write(json.dumps(o, ensure_ascii=False) + "\n")
    st = load_state(rec_repo)
    st["pendingSend"]["sentAtMs"] = 1
    st["pendingSend"]["result"] = "interrupted"
    loop_state.save_state(rec_repo, st)
    rrec = driver.cmd_recover(ns(repo=rec_repo))
    check(
        "claude recover finds session by marker in transcript and upgrades to done",
        rrec.get("result") == "done"
        and load_state(rec_repo)["session"]["id"] == sid_r
        and "recover done" in (rrec.get("summaryHead") or ""),
    )
    # incomplete turn -> interrupted
    rec2 = make_repo(os.path.join(root, "repo-recover2"))
    do_init(ns(repo=rec2, executor="claude", session="new", mode="auto"))
    loop_state.cmd_prepare_send(ns(repo=rec2, kind="initial"))
    st = load_state(rec2)
    st["session"]["id"] = sid_r
    st["session"]["rolloutPath"] = sess_path
    st["pendingSend"]["sentAtMs"] = 1
    st["pendingSend"]["result"] = "no_session_id"
    st["pendingSend"]["marker"] = "marker-not-in-session"
    loop_state.save_state(rec2, st)
    rrec2 = driver.cmd_recover(ns(repo=rec2))
    check("claude recover without completed marker entry -> interrupted", rrec2.get("result") == "interrupted")
