#!/usr/bin/env python3
"""Offline checks for the mcode adapter + driver (fake mcode CLI + synthetic session dirs)."""
from __future__ import annotations

import base64
import json
import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from adapters import mcode as mc  # noqa: E402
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

FAKE_MCODE = r'''#!/usr/bin/env python3
import base64, json, os, subprocess, sys, time

if "--version" in sys.argv:
    print("0.9.2-fake")
    sys.exit(0)

argv = sys.argv[1:]
assert argv and argv[0] == "exec", argv
rest = argv[1:]
opts = {"cwd": None, "sid": None, "model": None, "effort": None, "perm": None, "prompt_mode": None, "input": None, "output_format": None}
i = 0
while i < len(rest):
    a = rest[i]
    if a in ("--cwd", "--session", "--model", "--effort", "--permission", "--prompt-mode", "--input", "--output-format"):
        v = rest[i + 1]
        i += 2
        k = a[2:].replace("-", "_")
        if k == "session": opts["sid"] = v
        elif k == "permission": opts["perm"] = v
        else: opts[k] = v
    else:
        i += 1
prompt = sys.stdin.read() if opts["input"] == "-" else ""
cwd = opts["cwd"] or os.getcwd()
marker = prompt.splitlines()[0] if prompt else ""

if os.environ.get("MCODE_FAKE_LOG"):
    with open(os.environ["MCODE_FAKE_LOG"], "a", encoding="utf-8") as f:
        f.write(json.dumps({"sid": opts["sid"], "opts": opts, "marker": marker, "prompt": prompt, "cwd": cwd}, ensure_ascii=False) + "\n")

mode = os.environ.get("MCODE_FAKE_MODE", "ok")
new_sid = os.environ.get("MCODE_FAKE_NEW_SESSION_ID") or "mvs_" + "1" * 32
final_sid = opts["sid"] or new_sid
model = os.environ.get("MCODE_FAKE_ACTUAL_MODEL") or (opts["model"].split("/", 1)[1] if opts["model"] and "/" in opts["model"] else None) or "MiniMax-M3.1-Flash"
effort = os.environ.get("MCODE_FAKE_ACTUAL_EFFORT") or opts["effort"] or "default"

def emit(obj, code=0):
    print(json.dumps(obj, ensure_ascii=False), flush=True)
    sys.exit(code)

def write_session(session_id, complete=True, text="实现完成\n测试通过"):
    home = os.environ.get("MCODE_HOME") or os.path.expanduser("~/.minimax")
    b64 = base64.urlsafe_b64encode(session_id.encode()).decode().rstrip("=")
    d = os.path.join(home, "v2", "sessions", "2026", "12", "23", f"19-00-00-000-session_{b64}")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"schemaVersion": 1, "sessionId": session_id}, f)
    with open(os.path.join(d, "llm-call.json"), "w", encoding="utf-8") as f:
        json.dump({"model": model, "provider": "minimax", "thinkingLevel": effort}, f)
    rows = [
        {"message_id": "m1", "turn_id": "t1", "message": {"role": "user", "content": [{"type": "text", "text": prompt}]}},
        {"message_id": "m2", "turn_id": "t1", "message": {
            "role": "assistant", "provider": "minimax", "model": model,
            "content": [{"type": "text", "text": text}],
            "stopReason": "stop" if complete else "toolUse",
        }},
    ]
    with open(os.path.join(d, "messages.jsonl"), "a", encoding="utf-8") as f:
        for o in rows:
            f.write(json.dumps(o, ensure_ascii=False) + "\n")
    return d

def finish(session_id, text="实现完成\n测试通过"):
    emit({
        "schemaVersion": 1, "type": "exec.result", "runId": "exec_fake", "sessionId": session_id,
        "turnId": "turn_fake", "status": "succeeded", "output": text,
        "requestedModel": {"providerId": "minimax", "modelId": model, "variant": "thinking"},
        "model": {"providerId": "minimax", "modelId": model, "variant": "thinking"},
        "usage": {"inputTokens": 10, "outputTokens": 2}, "durationMs": 12,
    })

if mode == "auth_error":
    sys.stderr.write("mcode exec failed: The run failed: Not logged in. Please run mcode login.\n")
    sys.stderr.flush()
    time.sleep(600)

if mode == "exit_fail":
    sys.stderr.write("mcode exec failed: The run failed: boom subprocess\n")
    sys.exit(7)

if mode == "bad_json":
    print("not-json {{{")
    sys.exit(0)

if mode == "error_json":
    emit({"schemaVersion": 1, "type": "exec.result", "sessionId": final_sid, "status": "failed", "error": "insufficient balance 余额不足"}, code=1)

if mode == "quota_stderr":
    sys.stderr.write("mcode exec failed: The run failed: insufficient balance 余额不足\n")
    sys.stderr.flush()
    time.sleep(600)

if mode == "rate_limit_3":
    for i in range(3):
        sys.stderr.write(f"mcode exec failed: rate limit exceeded 429 (attempt {i + 1})\n")
        sys.stderr.flush()
        time.sleep(0.4)
    time.sleep(600)

if mode == "mismatch":
    finish("mvs_" + "9" * 32)

if mode == "no_session_id":
    emit({"schemaVersion": 1, "type": "exec.result", "status": "succeeded", "output": "done"})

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
        f.write("\n// touched by fake mcode\n")

if "probe.txt" in prompt:
    with open(os.path.join(cwd, "probe.txt"), "w") as f:
        f.write("ok\n")
else:
    with open(os.path.join(cwd, "fake-done.txt"), "w") as f:
        f.write("work done\n")
write_session(final_sid)
finish(final_sid)
'''


