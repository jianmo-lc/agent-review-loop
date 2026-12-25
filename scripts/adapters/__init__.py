#!/usr/bin/env python3
"""Executor adapter registry and shared helpers for agent-review-loop.

An adapter module under ``adapters/`` is a plain Python module that exposes:

  EXECUTOR, LABEL          executor id / human label
  CAPABILITIES             dict: session, rollout, lockPreflight, presence, manual,
                           globalLock, errorClassification, modelActual
  resolve_binary()         -> absolute CLI path; raises LoopError with an actionable hint
  build_command(...)       -> argv list for one headless turn
  build_env(cli)           -> env dict for the child process
  parse_output(...)        -> normalized turn result dict
  session_id_valid(sid)    -> bool
  bind_session(state, sid, repo)  -> write the returned session id into state["session"]
  presence_pids(sid)       -> list of {"processId", "alive", ...} (empty when unsupported)
  session_model(sid)       -> actual model selection string or None
  make_monitor(...)        -> live monitor for the watchdog (see LogMonitor)

Optional hooks (driver checks with ``getattr`` / CAPABILITIES):

  doctor_details(repo, cli, args, out) -> bool
  lock_preflight(repo, cli, args) -> (ok, detail, info)
  post_round_clean(cli, args, pf_info) -> None
  global_lock(repo, marker, wait_sec) -> contextmanager
  global_lock_info() -> dict
  find_session_by_marker(marker, since_ms) -> str | None
  marker_process_alive(marker) -> bool
  latest_marker_entry(rollout, marker) -> dict | None
  rollout_path_for(sid) -> str
  rollout_mtime(path) -> float
  activity_mtime(sid) -> float
  manual_next_step(state, marker) -> str
"""
from __future__ import annotations

import importlib
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from common import (  # noqa: E402
    HOST_SESSION_VARS,
    LoopError,
    StderrTail,
    classify_runtime_error,
    iso_now,
)

EXECUTORS = ("zcode", "codex", "claude", "agy", "mcode", "workbuddy")

CAPABILITY_KEYS = (
    "session",
    "rollout",
    "lockPreflight",
    "presence",
    "manual",
    "globalLock",
    "errorClassification",
    "modelActual",
)


def get_adapter(name: str | None):
    """Return the adapter module for ``name`` (default zcode); raises LoopError when unknown."""
    key = name or "zcode"
    if key not in EXECUTORS:
        raise LoopError(f"未知执行器：{key!r}（支持：{', '.join(EXECUTORS)}）")
    try:
        return importlib.import_module(f"adapters.{key}")
    except ImportError as exc:
        raise LoopError(f"执行器适配器 {key} 不可用：{exc}") from exc


def list_adapters() -> list[dict]:
    out = []
    for name in EXECUTORS:
        try:
            mod = get_adapter(name)
        except LoopError:
            continue
        out.append({"executor": name, "label": getattr(mod, "LABEL", name), "capabilities": dict(getattr(mod, "CAPABILITIES", {}))})
    return out


def base_env() -> dict:
    """Child env: drop host-session markers so the worker does not mistake itself for the host."""
    env = {k: v for k, v in os.environ.items() if k not in HOST_SESSION_VARS}
    env["REVIEW_LOOP_ACTIVE"] = "1"
    return env


class LogMonitor:
    """Tail a turn's stdout/stderr log files for the watchdog.

    ``on_out_line(line, monitor)`` may parse stdout incrementally (e.g. JSONL events)
    and update ``monitor.model`` / ``monitor.progress``; ``classify`` maps a stderr line
    to an error kind (default: classify_runtime_error).
    """

    def __init__(self, out_path: str, err_path: str, *, classify=None, on_out_line=None):
        self.out_path = out_path
        self.err_path = err_path
        self.stderr = StderrTail(err_path)
        self.out_offset = 0
        self.out_lines = 0
        self.progress = 0
        self.model: str | None = None
        self.errors: list[dict] = []
        self.last_error: str | None = None
        self._classify = classify or classify_runtime_error
        self._on_out_line = on_out_line
        self._out_buf = b""
        self.extra: dict = {}

    def _record(self, kind: str, message: str) -> None:
        self.errors.append({"kind": kind, "message": message[:300], "at": iso_now()})
        self.last_error = message[:300]
        self.stderr.note(kind, message[:300])

    def _poll_out(self) -> list[str]:
        try:
            size = os.path.getsize(self.out_path)
        except OSError:
            return []
        if size < self.out_offset:
            self.out_offset = 0
            self._out_buf = b""
        if size == self.out_offset:
            return []
        try:
            with open(self.out_path, "rb") as f:
                f.seek(self.out_offset)
                data = f.read(min(size - self.out_offset, 1 << 20))
        except OSError:
            return []
        if not data:
            return []
        self.out_offset += len(data)
        self._out_buf += data
        lines = self._out_buf.split(b"\n")
        self._out_buf = lines.pop()
        out = []
        for raw in lines:
            s = raw.decode("utf-8", errors="replace").strip()
            if s:
                self.out_lines += 1
                out.append(s)
        return out

    def poll(self) -> list[dict]:
        events: list[dict] = []
        for line in self._poll_out():
            self.progress += 1
            if self._on_out_line is not None:
                try:
                    self._on_out_line(line, self)
                except Exception:
                    pass
        for line in self.stderr.poll():
            kind = self._classify(line)
            if not kind:
                continue
            self._record(kind, line)
            events.append({"kind": kind, "message": line[:300], "source": "stderr"})
        return events

    def mtime(self) -> float:
        best = 0.0
        for p in (self.out_path, self.err_path):
            try:
                best = max(best, os.path.getmtime(p))
            except OSError:
                pass
        return best

    def summary(self) -> dict:
        return {
            "outBytes": self.out_offset,
            "outLines": self.out_lines,
            "progress": self.progress,
            "errors": self.errors[-5:],
            "model": self.model,
            "extra": dict(self.extra),
        }

    def stderr_summary(self) -> dict:
        return self.stderr.summary()


class BaseMonitor(LogMonitor):
    """Default monitor for line-oriented CLIs; adapters may subclass to override poll/mtime."""


def now_iso() -> str:
    return iso_now()


def _sleep(sec: float) -> None:  # pragma: no cover - helper for adapters
    time.sleep(sec)
