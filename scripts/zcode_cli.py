#!/usr/bin/env python3
"""Headless ZCode CLI driver for zcode-review-loop.

Replaces zcode_gui.py (macOS GUI delivery) + zcode_monitor.py (background polling):
  doctor      定位 CLI / node / provider 配置 / DB，无 GUI 检查
  probe       空临时目录里跑一条极小 prompt，验证登录态与写权限（消耗一次模型调用）
  run-round   auto 模式核心执行器：单飞锁 + zcode.cjs -p --json [--resume] + 看门狗 + 断言
  manual-copy 人工降级：剪贴板/全文输出，不碰窗口
  wait-round  manual 模式专用：只盯 rollout 等 done/stalled/timeout
  recover     后台任务被打断后的幂等恢复，绝不重发
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from zcode_common import (  # noqa: E402
    AUTH_ERROR_RE,
    AUTO_CLEAN_REASONS,
    DEFAULT_LIMITS,
    LOCK_TIMEOUT_RE,
    LoopError,
    SESSION_ID_RE,
    RolloutTail,
    StderrTail,
    active_failure_cooldown,
    build_cli_env,
    classify_runtime_error,
    clean_stale_zcode_locks,
    clear_stop_flag,
    cli_base_cmd,
    cli_process_lines,
    cli_version,
    default_model_selection,
    desktop_zcode_processes,
    diff_snapshots,
    extract_json_object,
    find_latest_marker_entry,
    format_model_info,
    git_tracked_files,
    find_newest_rollout_with_marker,
    global_lock_path,
    iso_now,
    load_state,
    marker_process_alive,
    model_matches,
    now_ms,
    pgid_alive,
    pid_alive,
    pid_file_path,
    presence_pids,
    prepare_cli_prompt,
    provider_config_for,
    read_pid_file,
    resolve_cli_path,
    rollout_mtime,
    rollout_path_for,
    runtime_residue,
    save_state,
    scan_zcode_locks,
    session_model,
    snapshot_workspace,
    state_dir,
    state_path,
    stop_requested,
    truncate_text,
    update_pid_file,
    write_pid_file,
    write_stop_flag,
    workspace_digest,
    zcode_db_path,
    zcode_rollout_dir,
    _connect_ro,
)
import loop_state  # noqa: E402

PROBE_PROMPT = "请在当前目录新建文件 probe.txt，内容写 ok；然后只回复：完成"
# 进程扫描不可用时的兜底阈值：rollout 近期有写入就视为「有在飞回合」
BUSY_ROLLOUT_RECENT_SEC = 120.0
# 剔除「上一轮自己刚结束」写入的宽限：mtime 落在上一轮完成时间 + 宽限内视为自己的产物
BUSY_OWN_WRITE_GRACE_MS = 60_000


def _read_message(repo: str, message_file: str) -> tuple[str, str]:
    if not message_file:
        raise LoopError("缺少 messageFile；先运行 loop_state.py prepare-send")
    path = message_file if os.path.isabs(message_file) else os.path.join(repo, message_file)
    if not os.path.isfile(path):
        raise LoopError(f"消息文件不存在：{path}")
    with open(path, "r", encoding="utf-8") as f:
        return path, f.read().strip()


def _lock_content(f) -> str:
    try:
        f.seek(0)
        return f.read().strip()
    except OSError:
        return ""


@contextlib.contextmanager
def _run_lock(repo: str, marker: str, timeout: float | None = None):
    """单飞锁：<stateDir>/run.lock；拿不到说明已有回合在运行。

    timeout=None 保持原快速失败语义；给 timeout 时阻塞等锁至期限（stop 兜底落盘用）。
    """
    if fcntl is None:
        raise LoopError("当前平台不支持 fcntl 文件锁，无法保证 run-round 单飞")
    os.makedirs(state_dir(repo), exist_ok=True)
    path = os.path.join(state_dir(repo), "run.lock")
    f = open(path, "a+")
    try:
        if timeout is None:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise LoopError(
                    f"round_already_running: 另一个回合正在运行（{_lock_content(f) or 'run.lock 被占用'}）；等待其结束，不要并行启动"
                )
        else:
            deadline = time.time() + timeout
            while True:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.time() >= deadline:
                        raise LoopError(
                            f"stop 无法获得 run.lock（run-round 正在收尾，已等 {int(timeout)}s）；稍后重试 stop"
                        )
                    time.sleep(0.2)
        f.seek(0)
        f.truncate()
        f.write(json.dumps({"pid": os.getpid(), "marker": marker, "startedAt": iso_now()}) + "\n")
        f.flush()
        yield
    finally:
        try:
            fcntl.flock(f, fcntl.LOCK_UN)
        except OSError:
            pass
        f.close()


def _lock_holder(repo: str) -> str | None:
    """锁被占用时返回锁文件内容，空闲返回 None。"""
    if fcntl is None:
        return None
    path = os.path.join(state_dir(repo), "run.lock")
    if not os.path.exists(path):
        return None
    try:
        f = open(path, "a+")
    except OSError:
        return None
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return _lock_content(f) or "locked"
        fcntl.flock(f, fcntl.LOCK_UN)
        return None
    finally:
        f.close()


@contextlib.contextmanager
def _global_zcode_lock(repo: str, marker: str, wait_sec: float = 0.0, poll_sec: float = 0.5):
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


@contextlib.contextmanager
def _round_locks(repo: str, marker: str, wait_lock_sec: float = 0.0):
    """先拿本仓库单飞锁（同仓库重复启动立刻拒绝），再排队拿跨仓库全局锁。"""
    with _run_lock(repo, marker):
        with _global_zcode_lock(repo, marker, wait_sec=wait_lock_sec):
            yield


def _global_lock_info() -> dict:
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


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        pgid = os.getpgid(proc.pid)
    except ProcessLookupError:
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    for _ in range(20):
        if proc.poll() is not None:
            return
        time.sleep(0.5)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def _entry_brief(entry: dict | None) -> dict | None:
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


def _finish_round(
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
    raw_model = (state.get("session") or {}).get("model") or (
        (diag or {}).get("model") if isinstance(diag, dict) else None
    )
    model_info = format_model_info(raw_model)
    logs_dir = os.path.join(state_dir(repo), "logs")
    os.makedirs(logs_dir, exist_ok=True)
    stamped = time.strftime("%Y%m%d-%H%M%S")
    result_log_abs = os.path.join(logs_dir, f"round-{kind}-r{round_no}-{stamped}.json")
    # 有 preSendFiles 快照且本轮已发送 → 算半成品差异（lock_preflight 等未发送场景不产生）
    changed_files = None
    if pending.get("sentAtMs") and pending.get("preSendFiles") is not None:
        excludes = list(state.get("excludePatterns") or [])
        changed_files = diff_snapshots(pending["preSendFiles"], snapshot_workspace(repo, excludes))
        # 快照 diff 按「何时进入 git status」分类：本轮才变脏的已跟踪文件会被误归 added，用 git ls-files 归位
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
                "marker": pending.get("marker"),
                "finishedAt": iso_now(),
                "entry": _entry_brief(entry),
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
    # 补写实时 sidecar 的最终 endedAt/result（文件由 run-round 看门狗创建）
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
        summary_abs = os.path.join(logs_dir, f"{kind}-r{round_no}-{stamped}-zcode-summary.txt")
        with open(summary_abs, "w", encoding="utf-8") as f:
            f.write(summary_text)
        summary_rel = os.path.relpath(summary_abs, repo)
    duration_ms = None
    if pending.get("sentAtMs"):
        duration_ms = now_ms() - int(pending["sentAtMs"])
    updated = loop_state.apply_round_result(
        repo,
        state,
        result=result,
        detail=detail,
        summary_text=summary_text,
        run_log_file=run_log_rel,
        summary_file=summary_rel,
        session_id_returned=session_id_returned,
        duration_ms=duration_ms,
        entry_brief=_entry_brief(entry),
        diag=diag,
        changed_files=changed_files,
        model_warning=model_warning,
        model=raw_model,
        verify=verify,
    )
    # endedAt 与 endResult 在结论落盘后一起写：stop 等 endedAt 出现时 state 必已收尾（消除竞态）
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


# ---------------------------------------------------------------------------
# doctor / probe
# ---------------------------------------------------------------------------

def cmd_doctor(args: argparse.Namespace) -> dict:
    out: dict = {
        "ok": False,
        "cliPath": None,
        "cliVersion": None,
        "nodePath": None,
        "providerConfig": None,
        "dbPath": zcode_db_path(),
        "dbExists": os.path.isfile(zcode_db_path()),
        "warnings": [],
        "reason": None,
    }
    try:
        cli = resolve_cli_path()
    except LoopError as exc:
        out["reason"] = str(exc)
        return out
    out["cliPath"] = cli
    out["providerConfig"] = provider_config_for(cli)
    if not out["providerConfig"]:
        out["warnings"].append("未找到 zcode-builtin.json：独立安装的 CLI 通常自带配置可忽略；应用内置 CLI 必需")
    # 仅脚本型 CLI（.cjs/.js/.mjs）需要 node；原生/包装二进制不要求
    need_node = cli.endswith((".cjs", ".js", ".mjs"))
    node = shutil.which("node") if need_node else None
    out["nodePath"] = node
    if need_node and not node:
        out["reason"] = "node 不在 PATH：zcode.cjs 需要 node 才能运行（先安装 Node.js）"
        return out
    ver = cli_version(cli)
    out["cliVersion"] = ver
    if not ver:
        out["reason"] = "`zcode --version` 运行失败：CLI（或 node）环境异常"
        return out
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
                "可运行 `zcode_cli.py doctor --fix` 受控自动清理（需桌面端未运行且无存活 zcode 进程）"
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
    repo_abs = os.path.abspath(args.repo)
    if os.path.isfile(state_path(repo_abs)):
        try:
            out["runtimeResidue"] = runtime_residue(repo_abs)
        except Exception:
            out["runtimeResidue"] = None
    else:
        out["runtimeResidue"] = None
    gl = _global_lock_info()
    out["globalLock"] = gl
    if gl.get("held"):
        out["warnings"].append(
            f"另一个项目的 ZCode 回合正在运行（全局锁持有者：{gl.get('holder')}）；"
            "ZCode CLI 的 ~/.zcode 锁全局串行，多项目并行请给 run-round 加 --wait-lock-sec 排队"
        )
    out["ok"] = True
    return out


def cmd_probe(args: argparse.Namespace) -> dict:
    try:
        cli = resolve_cli_path()
    except LoopError as exc:
        return {"ok": False, "reason": "cli_not_found", "detail": str(exc)}
    tmp = tempfile.mkdtemp(prefix="zcode-probe-")
    cmd = cli_base_cmd(cli) + ["-p", PROBE_PROMPT, "--cwd", tmp, "--json", "--mode", "yolo"]
    try:
        try:
            proc = subprocess.run(
                cmd,
                cwd=tmp,
                env=build_cli_env(cli),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=args.timeout_sec,
                start_new_session=True,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "reason": "probe_timeout", "detail": f"probe 超过 {args.timeout_sec}s 未结束", "probeDir": tmp}
        data = extract_json_object(proc.stdout)
        response = str(data.get("response") or "").strip()
        wrote = os.path.isfile(os.path.join(tmp, "probe.txt"))
        tail = ((proc.stdout or "") + (proc.stderr or "")).strip()[-400:]
        ok = bool(response) and wrote
        out = {
            "ok": ok,
            "response": response[:400],
            "wroteProbeFile": wrote,
            "exitCode": proc.returncode,
            "probeDir": tmp,
            "reason": None if ok else ("无回复或未写出 probe.txt" if proc.returncode == 0 else tail or "CLI 非正常退出"),
        }
        if AUTH_ERROR_RE.search(tail):
            out["reason"] = "login_required: " + truncate_text(tail, 300)
        if ok:
            shutil.rmtree(tmp, ignore_errors=True)
            out["probeDir"] = None
        return out
    except Exception as exc:
        return {"ok": False, "reason": f"probe_error: {type(exc).__name__}: {exc}", "probeDir": tmp}


# ---------------------------------------------------------------------------
# run-round（auto 模式核心）
# ---------------------------------------------------------------------------

def _previous_round_marker(state: dict) -> str | None:
    rounds = state.get("rounds") or []
    if rounds:
        last = max(rounds, key=lambda r: int(r.get("round") or 0))
        return last.get("marker")
    return (state.get("initial") or {}).get("marker")


def _last_completed_ms(state: dict) -> int:
    vals = []
    init = state.get("initial") or {}
    if init.get("completedAtMs"):
        vals.append(int(init["completedAtMs"]))
    for r in state.get("rounds") or []:
        if r.get("completedAtMs"):
            vals.append(int(r["completedAtMs"]))
    return max(vals) if vals else 0


def _assert_session_idle(state: dict, repo: str, ignore_presence_pids: bool = False) -> None:
    """attach/resume 轮发送前确认目标会话无在飞回合。

    判定顺序（先准后降级）：
    1. run.pid 未结束且 childPid/pythonPid/childPgid 活 → busy（提示 zcode_cli.py stop）；
    2. session_runtime_presence 中 alive pid → busy（--ignore-presence-pids 可跳过）；
    3. ps 扫描可用时按命令行含 sid 判断；
    4. 扫描不可用时回退 rollout 活跃度判断，并剔除「上一轮自己刚结束」的写入。
    --session new 首轮（sid 为空）跳过 2-4（无会话可撞；run.pid 检查仍保留）。
    """
    sid = (state.get("session") or {}).get("id")
    pidf = read_pid_file(repo)
    if pidf and pidf.get("endedAt") is None:
        if (
            pid_alive(int(pidf.get("childPid") or 0))
            or pid_alive(int(pidf.get("pythonPid") or 0))
            or pgid_alive(int(pidf.get("childPgid") or 0))
        ):
            raise LoopError(
                f"session_busy: 上一回合仍在运行（childPid={pidf.get('childPid')}, "
                f"pythonPid={pidf.get('pythonPid')}）；如需中止运行 zcode_cli.py stop --repo {repo}"
            )
    if not sid:
        return
    if not ignore_presence_pids:
        alive_pres = [p for p in presence_pids(sid) if p.get("alive")]
        if alive_pres:
            shown = "；".join(f"pid={p['processId']} owner={p.get('ownerId')}" for p in alive_pres[:5])
            raise LoopError(
                f"session_busy: 会话 {sid} 在 session_runtime_presence 中仍有存活进程（{shown}）；"
                f"确认非在飞回合后可用 run-round --ignore-presence-pids 跳过该检查"
            )
    try:
        lines = cli_process_lines()
    except LoopError:
        lines = None
    if lines is not None:
        for ln in lines:
            if sid in ln:
                raise LoopError(f"session_busy: 会话 {sid} 已有进行中的 zcode 进程，不并发发送：{ln[:200]}")
        return
    rollout = state.get("session", {}).get("rolloutPath") or rollout_path_for(sid)
    mtime = rollout_mtime(rollout)
    quiet = time.time() - mtime if mtime else 1e9
    if quiet >= BUSY_ROLLOUT_RECENT_SEC:
        return
    # 近 120s 内有写入：先剔除「上一轮自己刚结束」的产物，剩下的才算疑似在飞
    prev_marker = _previous_round_marker(state)
    if prev_marker:
        entry = find_latest_marker_entry(rollout, prev_marker)
        if entry and entry.get("finishReason") == "stop":
            return
    last_completed_ms = _last_completed_ms(state)
    if last_completed_ms and mtime * 1000 <= last_completed_ms + BUSY_OWN_WRITE_GRACE_MS:
        return
    raise LoopError(
        f"session_busy: 进程扫描不可用且会话 {sid} 的 rollout {int(quiet)}s 前仍有写入、"
        "未见上一轮完成标记，疑似有在飞回合；稍后再试"
    )


def _lock_preflight(repo: str, cli_path: str, args: argparse.Namespace) -> tuple[bool, str, dict]:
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


def _install_signal_bridge() -> None:
    def _raise(signum, frame):  # noqa: ARG001
        raise KeyboardInterrupt

    try:
        signal.signal(signal.SIGTERM, _raise)
    except ValueError:
        pass  # 非主线程（测试嵌入调用）无法装信号桥，忽略


def _write_sidecar(sidecar_abs, *, kind, round_no, marker, sid, proc, started_iso, started, rollout_tail, stderr_tail, ended_at=None, result=None):
    """实时诊断 sidecar（§2.3）：看门狗每 ≥5s 原子写一次，退出后写最终版。"""
    data = {
        "pid": proc.pid if proc is not None else None,
        "pgid": proc.pid if proc is not None else None,
        "pythonPid": os.getpid(),
        "kind": kind,
        "round": round_no,
        "marker": marker,
        "sessionId": sid,
        "startedAt": started_iso,
        "elapsedSec": round(time.time() - started, 1),
        "model": getattr(rollout_tail, "model", None),
        "modelInfo": format_model_info(getattr(rollout_tail, "model", None)),
        "rollout": rollout_tail.summary() if rollout_tail is not None else None,
        "stderr": stderr_tail.summary() if stderr_tail is not None else None,
        "endedAt": ended_at,
        "result": result,
    }
    tmp = sidecar_abs + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, sidecar_abs)


def _build_diag(rollout_tail, stderr_tail, started) -> dict:
    return {
        "model": getattr(rollout_tail, "model", None),
        "modelInfo": format_model_info(getattr(rollout_tail, "model", None)),
        "rollout": rollout_tail.summary() if rollout_tail is not None else None,
        "stderr": stderr_tail.summary() if stderr_tail is not None else None,
        "elapsedSec": round(time.time() - started, 1),
    }


def cmd_run_round(args: argparse.Namespace) -> dict:
    repo = os.path.abspath(args.repo)
    state = load_state(repo)
    if state.get("mode") != "auto":
        raise LoopError("run-round 仅用于 auto（CLI）模式；manual 模式用 manual-copy + wait-round")
    pending = state.get("pendingSend") or {}
    if not pending.get("preparedAtMs"):
        raise LoopError("pendingSend 尚未准备好：先运行 loop_state.py prepare-send")
    if pending.get("sentAtMs"):
        raise LoopError("pendingSend 已发送且未完成：先运行 zcode_cli.py recover，不要重复发送")
    # 失败冷却（D11）：rate_limited / quota_exceeded 后冷却期内拒绝自动重试，避免连续撞限流/额度
    cooldown = active_failure_cooldown(state)
    if cooldown and not getattr(args, "force_cooldown", False):
        until_txt = time.strftime("%H:%M:%S", time.localtime(int(cooldown.get("untilMs") or 0) / 1000))
        raise LoopError(
            f"cooldown_active: 上一次回合因 {cooldown.get('result')} 失败，仍在冷却中（还需 "
            f"{int(cooldown.get('remainingSec') or 0)}s，至 {until_txt}）；等待冷却结束，或确认已恢复后加 --force-cooldown 立即重试"
        )
    kind = pending.get("kind")
    round_no = int(pending.get("round") or 0)
    marker = pending.get("marker")
    session = state.get("session") or {}
    sid = session.get("id")
    if sid is None:
        # 只有「上一次首次发送可能已创建会话」时才拒绝，先 recover 反查 DB。
        # - bad_json：CLI 可能已建会话（只是输出损坏），必须先反查；
        # - session_unknown：recover 已确认 DB 无本 marker（未建会话），允许重试；
        # - login_required / cli_failed：建会话前失败，允许处理后重试。
        may_created = ("no_session_id", "interrupted", "stalled", "timeout", "session_mismatch", "bad_json")
        prev_results = []
        if (state.get("initial") or {}).get("sentAtMs"):
            prev_results.append((state.get("initial") or {}).get("result"))
        prev_results += [r.get("result") for r in state.get("rounds") or [] if r.get("sentAtMs")]
        if any(res is None or res in may_created for res in prev_results):
            raise LoopError(
                "上一次发送可能已创建会话但 sessionId 未写回：先运行 zcode_cli.py recover --repo <repo>"
                "（不要先重新 prepare-send）；recover 确认未建会话后即可重试首轮"
            )
    _assert_session_idle(state, repo, ignore_presence_pids=bool(getattr(args, "ignore_presence_pids", False)))
    _msg_path, msg_text = _read_message(repo, pending.get("messageFileAbs") or pending.get("messageFile"))
    if marker not in msg_text:
        raise LoopError(f"消息文件不含 marker {marker}")

    limits = dict(DEFAULT_LIMITS)
    limits.update(state.get("limits") or {})
    if args.timeout_sec:
        limits["roundTimeoutSec"] = float(args.timeout_sec)

    logs_dir = os.path.join(state_dir(repo), "logs")
    os.makedirs(logs_dir, exist_ok=True)
    short = marker.rsplit(":", 1)[-1].rstrip("]")
    run_log_abs = os.path.join(logs_dir, f"run-{kind}-r{round_no}-{short}.log")
    err_log_abs = os.path.join(logs_dir, f"run-{kind}-r{round_no}-{short}.err.log")
    meta_log_abs = os.path.join(logs_dir, f"run-{kind}-r{round_no}-{short}.meta")
    sidecar_abs = meta_log_abs + ".json"
    run_log_rel = os.path.relpath(run_log_abs, repo)

    _install_signal_bridge()
    with _round_locks(repo, marker, wait_lock_sec=float(getattr(args, "wait_lock_sec", 0.0) or 0.0)):
        # 残留 stop 请求只在「进程被强杀没来得及 finally」时存在；本轮是新回合，先清掉
        clear_stop_flag(repo)
        if getattr(args, "force_cooldown", False):
            fresh = load_state(repo)
            if fresh.get("failureCooldown"):
                fresh.pop("failureCooldown", None)
                save_state(repo, fresh)
        try:
            cli = resolve_cli_path()
        except LoopError as exc:
            # 锁内落盘：只可能属于本回合，不会污染其它进程持有的回合
            return _finish_round(repo, result="cli_not_found", detail=str(exc))
        # 锁 preflight（D1/D2）：空锁目录阻断 / 桌面端默认只记录
        pf_ok, pf_detail, pf_info = _lock_preflight(repo, cli, args)
        if not pf_ok:
            out = _finish_round(repo, result="lock_preflight", detail=pf_detail)
            out["preflight"] = pf_info
            return out
        # stdout / stderr 分文件：只解析 stdout，避免头部/噪声干扰 JSON 提取
        loop_state.mark_sent(repo, load_state(repo), marker, "cli")
        state = load_state(repo)
        sent_at_ms = int((state.get("pendingSend") or {}).get("sentAtMs") or now_ms())
        dispatch_model_raw = (state.get("session") or {}).get("model") or default_model_selection()
        print(
            time.strftime("%H:%M:%S"),
            f"ROUND-SENT kind={kind} r{round_no} model={format_model_info(dispatch_model_raw)['display']}",
            flush=True,
        )
        # 先校验 --attach 文件，避免 prepare_cli_prompt 落盘临时文件后因参数错误泄漏
        attach_paths = []
        for att in args.attach or []:
            abs_att = os.path.abspath(att)
            if not os.path.isfile(abs_att):
                raise LoopError(f"--attach 文件不存在：{abs_att}")
            attach_paths.append(abs_att)
        # 命令行 prompt 长度保护（D10）：过长时落临时文件，只把文件路径指针传给 CLI
        prompt_arg, prompt_tmp, prompt_meta = prepare_cli_prompt(msg_text)
        if prompt_tmp and marker:
            # 文件指针模式把 marker 留在首行：首轮 rollout 反查 marker 时第一条请求就能命中
            prompt_arg = f"{marker}\n{prompt_arg}"
        # --disallowed-tools Skill：禁止 ZCode 加载任何 skill。否则它会在 ~/.agents/skills 里发现
        # 同名 zcode-review-loop（按 prompt/路径关键词自动加载）并把自己当成审核方拒绝实现。
        cmd = cli_base_cmd(cli) + [
            "-p", prompt_arg, "--cwd", repo, "--json", "--mode", args.mode,
            "--disallowed-tools", "Skill",
        ]
        if sid:
            cmd += ["--resume", sid]
        for abs_att in attach_paths:
            cmd += ["--attach", abs_att]
        env = build_cli_env(cli)
        rollout = session.get("rolloutPath") if sid else None
        # 头部（含完整 prompt 的命令行）单独写 meta：err 日志只留 stderr 正文，避免污染鉴权关键词匹配
        with open(meta_log_abs, "w", encoding="utf-8") as meta_f:
            meta_f.write(
                f"# run-round {kind} r{round_no} marker={marker}\n"
                f"# prompt: {json.dumps(prompt_meta, ensure_ascii=False)}\n"
                f"# cmd: {shlex.join(cmd)}\n"
            )
        try:
            with open(run_log_abs, "w", encoding="utf-8") as out_f, open(err_log_abs, "w", encoding="utf-8") as err_f:
                proc = subprocess.Popen(
                    cmd,
                    cwd=repo,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=out_f,
                    stderr=err_f,
                    start_new_session=True,
                )
        except Exception:
            if prompt_tmp:
                try:
                    os.remove(prompt_tmp)
                except OSError:
                    pass
            raise
        write_pid_file(
            repo,
            {
                "pythonPid": os.getpid(),
                "childPid": proc.pid,
                "childPgid": proc.pid,  # start_new_session=True：子进程即组长
                "marker": marker,
                "kind": kind,
                "round": round_no,
                "sessionId": sid,
                "startedAt": iso_now(),
                "endedAt": None,
                "endResult": None,
            },
        )
        print(
            time.strftime("%H:%M:%S"),
            f"round started kind={kind} r{round_no} pid={proc.pid} session={sid or '(new)'}",
            flush=True,
        )
        started_iso = iso_now()
        started = time.time()
        watchdog_result: str | None = None
        detail = ""
        rollout_tail = None
        stderr_tail = StderrTail(err_log_abs)
        rate_hits: list[float] = []
        last_sidecar: float | None = None
        try:
            while True:
                # stop 标志优先于进程存活检查：stop 先写标志再发信号，见标志即按 stopped 收尾
                if stop_requested(repo):
                    _kill_group(proc)
                    watchdog_result, detail = "stopped", "收到 stop 请求，已终止进程组"
                    break
                if proc.poll() is not None:
                    break
                now = time.time()
                if rollout_tail is None:
                    if rollout is None:
                        rollout = find_newest_rollout_with_marker(zcode_rollout_dir(), marker, started - 2)
                    if rollout:
                        rollout_tail = RolloutTail(rollout)
                if rollout_tail is not None:
                    for entry in rollout_tail.poll():
                        err_obj = entry.get("error")
                        msg = err_obj.get("message") if isinstance(err_obj, dict) else None
                        if not msg:
                            continue
                        rt = classify_runtime_error(str(msg))
                        if rt == "rate_limited":
                            rate_hits.append(now)
                            stderr_tail.note(rt, str(msg)[:300])
                        elif rt:  # quota_exceeded / login_required 首击即杀
                            _kill_group(proc)
                            watchdog_result = rt
                            detail = f"rollout 报告 {rt}：{str(msg)[:300]}"
                            break
                    if watchdog_result:
                        break
                for line in stderr_tail.poll():
                    rt = classify_runtime_error(line)
                    if not rt:
                        continue
                    stderr_tail.note(rt, line[:300])
                    if rt == "rate_limited":
                        rate_hits.append(now)
                    else:
                        _kill_group(proc)
                        watchdog_result = rt
                        detail = f"stderr 报告 {rt}：{line[:300]}"
                        break
                if watchdog_result:
                    break
                if len(rate_hits) >= 3 or (rate_hits and now - rate_hits[0] >= 180):
                    _kill_group(proc)
                    watchdog_result = "rate_limited"
                    detail = (
                        f"持续限流（{len(rate_hits)} 次命中，首次 {int(now - rate_hits[0])}s 前）："
                        f"{stderr_tail.last_error or ''}"
                    )
                    break
                mtime = rollout_mtime(rollout) if rollout else 0.0
                quiet = now - max(mtime, started)
                if quiet >= float(limits["stallQuietSec"]):
                    _kill_group(proc)
                    watchdog_result, detail = "stalled", f"rollout 已 {int(quiet)}s 无更新，看门狗已杀掉进程组"
                    break
                if now_ms() - sent_at_ms >= float(limits["roundTimeoutSec"]) * 1000:
                    _kill_group(proc)
                    watchdog_result, detail = "timeout", f"本轮超过 {int(float(limits['roundTimeoutSec']) / 60)} 分钟上限，已杀掉进程组"
                    break
                if last_sidecar is None or now - last_sidecar >= 5.0:
                    _write_sidecar(
                        sidecar_abs, kind=kind, round_no=round_no, marker=marker, sid=sid,
                        proc=proc, started_iso=started_iso, started=started,
                        rollout_tail=rollout_tail, stderr_tail=stderr_tail,
                    )
                    last_sidecar = now
                time.sleep(args.poll)
        except KeyboardInterrupt:
            _kill_group(proc)
            clear_stop_flag(repo)
            watchdog_result = "interrupted"
            detail = "run-round 收到 SIGINT/SIGTERM，已终止子进程；用 recover 判定结果，不要重发"
        finally:
            clear_stop_flag(repo)
            _write_sidecar(
                sidecar_abs, kind=kind, round_no=round_no, marker=marker, sid=sid,
                proc=proc, started_iso=started_iso, started=started,
                rollout_tail=rollout_tail, stderr_tail=stderr_tail,
                ended_at=iso_now(), result=watchdog_result,
            )
            if prompt_tmp:
                try:
                    os.remove(prompt_tmp)
                except OSError:
                    pass

        # 受控自清理（D8）：子进程已退出时清掉本轮/上一轮遗留的空锁，避免下一轮 preflight 再次暂停
        if not getattr(args, "no_auto_clean_locks", False):
            try:
                _provider = provider_config_for(cli)
                _extra = [os.path.dirname(_provider)] if _provider else []
                pf_info["postClean"] = clean_stale_zcode_locks(
                    _extra,
                    min_age_sec=0.0,
                    allow_desktop=bool(getattr(args, "allow_desktop_clean", False)),
                    desktop_min_age_sec=float(getattr(args, "desktop_lock_min_age_sec", 15.0) or 0.0),
                )
            except Exception:
                pass

        if rollout_tail is not None:
            rollout_tail.poll()  # 收尾前最后一次增量：把退出前刚写入的条目（含结构化 error）收进来
        diag = _build_diag(rollout_tail, stderr_tail, started)
        if watchdog_result:
            out = _finish_round(repo, result=watchdog_result, detail=detail, run_log_rel=run_log_rel, diag=diag)
            out["preflight"] = pf_info
            return out

        with open(run_log_abs, "r", encoding="utf-8", errors="replace") as f:
            out_text = f.read()
        with open(err_log_abs, "r", encoding="utf-8", errors="replace") as f:
            err_text = f.read()
        data = extract_json_object(out_text)
        response = str(data.get("response") or "").strip()
        returned_sid = data.get("sessionId")
        # err 日志只有 stderr 正文（头部在 .meta），可直接用于鉴权/错误关键词匹配
        tail = (out_text.strip() + "\n" + err_text.strip())[-500:]
        if proc.returncode != 0 or not response:
            if LOCK_TIMEOUT_RE.search(tail):
                m = LOCK_TIMEOUT_RE.search(tail)
                out = _finish_round(
                    repo,
                    result="lock_timeout",
                    detail=(
                        "ZCode CLI 启动被 ~/.zcode 文件锁超时卡住（常见于另一个 ZCode 回合/项目正在运行，"
                        "或桌面端刷新残留的 *.lock 目录）：" + (m.group(0) if m else tail[-300:])
                    ),
                    run_log_rel=run_log_rel,
                    diag=diag,
                )
                out["preflight"] = pf_info
                return out
            if AUTH_ERROR_RE.search(tail):
                out = _finish_round(
                    repo,
                    result="login_required",
                    detail="ZCode 未登录或鉴权失败：" + tail[-300:],
                    run_log_rel=run_log_rel,
                    diag=diag,
                )
                out["preflight"] = pf_info
                return out
            # 退出后补分类（D6）：快速失败场景优先 rollout 结构化 error，再兜 stderr 关键词
            rollout_errors = getattr(rollout_tail, "errors", None) if rollout_tail is not None else None
            rt = (rollout_errors[-1].get("kind") if rollout_errors else None) or classify_runtime_error(
                err_text[-4000:]
            )
            if rt in ("quota_exceeded", "rate_limited", "login_required"):
                src = "rollout error" if (rollout_errors and rollout_errors[-1].get("kind") == rt) else "stderr"
                out = _finish_round(
                    repo,
                    result=rt,
                    detail=f"CLI 退出（code={proc.returncode}）前报 {rt}（{src}）：{(rollout_errors[-1]['message'] if rollout_errors else None) or stderr_tail.last_error or tail[-300:]}",
                    run_log_rel=run_log_rel,
                    diag=diag,
                )
                out["preflight"] = pf_info
                return out
            res = "cli_failed" if proc.returncode != 0 else "bad_json"
            out = _finish_round(
                repo,
                result=res,
                detail=tail[-400:] or "CLI 无有效输出",
                run_log_rel=run_log_rel,
                diag=diag,
            )
            out["preflight"] = pf_info
            return out

        # 会话断言：首轮回写，续轮必须相等
        if sid is None:
            if not (isinstance(returned_sid, str) and SESSION_ID_RE.match(returned_sid)):
                out = _finish_round(
                    repo,
                    result="no_session_id",
                    detail=f"首轮 JSON 未返回合法 sessionId：{returned_sid!r}",
                    run_log_rel=run_log_rel,
                    diag=diag,
                )
                out["preflight"] = pf_info
                return out
            fresh = load_state(repo)
            sess = fresh.setdefault("session", {})
            sess["id"] = returned_sid
            sess["directory"] = repo
            sess["ownedByLoop"] = True
            sess["rolloutPath"] = rollout_path_for(returned_sid)
            fresh["updatedAt"] = iso_now()
            try:
                save_state(repo, fresh)
            except Exception as exc:
                out = _finish_round(
                    repo,
                    result="no_session_id",
                    detail=f"sessionId 写回 state 失败：{exc}；用 recover 反查 DB，不要重发",
                    run_log_rel=run_log_rel,
                    diag=diag,
                )
                out["preflight"] = pf_info
                return out
            sid = returned_sid
        elif str(returned_sid) != sid:
            out = _finish_round(
                repo,
                result="session_mismatch",
                detail=f"CLI 返回 sessionId={returned_sid}，state 期望 {sid}；绝不换会话重发",
                run_log_rel=run_log_rel,
                session_id_returned=str(returned_sid),
                diag=diag,
            )
            out["preflight"] = pf_info
            return out

        # HEAD 断言：ZCode 不得自行 commit
        baseline_head = (state.get("baseline") or {}).get("head")
        if baseline_head:
            head_now = loop_state.git_head(repo)
            if head_now and head_now != baseline_head:
                out = _finish_round(
                    repo,
                    result="head_changed",
                    detail=f"HEAD 已从基线 {baseline_head[:12]} 变为 {head_now[:12]}（可能自行 commit）；不回滚，等用户处理",
                    run_log_rel=run_log_rel,
                    session_id_returned=sid,
                    diag=diag,
                )
                out["preflight"] = pf_info
                return out

        # 实际模型记录与校验（D3）：不写 provider_config，只记录 + 与 --model 期望比对
        actual_model = (getattr(rollout_tail, "model", None) if rollout_tail else None) or (
            session_model(sid) if sid else None
        )
        model_warning = None
        if actual_model:
            fresh = load_state(repo)
            if (fresh.get("session") or {}).get("model") != actual_model:
                fresh.setdefault("session", {})["model"] = actual_model
                fresh["updatedAt"] = iso_now()
                save_state(repo, fresh)
            model_expected = (state.get("session") or {}).get("modelExpected")
            if model_expected and not model_matches(actual_model, model_expected):
                msg = f"实际模型 {actual_model} 与期望 {model_expected} 不符"
                if (state.get("session") or {}).get("requireModel"):
                    out = _finish_round(
                        repo,
                        result="model_mismatch",
                        detail=msg,
                        run_log_rel=run_log_rel,
                        session_id_returned=sid,
                        diag=diag,
                    )
                    out["preflight"] = pf_info
                    return out
                model_warning = msg + "（仅告警）"

        out = _finish_round(
            repo,
            result="done",
            detail="CLI 回合完成",
            summary_text=response,
            run_log_rel=run_log_rel,
            session_id_returned=sid,
            diag=diag,
            model_warning=model_warning,
        )
        out["preflight"] = pf_info
        return out


# ---------------------------------------------------------------------------
# stop（单写者：写 stop.requested + 只杀 childPgid；正常路径由 run-round 自己落 stopped）
# ---------------------------------------------------------------------------

def _stop_finish_locked(repo: str) -> None:
    """持锁兜底落 stopped（run-round 已死/僵死、无法自己收尾时）。"""
    try:
        with _run_lock(repo, "stop", timeout=5.0):
            st = load_state(repo)
            p = st.get("pendingSend") or {}
            if not p.get("completedAtMs") or p.get("result") != "stopped":
                _finish_round(repo, result="stopped", detail="人工 stop 终止（超时兜底）")
    except LoopError:
        pass  # 拿不到锁说明 run-round 正在收尾，让它自己落 stopped


def cmd_stop(args: argparse.Namespace) -> dict:
    repo = os.path.abspath(args.repo)
    state = load_state(repo)
    pending = state.get("pendingSend") or {}
    sid = (state.get("session") or {}).get("id")
    t0 = time.time()
    pidf = read_pid_file(repo)
    holder = _lock_holder(repo)
    report: dict = {
        "killedPids": [],
        "killedGroups": [],
        "escalatedToKill": False,
        "elapsedMs": 0,
        "runPidEnded": bool(pidf and pidf.get("endedAt")),
        "presencePidsAlive": [],
    }

    py_alive = bool(pidf and pidf.get("endedAt") is None and pid_alive(int(pidf.get("pythonPid") or 0)))
    child_alive = bool(pidf and pidf.get("endedAt") is None and pgid_alive(int(pidf.get("childPgid") or 0)))
    python_pid = int(pidf.get("pythonPid") or 0) if pidf else 0
    child_pgid = int(pidf.get("childPgid") or 0) if pidf else 0

    if not py_alive and not child_alive and not holder:
        report["elapsedMs"] = int((time.time() - t0) * 1000)
        return {"ok": True, "alreadyStopped": True, "stopReport": report}

    write_stop_flag(repo)
    if not py_alive and not child_alive:
        # run-round 持锁但 run.pid 尚未就绪（启动窗口，含 preflight/mark_sent/Popen）：
        # 保留标志不清除，让 run-round 看门狗在一个轮询内自己看到并按 stopped 收尾
        report["elapsedMs"] = int((time.time() - t0) * 1000)
        return {
            "ok": True,
            "pending": True,
            "hint": "run-round 正在启动（锁已占用、run.pid 未就绪）；停止请求已保存，将自动生效；稍后可重跑 stop 确认",
            "stopReport": report,
        }
    wait_sec = float(args.wait if args.wait else 10)

    def _run_pid_ended() -> bool:
        cur = read_pid_file(repo)
        return bool(cur and cur.get("endedAt"))

    if child_alive:
        try:
            os.killpg(child_pgid, signal.SIGTERM)
            report["killedGroups"].append(child_pgid)
        except (ProcessLookupError, PermissionError):
            pass
        if py_alive:
            deadline = time.time() + wait_sec
            while time.time() < deadline and not _run_pid_ended():
                time.sleep(0.25)
            if not _run_pid_ended():
                # 超时兜底：SIGKILL 组 → 给 python 2s → 仍僵则杀 python 并持锁落 stopped
                report["escalatedToKill"] = True
                try:
                    os.killpg(child_pgid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                time.sleep(2)
                if pid_alive(python_pid):
                    try:
                        os.kill(python_pid, signal.SIGKILL)
                        report["killedPids"].append(python_pid)
                    except OSError:
                        pass
                time.sleep(1)
                _stop_finish_locked(repo)
        else:
            # python 已死、仅 child 活（宿主强杀 python 场景）：杀组后持锁落 stopped
            time.sleep(0.5)
            if pgid_alive(child_pgid):
                report["escalatedToKill"] = True
                try:
                    os.killpg(child_pgid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
            _stop_finish_locked(repo)
    elif py_alive:
        # child 已死、python 僵住：等 2s 让它自己收尾，仍僵则杀并兜底
        deadline = time.time() + 2
        while time.time() < deadline and not _run_pid_ended():
            time.sleep(0.25)
        if pid_alive(python_pid) and not _run_pid_ended():
            report["escalatedToKill"] = True
            try:
                os.kill(python_pid, signal.SIGKILL)
                report["killedPids"].append(python_pid)
            except OSError:
                pass
            time.sleep(1)
            _stop_finish_locked(repo)

    clear_stop_flag(repo)
    if sid:
        try:
            report["presencePidsAlive"] = [p for p in presence_pids(sid) if p.get("alive")]
        except Exception:
            pass
    report["runPidEnded"] = bool(_run_pid_ended()) or report["runPidEnded"]
    report["elapsedMs"] = int((time.time() - t0) * 1000)
    return {"ok": True, "alreadyStopped": False, "stopReport": report}


# ---------------------------------------------------------------------------
# manual 模式（降级通道）
# ---------------------------------------------------------------------------

def _set_clipboard(text: str) -> tuple[bool, str | None]:
    try:
        from AppKit import NSPasteboard, NSPasteboardTypeString  # type: ignore
    except Exception as exc:
        return False, f"剪贴板不可用（{exc}）；请从 messageText 手动复制"
    try:
        pb = NSPasteboard.generalPasteboard()
        pb.clearContents()
        pb.setString_forType_(text, NSPasteboardTypeString)
        return True, None
    except Exception as exc:
        return False, str(exc)


def cmd_manual_copy(args: argparse.Namespace) -> dict:
    repo = os.path.abspath(args.repo)
    state = load_state(repo)
    pending = state.get("pendingSend") or {}
    path, text = _read_message(repo, pending.get("messageFileAbs") or pending.get("messageFile"))
    copied, copy_error = _set_clipboard(text)
    session = state.get("session") or {}
    target = session.get("title") or session.get("id") or "(未知会话)"
    return {
        "ok": True,
        "copied": copied,
        "copyError": copy_error,
        "messageFile": path,
        "marker": pending.get("marker"),
        "messageText": text,
        "session": {"id": session.get("id"), "title": session.get("title")},
        "nextStep": (
            f"请用户确认目标会话「{target}」后手动粘贴发送；发送后运行 "
            "zcode_session.py delivered --session <sid> --marker <marker> --wait 10 确认送达，"
            "再 loop_state.py mark-sent --via manual 与 mark-delivered，最后后台运行 zcode_cli.py wait-round"
        ),
    }


def cmd_wait_round(args: argparse.Namespace) -> dict:
    repo = os.path.abspath(args.repo)
    state = load_state(repo)
    if state.get("mode") != "manual":
        raise LoopError("wait-round 仅用于 manual 模式；auto 模式的完成判定内置于 run-round")
    pending = state.get("pendingSend") or {}
    sent_at_ms = pending.get("sentAtMs")
    if not sent_at_ms:
        raise LoopError("指令尚未发送（pendingSend.sentAtMs 为空）")
    if pending.get("completedAtMs"):
        raise LoopError("本轮已结束，无需 wait-round")
    if not pending.get("deliveredAtMs"):
        raise LoopError("尚未确认送达：先 zcode_session.py delivered + loop_state.py mark-delivered")
    session = state.get("session") or {}
    sid = session.get("id")
    if not sid:
        raise LoopError("manual 模式必须锁定显式会话（session.id 为空）")
    marker = pending.get("marker")
    kind = pending.get("kind")
    round_no = int(pending.get("round") or 0)
    rollout = session.get("rolloutPath") or rollout_path_for(sid)
    limits = dict(DEFAULT_LIMITS)
    limits.update(state.get("limits") or {})
    if args.timeout_sec:
        limits["roundTimeoutSec"] = float(args.timeout_sec)

    started = time.time()
    sent_clock = int(sent_at_ms) / 1000.0
    last_ws_hash, _ = workspace_digest(repo)
    last_ws_change = time.time()
    print(
        time.strftime("%H:%M:%S"),
        f"wait-round started kind={kind} r{round_no} session={sid} marker={marker}",
        flush=True,
    )
    while True:
        now = time.time()
        entry = find_latest_marker_entry(rollout, marker)
        finish = entry.get("finishReason") if entry else None
        ws_hash, _ = workspace_digest(repo)
        if ws_hash != last_ws_hash:
            last_ws_hash = ws_hash
            last_ws_change = now
        quiet = now - max(rollout_mtime(rollout), sent_clock)
        ws_quiet = now - last_ws_change
        if entry and finish == "stop" and quiet >= float(limits["doneQuietSec"]) and ws_quiet >= float(limits["wsQuietSec"]):
            return _finish_round(
                repo,
                result="done",
                detail="rollout 最新 marker 条目已完成且工作区安静",
                summary_text=entry.get("text") or "",
                entry=entry,
            )
        if quiet >= float(limits["stallQuietSec"]):
            return _finish_round(
                repo,
                result="stalled",
                detail=f"rollout 已连续 {int(quiet)}s 无更新（finishReason={finish}）",
                entry=entry,
            )
        if now_ms() - int(sent_at_ms) >= float(limits["roundTimeoutSec"]) * 1000:
            return _finish_round(
                repo,
                result="timeout",
                detail=f"本轮超过 {int(float(limits['roundTimeoutSec']) / 60)} 分钟上限",
                entry=entry,
            )
        if now - started >= 30 and int(now) % 60 < args.poll:
            print(time.strftime("%H:%M:%S"), f"waiting finish={finish} quiet={int(quiet)}s ws_quiet={int(ws_quiet)}s", flush=True)
        time.sleep(args.poll)


# ---------------------------------------------------------------------------
# recover（幂等恢复，绝不重发）
# ---------------------------------------------------------------------------

def _find_session_by_marker(marker: str, since_ms: int) -> str | None:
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


# recover 复查名单（D5）：这些 result 才需要反查 DB/rollout；规则只升级不降级
RECHECK_RESULTS = ("interrupted", "no_session_id", "session_unknown", "stopped", "quota_exceeded", "rate_limited")
KEEP_RESULTS = ("stopped", "quota_exceeded", "rate_limited")  # 未发现完成条目时维持原 result


def cmd_recover(args: argparse.Namespace) -> dict:
    repo = os.path.abspath(args.repo)
    state = load_state(repo)
    pending = state.get("pendingSend") or {}
    marker = pending.get("marker")
    sent_at_ms = pending.get("sentAtMs")
    if not sent_at_ms:
        # pending 可能已被重新 prepare 覆盖（用户先 prepare 后 recover 的顺序）：
        # 回退用上一条首轮发送的 marker 反查；结论仍落盘到当前 pending（会被下次 prepare 覆盖，无害）
        init = state.get("initial") or {}
        if init.get("sentAtMs") and init.get("marker") and not (state.get("session") or {}).get("id"):
            marker = init["marker"]
            sent_at_ms = int(init["sentAtMs"])
        else:
            raise LoopError("没有进行中的发送（pendingSend.sentAtMs 为空）；无需 recover")
    sid = (state.get("session") or {}).get("id")
    result = pending.get("result")

    def _verify_out() -> dict | None:
        if not getattr(args, "verify", False) or not (state.get("verifyCommands") or []):
            return None
        return loop_state.run_verify(repo, state, timeout_sec=300.0)

    def _attach_verify(out: dict, v: dict | None) -> dict:
        if not v:
            return out
        out["verify"] = v
        if out.get("detail") is not None:
            out["detail"] = f"{out['detail']}；verify: {v.get('passed')}/{v.get('total')} passed"
        return out

    # 已有结论且会话已锁定：仅在复查名单里才需要反查；--verify 时仍跑 verify 并附上
    if pending.get("completedAtMs") and sid and result not in RECHECK_RESULTS:
        out = {
            "ok": True,
            "noActionNeeded": True,
            "result": result,
            "detail": "本轮已有结论且会话已锁定；无需 recover",
            "note": "本轮已有结论且会话已锁定；无需 recover",
        }
        return _attach_verify(out, _verify_out())
    holder = _lock_holder(repo)
    if holder:
        return {
            "ok": True,
            "stillRunning": True,
            "lock": holder,
            "note": "有 run-round 仍在运行（锁被占用）；等它结束，不要重发",
        }
    pidf = read_pid_file(repo)
    if pidf and pidf.get("endedAt") is None and (
        pid_alive(int(pidf.get("pythonPid") or 0)) or pgid_alive(int(pidf.get("childPgid") or 0))
    ):
        return {
            "ok": True,
            "stillRunning": True,
            "runPid": pidf,
            "hint": f"如需中止，运行 zcode_cli.py stop --repo {repo}",
            "note": "run.pid 显示上一回合进程仍在运行；等它结束或先 stop，不要重发",
        }
    scan_error = None
    try:
        alive = marker_process_alive(marker)
    except LoopError as exc:
        scan_error = str(exc)
        alive = False
    if alive:
        return {
            "ok": True,
            "stillRunning": True,
            "note": "检测到处理本 marker 的 zcode 进程仍在运行；稍后再 recover",
        }
    verify = _verify_out()
    if not sid:
        # 首轮中断：模型可能已跑但 sessionId 没写回，用 marker 反查 DB 找回会话
        found = _find_session_by_marker(marker, int(sent_at_ms))
        if not found:
            detail = (
                "recover：DB 中无含本 marker 的会话（CLI 未建成会话），"
                "可 resume 后重新 prepare-send 重试首轮"
            )
            if scan_error:
                detail += f"（另：{scan_error}）"
            return _attach_verify(_finish_round(repo, result="session_unknown", detail=detail, verify=verify), verify)
        fresh = load_state(repo)
        sess = fresh.setdefault("session", {})
        sess["id"] = found
        sess["directory"] = repo
        sess["rolloutPath"] = rollout_path_for(found)
        fresh["updatedAt"] = iso_now()
        save_state(repo, fresh)
        state = load_state(repo)
        sid = found
    rollout = (state.get("session") or {}).get("rolloutPath") or rollout_path_for(sid)
    entry = find_latest_marker_entry(rollout, marker)
    if entry and entry.get("finishReason") == "stop":
        # 只升级不降级（D5）：rollout 本 marker 条目完成 → 升 done（无论原 result）
        detail = "recover：rollout 最新 marker 条目已完成"
        if scan_error:
            detail += f"（另：{scan_error}）"
        return _attach_verify(
            _finish_round(
                repo,
                result="done",
                detail=detail,
                summary_text=entry.get("text") or "",
                entry=entry,
                session_id_returned=sid,
                verify=verify,
            ),
            verify,
        )
    if result in KEEP_RESULTS:
        # 未发现完成条目 → 维持原 result 不改写（不降级为 interrupted）
        out = {
            "ok": True,
            "result": result,
            "kept": True,
            "detail": "recover 复查：未发现完成条目，维持原 result",
            "entry": _entry_brief(entry),
            "modelInfo": format_model_info((load_state(repo).get("session") or {}).get("model")),
        }
        if verify:
            out["verify"] = verify
            out["detail"] += f"；verify: {verify.get('passed')}/{verify.get('total')} passed"
            fresh = load_state(repo)
            if isinstance(fresh.get("pendingSend"), dict):
                fresh["pendingSend"]["verify"] = verify
                save_state(repo, fresh)
        return out
    if scan_error:
        # 扫描不可用 → 回退 rollout 活跃度：近期有写入疑似仍在跑（不下结论），
        # 已静默则等同看门狗的 stalled/timeout 语义，按中断落盘
        mtime = rollout_mtime(rollout)
        quiet = time.time() - mtime if mtime else 1e9
        if quiet < BUSY_ROLLOUT_RECENT_SEC:
            return {
                "ok": True,
                "stillRunning": True,
                "unknown": True,
                "reason": scan_error,
                "entry": _entry_brief(entry),
                "note": f"进程扫描不可用，但 rollout {int(quiet)}s 前仍有写入，回合疑似仍在进行；稍后再 recover",
            }
        return _attach_verify(
            _finish_round(
                repo,
                result="interrupted",
                detail=f"recover：进程扫描不可用，rollout 已静默 {int(quiet)}s（finishReason={(entry or {}).get('finishReason')}），按中断处理；不要重发，等用户决定",
                entry=entry,
                session_id_returned=sid,
                verify=verify,
            ),
            verify,
        )
    if entry:
        return _attach_verify(
            _finish_round(
                repo,
                result="interrupted",
                detail=f"recover：rollout 有本轮条目但未完成（finishReason={entry.get('finishReason')}）且无存活进程；不要重发，等用户决定",
                entry=entry,
                session_id_returned=sid,
                verify=verify,
            ),
            verify,
        )
    return _attach_verify(
        _finish_round(
            repo,
            result="interrupted",
            detail="recover：未找到本轮 rollout 条目且无存活进程；不要重发，等用户决定",
            session_id_returned=sid,
            verify=verify,
        ),
        verify,
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="ZCode headless CLI driver (auto + manual fallback)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("doctor", help="定位 CLI/node/provider/DB，无 GUI 检查")
    sp.add_argument("--repo", default=".")
    sp.add_argument("--fix", action="store_true", help="受控清理残留空锁目录（需桌面端未运行且无存活 zcode 进程）")
    sp.add_argument("--lock-min-age-sec", type=float, default=1.0, help="--fix 清理的最小锁年龄（秒）")
    sp.add_argument("--allow-desktop-clean", action="store_true", help="桌面端在跑时也允许 --fix 清理陈旧空锁（需年龄 ≥ --desktop-lock-min-age-sec）")
    sp.add_argument("--desktop-lock-min-age-sec", type=float, default=15.0, help="桌面端运行时清理的最小锁年龄（秒，默认 15）")
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser("probe", help="空临时目录跑极小 prompt 验证登录态与写权限（消耗一次模型调用）")
    sp.add_argument("--repo", default=".")
    sp.add_argument("--timeout-sec", type=float, default=180.0)
    sp.set_defaults(func=cmd_probe)

    sp = sub.add_parser("run-round", help="auto 模式：后台单进程阻塞执行一轮（单飞锁 + 锁 preflight + 看门狗 + 断言）")
    sp.add_argument("--repo", required=True)
    sp.add_argument("--timeout-sec", type=float, default=None)
    sp.add_argument("--mode", choices=["yolo", "edit", "build", "plan", "guarded"], default="yolo")
    sp.add_argument("--attach", action="append", default=[], help="附加本地文件（绝对路径，可重复）")
    sp.add_argument("--poll", type=float, default=2.0)
    sp.add_argument("--lock-grace-sec", type=float, default=0.0, help="锁 preflight 宽限：全部残留锁年龄小于该值时等待后重扫一次")
    sp.add_argument("--lock-min-age-sec", type=float, default=1.0, help="preflight 自动清理的最小锁年龄（秒）；回合结束后的清理不限年龄")
    sp.add_argument("--no-auto-clean-locks", action="store_true", help="关闭残留空锁受控自清理（默认在 preflight 与回合结束后各尝试一次）")
    sp.add_argument(
        "--allow-desktop-clean", action="store_true",
        help="桌面端在跑时也允许受控清理陈旧空锁（需锁年龄 ≥ --desktop-lock-min-age-sec、无 zcode.cjs headless 进程/活跃会话；默认桌面端在跑不清理）",
    )
    sp.add_argument("--desktop-lock-min-age-sec", type=float, default=15.0, help="桌面端运行时清理的最小锁年龄（秒，默认 15）")
    sp.add_argument("--require-no-desktop", action="store_true", help="ZCode 桌面端在运行时阻断（默认只记录 warning）")
    sp.add_argument("--ignore-presence-pids", action="store_true", help="跳过 session_runtime_presence 存活 pid 检查（pid 复用误判逃生口）")
    sp.add_argument(
        "--wait-lock-sec", type=float, default=0.0,
        help="跨仓库全局排队锁等待秒数：另一个项目的 ZCode 回合在跑时排队等待（默认 0=立刻报 global_lock_busy）；多项目并行建议给足（如 1800）",
    )
    sp.add_argument(
        "--force-cooldown", action="store_true",
        help="忽略 rate_limited/quota_exceeded 后的失败冷却（默认 300s）立即重试；仅在确认已恢复时使用",
    )
    sp.set_defaults(func=cmd_run_round)

    sp = sub.add_parser("stop", help="停止运行中的回合：写 stop.requested 并只向 childPgid 发信号；绝不碰桌面端进程")
    sp.add_argument("--repo", required=True)
    sp.add_argument("--wait", type=float, default=10.0, help="等待 run-round 自己落 stopped 的秒数")
    sp.set_defaults(func=cmd_stop)

    sp = sub.add_parser("manual-copy", help="manual 模式：复制指令全文并输出目标会话，不碰窗口")
    sp.add_argument("--repo", required=True)
    sp.set_defaults(func=cmd_manual_copy)

    sp = sub.add_parser("wait-round", help="manual 模式：只盯 rollout 等 done/stalled/timeout")
    sp.add_argument("--repo", required=True)
    sp.add_argument("--timeout-sec", type=float, default=None)
    sp.add_argument("--poll", type=float, default=5.0)
    sp.set_defaults(func=cmd_wait_round)

    sp = sub.add_parser("recover", help="后台任务被打断后的幂等恢复；绝不重发；只升级不降级")
    sp.add_argument("--repo", required=True)
    sp.add_argument("--verify", action="store_true", help="复查结论附带运行 verifyCommands 的结果")
    sp.set_defaults(func=cmd_recover)
    return p


def main(argv: list[str] | None = None) -> int:
    if os.environ.get("ZCODE_LOOP_ACTIVE") == "1":
        print(
            json.dumps(
                {"ok": False, "error": "禁止被派工的 ZCode 进程调用 zcode_cli.py（ZCODE_LOOP_ACTIVE=1）；loop 只能由宿主会话驱动"},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        res = args.func(args)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok", True) and res.get("result") in (None, "done") else 2
    except LoopError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    except Exception as exc:  # pragma: no cover - defensive CLI boundary
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