def run_checks(check, root):
    fake_cli = os.path.join(root, "fake_mcode.py")
    with open(fake_cli, "w", encoding="utf-8") as f:
        f.write(FAKE_MCODE)
    os.chmod(fake_cli, 0o755)
    minimax_home = os.path.join(root, "minimax-home")
    os.makedirs(os.path.join(minimax_home, "v2", "sessions"), exist_ok=True)
    os.makedirs(os.path.join(minimax_home, "auth"), exist_ok=True)
    log_path = os.path.join(root, "mcode-invocations.jsonl")
    set_env(
        MCODE_CLI_PATH=fake_cli,
        MCODE_HOME=minimax_home,
        MCODE_FAKE_LOG=log_path,
        MCODE_FAKE_MODE="ok",
    )
    del_env("MCODE_FAKE_NEW_SESSION_ID", "MCODE_FAKE_ACTUAL_MODEL", "MCODE_FAKE_ACTUAL_EFFORT")
    harness.TASK = os.path.join(root, "plan.md")
    with open(harness.TASK, "w", encoding="utf-8") as f:
        f.write("# Task\nImplement feature X\n")

    def invocations():
        if not os.path.isfile(log_path):
            return []
        return [json.loads(l) for l in open(log_path, encoding="utf-8") if l.strip()]

    # ---- doctor / init ----
    r0 = make_repo(os.path.join(root, "repo-doc"))
    doc = driver.cmd_doctor(ns(repo=r0, executor="mcode"))
    check(
        "doctor --executor mcode reports binary/auth/capabilities",
        doc["ok"] is True
        and doc["executor"] == "mcode"
        and doc["executorLabel"] == "MiniMax Code"
        and doc["cliVersion"] == "0.9.2-fake"
        and doc["authDirExists"] is True
        and doc["capabilities"]["modelActual"] is True
        and doc["capabilities"]["manual"] is False,
    )

    repo = make_repo(os.path.join(root, "repo-mcode"))
    init = do_init(ns(repo=repo, executor="mcode", session="new", mode="auto", model="minimax/MiniMax-M3.1-Flash$low"))
    st = load_state(repo)
    check(
        "init --executor mcode persists executor/modelSelection/modelExpected",
        init["executor"] == "mcode"
        and st["executor"] == "mcode"
        and st["modelSelection"] == "minimax/MiniMax-M3.1-Flash$low"
        and st["session"]["modelExpected"] == "minimax/MiniMax-M3.1-Flash$low"
        and init["cliPath"] == os.path.abspath(fake_cli),
    )
    check(
        "init mcode rejects attach session",
        "不支持 attach" in expect_loop_error(lambda: do_init(ns(repo=repo, executor="mcode", session="sess_abc", force=True))),
    )
    check(
        "init mcode rejects manual mode",
        "manual 模式仅 ZCode 支持" in expect_loop_error(lambda: do_init(ns(repo=repo, executor="mcode", mode="manual", force=True))),
    )

    # ---- prepare-send: declared model info ----
    ps = loop_state.cmd_prepare_send(ns(repo=repo, kind="initial"))
    mi = ps["modelInfo"]
    check(
        "prepare-send modelInfo is declared/unverified for mcode --model",
        mi["source"] == "declared"
        and mi["verified"] is False
        and mi["providerName"] == "MiniMax"
        and mi["modelId"] == "MiniMax-M3.1-Flash"
        and mi["reasoningLevel"] == "low"
        and "（执行方声明，未实测）" in mi["display"],
    )

    # ---- first round happy path ----
    set_env(MCODE_FAKE_NEW_SESSION_ID="mvs_" + "a" * 32)
    r = driver.cmd_run_round(ns(repo=repo))
    inv = invocations()
    check(
        "mcode first round done with session write-back",
        r["result"] == "done"
        and (load_state(repo).get("initial") or {}).get("sessionIdReturned") == "mvs_" + "a" * 32
        and load_state(repo)["session"]["id"] == "mvs_" + "a" * 32
        and load_state(repo)["phase"] == "review_pending",
    )
    check(
        "mcode first round invoked exec with cwd/permission/prompt-mode/model/effort/stdin",
        inv
        and inv[0]["sid"] is None
        and inv[0]["opts"]["cwd"] == repo
        and inv[0]["opts"]["perm"] == "full"
        and inv[0]["opts"]["prompt_mode"] == "coding"
        and inv[0]["opts"]["model"] == "minimax/MiniMax-M3.1-Flash"
        and inv[0]["opts"]["effort"] == "low"
        and inv[0]["opts"]["input"] == "-"
        and inv[0]["opts"]["output_format"] == "json"
        and inv[0]["marker"] == ps["marker"]
        and ps["marker"] in inv[0]["prompt"],
    )
    check(
        "mcode first round records actual model from session transcript",
        r["modelInfo"]["source"] == "actual"
        and r["modelInfo"]["providerName"] == "MiniMax"
        and r["modelInfo"]["modelId"] == "MiniMax-M3.1-Flash"
        and r["modelInfo"]["reasoningLevel"] == "low"
        and load_state(repo)["session"]["model"] == "minimax/MiniMax-M3.1-Flash$low",
    )
    st = load_state(repo)
    check(
        "mcode session transcript recorded and changedFiles tracked",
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
    set_env(MCODE_FAKE_MODE="write_files")
    r2 = driver.cmd_run_round(ns(repo=repo))
    inv = invocations()
    check(
        "mcode second round uses --session <sid>",
        r2["result"] == "done"
        and inv[-1]["sid"] == "mvs_" + "a" * 32
        and inv[-1]["marker"] == ps2["marker"]
        and "app.ts" in (r2.get("changedFiles") or {}).get("modified", [])
        and "fake-new.txt" in (r2.get("changedFiles") or {}).get("added", []),
    )

    # ---- failure paths ----
    def fresh_repo(name, **init_kw):
        rp = make_repo(os.path.join(root, name))
        do_init(ns(repo=rp, executor="mcode", session="new", mode="auto", **init_kw))
        loop_state.cmd_prepare_send(ns(repo=rp, kind="initial"))
        return rp

    set_env(MCODE_FAKE_MODE="auth_error")
    ra = fresh_repo("repo-auth")
    r = driver.cmd_run_round(ns(repo=ra, poll=0.2))
    check("mcode auth error kills turn -> login_required", r["result"] == "login_required")

    set_env(MCODE_FAKE_MODE="error_json")
    rej = fresh_repo("repo-errjson")
    r = driver.cmd_run_round(ns(repo=rej))
    check(
        "mcode failed json with insufficient balance -> quota_exceeded + cooldown",
        r["result"] == "quota_exceeded" and load_state(rej).get("failureCooldown") is not None,
    )

    set_env(MCODE_FAKE_MODE="exit_fail")
    re_ = fresh_repo("repo-exit")
    r = driver.cmd_run_round(ns(repo=re_))
    check("mcode non-zero exit without auth/quota -> cli_failed", r["result"] == "cli_failed" and "boom" in r["detail"])

    set_env(MCODE_FAKE_MODE="bad_json")
    rb = fresh_repo("repo-badjson")
    r = driver.cmd_run_round(ns(repo=rb))
    check("mcode empty/garbled output -> bad_json", r["result"] == "bad_json")

    set_env(MCODE_FAKE_MODE="mismatch")
    with open(os.path.join(repo, ".review-loop", "reviews", "round-2.md"), "w") as f:
        f.write("# Round 2\n")
    loop_state.cmd_record_review(ns(repo=repo, round=2, must=1, should=0, nice=0, review_file=".review-loop/reviews/round-2.md"))
    loop_state.cmd_prepare_send(ns(repo=repo, kind="review", round=2))
    r = driver.cmd_run_round(ns(repo=repo))
    check("mcode second-turn session mismatch -> session_mismatch", r["result"] == "session_mismatch")

    set_env(MCODE_FAKE_MODE="no_session_id")
    rn2 = fresh_repo("repo-nosid")
    r = driver.cmd_run_round(ns(repo=rn2))
    check("mcode first round missing sessionId -> no_session_id", r["result"] == "no_session_id")

    set_env(MCODE_FAKE_MODE="commit")
    rc = fresh_repo("repo-commit")
    r = driver.cmd_run_round(ns(repo=rc))
    check("mcode self-commit -> head_changed", r["result"] == "head_changed")

    set_env(MCODE_FAKE_MODE="quota_stderr")
    rq = fresh_repo("repo-quota")
    r = driver.cmd_run_round(ns(repo=rq, poll=0.2))
    check(
        "mcode quota error in stderr kills turn -> quota_exceeded",
        r["result"] == "quota_exceeded" and load_state(rq).get("failureCooldown") is not None,
    )

    set_env(MCODE_FAKE_MODE="rate_limit_3")
    rl = fresh_repo("repo-ratelimit")
    r = driver.cmd_run_round(ns(repo=rl, poll=0.2))
    check("mcode repeated rate limit kills turn -> rate_limited", r["result"] == "rate_limited")

    # ---- model mismatch ----
    set_env(MCODE_FAKE_MODE="ok")
    set_env(MCODE_FAKE_NEW_SESSION_ID="mvs_" + "b" * 32)
    set_env(MCODE_FAKE_ACTUAL_MODEL="MiniMax-M3.1-Flash", MCODE_FAKE_ACTUAL_EFFORT="high")
    rmm = fresh_repo("repo-modelmm", model="minimax/other-model$low", require_model=True)
    r = driver.cmd_run_round(ns(repo=rmm))
    del_env("MCODE_FAKE_ACTUAL_MODEL", "MCODE_FAKE_ACTUAL_EFFORT")
    check(
        "mcode actual model != required --model -> model_mismatch",
        r["result"] == "model_mismatch" and "实际模型" in r["detail"],
    )

    # ---- attach/manual unsupported ----
    ra2 = fresh_repo("repo-attach")
    check(
        "mcode run-round rejects --attach",
        "--attach 仅 ZCode" in expect_loop_error(lambda: driver.cmd_run_round(ns(repo=ra2, attach=["/tmp/x"]))),
    )
    check(
        "mcode manual-copy rejected (manual not supported)",
        "不支持 manual" in expect_loop_error(lambda: driver.cmd_manual_copy(ns(repo=repo))),
    )
    check(
        "mcode wait-round rejected (auto mode)",
        "仅用于 manual" in expect_loop_error(lambda: driver.cmd_wait_round(ns(repo=repo))),
    )

    # ---- probe ----
    set_env(MCODE_FAKE_MODE="ok")
    set_env(MCODE_FAKE_NEW_SESSION_ID="mvs_" + "c" * 32)
    probe_repo = make_repo(os.path.join(root, "repo-probe"))
    pr = driver.cmd_probe(ns(repo=probe_repo, executor="mcode", timeout_sec=30))
    check(
        "mcode probe succeeds (writes probe.txt, captures response)",
        pr["ok"] is True and pr["wroteProbeFile"] is True and pr["response"] == "实现完成\n测试通过",
    )
    set_env(MCODE_FAKE_MODE="auth_error")
    pa = driver.cmd_probe(ns(repo=probe_repo, executor="mcode", timeout_sec=15))
    check(
        "mcode probe detects auth error early -> login_required (not timeout)",
        pa["ok"] is False and (pa.get("reason") or "").startswith("login_required"),
    )

    # ---- recover: transcript reverse lookup + upgrade ----
    rec_repo = make_repo(os.path.join(root, "repo-recover"))
    do_init(ns(repo=rec_repo, executor="mcode", session="new", mode="auto"))
    psr = loop_state.cmd_prepare_send(ns(repo=rec_repo, kind="initial"))
    marker_r = psr["marker"]
    sid_r = "mvs_" + "d" * 32
    b64 = base64.urlsafe_b64encode(sid_r.encode()).decode().rstrip("=")
    sess_dir = os.path.join(minimax_home, "v2", "sessions", "2026", "12", "23", f"19-00-00-000-session_{b64}")
    os.makedirs(sess_dir, exist_ok=True)
    with open(os.path.join(sess_dir, "manifest.json"), "w") as f:
        json.dump({"sessionId": sid_r}, f)
    with open(os.path.join(sess_dir, "llm-call.json"), "w") as f:
        json.dump({"model": "MiniMax-M3.1-Flash", "provider": "minimax", "thinkingLevel": "high"}, f)
    with open(os.path.join(sess_dir, "messages.jsonl"), "w", encoding="utf-8") as f:
        for o in [
            {"message_id": "m1", "message": {"role": "user", "content": [{"type": "text", "text": marker_r + "\nwork"}]}},
            {"message_id": "m2", "message": {"role": "assistant", "provider": "minimax", "model": "MiniMax-M3.1-Flash",
                                             "content": [{"type": "text", "text": "recover done"}], "stopReason": "stop"}},
        ]:
            f.write(json.dumps(o, ensure_ascii=False) + "\n")
    st = load_state(rec_repo)
    st["pendingSend"]["sentAtMs"] = 1
    st["pendingSend"]["result"] = "interrupted"
    loop_state.save_state(rec_repo, st)
    rrec = driver.cmd_recover(ns(repo=rec_repo))
    check(
        "mcode recover finds session by marker in transcript and upgrades to done",
        rrec.get("result") == "done"
        and load_state(rec_repo)["session"]["id"] == sid_r
        and "recover done" in (rrec.get("summaryHead") or ""),
    )
    rec2 = make_repo(os.path.join(root, "repo-recover2"))
    do_init(ns(repo=rec2, executor="mcode", session="new", mode="auto"))
    loop_state.cmd_prepare_send(ns(repo=rec2, kind="initial"))
    st = load_state(rec2)
    st["session"]["id"] = sid_r
    st["session"]["rolloutPath"] = os.path.join(sess_dir, "messages.jsonl")
    st["pendingSend"]["sentAtMs"] = 1
    st["pendingSend"]["result"] = "no_session_id"
    st["pendingSend"]["marker"] = "marker-not-in-session"
    loop_state.save_state(rec2, st)
    rrec2 = driver.cmd_recover(ns(repo=rec2))
    check("mcode recover without completed marker entry -> interrupted", rrec2.get("result") == "interrupted")
