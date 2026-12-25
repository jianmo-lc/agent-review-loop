#!/usr/bin/env python3
"""Offline checks for the workbuddy adapter + driver (fake codebuddy CLI + synthetic transcripts)."""
from __future__ import annotations

import json
import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from adapters import workbuddy as wb  # noqa: E402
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

FAKE_CODEBUDDY = r'''#!/usr/bin/env python3
import json, os, subprocess, sys, time

if "--version" in sys.argv:
    print("2.191.3 (WorkBuddy Code) (fake)")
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

if os.environ.get("FAKE_CODEBUDDY_LOG"):
    with open(os.environ["FAKE_CODEBUDDY_LOG"], "a", encoding="utf-8") as f:
        f.write(json.dumps({"sid": opts["resume"], "opts": opts, "marker": marker, "prompt": prompt, "cwd": cwd}, ensure_ascii=False) + "\n")

mode = os.environ.get("FAKE_CODEBUDDY_MODE", "ok")
new_sid = os.environ.get("FAKE_CODEBUDDY_NEW_SESSION_ID") or "11111111-2222-4333-8444-555555555555"
final_sid = opts["resume"] or new_sid
model = os.environ.get("FAKE_CODEBUDDY_ACTUAL_MODEL") or opts["model"] or "deepseek-v4.1-flash"
effort = os.environ.get("FAKE_CODEBUDDY_ACTUAL_EFFORT") or opts["effort"] or "low"

def transcript_path(session_id):
    home = os.environ.get("CODEBUDDY_CONFIG_DIR") or os.path.expanduser("~/.codebuddy")
    d = os.path.join(home, "projects", cwd.replace("/", "-"))
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f"{session_id}.jsonl")

def write_transcript(session_id, complete=True, text="实现完成\n测试通过"):
    path = transcript_path(session_id)
    lines = [
        {"type": "message", "role": "user", "sessionId": session_id, "cwd": cwd,
         "content": [{"type": "input_text", "text": prompt}]},
        {"type": "message", "role": "assistant", "sessionId": session_id, "cwd": cwd,
         "status": "completed" if complete else "incomplete", "model": model, "effort": effort,
         "content": [{"type": "output_text", "text": text}]},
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
    # 真实 CLI 未登录时就是 stderr 提示 + 退出码 0
    sys.stderr.write("Authentication required. Please use /login command to sign in to your account\n")
    sys.exit(0)

if mode == "auth_hang":
    sys.stderr.write("Authentication required. Please use /login command to sign in to your account\n")
    sys.stderr.flush()
    time.sleep(600)

if mode == "exit_fail":
    sys.stderr.write("boom: subprocess failed\n")
    sys.exit(7)

if mode == "bad_json":
    print("not-json {{{")
    sys.exit(0)

if mode == "is_error":
    finish(final_sid, "Authentication required. Please use /login command to sign in to your account", is_error=True)

if mode == "json_array":
    print(json.dumps([{
        "type": "result", "subtype": "success", "is_error": False,
        "result": "array wrapped reply", "session_id": final_sid,
        "modelUsage": {model: {"inputTokens": 10, "outputTokens": 2}},
        "__timestamp": 1,
    }], ensure_ascii=False))
    sys.exit(0)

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

if mode == "write_files":
    with open(os.path.join(cwd, "fake-new.txt"), "w") as f:
        f.write("new file\n")
    with open(os.path.join(cwd, "app.ts"), "a") as f:
        f.write("\n// touched by fake workbuddy\n")

if mode == "sleep_then_ok":
    time.sleep(float(os.environ.get("FAKE_CODEBUDDY_SLEEP_SEC", "2")))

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
    fake_cli = os.path.join(root, "fake_codebuddy.py")
    with open(fake_cli, "w", encoding="utf-8") as f:
        f.write(FAKE_CODEBUDDY)
    os.chmod(fake_cli, 0o755)
    cb_home = os.path.join(root, "codebuddy-home")
    os.makedirs(os.path.join(cb_home, "projects"), exist_ok=True)
    with open(os.path.join(cb_home, ".credentials.json"), "w") as f:
        f.write("{}")
    log_path = os.path.join(root, "workbuddy-invocations.jsonl")
    set_env(
        WORKBUDDY_CLI_PATH=fake_cli,
        CODEBUDDY_CONFIG_DIR=cb_home,
        FAKE_CODEBUDDY_LOG=log_path,
        FAKE_CODEBUDDY_MODE="ok",
    )
    del_env(
        "CODEBUDDY_CLI_PATH",
        "CODEBUDDY_AUTH_TOKEN",
        "CODEBUDDY_API_KEY",
        "CODEBUDDY_BASE_URL",
        "WORKBUDDY_BASE_URL",
        "CODEBUDDY_AUTH_DIR",
        "FAKE_CODEBUDDY_NEW_SESSION_ID",
        "FAKE_CODEBUDDY_SLEEP_SEC",
        "FAKE_CODEBUDDY_ACTUAL_MODEL",
        "FAKE_CODEBUDDY_ACTUAL_EFFORT",
    )
    harness.TASK = os.path.join(root, "plan.md")
    with open(harness.TASK, "w", encoding="utf-8") as f:
        f.write("# Task\nImplement feature X\n")

    def invocations():
        if not os.path.isfile(log_path):
            return []
        return [json.loads(l) for l in open(log_path, encoding="utf-8") if l.strip()]

    # ---- doctor / init ----
    r0 = make_repo(os.path.join(root, "repo-doc"))
    doc = driver.cmd_doctor(ns(repo=r0, executor="workbuddy"))
    check(
        "doctor --executor workbuddy reports binary/auth/capabilities",
        doc["ok"] is True
        and doc["executor"] == "workbuddy"
        and doc["executorLabel"] == "WorkBuddy Code"
        and doc["cliVersion"] == "2.191.3 (WorkBuddy Code) (fake)"
        and doc["authConfigured"] is True
        and doc["capabilities"]["manual"] is False
        and doc["capabilities"]["globalLock"] is False,
    )

    # ---- env hygiene / session-domain base URL / real-output parsing ----
    auth_dir = os.path.join(root, "auth-info")
    os.makedirs(auth_dir, exist_ok=True)
    with open(os.path.join(auth_dir, "Tencent-Cloud.coding-copilot.info"), "w", encoding="utf-8") as f:
        json.dump({"auth": {"domain": "www.codebuddy.cn", "accessToken": "tok", "expiresAt": 1}}, f)
    set_env(
        CODEBUDDY_HOST="workbuddy-desktop",
        WORKBUDDY_CONFIG_DIR="/tmp/should-be-stripped",
        CODEBUDDY_CUSTOM_HEADERS="X-Client-Product: workbuddy-ai",
        CODEBUDDY_AUTH_DIR=auth_dir,
    )
    env_wb = wb.build_env(fake_cli)
    check(
        "workbuddy build_env strips desktop-injected env and derives CODEBUDDY_BASE_URL from session domain",
        "CODEBUDDY_HOST" not in env_wb
        and "WORKBUDDY_CONFIG_DIR" not in env_wb
        and "CODEBUDDY_CUSTOM_HEADERS" not in env_wb
        and env_wb.get("CODEBUDDY_CONFIG_DIR") == cb_home
        and env_wb.get("CODEBUDDY_BASE_URL") == "https://www.codebuddy.cn/v2",
    )
    set_env(CODEBUDDY_BASE_URL="https://copilot.tencent.com")
    env_wb2 = wb.build_env(fake_cli)
    check(
        "workbuddy build_env respects explicit CODEBUDDY_BASE_URL",
        env_wb2.get("CODEBUDDY_BASE_URL") == "https://copilot.tencent.com",
    )
    del_env("CODEBUDDY_BASE_URL", "CODEBUDDY_HOST", "WORKBUDDY_CONFIG_DIR", "CODEBUDDY_CUSTOM_HEADERS", "CODEBUDDY_AUTH_DIR")

    parsed_arr = wb.parse_output(
        out_text='[{"type":"result","is_error":false,"result":"array wrapped reply",'
                 '"session_id":"11111111-2222-4333-8444-555555555555",'
                 '"modelUsage":{"hy4.1-flash":{"inputTokens":1}},"__timestamp":1}]',
        err_text="", returncode=0,
    )
    check(
        "workbuddy parse_output accepts JSON array wrapping the result object",
        parsed_arr["ok"] is True
        and parsed_arr["response"] == "array wrapped reply"
        and parsed_arr["session_id"] == "11111111-2222-4333-8444-555555555555"
        and parsed_arr["model"] == "hy4.1-flash",
    )
    pd_proj = os.path.join(cb_home, "projects", "-tmp-pd")
    os.makedirs(pd_proj, exist_ok=True)
    sid_pd = "55555555-2222-4333-8444-555555555555"
    with open(os.path.join(pd_proj, sid_pd + ".jsonl"), "w", encoding="utf-8") as f:
        f.write(json.dumps({
            "type": "message", "role": "assistant", "sessionId": sid_pd, "status": "completed",
            "providerData": {"model": "hy4.1-flash-free", "requestModelId": "hy4.1-flash"},
            "content": [{"type": "output_text", "text": "done"}],
        }, ensure_ascii=False) + "\n")
    check(
        "workbuddy session_model reads providerData.model from real transcript",
        wb.session_model(sid_pd) == "workbuddy/hy4.1-flash-free",
    )

    repo = make_repo(os.path.join(root, "repo-workbuddy"))
    init = do_init(ns(repo=repo, executor="workbuddy", session="new", mode="auto", model="workbuddy/deepseek-v4.1-flash$high"))
    st = load_state(repo)
    check(
        "init --executor workbuddy persists executor/modelSelection/modelExpected",
        init["executor"] == "workbuddy"
        and st["executor"] == "workbuddy"
        and st["modelSelection"] == "workbuddy/deepseek-v4.1-flash$high"
        and st["session"]["modelExpected"] == "workbuddy/deepseek-v4.1-flash$high"
        and init["cliPath"] == os.path.abspath(fake_cli),
    )
    check(
        "init workbuddy rejects attach session",
        "不支持 attach" in expect_loop_error(lambda: do_init(ns(repo=repo, executor="workbuddy", session="sess_abc", force=True))),
    )
    check(
        "init workbuddy rejects manual mode",
        "manual 模式仅 ZCode 支持" in expect_loop_error(lambda: do_init(ns(repo=repo, executor="workbuddy", mode="manual", force=True))),
    )

    # ---- prepare-send: declared model info ----
    ps = loop_state.cmd_prepare_send(ns(repo=repo, kind="initial"))
    mi = ps["modelInfo"]
    check(
        "prepare-send modelInfo is declared/unverified for workbuddy --model",
        mi["source"] == "declared"
        and mi["verified"] is False
        and mi["providerName"] == "WorkBuddy Code"
        and mi["modelId"] == "deepseek-v4.1-flash"
        and mi["reasoningLevel"] == "high"
        and "（执行方声明，未实测）" in mi["display"],
    )

    # ---- first round happy path ----
    set_env(FAKE_CODEBUDDY_NEW_SESSION_ID="11111111-2222-4333-8444-555555555555")
    r = driver.cmd_run_round(ns(repo=repo))
    inv = invocations()
    check(
        "workbuddy first round done with session write-back",
        r["result"] == "done"
        and (load_state(repo).get("initial") or {}).get("sessionIdReturned") == "11111111-2222-4333-8444-555555555555"
        and load_state(repo)["session"]["id"] == "11111111-2222-4333-8444-555555555555"
        and load_state(repo)["phase"] == "review_pending",
    )
    check(
        "workbuddy first round invoked -p --output-format json with model/effort/sandbox/disallowed Skill",
        inv
        and inv[0]["sid"] is None
        and inv[0]["opts"]["model"] == "deepseek-v4.1-flash"
        and inv[0]["opts"]["effort"] == "high"
        and inv[0]["opts"]["perm"] == "acceptEdits"
        and json.loads(inv[0]["opts"]["settings"])["sandbox"]["enabled"] is True
        and inv[0]["opts"]["disallowed"] == "Skill"
        and inv[0]["marker"] == ps["marker"]
        and ps["marker"] in inv[0]["prompt"]
        and inv[0]["cwd"] == os.path.realpath(repo),
    )
    check(
        "workbuddy first round records actual model from transcript",
        r["modelInfo"]["source"] == "actual"
        and r["modelInfo"]["providerName"] == "WorkBuddy Code"
        and r["modelInfo"]["modelId"] == "deepseek-v4.1-flash"
        and r["modelInfo"]["reasoningLevel"] == "high"
        and load_state(repo)["session"]["model"] == "workbuddy/deepseek-v4.1-flash$high",
    )
    st = load_state(repo)
    check(
        "workbuddy session transcript recorded and changedFiles tracked",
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
    set_env(FAKE_CODEBUDDY_MODE="write_files")
    r2 = driver.cmd_run_round(ns(repo=repo))
    inv = invocations()
    check(
        "workbuddy second round uses --resume <sid>",
        r2["result"] == "done"
        and inv[-1]["sid"] == "11111111-2222-4333-8444-555555555555"
        and inv[-1]["marker"] == ps2["marker"]
        and "app.ts" in (r2.get("changedFiles") or {}).get("modified", [])
        and "fake-new.txt" in (r2.get("changedFiles") or {}).get("added", []),
    )

    # ---- failure paths ----
    def fresh_repo(name, **init_kw):
        rp = make_repo(os.path.join(root, name))
        do_init(ns(repo=rp, executor="workbuddy", session="new", mode="auto", **init_kw))
        loop_state.cmd_prepare_send(ns(repo=rp, kind="initial"))
        return rp

    set_env(FAKE_CODEBUDDY_MODE="auth_error")
    ra = fresh_repo("repo-auth")
    r = driver.cmd_run_round(ns(repo=ra))
    check(
        "workbuddy auth error (stderr, rc 0) -> login_required",
        r["result"] == "login_required" and "login" in r["detail"].lower(),
    )

    set_env(FAKE_CODEBUDDY_MODE="is_error")
    rie = fresh_repo("repo-iserr")
    r = driver.cmd_run_round(ns(repo=rie))
    check("workbuddy is_error JSON with auth text -> login_required", r["result"] == "login_required")

    set_env(FAKE_CODEBUDDY_MODE="exit_fail")
    re_ = fresh_repo("repo-exit")
    r = driver.cmd_run_round(ns(repo=re_))
    check("workbuddy non-zero exit without auth/quota -> cli_failed", r["result"] == "cli_failed" and "boom" in r["detail"])

    set_env(FAKE_CODEBUDDY_MODE="bad_json")
    rb = fresh_repo("repo-badjson")
    r = driver.cmd_run_round(ns(repo=rb))
    check("workbuddy empty/garbled output -> bad_json", r["result"] == "bad_json")

    set_env(FAKE_CODEBUDDY_MODE="mismatch")
    with open(os.path.join(repo, ".review-loop", "reviews", "round-2.md"), "w") as f:
        f.write("# Round 2\n")
    loop_state.cmd_record_review(ns(repo=repo, round=2, must=1, should=0, nice=0, review_file=".review-loop/reviews/round-2.md"))
    loop_state.cmd_prepare_send(ns(repo=repo, kind="review", round=2))
    r = driver.cmd_run_round(ns(repo=repo))
    check("workbuddy second-turn session mismatch -> session_mismatch", r["result"] == "session_mismatch")

    set_env(FAKE_CODEBUDDY_MODE="no_session_id")
    rn2 = fresh_repo("repo-nosid")
    r = driver.cmd_run_round(ns(repo=rn2))
    check("workbuddy first round missing session_id -> no_session_id", r["result"] == "no_session_id")

    set_env(FAKE_CODEBUDDY_MODE="commit")
    rc = fresh_repo("repo-commit")
    r = driver.cmd_run_round(ns(repo=rc))
    check("workbuddy self-commit -> head_changed", r["result"] == "head_changed")

    set_env(FAKE_CODEBUDDY_MODE="quota_stderr")
    rq = fresh_repo("repo-quota")
    r = driver.cmd_run_round(ns(repo=rq, poll=0.2))
    check(
        "workbuddy quota error in stderr kills turn -> quota_exceeded + cooldown",
        r["result"] == "quota_exceeded" and load_state(rq).get("failureCooldown") is not None,
    )

    set_env(FAKE_CODEBUDDY_MODE="rate_limit_3")
    rl = fresh_repo("repo-ratelimit")
    r = driver.cmd_run_round(ns(repo=rl, poll=0.2))
    check("workbuddy repeated rate limit kills turn -> rate_limited", r["result"] == "rate_limited")

    # ---- model mismatch ----
    set_env(FAKE_CODEBUDDY_MODE="ok")
    set_env(FAKE_CODEBUDDY_NEW_SESSION_ID="22222222-2222-4333-8444-555555555555")
    set_env(FAKE_CODEBUDDY_ACTUAL_MODEL="deepseek-v4.1-flash", FAKE_CODEBUDDY_ACTUAL_EFFORT="high")
    rmm = fresh_repo("repo-modelmm", model="workbuddy/other-model$low", require_model=True)
    r = driver.cmd_run_round(ns(repo=rmm))
    del_env("FAKE_CODEBUDDY_ACTUAL_MODEL", "FAKE_CODEBUDDY_ACTUAL_EFFORT")
    check(
        "workbuddy actual model != required --model -> model_mismatch",
        r["result"] == "model_mismatch" and "实际模型" in r["detail"],
    )

    # ---- attach/manual unsupported ----
    ra2 = fresh_repo("repo-attach")
    check(
        "workbuddy run-round rejects --attach",
        "--attach 仅 ZCode" in expect_loop_error(lambda: driver.cmd_run_round(ns(repo=ra2, attach=["/tmp/x"]))),
    )
    check(
        "workbuddy manual-copy rejected (manual not supported)",
        "不支持 manual" in expect_loop_error(lambda: driver.cmd_manual_copy(ns(repo=repo))),
    )
    check(
        "workbuddy wait-round rejected (auto mode)",
        "仅用于 manual" in expect_loop_error(lambda: driver.cmd_wait_round(ns(repo=repo))),
    )

    # ---- probe ----
    set_env(FAKE_CODEBUDDY_MODE="ok")
    set_env(FAKE_CODEBUDDY_NEW_SESSION_ID="33333333-2222-4333-8444-555555555555")
    probe_repo = make_repo(os.path.join(root, "repo-probe"))
    pr = driver.cmd_probe(ns(repo=probe_repo, executor="workbuddy", timeout_sec=30))
    check(
        "workbuddy probe succeeds (writes probe.txt, captures response)",
        pr["ok"] is True and pr["wroteProbeFile"] is True and pr["response"] == "实现完成\n测试通过",
    )

    set_env(FAKE_CODEBUDDY_MODE="auth_hang")
    probe_repo2 = make_repo(os.path.join(root, "repo-probe-auth"))
    pr2 = driver.cmd_probe(ns(repo=probe_repo2, executor="workbuddy", timeout_sec=15))
    check(
        "workbuddy probe detects auth error early -> login_required (not timeout)",
        pr2["ok"] is False and str(pr2.get("reason") or "").startswith("login_required"),
    )

    # ---- recover: transcript reverse lookup + upgrade ----
    rec_repo = make_repo(os.path.join(root, "repo-recover"))
    do_init(ns(repo=rec_repo, executor="workbuddy", session="new", mode="auto"))
    psr = loop_state.cmd_prepare_send(ns(repo=rec_repo, kind="initial"))
    marker_r = psr["marker"]
    sid_r = "44444444-2222-4333-8444-555555555555"
    proj_dir = os.path.join(cb_home, "projects", rec_repo.replace("/", "-"))
    os.makedirs(proj_dir, exist_ok=True)
    sess_path = os.path.join(proj_dir, f"{sid_r}.jsonl")
    with open(sess_path, "w", encoding="utf-8") as f:
        for o in [
            {"type": "message", "role": "user", "sessionId": sid_r, "cwd": rec_repo,
             "content": [{"type": "input_text", "text": marker_r + "\nwork"}]},
            {"type": "message", "role": "assistant", "sessionId": sid_r, "cwd": rec_repo,
             "status": "completed", "model": "deepseek-v4.1-flash", "effort": "high",
             "content": [{"type": "output_text", "text": "recover done"}]},
        ]:
            f.write(json.dumps(o, ensure_ascii=False) + "\n")
    st = load_state(rec_repo)
    st["pendingSend"]["sentAtMs"] = 1
    st["pendingSend"]["result"] = "interrupted"
    loop_state.save_state(rec_repo, st)
    rrec = driver.cmd_recover(ns(repo=rec_repo))
    check(
        "workbuddy recover finds session by marker in transcript and upgrades to done",
        rrec.get("result") == "done"
        and load_state(rec_repo)["session"]["id"] == sid_r
        and "recover done" in (rrec.get("summaryHead") or ""),
    )
    # incomplete turn -> interrupted
    rec2 = make_repo(os.path.join(root, "repo-recover2"))
    do_init(ns(repo=rec2, executor="workbuddy", session="new", mode="auto"))
    loop_state.cmd_prepare_send(ns(repo=rec2, kind="initial"))
    st = load_state(rec2)
    st["session"]["id"] = sid_r
    st["session"]["rolloutPath"] = sess_path
    st["pendingSend"]["sentAtMs"] = 1
    st["pendingSend"]["result"] = "no_session_id"
    st["pendingSend"]["marker"] = "marker-not-in-session"
    loop_state.save_state(rec2, st)
    rrec2 = driver.cmd_recover(ns(repo=rec2))
    check("workbuddy recover without completed marker entry -> interrupted", rrec2.get("result") == "interrupted")
