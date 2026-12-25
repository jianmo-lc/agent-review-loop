#!/usr/bin/env python3
"""Offline checks for executor-agnostic core: state dir/marker, model info, adapter registry, init guards."""
from __future__ import annotations

import os
import re
import subprocess
import sys

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from adapters import EXECUTORS, get_adapter, list_adapters  # noqa: E402
from common import (  # noqa: E402
    LoopError,
    ensure_git_exclude,
    format_model_info,
    is_state_path,
    load_state,
    new_marker,
    parse_model_spec,
    state_dir,
    state_dir_name,
)
import driver  # noqa: E402
import loop_state  # noqa: E402
from tests.harness import (  # noqa: E402
    del_env,
    do_init,
    expect_loop_error,
    make_repo,
    ns,
    run,
    set_env,
)


def run_checks(check, root):
    fake_cli = os.path.join(root, "fake_zcode_cli.py")
    with open(fake_cli, "w", encoding="utf-8") as f:
        f.write("#!/usr/bin/env python3\nimport sys\nif '--version' in sys.argv:\n    print('fake-1.0')\n")
    os.chmod(fake_cli, 0o755)
    fake_home = os.path.join(root, "zhome")
    os.makedirs(fake_home, exist_ok=True)
    set_env(
        ZCODE_CLI_PATH=fake_cli,
        ZCODE_HOME=fake_home,
        ZCODE_DB_PATH=os.path.join(root, "zcode", "cli", "db", "db.sqlite"),
        ZCODE_ROLLOUT_DIR=os.path.join(root, "zcode", "cli", "rollout"),
        ZCODE_LOOP_GLOBAL_LOCK=os.path.join(root, "global.lock"),
    )
    del_env("REVIEW_LOOP_ACTIVE", "ZCODE_LOOP_ACTIVE")

    # ---- marker format ----
    mk = new_marker("abc123", "review", 2)
    check(
        "new_marker uses [review-loop:loop:kind:rN:hex]",
        bool(re.match(r"^\[review-loop:abc123:review:r2:[0-9a-f]{4}\]$", mk)),
    )

    # ---- state dir: default .review-loop; legacy reused in place ----
    r1 = make_repo(os.path.join(root, "repo-sd1"))
    check("state_dir default is .review-loop", state_dir_name(r1) == ".review-loop" and state_dir(r1) == os.path.join(r1, ".review-loop"))
    r2 = make_repo(os.path.join(root, "repo-sd2"))
    os.makedirs(os.path.join(r2, ".zcode-review-loop"), exist_ok=True)
    with open(os.path.join(r2, ".zcode-review-loop", "state.json"), "w") as f:
        f.write("{}")
    check("state_dir reuses legacy dir when legacy state.json exists", state_dir_name(r2) == ".zcode-review-loop")
    r3 = make_repo(os.path.join(root, "repo-sd3"))
    os.makedirs(os.path.join(r3, ".zcode-review-loop"), exist_ok=True)
    with open(os.path.join(r3, ".zcode-review-loop", "state.json"), "w") as f:
        f.write("{}")
    os.makedirs(os.path.join(r3, ".review-loop"), exist_ok=True)
    check("state_dir prefers new dir once it exists", state_dir_name(r3) == ".review-loop")

    # ---- git exclude covers both dirs ----
    ensure_git_exclude(r1)
    excl = open(os.path.join(r1, ".git", "info", "exclude"), encoding="utf-8").read()
    check(
        "git exclude lists both .review-loop and .zcode-review-loop",
        "/.review-loop/" in excl and "/.zcode-review-loop/" in excl,
    )
    check(
        "is_state_path covers both state dirs",
        is_state_path(".review-loop/state.json")
        and is_state_path(".zcode-review-loop/state.json")
        and not is_state_path("src/app.ts"),
    )

    # ---- model spec / model info ----
    parsed = parse_model_spec("codex/gpt-5.3-codex$high")
    check(
        "parse_model_spec splits provider/model$level",
        parsed == {"providerId": "codex", "modelId": "gpt-5.3-codex", "reasoningLevel": "high"},
    )
    check("parse_model_spec rejects missing slash", "provider/model" in expect_loop_error(lambda: parse_model_spec("gpt-5")))
    mi_declared = format_model_info("codex/gpt-5.3-codex$high", executor="codex", source="declared", verified=False)
    check(
        "format_model_info declared adds unverified marker + executor provider name",
        mi_declared["providerName"] == "Codex CLI"
        and mi_declared["source"] == "declared"
        and mi_declared["verified"] is False
        and "（执行方声明，未实测）" in mi_declared["display"]
        and "强度 high" in mi_declared["display"],
    )
    mi_actual = format_model_info("claude/claude-opus-4-6$max", executor="claude", source="actual", verified=True)
    check(
        "format_model_info actual has no declared marker",
        mi_actual["providerName"] == "Claude Code" and "未实测" not in mi_actual["display"],
    )

    # ---- adapter registry ----
    check(
        "EXECUTORS lists six named executors",
        EXECUTORS == ("zcode", "codex", "claude", "agy", "mcode", "workbuddy"),
    )
    zc = get_adapter("zcode")
    check(
        "zcode adapter exposes executor label + capabilities",
        zc.EXECUTOR == "zcode"
        and zc.LABEL == "ZCode"
        and all(zc.CAPABILITIES.get(k) for k in ("session", "rollout", "lockPreflight", "presence", "manual", "globalLock", "errorClassification", "modelActual")),
    )
    check("unknown executor rejected", "未知执行器" in expect_loop_error(lambda: get_adapter("nope")))
    names = [a["executor"] for a in list_adapters()]
    check("list_adapters includes zcode", "zcode" in names)

    # ---- init guards ----
    r4 = make_repo(os.path.join(root, "repo-init"))
    init = do_init(ns(repo=r4, session="new", mode="auto"))
    st = load_state(r4)
    check(
        "init defaults executor=zcode and persists it",
        init["executor"] == "zcode" and st["executor"] == "zcode" and init["stateDir"] == state_dir(r4),
    )
    check("init rejects unknown executor", "不支持的执行器" in expect_loop_error(lambda: do_init(ns(repo=r4, executor="bogus", force=True))))
    check(
        "init zcode --model with new session rejected",
        "不支持 --model" in expect_loop_error(lambda: do_init(ns(repo=r4, model="zcode/glm$max", force=True))),
    )
    check(
        "init --require-model without --model rejected",
        "--require-model" in expect_loop_error(lambda: do_init(ns(repo=r4, require_model=True, force=True))),
    )
    check(
        "init zcode --model (any spec) with new session rejected",
        "--model" in expect_loop_error(lambda: do_init(ns(repo=r4, model="glm", force=True))),
    )

    # ---- legacy phase accepted by status ----
    st = load_state(r4)
    st["phase"] = "zcode_working"
    loop_state.save_state(r4, st)
    summ = loop_state.cmd_status(ns(repo=r4))
    check(
        "status accepts legacy phase zcode_working and reports executor",
        summ["phase"] == "zcode_working" and summ["executor"] == "zcode" and summ["capabilities"]["manual"] is True,
    )
    check(
        "status exposes stateDir and modelInfo source",
        summ["stateDir"] == state_dir(r4) and "source" in summ["modelInfo"],
    )

    # ---- driver guard: worker process may not drive the loop ----
    env = {**os.environ, "REVIEW_LOOP_ACTIVE": "1"}
    proc = subprocess.run(
        [sys.executable, os.path.join(SCRIPT_DIR, "driver.py"), "status", "--repo", r4],
        capture_output=True, text=True, env=env,
    )
    check(
        "driver refuses to run when REVIEW_LOOP_ACTIVE=1",
        proc.returncode == 1 and "REVIEW_LOOP_ACTIVE=1" in proc.stdout,
    )
