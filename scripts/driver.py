#!/usr/bin/env python3
"""Generic headless loop driver for agent-review-loop (executor-agnostic).

Subcommands: doctor, probe, run-round, stop, manual-copy, wait-round, recover.
Executor-specific behavior (binary resolution, argv, output parsing, live monitor,
locks, presence, model introspection) lives in adapters/<executor>.py and is selected
by state["executor"] (default zcode).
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

from adapters import get_adapter  # noqa: E402
from common import (  # noqa: E402
    AUTH_ERROR_RE,
    DEFAULT_LIMITS,
    classify_runtime_error,
    LoopError,
    _atomic_write_json,
    active_failure_cooldown,
    clear_stop_flag,
    extract_json_object,
    format_model_info,
    iso_now,
    load_state,
    model_matches,
    now_ms,
    pgid_alive,
    pid_alive,
    pid_file_path,
    prepare_cli_prompt,
    read_pid_file,
    runtime_residue,
    save_state,
    state_dir,
    state_path,
    stop_requested,
    truncate_text,
    update_pid_file,
    write_pid_file,
    write_stop_flag,
)
import loop_state  # noqa: E402

PROBE_PROMPT = "请在当前目录新建文件 probe.txt，内容写 ok；然后只回复：完成"
# 进程扫描不可用时的兜底阈值：rollout 近期有写入就视为「有在飞回合」
BUSY_ROLLOUT_RECENT_SEC = 120.0
# 剔除「上一轮自己刚结束」写入的宽限：mtime 落在上一轮完成时间 + 宽限内视为自己的产物
BUSY_OWN_WRITE_GRACE_MS = 60_000

_entry_brief = loop_state.entry_brief
_finish_round = loop_state.finish_round


# ---------------------------------------------------------------------------
# generic locks (per-repo single flight; global queue lock is adapter-owned)
# ---------------------------------------------------------------------------

def _lock_content(f) -> str:
    try:
        f.seek(0)
        return f.read().strip()
    except OSError:
        return ""


@contextlib.contextmanager
def run_lock(repo: str, marker: str, timeout: float | None = None):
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


def lock_holder(repo: str) -> str | None:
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
def round_locks(adapter, repo: str, marker: str, wait_lock_sec: float = 0.0):
    """先拿本仓库单飞锁，再按适配器能力排队拿跨仓库全局锁（仅 zcode）。"""
    with run_lock(repo, marker):
        if adapter.CAPABILITIES.get("globalLock") and hasattr(adapter, "global_lock"):
            with adapter.global_lock(repo, marker, wait_sec=wait_lock_sec):
                yield
        else:
            yield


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


def _install_signal_bridge() -> None:
    def _raise(signum, frame):  # noqa: ARG001
        raise KeyboardInterrupt

    try:
        signal.signal(signal.SIGTERM, _raise)
    except ValueError:
        pass  # 非主线程（测试嵌入调用）无法装信号桥，忽略


def _read_message(repo: str, message_file: str) -> tuple[str, str]:
    if not message_file:
        raise LoopError("缺少 messageFile；先运行 loop_state.py prepare-send")
    path = message_file if os.path.isabs(message_file) else os.path.join(repo, message_file)
    if not os.path.isfile(path):
        raise LoopError(f"消息文件不存在：{path}")
    with open(path, "r", encoding="utf-8") as f:
        return path, f.read().strip()


def _state_executor(repo: str, override: str | None = None) -> str:
    if override:
        return override
    try:
        if os.path.isfile(state_path(repo)):
            return load_state(repo).get("executor") or "zcode"
    except Exception:
        pass
    return "zcode"


# ---------------------------------------------------------------------------
# doctor / probe
# ---------------------------------------------------------------------------

def cmd_doctor(args: argparse.Namespace) -> dict:
    repo = os.path.abspath(args.repo)
    executor = _state_executor(repo, getattr(args, "executor", None))
    adapter = get_adapter(executor)
    out: dict = {
        "ok": False,
        "executor": executor,
        "executorLabel": getattr(adapter, "LABEL", executor),
        "capabilities": dict(getattr(adapter, "CAPABILITIES", {})),
        "stateDir": state_dir(repo),
        "cliPath": None,
        "cliVersion": None,
        "warnings": [],
        "reason": None,
    }
    try:
        cli = adapter.resolve_binary()
    except LoopError as exc:
        out["reason"] = str(exc)
        return out
    out["cliPath"] = cli
    details = getattr(adapter, "doctor_details", None)
    if details is not None:
        details(repo, cli, args, out)
    else:
        ver = adapter.binary_version(cli) if hasattr(adapter, "binary_version") else None
        out["cliVersion"] = ver
        if ver:
            out["ok"] = True
        else:
            out["reason"] = f"`{os.path.basename(cli)} --version` 运行失败：CLI 环境异常"
    if "runtimeResidue" not in out:
        try:
            out["runtimeResidue"] = runtime_residue(repo) if os.path.isfile(state_path(repo)) else None
        except Exception:
            out["runtimeResidue"] = None
    return out


def cmd_probe(args: argparse.Namespace) -> dict:
    repo = os.path.abspath(args.repo)
    executor = _state_executor(repo, getattr(args, "executor", None))
    adapter = get_adapter(executor)
    try:
        cli = adapter.resolve_binary()
    except LoopError as exc:
        return {"ok": False, "reason": "cli_not_found", "detail": str(exc)}
    tmp = tempfile.mkdtemp(prefix=f"{executor}-probe-")
    prompt = getattr(adapter, "PROBE_PROMPT", PROBE_PROMPT)
    try:
        cmd = adapter.build_command(
            cli=cli, repo=tmp, prompt_arg=prompt, prompt_meta={"mode": "inline", "bytes": len(prompt.encode("utf-8"))},
            sid=None, mode="yolo", marker=None, attach_paths=[], state={}, out_log=None, err_log=None,
        )
        classify_text = getattr(adapter, "classify_text", None)
        try:
            stdin_pipe = subprocess.PIPE if getattr(adapter, "PROMPT_VIA_STDIN", False) else subprocess.DEVNULL
            with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
                proc = subprocess.Popen(
                    cmd,
                    cwd=tmp,
                    env=adapter.build_env(cli),
                    stdin=stdin_pipe,
                    stdout=out_f,
                    stderr=err_f,
                    start_new_session=True,
                )
                if stdin_pipe == subprocess.PIPE and proc.stdin is not None:
                    try:
                        proc.stdin.write(prompt.encode("utf-8"))
                        proc.stdin.close()
                    except (BrokenPipeError, OSError):
                        pass
                deadline = time.time() + float(args.timeout_sec)
                timed_out = False
                early_auth = ""
                while proc.poll() is None:
                    if time.time() >= deadline:
                        timed_out = True
                        _kill_group(proc)
                        break
                    # 未登录的 CLI 可能挂在 OAuth 等待上：从 stderr 增量识别并提前结束
                    err_f.seek(0)
                    peek = err_f.read()[-4000:].decode("utf-8", errors="replace")
                    kind = classify_text(peek) if classify_text is not None else classify_runtime_error(peek)
                    if kind == "login_required":
                        early_auth = peek
                        _kill_group(proc)
                        break
                    time.sleep(0.3)
                if timed_out:
                    return {"ok": False, "reason": "probe_timeout", "detail": f"probe 超过 {args.timeout_sec}s 未结束", "probeDir": tmp}
                if early_auth:
                    return {
                        "ok": False,
                        "reason": "login_required: " + truncate_text(early_auth.strip(), 300),
                        "probeDir": tmp,
                    }
                out_f.seek(0)
                err_f.seek(0)
                stdout_text = out_f.read().decode("utf-8", errors="replace")
                stderr_text = err_f.read().decode("utf-8", errors="replace")
                returncode = proc.returncode
        except Exception as exc:
            return {"ok": False, "reason": f"probe_error: {type(exc).__name__}: {exc}", "probeDir": tmp}
        parsed = adapter.parse_output(
            out_text=stdout_text, err_text=stderr_text, returncode=returncode,
            marker=None, sid=None, monitor=None,
        )
        response = str(parsed.get("response") or "").strip()
        wrote = os.path.isfile(os.path.join(tmp, "probe.txt"))
        tail = (stdout_text + stderr_text).strip()[-400:]
        ok = bool(parsed.get("ok")) and bool(response) and wrote
        out = {
            "ok": ok,
            "response": response[:400],
            "wroteProbeFile": wrote,
            "exitCode": returncode,
            "probeDir": tmp,
            "reason": None,
        }
        if not ok:
            tail_is_auth = (
                classify_text(tail) == "login_required" if classify_text is not None else bool(AUTH_ERROR_RE.search(tail))
            )
            if parsed.get("error_kind") == "login_required" or tail_is_auth:
                out["reason"] = "login_required: " + truncate_text(tail, 300)
            elif parsed.get("error_detail"):
                out["reason"] = parsed["error_detail"]
            elif returncode == 0:
                out["reason"] = "无回复或未写出 probe.txt"
            else:
                out["reason"] = tail or "CLI 非正常退出"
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


def assert_session_idle(state: dict, repo: str, adapter=None, ignore_presence_pids: bool = False) -> None:
    """attach/resume 轮发送前确认目标会话无在飞回合。

    判定顺序（先准后降级）：
    1. run.pid 未结束且 childPid/pythonPid/childPgid 活 → busy（提示 driver.py stop）；
    2. session presence 中 alive pid → busy（--ignore-presence-pids 可跳过）；
    3. ps 扫描可用时按命令行含 sid 判断；
    4. 扫描不可用时回退 rollout 活跃度判断（仅支持 rollout 的适配器），并剔除「上一轮自己刚结束」的写入。
    --session new 首轮（sid 为空）跳过 2-4（无会话可撞；run.pid 检查仍保留）。
    """
    if adapter is None:
        adapter = get_adapter(state.get("executor") or "zcode")
    label = getattr(adapter, "LABEL", "执行器")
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
                f"pythonPid={pidf.get('pythonPid')}）；如需中止运行 driver.py stop --repo {repo}"
            )
    if not sid:
        return
    if not ignore_presence_pids and adapter.CAPABILITIES.get("presence") and hasattr(adapter, "presence_pids"):
        try:
            alive_pres = [p for p in adapter.presence_pids(sid) if p.get("alive")]
        except Exception:
            alive_pres = []
        if alive_pres:
            shown = "；".join(f"pid={p.get('processId')} owner={p.get('ownerId')}" for p in alive_pres[:5])
            raise LoopError(
                f"session_busy: 会话 {sid} 仍有存活进程（{shown}）；"
                f"确认非在飞回合后可用 run-round --ignore-presence-pids 跳过该检查"
            )
    lines = None
    if hasattr(adapter, "cli_process_lines"):
        try:
            lines = adapter.cli_process_lines()
        except LoopError:
            lines = None
        except Exception:
            lines = None
    if lines is not None:
        for ln in lines:
            if sid in ln:
                raise LoopError(f"session_busy: 会话 {sid} 已有进行中的 {label} 进程，不并发发送：{ln[:200]}")
        return
    if not (
        adapter.CAPABILITIES.get("rollout")
        and hasattr(adapter, "rollout_path_for")
        and hasattr(adapter, "rollout_mtime")
        and hasattr(adapter, "latest_marker_entry")
    ):
        return
    rollout = (state.get("session") or {}).get("rolloutPath") or adapter.rollout_path_for(sid)
    mtime = adapter.rollout_mtime(rollout)
    quiet = time.time() - mtime if mtime else 1e9
    if quiet >= BUSY_ROLLOUT_RECENT_SEC:
        return
    # 近 120s 内有写入：先剔除「上一轮自己刚结束」的产物，剩下的才算疑似在飞
    prev_marker = _previous_round_marker(state)
    if prev_marker:
        entry = adapter.latest_marker_entry(rollout, prev_marker)
        if entry and entry.get("finishReason") == "stop":
            return
    last_completed_ms = _last_completed_ms(state)
    if last_completed_ms and mtime * 1000 <= last_completed_ms + BUSY_OWN_WRITE_GRACE_MS:
        return
    raise LoopError(
        f"session_busy: 进程扫描不可用且会话 {sid} 的 rollout {int(quiet)}s 前仍有写入、"
        "未见上一轮完成标记，疑似有在飞回合；稍后再试"
    )


def _write_sidecar(sidecar_abs, *, kind, round_no, marker, sid, proc, started_iso, started, monitor, executor, ended_at=None, result=None):
    """实时诊断 sidecar（§2.3）：看门狗每 ≥5s 原子写一次，退出后写最终版。"""
    model = getattr(monitor, "model", None) if monitor is not None else None
    data = {
        "pid": proc.pid if proc is not None else None,
        "pgid": proc.pid if proc is not None else None,
        "pythonPid": os.getpid(),
        "executor": executor,
        "kind": kind,
        "round": round_no,
        "marker": marker,
        "sessionId": sid,
        "startedAt": started_iso,
        "elapsedSec": round(time.time() - started, 1),
        "model": model,
        "modelInfo": format_model_info(model, executor=executor),
        "rollout": monitor.summary() if monitor is not None else None,
        "stderr": monitor.stderr_summary() if monitor is not None and hasattr(monitor, "stderr_summary") else None,
        "endedAt": ended_at,
        "result": result,
    }
    tmp = sidecar_abs + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, sidecar_abs)


def _build_diag(monitor, started, executor) -> dict:
    model = getattr(monitor, "model", None) if monitor is not None else None
    return {
        "model": model,
        "modelInfo": format_model_info(model, executor=executor),
        "rollout": monitor.summary() if monitor is not None else None,
        "stderr": monitor.stderr_summary() if monitor is not None and hasattr(monitor, "stderr_summary") else None,
        "elapsedSec": round(time.time() - started, 1),
    }


def _dispatch_model_raw(state: dict, adapter) -> str | None:
    sess = state.get("session") or {}
    raw = sess.get("model") or state.get("modelSelection")
    if not raw and hasattr(adapter, "default_model_selection"):
        try:
            raw = adapter.default_model_selection()
        except Exception:
            raw = None
    return raw


def cmd_run_round(args: argparse.Namespace) -> dict:
    repo = os.path.abspath(args.repo)
    state = load_state(repo)
    executor = state.get("executor") or "zcode"
    adapter = get_adapter(executor)
    if state.get("mode") != "auto":
        raise LoopError("run-round 仅用于 auto（CLI）模式；manual 模式用 manual-copy + wait-round")
    pending = state.get("pendingSend") or {}
    if not pending.get("preparedAtMs"):
        raise LoopError("pendingSend 尚未准备好：先运行 loop_state.py prepare-send")
    if pending.get("sentAtMs"):
        raise LoopError("pendingSend 已发送且未完成：先运行 driver.py recover，不要重复发送")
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
        # 只有「上一次首次发送可能已创建会话」时才拒绝，先 recover 反查会话。
        may_created = ("no_session_id", "interrupted", "stalled", "timeout", "session_mismatch", "bad_json")
        prev_results = []
        if (state.get("initial") or {}).get("sentAtMs"):
            prev_results.append((state.get("initial") or {}).get("result"))
        prev_results += [r.get("result") for r in state.get("rounds") or [] if r.get("sentAtMs")]
        if any(res is None or res in may_created for res in prev_results):
            raise LoopError(
                "上一次发送可能已创建会话但 sessionId 未写回：先运行 driver.py recover --repo <repo>"
                "（不要先重新 prepare-send）；recover 确认未建会话后即可重试首轮"
            )
    assert_session_idle(state, repo, adapter, ignore_presence_pids=bool(getattr(args, "ignore_presence_pids", False)))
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
    with round_locks(adapter, repo, marker, wait_lock_sec=float(getattr(args, "wait_lock_sec", 0.0) or 0.0)):
        # 残留 stop 请求只在「进程被强杀没来得及 finally」时存在；本轮是新回合，先清掉
        clear_stop_flag(repo)
        if getattr(args, "force_cooldown", False):
            fresh = load_state(repo)
            if fresh.get("failureCooldown"):
                fresh.pop("failureCooldown", None)
                save_state(repo, fresh)
        try:
            cli = adapter.resolve_binary()
        except LoopError as exc:
            # 锁内落盘：只可能属于本回合，不会污染其它进程持有的回合
            return _finish_round(repo, result="cli_not_found", detail=str(exc))
        # 锁 preflight（D1/D2）：仅支持该能力的适配器（zcode）
        pf_ok, pf_detail, pf_info = True, "", {}
        if adapter.CAPABILITIES.get("lockPreflight") and hasattr(adapter, "lock_preflight"):
            pf_ok, pf_detail, pf_info = adapter.lock_preflight(repo, cli, args)
            if not pf_ok:
                out = _finish_round(repo, result="lock_preflight", detail=pf_detail)
                out["preflight"] = pf_info
                return out
        # stdout / stderr 分文件：只解析 stdout，避免头部/噪声干扰 JSON 提取
        loop_state.mark_sent(repo, load_state(repo), marker, "cli")
        state = load_state(repo)
        sent_at_ms = int((state.get("pendingSend") or {}).get("sentAtMs") or now_ms())
        dispatch_model_raw = _dispatch_model_raw(state, adapter)
        print(
            time.strftime("%H:%M:%S"),
            f"ROUND-SENT kind={kind} r{round_no} executor={executor} model={format_model_info(dispatch_model_raw, executor=executor)['display']}",
            flush=True,
        )
        attach_paths = []
        for att in getattr(args, "attach", None) or []:
            if executor != "zcode":
                raise LoopError("--attach 仅 ZCode 执行器支持")
            abs_att = os.path.abspath(att)
            if not os.path.isfile(abs_att):
                raise LoopError(f"--attach 文件不存在：{abs_att}")
            attach_paths.append(abs_att)
        # 命令行 prompt 长度保护（D10）：过长时落临时文件，只把文件路径指针传给 CLI
        prompt_arg, prompt_tmp, prompt_meta = prepare_cli_prompt(msg_text)
        if prompt_tmp and marker:
            # 文件指针模式把 marker 留在首行：首轮反查 marker 时第一条请求就能命中
            prompt_arg = f"{marker}\n{prompt_arg}"
        cmd = adapter.build_command(
            cli=cli, repo=repo, prompt_arg=prompt_arg, prompt_meta=prompt_meta,
            sid=sid, mode=getattr(args, "mode", "yolo"), marker=marker,
            attach_paths=attach_paths, state=state, out_log=run_log_abs, err_log=err_log_abs,
        )
        env = adapter.build_env(cli)
        # 部分 CLI（codex）从 stdin 读 prompt：写临时文件重定向，避免管道阻塞
        stdin_handle = subprocess.DEVNULL
        stdin_tmp_path = None
        if getattr(adapter, "PROMPT_VIA_STDIN", False):
            fd, stdin_tmp_path = tempfile.mkstemp(prefix="review-loop-stdin-", suffix=".txt")
            with os.fdopen(fd, "w", encoding="utf-8") as sf:
                sf.write(prompt_arg)
            stdin_handle = open(stdin_tmp_path, "rb")
        # 头部（含完整 prompt 的命令行）单独写 meta：err 日志只留 stderr 正文，避免污染鉴权关键词匹配
        with open(meta_log_abs, "w", encoding="utf-8") as meta_f:
            meta_f.write(
                f"# run-round {kind} r{round_no} executor={executor} marker={marker}\n"
                f"# prompt: {json.dumps(prompt_meta, ensure_ascii=False)}\n"
                f"# cmd: {shlex.join(cmd)}\n"
            )
        try:
            with open(run_log_abs, "w", encoding="utf-8") as out_f, open(err_log_abs, "w", encoding="utf-8") as err_f:
                proc = subprocess.Popen(
                    cmd,
                    cwd=repo,
                    env=env,
                    stdin=stdin_handle,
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
            if stdin_handle is not subprocess.DEVNULL:
                try:
                    stdin_handle.close()
                except OSError:
                    pass
            if stdin_tmp_path:
                try:
                    os.remove(stdin_tmp_path)
                except OSError:
                    pass
            raise
        if stdin_handle is not subprocess.DEVNULL:
            try:
                stdin_handle.close()
            except OSError:
                pass
        write_pid_file(
            repo,
            {
                "pythonPid": os.getpid(),
                "childPid": proc.pid,
                "childPgid": proc.pid,  # start_new_session=True：子进程即组长
                "executor": executor,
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
        monitor = adapter.make_monitor(
            repo=repo, marker=marker, sid=sid, out_log=run_log_abs, err_log=err_log_abs,
            started=started, cli=cli, state=state, session=session,
        )
        rate_hits: list[float] = []
        last_sidecar: float | None = None
        stall_subject = getattr(adapter, "STALL_SUBJECT", "输出日志")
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
                for ev in monitor.poll():
                    ev_kind = ev.get("kind")
                    ev_msg = ev.get("message") or ""
                    if not ev_kind:
                        continue
                    if ev_kind == "rate_limited":
                        rate_hits.append(now)
                    elif ev_kind in ("quota_exceeded", "login_required"):
                        _kill_group(proc)
                        watchdog_result = ev_kind
                        detail = f"{ev.get('source', 'log')} 报告 {ev_kind}：{ev_msg[:300]}"
                        break
                if watchdog_result:
                    break
                if len(rate_hits) >= 3 or (rate_hits and now - rate_hits[0] >= 180):
                    _kill_group(proc)
                    watchdog_result = "rate_limited"
                    detail = (
                        f"持续限流（{len(rate_hits)} 次命中，首次 {int(now - rate_hits[0])}s 前）："
                        f"{getattr(monitor, 'last_error', None) or ''}"
                    )
                    break
                mtime = monitor.mtime() if hasattr(monitor, "mtime") else 0.0
                quiet = now - max(mtime, started)
                if quiet >= float(limits["stallQuietSec"]):
                    _kill_group(proc)
                    watchdog_result, detail = "stalled", f"{stall_subject}已 {int(quiet)}s 无更新，看门狗已杀掉进程组"
                    break
                if now_ms() - sent_at_ms >= float(limits["roundTimeoutSec"]) * 1000:
                    _kill_group(proc)
                    watchdog_result, detail = "timeout", f"本轮超过 {int(float(limits['roundTimeoutSec']) / 60)} 分钟上限，已杀掉进程组"
                    break
                if last_sidecar is None or now - last_sidecar >= 5.0:
                    _write_sidecar(
                        sidecar_abs, kind=kind, round_no=round_no, marker=marker, sid=sid,
                        proc=proc, started_iso=started_iso, started=started,
                        monitor=monitor, executor=executor,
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
                monitor=monitor, executor=executor,
                ended_at=iso_now(), result=watchdog_result,
            )
            if prompt_tmp:
                try:
                    os.remove(prompt_tmp)
                except OSError:
                    pass
            if stdin_tmp_path:
                try:
                    os.remove(stdin_tmp_path)
                except OSError:
                    pass

        # 受控自清理（D8）：子进程已退出时清掉本轮/上一轮遗留的空锁（仅 zcode）
        if not getattr(args, "no_auto_clean_locks", False) and hasattr(adapter, "post_round_clean"):
            try:
                adapter.post_round_clean(cli, args, pf_info)
            except Exception:
                pass

        if hasattr(monitor, "poll"):
            try:
                monitor.poll()  # 收尾前最后一次增量：把退出前刚写入的条目（含结构化 error）收进来
            except Exception:
                pass
        diag = _build_diag(monitor, started, executor)
        if watchdog_result:
            out = _finish_round(repo, result=watchdog_result, detail=detail, run_log_rel=run_log_rel, diag=diag)
            out["preflight"] = pf_info
            return out

        with open(run_log_abs, "r", encoding="utf-8", errors="replace") as f:
            out_text = f.read()
        with open(err_log_abs, "r", encoding="utf-8", errors="replace") as f:
            err_text = f.read()
        parsed = adapter.parse_output(
            out_text=out_text, err_text=err_text, returncode=proc.returncode,
            marker=marker, sid=sid, monitor=monitor,
        )
        if not parsed.get("ok"):
            res = parsed.get("error_kind") or ("cli_failed" if proc.returncode != 0 else "bad_json")
            out = _finish_round(
                repo,
                result=res,
                detail=parsed.get("error_detail") or "CLI 无有效输出",
                run_log_rel=run_log_rel,
                diag=diag,
            )
            out["preflight"] = pf_info
            return out
        response = str(parsed.get("response") or "").strip()
        returned_sid = parsed.get("session_id")

        # 会话断言：首轮回写，续轮必须相等
        if sid is None:
            if not adapter.session_id_valid(returned_sid):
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
            try:
                adapter.bind_session(fresh, returned_sid, repo)
                fresh["updatedAt"] = iso_now()
                save_state(repo, fresh)
            except Exception as exc:
                out = _finish_round(
                    repo,
                    result="no_session_id",
                    detail=f"sessionId 写回 state 失败：{exc}；用 recover 反查，不要重发",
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

        # HEAD 断言：执行器不得自行 commit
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
        actual_model = (
            getattr(monitor, "model", None)
            or (adapter.session_model(sid) if (sid and hasattr(adapter, "session_model")) else None)
            or parsed.get("model")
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
        with run_lock(repo, "stop", timeout=5.0):
            st = load_state(repo)
            p = st.get("pendingSend") or {}
            if not p.get("completedAtMs") or p.get("result") != "stopped":
                _finish_round(repo, result="stopped", detail="人工 stop 终止（超时兜底）")
    except LoopError:
        pass  # 拿不到锁说明 run-round 正在收尾，让它自己落 stopped


def cmd_stop(args: argparse.Namespace) -> dict:
    repo = os.path.abspath(args.repo)
    state = load_state(repo)
    adapter = get_adapter(state.get("executor") or "zcode")
    sid = (state.get("session") or {}).get("id")
    t0 = time.time()
    pidf = read_pid_file(repo)
    holder = lock_holder(repo)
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
    if sid and adapter.CAPABILITIES.get("presence") and hasattr(adapter, "presence_pids"):
        try:
            report["presencePidsAlive"] = [p for p in adapter.presence_pids(sid) if p.get("alive")]
        except Exception:
            pass
    report["runPidEnded"] = bool(_run_pid_ended()) or report["runPidEnded"]
    report["elapsedMs"] = int((time.time() - t0) * 1000)
    return {"ok": True, "alreadyStopped": False, "stopReport": report}


# ---------------------------------------------------------------------------
# manual 模式（降级通道，仅 zcode）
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
    adapter = get_adapter(state.get("executor") or "zcode")
    if not adapter.CAPABILITIES.get("manual"):
        raise LoopError(f"{getattr(adapter, 'LABEL', '')} 执行器不支持 manual 模式")
    pending = state.get("pendingSend") or {}
    path, text = _read_message(repo, pending.get("messageFileAbs") or pending.get("messageFile"))
    copied, copy_error = _set_clipboard(text)
    session = state.get("session") or {}
    target = session.get("title") or session.get("id") or "(未知会话)"
    marker = pending.get("marker")
    next_step = (
        adapter.manual_next_step(state, marker)
        if hasattr(adapter, "manual_next_step")
        else (
            f"请用户确认目标会话「{target}」后手动粘贴发送；发送后运行 "
            "loop_state.py mark-sent --via manual 与 mark-delivered，最后后台运行 driver.py wait-round"
        )
    )
    return {
        "ok": True,
        "copied": copied,
        "copyError": copy_error,
        "messageFile": path,
        "marker": marker,
        "messageText": text,
        "session": {"id": session.get("id"), "title": session.get("title")},
        "nextStep": next_step,
    }


def cmd_wait_round(args: argparse.Namespace) -> dict:
    repo = os.path.abspath(args.repo)
    state = load_state(repo)
    adapter = get_adapter(state.get("executor") or "zcode")
    if state.get("mode") != "manual":
        raise LoopError("wait-round 仅用于 manual 模式；auto 模式的完成判定内置于 run-round")
    if not adapter.CAPABILITIES.get("manual"):
        raise LoopError(f"{getattr(adapter, 'LABEL', '')} 执行器不支持 manual 模式")
    pending = state.get("pendingSend") or {}
    sent_at_ms = pending.get("sentAtMs")
    if not sent_at_ms:
        raise LoopError("指令尚未发送（pendingSend.sentAtMs 为空）")
    if pending.get("completedAtMs"):
        raise LoopError("本轮已结束，无需 wait-round")
    if not pending.get("deliveredAtMs"):
        raise LoopError("尚未确认送达：先确认送达并运行 loop_state.py mark-delivered")
    session = state.get("session") or {}
    sid = session.get("id")
    if not sid:
        raise LoopError("manual 模式必须锁定显式会话（session.id 为空）")
    marker = pending.get("marker")
    kind = pending.get("kind")
    round_no = int(pending.get("round") or 0)
    rollout = session.get("rolloutPath") or adapter.rollout_path_for(sid)
    limits = dict(DEFAULT_LIMITS)
    limits.update(state.get("limits") or {})
    if args.timeout_sec:
        limits["roundTimeoutSec"] = float(args.timeout_sec)

    started = time.time()
    sent_clock = int(sent_at_ms) / 1000.0
    last_ws_hash, _ = workspace_digest_safe(repo)
    last_ws_change = time.time()
    print(
        time.strftime("%H:%M:%S"),
        f"wait-round started kind={kind} r{round_no} session={sid} marker={marker}",
        flush=True,
    )
    while True:
        now = time.time()
        entry = adapter.latest_marker_entry(rollout, marker)
        finish = entry.get("finishReason") if entry else None
        ws_hash, _ = workspace_digest_safe(repo)
        if ws_hash != last_ws_hash:
            last_ws_hash = ws_hash
            last_ws_change = now
        quiet = now - max(adapter.rollout_mtime(rollout), sent_clock)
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


def workspace_digest_safe(repo: str):
    from common import workspace_digest

    return workspace_digest(repo)


# ---------------------------------------------------------------------------
# recover（幂等恢复，绝不重发）
# ---------------------------------------------------------------------------

# recover 复查名单（D5）：这些 result 才需要反查会话/日志；规则只升级不降级
RECHECK_RESULTS = ("interrupted", "no_session_id", "session_unknown", "stopped", "quota_exceeded", "rate_limited")
KEEP_RESULTS = ("stopped", "quota_exceeded", "rate_limited")  # 未发现完成条目时维持原 result


def cmd_recover(args: argparse.Namespace) -> dict:
    repo = os.path.abspath(args.repo)
    state = load_state(repo)
    executor = state.get("executor") or "zcode"
    adapter = get_adapter(executor)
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
    holder = lock_holder(repo)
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
            "hint": f"如需中止，运行 driver.py stop --repo {repo}",
            "note": "run.pid 显示上一回合进程仍在运行；等它结束或先 stop，不要重发",
        }
    scan_error = None
    alive = False
    if hasattr(adapter, "marker_process_alive"):
        try:
            alive = bool(adapter.marker_process_alive(marker))
        except LoopError as exc:
            scan_error = str(exc)
            alive = False
        except Exception as exc:
            scan_error = f"{type(exc).__name__}: {exc}"
            alive = False
    if alive:
        return {
            "ok": True,
            "stillRunning": True,
            "note": f"检测到处理本 marker 的 {getattr(adapter, 'LABEL', '')} 进程仍在运行；稍后再 recover",
        }
    verify = _verify_out()
    if not sid:
        # 首轮中断：模型可能已跑但 sessionId 没写回，用 marker 反查会话
        found = None
        if hasattr(adapter, "find_session_by_marker"):
            try:
                found = adapter.find_session_by_marker(marker, int(sent_at_ms))
            except LoopError as exc:
                scan_error = scan_error or str(exc)
        if not found:
            detail = (
                "recover：未找到含本 marker 的会话（CLI 未建成会话），"
                "可 resume 后重新 prepare-send 重试首轮"
            )
            if scan_error:
                detail += f"（另：{scan_error}）"
            return _attach_verify(_finish_round(repo, result="session_unknown", detail=detail, verify=verify), verify)
        fresh = load_state(repo)
        sess = fresh.setdefault("session", {})
        sess["id"] = found
        sess["directory"] = repo
        if hasattr(adapter, "rollout_path_for"):
            sess["rolloutPath"] = adapter.rollout_path_for(found)
        fresh["updatedAt"] = iso_now()
        save_state(repo, fresh)
        state = load_state(repo)
        sid = found
    entry = None
    rollout = None
    if hasattr(adapter, "latest_marker_entry") and hasattr(adapter, "rollout_path_for"):
        rollout = (state.get("session") or {}).get("rolloutPath") or adapter.rollout_path_for(sid)
        try:
            entry = adapter.latest_marker_entry(rollout, marker)
        except Exception:
            entry = None
    if entry and entry.get("finishReason") == "stop":
        # 只升级不降级（D5）：本 marker 条目完成 → 升 done（无论原 result）
        detail = "recover：本轮日志最新 marker 条目已完成"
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
            "modelInfo": format_model_info((load_state(repo).get("session") or {}).get("model"), executor=executor),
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
        # 扫描不可用 → 回退日志活跃度：近期有写入疑似仍在跑（不下结论），
        # 已静默则等同看门狗的 stalled/timeout 语义，按中断落盘
        mtime = adapter.rollout_mtime(rollout) if (rollout and hasattr(adapter, "rollout_mtime")) else 0.0
        quiet = time.time() - mtime if mtime else 1e9
        if quiet < BUSY_ROLLOUT_RECENT_SEC:
            return {
                "ok": True,
                "stillRunning": True,
                "unknown": True,
                "reason": scan_error,
                "entry": _entry_brief(entry),
                "note": f"进程扫描不可用，但日志 {int(quiet)}s 前仍有写入，回合疑似仍在进行；稍后再 recover",
            }
        return _attach_verify(
            _finish_round(
                repo,
                result="interrupted",
                detail=f"recover：进程扫描不可用，日志已静默 {int(quiet)}s（finishReason={(entry or {}).get('finishReason')}），按中断处理；不要重发，等用户决定",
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
                detail=f"recover：日志有本轮条目但未完成（finishReason={entry.get('finishReason')}）且无存活进程；不要重发，等用户决定",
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
            detail="recover：未找到本轮日志条目且无存活进程；不要重发，等用户决定",
            session_id_returned=sid,
            verify=verify,
        ),
        verify,
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Headless loop driver (auto + manual fallback); executor from state.executor")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("doctor", help="定位 CLI/环境/会话，无 GUI 检查")
    sp.add_argument("--repo", default=".")
    sp.add_argument("--executor", default=None, help="覆盖检查的执行器（默认读 state.executor，缺省 zcode）")
    sp.add_argument("--fix", action="store_true", help="受控清理残留空锁目录（仅 zcode）")
    sp.add_argument("--lock-min-age-sec", type=float, default=1.0, help="--fix 清理的最小锁年龄（秒）")
    sp.add_argument("--allow-desktop-clean", action="store_true", help="桌面端在跑时也允许 --fix 清理陈旧空锁（仅 zcode）")
    sp.add_argument("--desktop-lock-min-age-sec", type=float, default=15.0, help="桌面端运行时清理的最小锁年龄（秒，默认 15）")
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser("probe", help="空临时目录跑极小 prompt 验证登录态与写权限（消耗一次模型调用）")
    sp.add_argument("--repo", default=".")
    sp.add_argument("--executor", default=None, help="覆盖探测的执行器（默认读 state.executor，缺省 zcode）")
    sp.add_argument("--timeout-sec", type=float, default=180.0)
    sp.set_defaults(func=cmd_probe)

    sp = sub.add_parser("run-round", help="auto 模式：后台单进程阻塞执行一轮（单飞锁 + 看门狗 + 断言）")
    sp.add_argument("--repo", required=True)
    sp.add_argument("--timeout-sec", type=float, default=None)
    sp.add_argument("--mode", choices=["yolo", "edit", "build", "plan", "guarded"], default="yolo")
    sp.add_argument("--attach", action="append", default=[], help="附加本地文件（绝对路径，可重复；仅 zcode）")
    sp.add_argument("--poll", type=float, default=2.0)
    sp.add_argument("--lock-grace-sec", type=float, default=0.0, help="锁 preflight 宽限（仅 zcode）")
    sp.add_argument("--lock-min-age-sec", type=float, default=1.0, help="preflight 自动清理的最小锁年龄（仅 zcode）")
    sp.add_argument("--no-auto-clean-locks", action="store_true", help="关闭残留空锁受控自清理（仅 zcode）")
    sp.add_argument(
        "--allow-desktop-clean", action="store_true",
        help="桌面端在跑时也允许受控清理陈旧空锁（仅 zcode）",
    )
    sp.add_argument("--desktop-lock-min-age-sec", type=float, default=15.0, help="桌面端运行时清理的最小锁年龄（秒，默认 15）")
    sp.add_argument("--require-no-desktop", action="store_true", help="ZCode 桌面端在运行时阻断（仅 zcode）")
    sp.add_argument("--ignore-presence-pids", action="store_true", help="跳过会话存活进程检查（误判逃生口）")
    sp.add_argument(
        "--wait-lock-sec", type=float, default=0.0,
        help="跨仓库全局排队锁等待秒数（仅 zcode）：另一个项目的回合在跑时排队等待（默认 0=立刻报 global_lock_busy）",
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

    sp = sub.add_parser("wait-round", help="manual 模式：只盯会话日志等 done/stalled/timeout")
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
    if os.environ.get("REVIEW_LOOP_ACTIVE") == "1" or os.environ.get("ZCODE_LOOP_ACTIVE") == "1":
        print(
            json.dumps(
                {"ok": False, "error": "禁止被派工的执行器进程调用 driver.py（REVIEW_LOOP_ACTIVE=1）；loop 只能由宿主会话驱动"},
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
