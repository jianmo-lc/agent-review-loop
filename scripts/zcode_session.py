#!/usr/bin/env python3
"""Read-only helpers for locating the exact ZCode session and confirming message delivery."""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from adapters.zcode import (  # noqa: E402
    list_sessions,
    marker_delivered,
    presence_pids,
    rollout_path_for,
    session_info,
    wait_marker_delivered,
)
from common import LoopError  # noqa: E402


def _iso_to_ms(text: str) -> int:
    try:
        from datetime import datetime

        dt = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return int(dt.timestamp() * 1000)
    except Exception:
        raise LoopError(f"--since 无法解析为 ISO 时间：{text!r}")


def cmd_sessions(args: argparse.Namespace) -> dict:
    rows = list_sessions(
        os.path.abspath(args.workspace),
        include_subagents=bool(args.all),
        include_archived=bool(args.all),
    )
    since_ms = _iso_to_ms(args.since) if getattr(args, "since", None) else None
    out_rows = []
    for r in rows:
        model = r.get("model")
        if getattr(args, "model", None) and args.model not in (model or ""):
            continue
        if since_ms and int(r.get("time_created") or 0) < since_ms:
            continue
        rid = str(r.get("id") or "")
        rp = rollout_path_for(rid)
        try:
            rollout_bytes = os.path.getsize(rp) if os.path.isfile(rp) else 0
        except OSError:
            rollout_bytes = 0
        presence = [p["processId"] for p in presence_pids(rid) if p.get("alive")]
        out_rows.append(
            {
                "id": rid,
                "title": r.get("title"),
                "model": model,
                "timeCreated": r.get("time_created"),
                "timeUpdated": r.get("time_updated"),
                "timeArchived": r.get("time_archived"),
                "lastOutcome": r.get("last_outcome"),
                "rolloutBytes": rollout_bytes,
                "presencePids": presence,
            }
        )
    return {
        "ok": True,
        "workspace": os.path.abspath(args.workspace),
        "count": len(out_rows),
        "includesSubagentsAndArchived": bool(args.all),
        "sessions": out_rows,
    }


def cmd_info(args: argparse.Namespace) -> dict:
    info = session_info(args.session)
    info["existsRollout"] = os.path.isfile(info.get("rolloutPath") or "")
    info["ok"] = True
    return info


def cmd_delivered(args: argparse.Namespace) -> dict:
    if args.wait and args.wait > 0:
        found, elapsed = wait_marker_delivered(args.session, args.marker, args.since_ms, timeout_sec=args.wait)
    else:
        elapsed = 0.0
        found = marker_delivered(args.session, args.marker, args.since_ms)
    out = {
        "ok": True,
        "delivered": bool(found),
        "marker": args.marker,
        "session": args.session,
        "elapsedMs": int(elapsed * 1000),
    }
    if found:
        out["messageId"] = found.get("id")
        out["timeCreated"] = found.get("time_created")
    return out


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="ZCode session lookup / delivery confirmation")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("sessions")
    sp.add_argument("--workspace", required=True)
    sp.add_argument("--all", action="store_true", help="包含 subagent 会话与已归档会话（默认隐藏）")
    sp.add_argument("--model", default=None, help="只显示 model 含该子串的会话")
    sp.add_argument("--since", default=None, help="只显示 time_created 晚于该 ISO 时间的会话")
    sp.set_defaults(func=cmd_sessions)

    sp = sub.add_parser("info")
    sp.add_argument("--session", required=True)
    sp.set_defaults(func=cmd_info)

    sp = sub.add_parser("delivered")
    sp.add_argument("--session", required=True)
    sp.add_argument("--marker", required=True)
    sp.add_argument("--since-ms", type=int, default=None)
    sp.add_argument("--wait", type=float, default=0)
    sp.set_defaults(func=cmd_delivered)
    return p


def main(argv: list[str] | None = None) -> int:
    if os.environ.get("ZCODE_LOOP_ACTIVE") == "1" or os.environ.get("REVIEW_LOOP_ACTIVE") == "1":
        print(
            json.dumps(
                {"ok": False, "error": "禁止被派工的 ZCode 进程调用 zcode_session.py（ZCODE_LOOP_ACTIVE=1）"},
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
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
