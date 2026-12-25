#!/usr/bin/env python3
"""State manager for the agent-review-loop skill.

All state lives in <repo>/.review-loop/state.json (or legacy <repo>/.zcode-review-loop/state.json when it already exists),
excluded from git via .git/info/exclude. Executor selection is persisted in state.executor (zcode default).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import (  # noqa: E402
    DEFAULT_LIMITS,
    DEFAULT_MAX_ROUNDS,
    EXECUTOR_LABELS,
    FAILURE_COOLDOWN_RESULTS,
    LEGACY_STATE_DIR_NAME,
    LoopError,
    STATE_DIR_NAME,
    active_failure_cooldown,
    diff_snapshots,
    ensure_git_exclude,
    ensure_state_dirs,
    failure_cooldown_sec,
    format_model_info,
    git,
    git_head,
    git_tracked_files,
    is_git_repo,
    iso_now,
    load_state,
    model_matches,
    new_loop_id,
    new_marker,
    now_ms,
    parse_model_spec,
    pgid_alive,
    pid_alive,
    read_pid_file,
    runtime_residue,
    save_state,
    scope_files,
    snapshot_workspace,
    state_dir,
    state_dir_name,
    state_path,
    update_pid_file,
)

EXECUTORS = ("zcode", "codex", "claude", "agy", "mcode", "workbuddy")


def _adapter(executor: str):
    from adapters import get_adapter
    return get_adapter(executor)


def _resolve_repo(repo: str) -> str:
    repo = os.path.abspath(repo)
    if not is_git_repo(repo):
        raise LoopError(f"不是 git 仓库：{repo}")
    return repo


def _session_workspace_matches(info: dict, repo: str) -> bool:
    real_repo = os.path.realpath(repo)
    for key in ("directory", "path", "owner_project_path"):
        val = info.get(key)
        if val and os.path.realpath(val) == real_repo:
            return True
    return False


def _resolve_session(repo: str, session_arg: str) -> tuple[dict, str | None]:
    from adapters import zcode as zc
    warning = None
    if not session_arg or session_arg == "auto":
        sessions = zc.list_sessions(repo)
        if not sessions:
            raise LoopError(f"ZCode 中没有工作区为 {repo} 的会话；请先在 ZCode 中打开该目录并创建/打开任务")
        if len(sessions) > 1:
            lines = [f"- {s.get('id')}：{s.get('title') or '(无标题)'}" for s in sessions[:10]]
            raise LoopError(
                "该工作区存在多个 ZCode 会话，无法安全猜测目标会话；请用 --session <sess_xxx> 指定：\n"
                + "\n".join(lines)
            )
        chosen = sessions[0]
        info = zc.session_info(chosen["id"])
    else:
        info = zc.session_info(session_arg)
    if not _session_workspace_matches(info, repo):
        raise LoopError(
            f"会话 {info['id']} 的工作区与仓库不匹配：session={info.get('directory') or info.get('path') or info.get('owner_project_path')}, repo={repo}"
        )
    return info, warning


def cmd_init(args: argparse.Namespace) -> dict:
    repo = _resolve_repo(args.repo)
    if os.path.isfile(state_path(repo)) and not args.force:
        old = load_state(repo)
        raise LoopError(
            f"已有循环状态（loopId={old.get('loopId')}, phase={old.get('phase')}）；"
            "先 reset --archive 归档，或显式 init --force"
        )
    executor = getattr(args, "executor", None) or "zcode"
    if executor not in EXECUTORS:
        raise LoopError(f"不支持的执行器：{executor}（可选：{', '.join(EXECUTORS)}）")
    adapter = _adapter(executor)
    session_arg = args.session or "new"
    if executor != "zcode":
        if session_arg != "new":
            raise LoopError(
                f"{EXECUTOR_LABELS.get(executor, executor)} 执行器不支持 attach 已有会话（--session {session_arg}）；请用 --session new"
            )
        if args.mode == "manual":
            raise LoopError("manual 模式仅 ZCode 支持；其他执行器请用 --mode auto")
    if executor == "zcode" and args.model and session_arg == "new":
        raise LoopError("当前 ZCode CLI 不支持 --model；请在桌面端建会话后 --session sess_xxx attach")
    if args.model:
        parse_model_spec(args.model)  # 格式不对（缺 provider/ 等）直接拒绝，不等第一轮跑完才暴露
    if args.require_model and not args.model:
        raise LoopError("--require-model 需同时提供 --model")
    if args.mode == "manual" and session_arg in ("new", "auto"):
        raise LoopError(
            "manual 模式只支持显式 --session sess_xxx：新建或自动选中的会话都无法确保用户粘贴的目标；"
            "改用 --session sess_xxx 或 --mode auto"
        )
    if session_arg == "new":
        # 首个发送由 CLI 新建会话；id 为 null 只允许出现在首个发送之前，首轮成功后回写并锁死
        session_state = {
            "id": None,
            "title": "",
            "directory": repo,
            "rolloutPath": None,
            "ownedByLoop": True,
            "model": None,
            "modelExpected": args.model if executor != "zcode" else None,
            "requireModel": bool(args.require_model),
        }
        warning = None
    else:
        from adapters import zcode as zc
        info, warning = _resolve_session(repo, session_arg)
        session_state = {
            "id": info["id"],
            "title": info.get("title") or "",
            "directory": info.get("directory") or info.get("path") or repo,
            "rolloutPath": info.get("rolloutPath") or zc.rollout_path_for(info["id"]),
            "ownedByLoop": False,
            "model": zc.session_model(info["id"]),
            "modelExpected": args.model,
            "requireModel": bool(args.require_model),
        }
        # attach 时期望模型与 DB 实际模型不符 → 直接拒绝（D3：不做任何覆盖）
        if args.model and session_state["model"] and not model_matches(session_state["model"], args.model):
            raise LoopError(
                f"会话 {info['id']} 实际模型 {session_state['model']} 与 --model {args.model} 期望不符；"
                "请确认桌面端会话模型后重试"
            )
    if executor == "zcode":
        from adapters import zcode as zc
        cli_path = zc.resolve_cli_path() if args.mode == "auto" else None
    else:
        cli_path = adapter.resolve_binary()
    ensure_state_dirs(repo)
    ensure_git_exclude(repo)
    if not args.max_rounds or args.max_rounds < 1:
        raise LoopError("--max-rounds 必须 >= 1")

    sd_name = state_dir_name(repo)
    label = EXECUTOR_LABELS.get(executor, executor)
    base_mode = "current" if args.include_current else "future"
    excludes = list(args.exclude or [])
    snapshot = snapshot_workspace(repo, excludes)
    warnings: list[str] = []
    if warning:
        warnings.append(warning)
    if snapshot:
        preview = ", ".join(sorted(snapshot)[:10])
        warnings.append(f"基线不干净：{len(snapshot)} 个未提交改动（前 10：{preview}）")
    tracked = git(repo, "ls-files", "--", sd_name, check=False)
    if tracked.returncode == 0 and tracked.stdout.strip():
        warnings.append(f"状态目录被 git 跟踪（{sd_name}/ 下有已跟踪文件）；建议 git rm --cached 后依赖 .git/info/exclude")
    state = {
        "version": 2,
        "loopId": new_loop_id(),
        "repo": repo,
        "createdAt": iso_now(),
        "updatedAt": iso_now(),
        "executor": executor,
        "session": session_state,
        "mode": args.mode,
        "transport": "cli" if args.mode == "auto" else "manual",
        "cliPath": cli_path,
        "modelSelection": args.model,
        "maxRounds": int(args.max_rounds),
        "limits": dict(DEFAULT_LIMITS),
        "verifyCommands": list(args.verify or []),
        "excludePatterns": excludes,
        "baseline": {
            "mode": base_mode,
            "head": git_head(repo),
            "capturedAt": iso_now(),
            "files": snapshot,
        },
        "round": 0,
        "rounds": [],
        "initial": None,
        "pendingSend": None,
        "phase": "idle",
        "pauseReason": None,
        "lastZcodeSummaryHint": None,
        "initialTaskFile": None,
        "nextAction": f"准备初始任务（如需 {label} 实现）或运行 ponytail-review 做第 1 轮审核，然后 record-review",
    }
    if args.baseline_verify:
        if not state["verifyCommands"]:
            raise LoopError("--baseline-verify 需要配合 --verify 提供验证命令")
        state["baseline"]["verifyHealth"] = run_verify(repo, {"verifyCommands": state["verifyCommands"]})

    if args.task_file:
        src = os.path.abspath(args.task_file)
        if not os.path.isfile(src):
            raise LoopError(f"任务文件不存在：{src}")
        dst_rel = os.path.join(sd_name, "prompts", "initial-task.md")
        dst = os.path.join(repo, dst_rel)
        shutil.copyfile(src, dst)
        state["initialTaskFile"] = dst_rel
        state["nextAction"] = f"运行 loop_state.py prepare-send --kind initial 并发送给 {label}"

    save_state(repo, state)
    return {
        "ok": True,
        "repo": repo,
        "loopId": state["loopId"],
        "executor": executor,
        "executorLabel": label,
        "session": state["session"],
        "mode": state["mode"],
        "transport": state["transport"],
        "cliPath": state["cliPath"],
        "stateDir": state_dir(repo),
        "maxRounds": state["maxRounds"],
        "baselineMode": base_mode,
        "baselineDirtyCount": len(snapshot),
        "baselineHead": state["baseline"]["head"],
        "warning": warning,
        "warnings": warnings,
        "stateFile": os.path.join(state_dir(repo), "state.json"),
    }


def predicted_model_info(state: dict) -> dict:
    """派发时预计执行的模型：已有实际模型用 session.model；否则用 init --model 声明值；zcode 回退默认选择。"""
    sess = state.get("session") or {}
    executor = state.get("executor") or "zcode"
    raw = sess.get("model")
    source = "actual" if raw else None
    verified = True if raw else None
    if not raw:
        raw = state.get("modelSelection")
        if raw:
            source, verified = "declared", False
    if not raw and executor == "zcode":
        from adapters import zcode as zc
        raw = zc.default_model_selection()
        source, verified = "provider_config.defaultModelSelection", False
    info = format_model_info(raw, executor=executor, source=source, verified=verified)
    info["source"] = source
    return info


def summarize_state(state: dict) -> dict:
    pending = state.get("pendingSend")
    pending_brief = None
    if pending:
        pending_brief = {
            "kind": pending.get("kind"),
            "round": pending.get("round"),
            "marker": pending.get("marker"),
            "messageFile": pending.get("messageFile"),
            "sentAtMs": pending.get("sentAtMs"),
            "deliveredAtMs": pending.get("deliveredAtMs"),
            "result": pending.get("result"),
            "detail": pending.get("detail"),
            "diag": pending.get("diag"),
            "changedFiles": pending.get("changedFiles"),
        }
    baseline_files = (state.get("baseline") or {}).get("files") or {}
    last_round = None
    cands = [
        e
        for e in ([state.get("initial")] + list(state.get("rounds") or []))
        if e and (e.get("completedAtMs") or e.get("sentAtMs"))
    ]
    if cands:
        lr = max(cands, key=lambda e: (e.get("completedAtMs") or e.get("sentAtMs") or 0))
        last_round = {
            "result": lr.get("result"),
            "detail": lr.get("detail"),
            "durationMs": lr.get("durationMs"),
            "diag": lr.get("diag"),
            "changedFiles": lr.get("changedFiles"),
        }
    repo = state.get("repo") or "."
    runtime = None
    if state.get("phase") in ("working", "zcode_working", "send_prepared") and pending:
        logs_dir = os.path.join(state_dir(repo), "logs")
        best = None
        if os.path.isdir(logs_dir):
            for name in os.listdir(logs_dir):
                if not (name.startswith("run-") and name.endswith(".meta.json")):
                    continue
                try:
                    with open(os.path.join(logs_dir, name), "r", encoding="utf-8") as f:
                        d = json.load(f)
                except (OSError, ValueError):
                    continue
                if not isinstance(d, dict) or d.get("marker") != pending.get("marker"):
                    continue
                if best is None or str(d.get("startedAt") or "") > str(best.get("startedAt") or ""):
                    best = d
        if best is not None:
            best["alive"] = pid_alive(int(best.get("pid") or 0)) and not best.get("endedAt")
        runtime = best
    try:
        residue = runtime_residue(repo)
    except Exception:
        residue = {"runPid": None, "runPidAlive": False, "presencePidsAlive": []}
    actual_model_raw = (state.get("session") or {}).get("model") or (runtime or {}).get("model")
    executor = state.get("executor") or "zcode"
    try:
        capabilities = _adapter(executor).CAPABILITIES
    except Exception:
        capabilities = None
    return {
        "ok": True,
        "repo": state.get("repo"),
        "loopId": state.get("loopId"),
        "executor": executor,
        "executorLabel": EXECUTOR_LABELS.get(executor, executor),
        "stateDir": state_dir(state.get("repo") or "."),
        "capabilities": capabilities,
        "phase": state.get("phase"),
        "round": state.get("round"),
        "maxRounds": state.get("maxRounds"),
        "mode": state.get("mode"),
        "session": state.get("session"),
        "modelInfo": format_model_info(
            actual_model_raw,
            executor=executor,
            source=("actual" if actual_model_raw else None),
            verified=(True if actual_model_raw else None),
        ),
        "verifyCommands": state.get("verifyCommands"),
        "baseline": {
            "mode": (state.get("baseline") or {}).get("mode"),
            "head": (state.get("baseline") or {}).get("head"),
            "dirtyCount": len(baseline_files),
            "dirtyPreview": sorted(baseline_files)[:10],
            "verifyHealth": (state.get("baseline") or {}).get("verifyHealth"),
        },
        "pendingSend": pending_brief,
        "lastZcodeSummaryHint": state.get("lastZcodeSummaryHint"),
        "lastRound": last_round,
        "lastChangedFiles": (last_round or {}).get("changedFiles"),
        "runtime": runtime,
        "residue": residue,
        "failureCooldown": active_failure_cooldown(state),
        "rounds": [
            {
                "round": r.get("round"),
                "mustFix": r.get("mustFix"),
                "shouldFix": r.get("shouldFix"),
                "nice": r.get("nice"),
                "verdict": r.get("verdict"),
                "reviewFile": r.get("reviewFile"),
                "marker": r.get("marker"),
                "sentAtMs": r.get("sentAtMs"),
                "completedAtMs": r.get("completedAtMs"),
                "result": r.get("result"),
                "model": r.get("model"),
            }
            for r in state.get("rounds") or []
        ],
        "initial": state.get("initial"),
        "pauseReason": state.get("pauseReason"),
        "nextAction": state.get("nextAction"),
    }


def cmd_status(args: argparse.Namespace) -> dict:
    repo = os.path.abspath(args.repo)
    state = load_state(repo)
    return summarize_state(state)


def cmd_scope(args: argparse.Namespace) -> dict:
    repo = os.path.abspath(args.repo)
    state = load_state(repo)
    scope = scope_files(repo, state)
    scope["ok"] = True
    return scope


def run_verify(repo: str, state: dict, timeout_sec: float = 300.0, only: int | None = None) -> dict:
    """逐条运行 verifyCommands（shell=True, cwd=repo）；不改 phase；日志写 logs/verify-<ts>.log。"""
    cmds = [c for c in (state.get("verifyCommands") or []) if c]
    if not cmds:
        raise LoopError("没有 verifyCommands（init --verify），无法运行 verify")
    if only is not None:
        idx = int(only)
        if idx < 0 or idx >= len(cmds):
            raise LoopError(f"--only {idx} 超出范围（共 {len(cmds)} 条，索引 0-{len(cmds) - 1}）")
        cmds = [cmds[idx]]
    logs_dir = os.path.join(state_dir(repo), "logs")
    os.makedirs(logs_dir, exist_ok=True)
    log_abs = os.path.join(logs_dir, f"verify-{time.strftime('%Y%m%d-%H%M%S')}.log")
    results = []
    with open(log_abs, "w", encoding="utf-8") as lf:
        for cmd in cmds:
            t0 = time.time()
            exit_code = None
            timed_out = False
            tail = ""
            try:
                proc = subprocess.run(
                    cmd, shell=True, cwd=repo, timeout=timeout_sec, capture_output=True, text=True, errors="replace"
                )
                exit_code = proc.returncode
                tail = ((proc.stdout or "") + (proc.stderr or ""))[-400:]
            except subprocess.TimeoutExpired:
                timed_out = True
                tail = ""
            dur = int((time.time() - t0) * 1000)
            results.append({"cmd": cmd, "exitCode": exit_code, "durationMs": dur, "timedOut": timed_out, "tail": tail})
            lf.write(f"$ {cmd}\nexit={exit_code} timedOut={timed_out} durationMs={dur}\n{tail}\n\n")
    passed = sum(1 for r in results if r["exitCode"] == 0)
    return {
        "ok": True,
        "passed": passed,
        "total": len(results),
        "results": results,
        "logFile": os.path.relpath(log_abs, repo),
    }


def cmd_verify(args: argparse.Namespace) -> dict:
    repo = os.path.abspath(args.repo)
    state = load_state(repo)
    out = run_verify(repo, state, timeout_sec=float(args.timeout_sec or 300), only=args.only)
    return out


def cmd_reset(args: argparse.Namespace) -> dict:
    """归档并清空当前 loop（默认复制到 history/<loopId>-<ts>/），为重新 init 做准备。"""
    repo = _resolve_repo(args.repo)
    sd = state_dir(repo)
    if not os.path.isfile(state_path(repo)):
        raise LoopError(f"没有循环状态：{state_path(repo)}")
    pidf = read_pid_file(repo)
    round_alive = bool(
        pidf
        and pidf.get("endedAt") is None
        and (pid_alive(int(pidf.get("pythonPid") or 0)) or pgid_alive(int(pidf.get("childPgid") or 0)))
    )
    if round_alive and not args.force:
        raise LoopError("仍有运行中的回合；先 zcode_cli.py stop --repo <repo>，或 reset --force")
    state = load_state(repo)
    preserved: list[str] = []
    archived_to = None
    if not args.no_archive:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        dest = os.path.join(sd, "history", f"{state.get('loopId') or 'loop'}-{stamp}")
        os.makedirs(dest, exist_ok=True)
        for name in ("state.json", "run.pid", "run.lock"):
            src = os.path.join(sd, name)
            if os.path.isfile(src):
                shutil.copy2(src, os.path.join(dest, name))
        for sub in ("reviews", "prompts", "logs"):
            src = os.path.join(sd, sub)
            if os.path.isdir(src):
                shutil.copytree(src, os.path.join(dest, sub), dirs_exist_ok=True)
        archived_to = dest
    # 清理活动文件；回合仍存活（--force 强行重置）时保留 run.pid/run.lock：
    # 旧回合还持着该文件的 flock，删了会让新 run-round 拿到新锁、双写 state
    cleanup = ["state.json", "stop.requested"]
    if not round_alive:
        cleanup += ["run.pid", "run.lock"]
    for name in cleanup:
        try:
            os.remove(os.path.join(sd, name))
        except OSError:
            pass
    for sub, keep_all in (("reviews", False), ("logs", False)):
        d = os.path.join(sd, sub)
        if os.path.isdir(d):
            for name in os.listdir(d):
                try:
                    os.remove(os.path.join(d, name))
                except OSError:
                    pass
    prompts_dir = os.path.join(sd, "prompts")
    if os.path.isdir(prompts_dir):
        for name in os.listdir(prompts_dir):
            if name == "initial-task-source.md":
                preserved.append(f"prompts/{name}")
                continue
            try:
                os.remove(os.path.join(prompts_dir, name))
            except OSError:
                pass
    return {
        "ok": True,
        "archivedTo": archived_to,
        "preserved": preserved,
        "readyForInit": True,
    }


def _find_round(state: dict, round_no: int) -> dict | None:
    for r in state.get("rounds") or []:
        if int(r.get("round", -1)) == int(round_no):
            return r
    return None


def cmd_record_review(args: argparse.Namespace) -> dict:
    repo = os.path.abspath(args.repo)
    state = load_state(repo)
    round_no = int(args.round)
    if round_no < 1:
        raise LoopError("--round 必须 >= 1")
    if int(args.must) < 0 or int(args.should) < 0 or int(args.nice) < 0:
        raise LoopError("must / should / nice 必须是非负整数")

    review_file = args.review_file
    if review_file and not os.path.isabs(review_file):
        abs_review = os.path.join(repo, review_file)
    else:
        abs_review = review_file
    if not abs_review or not os.path.isfile(abs_review):
        raise LoopError(f"审核报告文件不存在：{review_file}")
    try:
        rel_review = os.path.relpath(abs_review, repo)
    except Exception:
        rel_review = abs_review

    passed = int(args.must) == 0 and int(args.should) == 0
    verdict = "pass" if passed else "request_changes"
    entry = _find_round(state, round_no)
    if entry is None:
        entry = {"round": round_no}
        state.setdefault("rounds", []).append(entry)
    entry.update(
        {
            "reviewFile": rel_review,
            "mustFix": int(args.must),
            "shouldFix": int(args.should),
            "nice": int(args.nice),
            "verdict": verdict,
            "recordedAt": iso_now(),
            "reviewRound": round_no,
        }
    )
    state["round"] = max(int(state.get("round") or 0), round_no)
    state["updatedAt"] = iso_now()
    if passed:
        state["phase"] = "passed"
        state["pauseReason"] = None
        state["nextAction"] = "审核通过：向用户汇报最终结果并停止循环，不要再给执行器派工"
    else:
        state["phase"] = "review_ready"
        state["pauseReason"] = None
        state["pendingSend"] = None
        state["nextAction"] = (
            f"运行 loop_state.py prepare-send --kind review --round {round_no}，"
            "然后在后台运行 driver.py run-round"
        )
    save_state(repo, state)
    return {
        "ok": True,
        "round": round_no,
        "verdict": verdict,
        "phase": state["phase"],
        "nextAction": state["nextAction"],
    }


def _verify_text(state: dict) -> str:
    cmds = [c for c in (state.get("verifyCommands") or []) if c]
    if not cmds:
        return "仓库既有验证命令"
    return " / ".join(f"`{c}`" for c in cmds)


def _worker_role_block(repo: str) -> str:
    sd = state_dir_name(repo)
    return (
        "【实现方角色声明】你是本次代码任务的实现方（implementer），不是审核者；计划和审核由外部 WorkBuddy 会话负责。\n"
        "- 禁止调用 Skill 工具加载任何 skill（尤其 agent-review-loop / zcode-review-loop / ponytail-review），也不要读取它们的 SKILL.md 或 references。\n"
        f"- 禁止读取、修改、删除 `{sd}/` 下除本指令指向的任务/审核文件以外的任何内容；"
        "禁止运行 loop_state.py / driver.py / zcode_session.py（loop 状态只能由外部会话改）。\n"
        "- 只修改业务代码完成本指令；不要 git commit / stash / reset；完成后只回复修改摘要与验证结果。\n"
    )


WORKER_ROLE_BLOCK = _worker_role_block(".")


def _send_next_action(state: dict) -> str:
    if state.get("mode") == "manual":
        return "运行 driver.py manual-copy 复制指令；用户手动粘贴发送并确认送达后 mark-sent --via manual + mark-delivered，再后台运行 driver.py wait-round"
    return "在后台运行 driver.py run-round --repo <repo>（阻塞至本轮结束），完成后读其输出"


def cmd_prepare_send(args: argparse.Namespace) -> dict:
    repo = os.path.abspath(args.repo)
    state = load_state(repo)
    kind = args.kind
    if kind not in ("initial", "review"):
        raise LoopError("--kind 必须是 initial 或 review")
    pending = state.get("pendingSend")
    if pending and not args.force:
        if pending.get("sentAtMs") and not pending.get("completedAtMs"):
            raise LoopError(
                f"已有进行中的发送 {pending.get('marker')}（本轮未结束）；若确认要放弃并用新指令，请加 --force"
            )
        if not pending.get("sentAtMs") and pending.get("preparedAtMs"):
            # 尚未发送：允许覆盖重新生成
            pass

    if kind == "review":
        round_no = int(args.round if args.round is not None else state.get("round") or 0)
        entry = _find_round(state, round_no)
        if not entry or not entry.get("reviewFile"):
            raise LoopError(f"没有第 {round_no} 轮审核记录（先运行 record-review）")
        review_rel = entry["reviewFile"]
        abs_review = review_rel if os.path.isabs(review_rel) else os.path.join(repo, review_rel)
        if not os.path.isfile(abs_review):
            raise LoopError(f"审核报告不存在：{abs_review}")
        marker = new_marker(state["loopId"], "review", round_no)
        sd_name = state_dir_name(repo)
        text = (
            f"{marker}\n"
            f"{_worker_role_block(repo)}"
            f"请阅读 {abs_review}（第 {round_no} 轮代码审核结果）。"
            f"请逐项修复其中的 Must fix 和 Should fix（Nice to have 自行取舍）；"
            f"完成后运行 {_verify_text(state)} 并回复修改摘要，不要自行 commit。"
        )
        short = marker.rsplit(":", 1)[-1].rstrip("]")
        file_rel = os.path.join(sd_name, "prompts", f"review-r{round_no}-{short}.txt")
        file_abs = os.path.join(repo, file_rel)
        os.makedirs(os.path.dirname(file_abs), exist_ok=True)
        with open(file_abs, "w", encoding="utf-8") as f:
            f.write(text + "\n")
        state["pendingSend"] = {
            "kind": "review",
            "round": round_no,
            "marker": marker,
            "messageFile": file_rel,
            "messageFileAbs": file_abs,
            "preparedAtMs": now_ms(),
            "sentAtMs": None,
            "deliveredAtMs": None,
            "sentVia": None,
            "completedAtMs": None,
            "preSendFiles": snapshot_workspace(repo, list(state.get("excludePatterns") or [])),
        }
        state["phase"] = "send_prepared"
        state["pauseReason"] = None
        state["updatedAt"] = iso_now()
        state["nextAction"] = _send_next_action(state)
    else:
        task_rel = state.get("initialTaskFile")
        if not task_rel:
            raise LoopError("init 时未提供 --task-file，无法生成 initial 指令")
        abs_task = task_rel if os.path.isabs(task_rel) else os.path.join(repo, task_rel)
        if not os.path.isfile(abs_task):
            raise LoopError(f"初始任务文件不存在：{abs_task}")
        marker = new_marker(state["loopId"], "init", 0)
        sd_name = state_dir_name(repo)
        text = (
            f"{marker}\n"
            f"{_worker_role_block(repo)}"
            f"请阅读 {abs_task} 中的任务要求并完整实现：逐项落地，不要自行 commit；"
            f"完成后运行 {_verify_text(state)} 并回复修改摘要。"
        )
        short = marker.rsplit(":", 1)[-1].rstrip("]")
        file_rel = os.path.join(sd_name, "prompts", f"initial-{short}.txt")
        file_abs = os.path.join(repo, file_rel)
        os.makedirs(os.path.dirname(file_abs), exist_ok=True)
        with open(file_abs, "w", encoding="utf-8") as f:
            f.write(text + "\n")
        state["pendingSend"] = {
            "kind": "initial",
            "round": 0,
            "marker": marker,
            "messageFile": file_rel,
            "messageFileAbs": file_abs,
            "preparedAtMs": now_ms(),
            "sentAtMs": None,
            "deliveredAtMs": None,
            "sentVia": None,
            "completedAtMs": None,
            "preSendFiles": snapshot_workspace(repo, list(state.get("excludePatterns") or [])),
        }
        state["phase"] = "send_prepared"
        state["pauseReason"] = None
        state["updatedAt"] = iso_now()
        state["nextAction"] = _send_next_action(state)

    save_state(repo, state)
    return {
        "ok": True,
        "kind": kind,
        "round": state["pendingSend"]["round"],
        "marker": state["pendingSend"]["marker"],
        "messageFile": file_rel,
        "messageFileAbs": file_abs,
        "messageText": text,
        "session": state["session"],
        "modelInfo": predicted_model_info(state),
        "mode": state["mode"],
        "nextAction": state["nextAction"],
    }


def _pending_send(state: dict, marker: str) -> dict:
    pending = state.get("pendingSend")
    if not pending or pending.get("marker") != marker:
        raise LoopError(f"pendingSend 与 marker 不匹配：{marker}")
    return pending


def _touch_target_entry(state: dict, pending: dict, **fields) -> None:
    if pending.get("kind") == "review":
        entry = _find_round(state, int(pending.get("round") or 0))
        if entry is None:
            entry = {"round": int(pending.get("round") or 0)}
            state.setdefault("rounds", []).append(entry)
        entry.update(fields)
        entry["marker"] = pending.get("marker")
        entry["sentAtMs"] = pending.get("sentAtMs")
    else:
        init = state.get("initial") or {"round": 0}
        init.update(fields)
        init["marker"] = pending.get("marker")
        # initial 条目跨重试复用：不用未发送 pending 的 None 抹掉历史 sentAtMs
        if pending.get("sentAtMs") or not init.get("sentAtMs"):
            init["sentAtMs"] = pending.get("sentAtMs")
        state["initial"] = init


def mark_sent(repo: str, state: dict, marker: str, via: str, sent_at_ms: int | None = None) -> dict:
    pending = _pending_send(state, marker)
    sent_at = int(sent_at_ms or pending.get("sentAtMs") or now_ms())
    pending["sentAtMs"] = sent_at
    pending["sentVia"] = via
    state["phase"] = "working"
    state["pauseReason"] = None
    state["updatedAt"] = iso_now()
    if via == "manual":
        state["nextAction"] = "后台运行 driver.py wait-round --repo <repo> 等 done/stalled/timeout"
    else:
        state["nextAction"] = "run-round 后台任务结束时本轮即结束；完成后运行 loop_state.py status"
    _touch_target_entry(state, pending)
    save_state(repo, state)
    return {
        "ok": True,
        "marker": marker,
        "sentAtMs": sent_at,
        "via": via,
        "phase": state["phase"],
        "modelInfo": predicted_model_info(state),
    }


def cmd_mark_sent(args: argparse.Namespace) -> dict:
    repo = os.path.abspath(args.repo)
    state = load_state(repo)
    return mark_sent(repo, state, args.marker, args.via, args.sent_at_ms)


def cmd_mark_delivered(args: argparse.Namespace) -> dict:
    repo = os.path.abspath(args.repo)
    state = load_state(repo)
    pending = _pending_send(state, args.marker)
    pending["deliveredAtMs"] = int(args.time_created or now_ms())
    if args.message_id:
        pending["deliveredMessageId"] = args.message_id
    state["updatedAt"] = iso_now()
    save_state(repo, state)
    return {"ok": True, "marker": args.marker, "deliveredAtMs": pending["deliveredAtMs"]}


def cmd_pause(args: argparse.Namespace) -> dict:
    repo = os.path.abspath(args.repo)
    state = load_state(repo)
    state["phase"] = "paused"
    state["pauseReason"] = args.reason
    state["updatedAt"] = iso_now()
    state["nextAction"] = args.next_action or "向用户说明暂停原因并等待用户处理后运行 loop_state.py resume"
    save_state(repo, state)
    return {"ok": True, "phase": "paused", "pauseReason": args.reason, "nextAction": state["nextAction"]}


def cmd_resume(args: argparse.Namespace) -> dict:
    repo = os.path.abspath(args.repo)
    state = load_state(repo)
    if state.get("phase") == "passed":
        pass
    elif any(r.get("verdict") == "pass" for r in state.get("rounds") or []):
        state["phase"] = "passed"
    else:
        pending = state.get("pendingSend")
        last_round = None
        for r in state.get("rounds") or []:
            if last_round is None or int(r.get("round", 0)) > int(last_round.get("round", 0)):
                last_round = r
        if pending and pending.get("sentAtMs") and not pending.get("completedAtMs"):
            state["phase"] = "working"
            state["nextAction"] = "先运行 driver.py recover --repo <repo> 判定上一轮结果，不要重发"
        elif pending and not pending.get("sentAtMs"):
            state["phase"] = "send_prepared"
            state["nextAction"] = (
                "待发指令已就绪：在后台运行 driver.py run-round --repo <repo>（manual 模式走 manual-copy）"
            )
        elif last_round and last_round.get("verdict") == "request_changes":
            if pending and pending.get("completedAtMs"):
                state["phase"] = "review_pending"
                state["nextAction"] = f"运行 ponytail-review 审核第 {int(last_round['round']) + 1} 轮"
            else:
                state["phase"] = "review_ready"
                state["nextAction"] = f"运行 loop_state.py prepare-send --kind review --round {last_round['round']} 并发送"
        else:
            state["phase"] = "idle"
            state["nextAction"] = "运行 ponytail-review 做第 1 轮审核，或先 prepare-send --kind initial"
    state["pauseReason"] = None
    state["updatedAt"] = iso_now()
    # 首轮已有结论但 session.id 仍为空：先 recover 反查（此时 pending 还持有旧 marker，重 prepare 会丢锚点）
    pending = state.get("pendingSend")
    if (
        pending
        and pending.get("completedAtMs")
        and not (state.get("session") or {}).get("id")
        and (state.get("initial") or {}).get("sentAtMs")
        and not any(r.get("sentAtMs") for r in state.get("rounds") or [])
    ):
        if pending.get("result") == "session_unknown":
            state["nextAction"] = "已确认未建会话：重新 prepare-send --kind initial 后在后台运行 driver.py run-round 重试首轮"
        else:
            state["nextAction"] = (
                "先运行 driver.py recover --repo <repo> 反查上一次首轮的会话（不要先重新 prepare-send）；"
                "确认未建会话后再重试"
            )
    fc = active_failure_cooldown(state)
    if fc:
        state["nextAction"] = (
            f"{state['nextAction']}；注意：上一次因 {fc.get('result')} 失败仍在冷却中，还需 "
            f"{int(fc.get('remainingSec') or 0)}s（至 "
            f"{time.strftime('%H:%M:%S', time.localtime(int(fc.get('untilMs') or 0) / 1000))}），"
            "冷却期内 run-round 会拒绝，确认恢复后可加 --force-cooldown 立即重试"
        )
    save_state(repo, state)
    return {"ok": True, "phase": state["phase"], "nextAction": state["nextAction"]}


PAUSE_NEXT_ACTIONS = {
    "cli_not_found": "未找到执行器 CLI：运行 driver.py doctor 排查（CLI 路径 / PATH）；不要重发",
    "login_required": "执行器未登录或鉴权失败：请用户按对应 CLI 登录后 resume；不要自动重发",
    "cli_failed": "执行器 CLI 非正常退出：查看 runLogFile 与 stderr；不要自动重发，向用户汇报后等待指示",
    "bad_json": "执行器输出无法解析：查看 run 日志；不要自动重发，向用户汇报后等待指示",
    "session_mismatch": "执行器返回的 sessionId 与 state 不一致：绝不换会话重试；向用户说明并等待决定",
    "no_session_id": "首轮未拿到 sessionId：运行 driver.py recover 反查（zcode 查 DB）；不要重发",
    "session_unknown": "recover 已确认 DB 中无本 marker 的会话（CLI 未建成会话）：可安全 resume 后重新 prepare-send 并重试首轮",
    "session_busy": "目标会话已有进行中的回合/进程：等待其结束后再恢复；不要并发发送",
    "head_changed": "检测到 HEAD 相对基线变化（ZCode 可能自行 commit）：只告警不回滚不 stash，向用户汇报等待决定",
    "timeout": "单轮超时（进程组已杀掉）：可能有半成品改动，见 status.changedFiles；loop 不会自动回滚；向用户汇报并等待决定是否继续或中止",
    "stalled": "执行器长时间无输出/rollout 无更新（进程组已杀掉）：可能有半成品改动，见 status.changedFiles；loop 不会自动回滚；向用户说明；确认后 resume，不要盲发",
    "interrupted": "后台任务被打断：可能有半成品改动，见 status.changedFiles；loop 不会自动回滚；运行 driver.py recover --repo <repo> 判定结果；不要重发",
    "lock_timeout": "ZCode CLI 启动被 ~/.zcode 文件锁超时卡住（常见于另一个 ZCode 回合/项目正在运行，或桌面端刷新残留锁）：先确认没有其它项目的 run-round 在跑（多项目并行给 run-round 加 --wait-lock-sec 排队），退出/重启 ZCode 桌面端后运行 doctor --fix 清理空锁，再 resume；不要自动重试",
    "quota_exceeded": "额度不足，进程组已终止；充值或换模型（桌面端切模型后 attach 新会话）；本会话可能有半成品（见 status.changedFiles）；处理后 resume；不要自动重试",
    "rate_limited": "接口持续限流，进程组已终止；稍后 resume 重试；不要自动重试",
    "lock_preflight": "检测到残留 ZCode 锁（或 --require-no-desktop 下桌面端在跑）；退出桌面端后按 detail 里的 rmdir/rm 命令清理；不要自动重试",
    "stopped": "已人工停止；用 status.changedFiles 检查半成品后决定保留或回滚；可用 recover 复查是否已完成（不重发）",
    "model_mismatch": "实际模型与 --model 期望不符；确认会话模型后决定是否继续",
}


def apply_round_result(
    repo: str,
    state: dict,
    *,
    result: str,
    detail: str = "",
    summary_text: str = "",
    completed_at_ms: int | None = None,
    entry_brief: dict | None = None,
    run_log_file: str | None = None,
    summary_file: str | None = None,
    session_id_returned: str | None = None,
    duration_ms: int | None = None,
    diag: dict | None = None,
    changed_files: dict | None = None,
    verify: dict | None = None,
    model_warning: str | None = None,
    model: str | None = None,
) -> dict:
    pending = state.get("pendingSend")
    if not pending:
        raise LoopError("没有 pendingSend，无法记录回合结果")
    pending["completedAtMs"] = int(completed_at_ms or now_ms())
    pending["result"] = result
    pending["detail"] = detail
    if run_log_file:
        pending["runLogFile"] = run_log_file
    if summary_file:
        pending["zcodeSummaryFile"] = summary_file
    if session_id_returned:
        pending["sessionIdReturned"] = session_id_returned
    if diag is not None:
        pending["diag"] = diag
    if changed_files is not None:
        pending["changedFiles"] = changed_files
    if verify is not None:
        pending["verify"] = verify
    if model_warning:
        pending["modelWarning"] = model_warning
    kind = pending.get("kind")
    round_no = int(pending.get("round") or 0)
    state["updatedAt"] = iso_now()

    entry_fields: dict = {}
    if diag is not None:
        entry_fields["diag"] = diag
    if changed_files is not None:
        entry_fields["changedFiles"] = changed_files
    if model:
        entry_fields["model"] = model

    if result == "done":
        hint = ""
        for line in (summary_text or "").splitlines():
            s = line.strip()
            if s:
                hint = s[:100]
                break
        state["lastZcodeSummaryHint"] = hint or None
        state.pop("failureCooldown", None)
        _touch_target_entry(
            state,
            pending,
            completedAtMs=pending["completedAtMs"],
            durationMs=duration_ms,
            sessionIdReturned=session_id_returned,
            result="done",
            runLogFile=run_log_file,
            zcodeSummaryHint=hint or None,
            zcodeSummaryFile=summary_file,
            **entry_fields,
        )
        next_round = round_no + 1
        state["phase"] = "review_pending"
        state["nextAction"] = (
            f"运行 ponytail-review 审核第 {next_round} 轮（先跑 loop_state.py scope 获取基线以来改动清单），"
            f"报告写入 {STATE_DIR_NAME}/reviews/round-{next_round}.md 后运行 record-review"
        )
    else:
        state["phase"] = "paused"
        state["pauseReason"] = f"{result}: {detail}" if detail else result
        next_action = PAUSE_NEXT_ACTIONS.get(result, "已暂停，向用户汇报后等待指示")
        if result in FAILURE_COOLDOWN_RESULTS:
            cooldown_sec = failure_cooldown_sec(state)
            if cooldown_sec > 0:
                now_ts = now_ms()
                until_ms = now_ts + int(cooldown_sec * 1000)
                state["failureCooldown"] = {
                    "result": result,
                    "atMs": now_ts,
                    "untilMs": until_ms,
                    "cooldownSec": cooldown_sec,
                }
                next_action = (
                    f"{next_action}；已进入 {int(cooldown_sec)}s 冷却（至 "
                    f"{time.strftime('%H:%M:%S', time.localtime(until_ms / 1000))}），"
                    "冷却期内 run-round 会拒绝自动重试（确认恢复后可加 --force-cooldown 立即重试）"
                )
        state["nextAction"] = next_action
        _touch_target_entry(state, pending, result=result, detail=detail, **entry_fields)
    save_state(repo, state)
    return {
        "ok": True,
        "result": result,
        "phase": state["phase"],
        "nextAction": state["nextAction"],
        "entry": entry_brief,
    }


def entry_brief(entry: dict | None) -> dict | None:
    if not entry:
        return None
    text = entry.get("text") or ""
    return {
        "requestId": entry.get("requestId"),
        "finishReason": entry.get("finishReason"),
        "completedAt": entry.get("completedAt"),
        "textHead": text[:240],
        "textLength": len(text),
    }


def finish_round(
    repo: str,
    *,
    result: str,
    detail: str,
    summary_text: str = "",
    run_log_rel: str | None = None,
    session_id_returned: str | None = None,
    entry: dict | None = None,
    diag: dict | None = None,
    model_warning: str | None = None,
    verify: dict | None = None,
) -> dict:
    """落盘结果日志/摘要并调用 apply_round_result（done → review_pending，其余 → paused）。"""
    state = load_state(repo)
    pending = state.get("pendingSend") or {}
    kind = pending.get("kind")
    round_no = int(pending.get("round") or 0)
    executor = state.get("executor") or "zcode"
    raw_model = (state.get("session") or {}).get("model") or (
        (diag or {}).get("model") if isinstance(diag, dict) else None
    )
    if raw_model:
        model_info = format_model_info(raw_model, executor=executor, source="actual", verified=True)
    else:
        # 适配器无法实测模型（如 agy）：回退到 --model 声明值（未实测）/ zcode 默认选择
        model_info = predicted_model_info(state)
    logs_dir = os.path.join(state_dir(repo), "logs")
    os.makedirs(logs_dir, exist_ok=True)
    stamped = time.strftime("%Y%m%d-%H%M%S")
    result_log_abs = os.path.join(logs_dir, f"round-{kind}-r{round_no}-{stamped}.json")
    changed_files = None
    if pending.get("sentAtMs") and pending.get("preSendFiles") is not None:
        excludes = list(state.get("excludePatterns") or [])
        changed_files = diff_snapshots(pending["preSendFiles"], snapshot_workspace(repo, excludes))
        if changed_files["added"]:
            tracked = git_tracked_files(repo, changed_files["added"])
            if tracked:
                changed_files["modified"] = sorted(set(changed_files["modified"]) | tracked)
                changed_files["added"] = sorted(p for p in changed_files["added"] if p not in tracked)
    with open(result_log_abs, "w", encoding="utf-8") as f:
        json.dump(
            {
                "result": result,
                "detail": detail,
                "kind": kind,
                "round": round_no,
                "executor": executor,
                "marker": pending.get("marker"),
                "finishedAt": iso_now(),
                "entry": entry_brief(entry),
                "model": raw_model,
                "modelInfo": model_info,
                "diag": diag,
                "changedFiles": changed_files,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )
        f.write("\n")
    short = ((pending.get("marker") or "").rsplit(":", 1)[-1].rstrip("]")) or "x"
    sidecar_abs = os.path.join(logs_dir, f"run-{kind}-r{round_no}-{short}.meta.json")
    if os.path.isfile(sidecar_abs):
        try:
            with open(sidecar_abs, "r", encoding="utf-8") as f:
                sd = json.load(f)
            if isinstance(sd, dict):
                sd["endedAt"] = sd.get("endedAt") or iso_now()
                sd["result"] = result
                tmp = sidecar_abs + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(sd, f, ensure_ascii=False, indent=2)
                    f.write("\n")
                os.replace(tmp, sidecar_abs)
        except (OSError, ValueError):
            pass
    summary_rel = None
    if result == "done" and summary_text:
        summary_abs = os.path.join(logs_dir, f"{kind}-r{round_no}-{stamped}-{executor}-summary.txt")
        with open(summary_abs, "w", encoding="utf-8") as f:
            f.write(summary_text)
        summary_rel = os.path.relpath(summary_abs, repo)
    duration_ms = None
    if pending.get("sentAtMs"):
        duration_ms = now_ms() - int(pending["sentAtMs"])
    updated = apply_round_result(
        repo,
        state,
        result=result,
        detail=detail,
        summary_text=summary_text,
        run_log_file=run_log_rel,
        summary_file=summary_rel,
        session_id_returned=session_id_returned,
        duration_ms=duration_ms,
        entry_brief=entry_brief(entry),
        diag=diag,
        changed_files=changed_files,
        model_warning=model_warning,
        model=raw_model,
        verify=verify,
    )
    update_pid_file(repo, endedAt=iso_now(), endResult=result)
    print(
        time.strftime("%H:%M:%S"),
        f"ROUND-FINISH result={result} detail={detail}",
        flush=True,
    )
    return {
        "ok": True,
        "result": result,
        "detail": detail,
        "phase": updated.get("phase"),
        "nextAction": updated.get("nextAction"),
        "summaryFile": summary_rel,
        "summaryHead": (summary_text or "")[:600],
        "logFile": os.path.relpath(result_log_abs, repo),
        "runLogFile": run_log_rel,
        "modelInfo": model_info,
        "diag": diag,
        "changedFiles": changed_files,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="agent-review-loop state manager (executors: zcode/codex/claude/agy/mcode/workbuddy)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("init")
    sp.add_argument("--repo", required=True)
    sp.add_argument(
        "--executor",
        choices=list(EXECUTORS),
        default="zcode",
        help="执行器：zcode（默认）/ codex / claude / agy / mcode / workbuddy",
    )
    sp.add_argument(
        "--session",
        default="new",
        help="new（默认：首轮由 CLI 新建会话并锁定）/ "
             "auto（仅 zcode：自动选唯一同工作区会话）/ sess_xxx（仅 zcode：attach 显式会话；可配 --model 校验实际模型）",
    )
    sp.add_argument("--mode", choices=["auto", "manual"], default="auto", help="auto=内置 CLI；manual=人工粘贴降级（仅 zcode + attach）")
    sp.add_argument("--max-rounds", type=int, default=DEFAULT_MAX_ROUNDS)
    sp.add_argument("--verify", action="append", default=[], help="验证命令，可重复")
    sp.add_argument("--exclude", action="append", default=[], help="从审核/监控范围排除的 glob/目录，可重复")
    sp.add_argument("--include-current", action="store_true", help="把启动时已有未提交改动也纳入审核交付范围（接管模式）")
    sp.add_argument("--task-file", default=None, help="初始实现任务/计划文件（复制到状态目录）")
    sp.add_argument("--model", default=None, help="模型选择/期望 provider/model[$level]：codex/claude/agy/mcode 会显式传给 CLI；zcode 仅 attach 时作期望校验")
    sp.add_argument("--require-model", action="store_true", help="运行回合实际模型与 --model 不符时暂停（默认仅 warning）")
    sp.add_argument("--baseline-verify", action="store_true", help="init 时对脏基线预跑一次 verify，结果写 baseline.verifyHealth")
    sp.add_argument("--force", action="store_true", help="已有循环状态时覆盖 state（不动 reviews/prompts/logs）")
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("reset", help="归档当前 loop 到 history/ 并清空活动状态（保留 prompts/initial-task-source.md）")
    sp.add_argument("--repo", required=True)
    sp.add_argument("--no-archive", action="store_true", help="不归档，直接清理")
    sp.add_argument("--force", action="store_true", help="run.pid 仍显示存活时也强制 reset")
    sp.set_defaults(func=cmd_reset)

    sp = sub.add_parser("verify", help="运行 verifyCommands（不改 phase），结果写 logs/verify-*.log")
    sp.add_argument("--repo", required=True)
    sp.add_argument("--timeout-sec", type=float, default=300)
    sp.add_argument("--only", type=int, default=None, help="只运行第 N 条（0 起）")
    sp.set_defaults(func=cmd_verify)

    sp = sub.add_parser("status")
    sp.add_argument("--repo", required=True)
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("scope")
    sp.add_argument("--repo", required=True)
    sp.set_defaults(func=cmd_scope)

    sp = sub.add_parser("record-review")
    sp.add_argument("--repo", required=True)
    sp.add_argument("--round", type=int, required=True)
    sp.add_argument("--must", type=int, required=True)
    sp.add_argument("--should", type=int, required=True)
    sp.add_argument("--nice", type=int, default=0)
    sp.add_argument("--review-file", required=True)
    sp.add_argument("--verdict", choices=["request_changes", "pass"], default=None)
    sp.set_defaults(func=cmd_record_review)

    sp = sub.add_parser("prepare-send")
    sp.add_argument("--repo", required=True)
    sp.add_argument("--kind", choices=["initial", "review"], required=True)
    sp.add_argument("--round", type=int, default=None)
    sp.add_argument("--force", action="store_true")
    sp.set_defaults(func=cmd_prepare_send)

    sp = sub.add_parser("mark-sent")
    sp.add_argument("--repo", required=True)
    sp.add_argument("--marker", required=True)
    sp.add_argument("--via", choices=["auto", "manual"], default="auto")
    sp.add_argument("--sent-at-ms", type=int, default=None)
    sp.set_defaults(func=cmd_mark_sent)

    sp = sub.add_parser("mark-delivered")
    sp.add_argument("--repo", required=True)
    sp.add_argument("--marker", required=True)
    sp.add_argument("--message-id", default=None)
    sp.add_argument("--time-created", type=int, default=None)
    sp.set_defaults(func=cmd_mark_delivered)

    sp = sub.add_parser("pause")
    sp.add_argument("--repo", required=True)
    sp.add_argument("--reason", required=True)
    sp.add_argument("--next-action", default=None)
    sp.set_defaults(func=cmd_pause)

    sp = sub.add_parser("resume")
    sp.add_argument("--repo", required=True)
    sp.set_defaults(func=cmd_resume)
    return p


def main(argv: list[str] | None = None) -> int:
    if os.environ.get("ZCODE_LOOP_ACTIVE") == "1":
        print(
            json.dumps(
                {"ok": False, "error": "禁止被派工的执行器进程调用 loop_state.py（ZCODE_LOOP_ACTIVE=1）；loop 状态只能由宿主会话修改"},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = args.func(args)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except LoopError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    except Exception as exc:  # pragma: no cover - defensive CLI boundary
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
