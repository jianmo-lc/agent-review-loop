"""Shared helpers for the agent-review-loop skill.

Generic utilities (state dir, git snapshots, model info, process helpers, locks, cooldown)
used by loop_state.py / driver.py and every executor adapter under adapters/.
Only Python stdlib is required here.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

STATE_DIR_NAME = ".review-loop"
LEGACY_STATE_DIR_NAME = ".zcode-review-loop"
DEFAULT_MAX_ROUNDS = 8
DEFAULT_LIMITS = {
    "roundTimeoutSec": 55 * 60,
    "stallQuietSec": 7 * 60,
    "doneQuietSec": 45,
    "wsQuietSec": 30,
}
# 跨仓库全局排队锁（仅 ZCode 适配器使用）：ZCode CLI 自身在 ~/.zcode 上的文件锁是全局串行的。
GLOBAL_LOCK_ENV = "ZCODE_LOOP_GLOBAL_LOCK"
# 失败冷却（D11）：rate_limited / quota_exceeded 后一段时间内拒绝自动重试
DEFAULT_FAILURE_COOLDOWN_SEC = 300.0
FAILURE_COOLDOWN_RESULTS = ("rate_limited", "quota_exceeded")
# 命令行 prompt 长度保护（D10）：超过上限时落临时文件，只把文件路径指针传给 CLI
MAX_CLI_PROMPT_BYTES = 100_000

# 具名执行器（adapter）对应的服务商展示名
EXECUTOR_LABELS = {
    "zcode": "ZCode",
    "codex": "Codex CLI",
    "claude": "Claude Code",
    "agy": "Antigravity CLI",
    "mcode": "MiniMax Code",
    "workbuddy": "WorkBuddy Code",
}
PROVIDER_NAME_MAP = {
    "codex": "Codex CLI",
    "claude": "Claude Code",
    "agy": "Antigravity CLI",
    "mcode": "MiniMax Code",
    "minimax": "MiniMax",
    "zcode": "ZCode",
    "workbuddy": "WorkBuddy Code",
    "codebuddy": "WorkBuddy Code",
}


class LoopError(RuntimeError):
    pass


def now_ms() -> int:
    return int(time.time() * 1000)


def iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())


def zcode_home() -> str:
    return os.environ.get("ZCODE_HOME", os.path.expanduser("~/.zcode"))


def zcode_db_path() -> str:
    return os.environ.get("ZCODE_DB_PATH", os.path.join(zcode_home(), "cli", "db", "db.sqlite"))


def zcode_rollout_dir() -> str:
    return os.environ.get("ZCODE_ROLLOUT_DIR", os.path.join(zcode_home(), "cli", "rollout"))


def state_dir(repo: str) -> str:
    """新循环用 .review-loop；已有旧版 .zcode-review-loop/state.json 时就地沿用旧目录（不搬迁）。"""
    new = os.path.join(repo, STATE_DIR_NAME)
    legacy = os.path.join(repo, LEGACY_STATE_DIR_NAME)
    if os.path.isdir(new) or not os.path.isfile(os.path.join(legacy, "state.json")):
        return new
    return legacy


def state_dir_name(repo: str) -> str:
    return os.path.basename(state_dir(repo))


def state_path(repo: str) -> str:
    return os.path.join(state_dir(repo), "state.json")


def ensure_state_dirs(repo: str) -> None:
    for sub in ("", "reviews", "prompts", "logs"):
        os.makedirs(os.path.join(state_dir(repo), sub), exist_ok=True)


def load_state(repo: str) -> dict:
    path = state_path(repo)
    if not os.path.exists(path):
        raise LoopError(f"未找到循环状态文件：{path}（先运行 loop_state.py init）")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_state(repo: str, state: dict) -> None:
    ensure_state_dirs(repo)
    path = state_path(repo)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def git(repo: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and proc.returncode != 0:
        raise LoopError(f"git {' '.join(args)} 失败：{proc.stderr.strip() or proc.stdout.strip()}")
    return proc


def is_git_repo(repo: str) -> bool:
    if not os.path.isdir(repo):
        return False
    proc = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def git_head(repo: str) -> str:
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def ensure_git_exclude(repo: str) -> None:
    proc = git(repo, "rev-parse", "--git-path", "info/exclude", check=False)
    if proc.returncode != 0:
        return
    rel = proc.stdout.strip()
    if not rel:
        return
    path = rel if os.path.isabs(rel) else os.path.join(repo, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    existing = ""
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            existing = f.read()
    entries = [f"/{n}/" for n in (STATE_DIR_NAME, LEGACY_STATE_DIR_NAME)]
    lines = existing.splitlines()
    add = [e for e in entries if e not in lines]
    if add:
        with open(path, "a", encoding="utf-8") as f:
            if existing and not existing.endswith("\n"):
                f.write("\n")
            f.write("\n".join(add) + "\n")


def matches_any(path: str, patterns: list[str]) -> bool:
    for pat in patterns or []:
        if not pat:
            continue
        p = pat.rstrip("/")
        if fnmatch.fnmatch(path, p) or fnmatch.fnmatch(path, p + "/**"):
            return True
        if path == p or path.startswith(p + "/"):
            return True
        if pat.endswith("/**"):
            prefix = pat[:-3].rstrip("/")
            if path == prefix or path.startswith(prefix + "/"):
                return True
    return False


def is_state_path(path: str) -> bool:
    for name in (STATE_DIR_NAME, LEGACY_STATE_DIR_NAME):
        if path == name or path.startswith(name + "/"):
            return True
    return False


def git_status_entries(repo: str) -> list[tuple[str, str]]:
    proc = subprocess.run(
        ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        cwd=repo,
        capture_output=True,
    )
    if proc.returncode != 0:
        return []
    data = proc.stdout.decode("utf-8", errors="surrogateescape")
    tokens = data.split("\0")
    entries: list[tuple[str, str]] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if not tok:
            continue
        if len(tok) < 4:
            continue
        status = tok[:2]
        path = tok[3:]
        if status[0] in ("R", "C") or status[1] in ("R", "C"):
            if i < len(tokens) and tokens[i]:
                i += 1
        entries.append((status, path))
    return entries


def file_sha256(abs_path: str) -> str:
    try:
        if os.path.islink(abs_path):
            return "LINK:" + hashlib.sha256(os.readlink(abs_path).encode()).hexdigest()
        if not os.path.exists(abs_path):
            return "MISSING"
        if os.path.isdir(abs_path):
            return "DIR"
        h = hashlib.sha256()
        with open(abs_path, "rb") as f:
            for chunk in iter(lambda: f.read(256 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return "UNREADABLE"


def snapshot_workspace(repo: str, excludes: list[str] | None = None) -> dict[str, dict]:
    excludes = excludes or []
    out: dict[str, dict] = {}
    for status, path in git_status_entries(repo):
        if is_state_path(path) or matches_any(path, excludes):
            continue
        out[path] = {
            "status": status,
            "sha256": file_sha256(os.path.join(repo, path)),
        }
    return out


def scope_files(repo: str, state: dict) -> dict:
    baseline = state.get("baseline") or {}
    base_head = baseline.get("head")
    mode = baseline.get("mode", "future")
    excludes = list(state.get("excludePatterns") or [])
    excludes.append(f"{STATE_DIR_NAME}/**")
    excludes.append(f"{LEGACY_STATE_DIR_NAME}/**")
    base_files = baseline.get("files") or {}

    candidates: set[str] = set()
    if base_head:
        proc = git(repo, "diff", "--name-only", "-z", base_head, check=False)
        if proc.returncode == 0:
            for p in proc.stdout.split("\0"):
                if p:
                    candidates.add(p)
    # 未跟踪文件也要纳入（git diff 不会包含）
    for status, path in git_status_entries(repo):
        if status == "??":
            candidates.add(path)

    files = []
    for path in sorted(candidates):
        if is_state_path(path) or matches_any(path, excludes):
            continue
        abs_path = os.path.join(repo, path)
        sha = file_sha256(abs_path)
        base = base_files.get(path)
        if mode == "current":
            include = True
        else:
            include = base is None or base.get("sha256") != sha
        if include:
            files.append({"path": path, "sha256": sha})

    head_now = git_head(repo) if is_git_repo(repo) else None
    return {
        "baseHead": base_head,
        "currentHead": head_now,
        "mode": mode,
        "count": len(files),
        "files": [f["path"] for f in files],
    }


def workspace_digest(repo: str) -> tuple[str, list[str]]:
    h = hashlib.sha256()
    paths = []
    for status, path in git_status_entries(repo):
        if is_state_path(path):
            continue
        paths.append(path)
        h.update(path.encode("utf-8", errors="replace"))
        h.update(status.encode("utf-8", errors="replace"))
        h.update(file_sha256(os.path.join(repo, path)).encode())
    return h.hexdigest(), paths


def new_loop_id() -> str:
    return secrets.token_hex(3)


def new_marker(loop_id: str, kind: str, round_no: int) -> str:
    return f"[review-loop:{loop_id}:{kind}:r{round_no}:{secrets.token_hex(2)}]"


def format_model_selection(sel: dict) -> str | None:
    """{"providerId","modelId","options":{"reasoningLevel"}} → provider/model[$level]。"""
    if not isinstance(sel, dict):
        return None
    p, m = sel.get("providerId"), sel.get("modelId")
    if not p or not m:
        return None
    s = f"{p}/{m}"
    opts = sel.get("options")
    level = opts.get("reasoningLevel") if isinstance(opts, dict) else sel.get("reasoningLevel")
    return f"{s}${level}" if level else s


def parse_model_spec(spec: str) -> dict:
    """"p/m$max" → {"providerId","modelId","reasoningLevel"}。"""
    if not spec or "/" not in spec:
        raise LoopError(f"--model 需要 provider/model[$level] 形式，收到：{spec!r}")
    base, _, level = spec.partition("$")
    provider, _, model = base.partition("/")
    if not provider or not model:
        raise LoopError(f"--model 需要 provider/model[$level] 形式，收到：{spec!r}")
    return {"providerId": provider, "modelId": model, "reasoningLevel": level or None}


def model_matches(actual: str | None, expected: str) -> bool:
    """expected 中给出的维度（provider/model/level）必须与 actual 一致；actual 缺失视为不符。"""
    if not actual:
        return False
    try:
        a = parse_model_spec(actual)
        e = parse_model_spec(expected)
    except LoopError:
        return False
    return all(a.get(k) == e[k] for k in ("providerId", "modelId", "reasoningLevel") if e.get(k))


def _load_json_dict(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def provider_display_name(provider_id: str | None, executor: str | None = None) -> str | None:
    """把 providerId 映射成可读名称：具名执行器直接映射；zcode 走本地配置查找。"""
    pid = (provider_id or "").strip()
    if not pid:
        return None
    if executor and executor != "zcode":
        return PROVIDER_NAME_MAP.get(pid) or EXECUTOR_LABELS.get(executor) or pid
    if pid in EXECUTOR_LABELS:
        return EXECUTOR_LABELS[pid]
    if pid in PROVIDER_NAME_MAP:
        return PROVIDER_NAME_MAP[pid]
    home = zcode_home()
    cfg = _load_json_dict(os.path.join(home, "v2", "provider_config.json")).get("config") or {}
    rules = ((cfg.get("providerConfigRules") or {}).get("providerRules")) or []
    if isinstance(rules, list):
        for r in rules:
            if isinstance(r, dict) and r.get("providerId") == pid and r.get("providerName"):
                return str(r["providerName"])
    desk = _load_json_dict(os.path.join(home, "v2", "config.json")).get("provider") or {}
    if isinstance(desk, dict):
        for key in (pid, f"builtin:{pid}"):
            ent = desk.get(key)
            if isinstance(ent, dict) and ent.get("name"):
                return str(ent["name"])
    builtin_paths = [
        os.environ.get("ZCODE_BUILTIN_CONFIG_FILE") or "",
        "/Applications/ZCode.app/Contents/Resources/config/provider/zcode-builtin.json",
    ]
    for bp in builtin_paths:
        if not bp:
            continue
        b = _load_json_dict(bp).get("config") or {}
        prules = b.get("providerConfigRules") or {}
        for r in prules.get("providerRules") or []:
            if isinstance(r, dict) and r.get("providerId") == pid and r.get("providerName"):
                return str(r["providerName"])
        for t in prules.get("templateRules") or []:
            if isinstance(t, dict) and t.get("templateId") == pid:
                names = t.get("templateNameMap") or {}
                nm = names.get("zh-CN") or names.get("en-US") or t.get("templateName")
                if nm:
                    return str(nm)
    return None


def format_model_info(
    raw: str | None,
    *,
    executor: str | None = None,
    source: str | None = None,
    verified: bool | None = None,
) -> dict:
    """provider/model[$level] → 结构化模型信息（汇报服务商/模型/强度用）；缺失字段为 None，不编造。

    source: actual / declared / provider_config.defaultModelSelection 等来源标记；verified 表示是否实测。
    """
    raw_s = (raw or "").strip() or None
    info = {
        "raw": raw_s,
        "providerId": None,
        "providerName": None,
        "modelId": None,
        "reasoningLevel": None,
        "display": None,
        "source": source,
        "verified": verified,
    }
    if not raw_s:
        info["display"] = "未知（尚未取得实际模型）"
        return info
    try:
        parsed = parse_model_spec(raw_s)
        info["providerId"] = parsed.get("providerId")
        info["modelId"] = parsed.get("modelId")
        info["reasoningLevel"] = parsed.get("reasoningLevel")
    except LoopError:
        info["modelId"] = raw_s
    if info["providerId"]:
        info["providerName"] = provider_display_name(info["providerId"], executor)
    if info["providerName"] and info["providerId"]:
        prov_txt = f"{info['providerName']}（{info['providerId']}）"
    else:
        prov_txt = info["providerName"] or info["providerId"] or "未知服务商"
    model_txt = info["modelId"] or "未知模型"
    level_txt = info["reasoningLevel"] or "未指定/未知"
    info["display"] = f"{prov_txt} / {model_txt} / 强度 {level_txt}"
    if source == "declared" and verified is False:
        info["display"] += "（执行方声明，未实测）"
    return info


# ---------------------------------------------------------------------------
# ZCode headless CLI helpers (bundled zcode.cjs / standalone zcode)
# ---------------------------------------------------------------------------

# 宿主会话变量：不清洗的话，派出去的 ZCode 子进程可能认为自己在宿主会话里而拒绝/误判
HOST_SESSION_VARS: tuple[str, ...] = (
    "ANTIGRAVITY_AGENT",
    "ANTIGRAVITY_CONVERSATION_ID",
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CODEX_THREAD_ID",
    "CODEX_CI",
    "CODEX_SANDBOX",
)
AUTH_ERROR_RE = re.compile(
    r"login|sign.?in|登录|authenticat|unauthori[sz]ed|api.?key|not logged in",
    re.I,
)
SESSION_ID_RE = re.compile(r"^sess_[A-Za-z0-9-]+$")
# ZCode CLI 启动时可能被 ~/.zcode 下的文件锁目录卡住（桌面端在跑/刷新残留）：
#   Timed out after 8007ms waiting for the ZCode file lock: .../marketplace.json.lock
LOCK_TIMEOUT_RE = re.compile(
    r"Timed out\b[^\n]{0,200}lock|Timed out acquiring[^\n]{0,200}lock"
    r"|zcode-builtin-refresh\.json\.lock|marketplace\.json\.lock",
    re.I,
)
# 运行中错误分类（D6）：quota 只认强短语/结构化 error；429 必须带限流语境
QUOTA_ERROR_RE = re.compile(
    r"insufficient[_ ]?(user[_ ])?quota|insufficient[_ ]?balance|预扣费额度|剩余额度|余额不足|欠费"
    r"|exceeded your current quota|payment[_ ]?required",
    re.I,
)
RATE_LIMIT_RE = re.compile(
    r"rate[_ -]?limit|too many requests|请求过于频繁|限流"
    r"|(?:http|status|code)[^\n]{0,12}\b429\b|\b429\s+too\s+many",
    re.I,
)
RUNTIME_AUTH_RE = re.compile(r"invalid[_ ]?api[_ ]?key|unauthori[sz]ed|\b401\b|not logged in", re.I)


def classify_runtime_error(text: str) -> str | None:
    """运行中/退出后错误分类；优先级 quota_exceeded > login_required > rate_limited。"""
    t = text or ""
    if QUOTA_ERROR_RE.search(t):
        return "quota_exceeded"
    if RUNTIME_AUTH_RE.search(t):
        return "login_required"
    if RATE_LIMIT_RE.search(t):
        return "rate_limited"
    return None

def global_lock_path() -> str:
    """跨仓库全局排队锁文件路径；ZCODE_LOOP_GLOBAL_LOCK 可覆盖（测试/隔离用）。"""
    override = os.environ.get(GLOBAL_LOCK_ENV)
    if override:
        return os.path.abspath(os.path.expanduser(override))
    return os.path.join(os.path.expanduser("~"), ".zcode-review-loop", "global.lock")


def prepare_cli_prompt(prompt: str, max_bytes: int | None = None) -> tuple[str, str | None, dict]:
    """命令行 prompt 长度保护（D10）：超过上限时写入临时文件，只把文件路径指针传给 CLI。

    返回 (arg_text, temp_path, meta)；meta = {mode: "inline"|"file", bytes, maxBytes[, path]}。
    上限取 max_bytes → 环境变量 ZCODE_LOOP_MAX_PROMPT_BYTES → MAX_CLI_PROMPT_BYTES；<=0 关闭保护。
    """
    if max_bytes is None:
        env = os.environ.get("ZCODE_LOOP_MAX_PROMPT_BYTES")
        try:
            limit = int(env) if env not in (None, "") else MAX_CLI_PROMPT_BYTES
        except ValueError:
            limit = MAX_CLI_PROMPT_BYTES
    else:
        limit = int(max_bytes)
    raw = prompt or ""
    size = len(raw.encode("utf-8"))
    meta: dict = {"mode": "inline", "bytes": size, "maxBytes": limit}
    if limit <= 0 or size <= limit:
        return raw, None, meta
    fd, path = tempfile.mkstemp(prefix="zcode-loop-prompt-", suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(raw)
    meta.update({"mode": "file", "path": path})
    arg = (
        f"完整任务内容较长（{size} 字节，超过命令行上限 {limit} 字节），已写入文件 {path}。"
        "请先完整读取该文件，并严格按其中的全部要求执行；不要修改或删除该文件。"
    )
    return arg, path, meta


def failure_cooldown_sec(state: dict) -> float:
    """失败冷却时长（秒）：环境变量 ZCODE_LOOP_FAILURE_COOLDOWN_SEC → state.limits.failureCooldownSec → 300s。"""
    env = os.environ.get("ZCODE_LOOP_FAILURE_COOLDOWN_SEC")
    if env not in (None, ""):
        try:
            return max(0.0, float(env))
        except ValueError:
            pass
    limits = (state or {}).get("limits") or {}
    try:
        return max(0.0, float(limits.get("failureCooldownSec", DEFAULT_FAILURE_COOLDOWN_SEC)))
    except (TypeError, ValueError):
        return DEFAULT_FAILURE_COOLDOWN_SEC


def active_failure_cooldown(state: dict, now: int | None = None) -> dict | None:
    """仍在生效的失败冷却记录（附 remainingSec）；没有或已过期返回 None。"""
    fc = (state or {}).get("failureCooldown")
    if not isinstance(fc, dict):
        return None
    try:
        until = int(fc.get("untilMs") or 0)
    except (TypeError, ValueError):
        return None
    cur = int(now if now is not None else now_ms())
    if until <= cur:
        return None
    return {**fc, "remainingSec": round((until - cur) / 1000.0, 1)}

def extract_json_object(text: str) -> dict:
    """解析 stdout 里的顶层 JSON 对象，容忍前后噪声。

    优先返回含 response/sessionId 键的对象（真实 --json 输出是 pretty-print 嵌套对象，
    从尾部反向扫会误取最内层如 projection）；找不到时退回扫到的第一个 dict。
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return {}
    decoder = json.JSONDecoder()
    fallback: dict | None = None
    pos = 0
    n = len(cleaned)
    while pos < n:
        idx = cleaned.find("{", pos)
        if idx == -1:
            break
        try:
            obj, end = decoder.raw_decode(cleaned, idx)
        except ValueError:
            pos = idx + 1
            continue
        if isinstance(obj, dict):
            if "response" in obj or "sessionId" in obj:
                return obj
            if fallback is None:
                fallback = obj
            pos = max(end, idx + 1)
        else:
            pos = idx + 1
    return fallback or {}

def truncate_text(text: str, max_len: int = 2000) -> str:
    if text is None:
        return ""
    return text if len(text) <= max_len else text[:max_len] + "\n…(truncated)"


# ---------------------------------------------------------------------------
# 回合运行期产物：run.pid / stop.requested / 增量扫描器 / 残留检查
# ---------------------------------------------------------------------------

def _atomic_write_json(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def pid_alive(pid: int) -> bool:
    if not pid or int(pid) <= 0:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def pgid_alive(pgid: int) -> bool:
    if not pgid or int(pgid) <= 0:
        return False
    try:
        os.killpg(int(pgid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def pid_file_path(repo: str) -> str:
    return os.path.join(state_dir(repo), "run.pid")


def read_pid_file(repo: str) -> dict | None:
    """读 <state>/run.pid；缺失/坏 JSON 返回 None。"""
    try:
        with open(pid_file_path(repo), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def write_pid_file(repo: str, data: dict) -> None:
    _atomic_write_json(pid_file_path(repo), data)


def update_pid_file(repo: str, **fields) -> None:
    """读-改-写 run.pid（endedAt/endResult）；文件不存在时是 no-op。"""
    data = read_pid_file(repo)
    if data is None:
        return
    data.update(fields)
    _atomic_write_json(pid_file_path(repo), data)


def stop_flag_path(repo: str) -> str:
    return os.path.join(state_dir(repo), "stop.requested")


def write_stop_flag(repo: str) -> None:
    _atomic_write_json(stop_flag_path(repo), {"requestedAtMs": now_ms(), "requestedAt": iso_now()})


def stop_requested(repo: str) -> bool:
    return os.path.exists(stop_flag_path(repo))


def clear_stop_flag(repo: str) -> None:
    try:
        os.remove(stop_flag_path(repo))
    except OSError:
        pass


def runtime_residue(repo: str) -> dict:
    """run-round 残留检查：run.pid 内容、进程是否仍活、presence 活 pid。"""
    pidf = read_pid_file(repo)
    alive = False
    if pidf and pidf.get("endedAt") is None:
        alive = (
            pid_alive(int(pidf.get("pythonPid") or 0))
            or pid_alive(int(pidf.get("childPid") or 0))
            or pgid_alive(int(pidf.get("childPgid") or 0))
        )
    pres: list[dict] = []
    try:
        state = load_state(repo)
        sid = (state.get("session") or {}).get("id")
        if sid:
            from adapters import get_adapter  # lazy: avoid import cycle
            adapter = get_adapter(state.get("executor") or "zcode")
            pres = [p for p in adapter.presence_pids(sid) if p.get("alive")]
    except Exception:
        pass
    return {"runPid": pidf, "runPidAlive": alive, "presencePidsAlive": pres}


def diff_snapshots(before: dict, after: dict) -> dict:
    """两个 workspace 快照（path → {status, sha256}）的差异：added/modified/removed。"""
    return {
        "added": sorted(p for p in after if p not in before),
        "modified": sorted(
            p for p in after if p in before and after[p].get("sha256") != before[p].get("sha256")
        ),
        "removed": sorted(p for p in before if p not in after),
    }


def git_tracked_files(repo: str, paths: list[str]) -> set[str]:
    """paths 中被 git 跟踪的子集（用于把「本轮才变脏的已跟踪文件」从 added 归位到 modified）。"""
    if not paths:
        return set()
    proc = git(repo, "ls-files", "--", *paths, check=False)
    if proc.returncode != 0:
        return set()
    return {ln for ln in proc.stdout.splitlines() if ln}

class StderrTail:
    """按 offset 增量读 err 日志；按 \\n 切行，尾部不完整行保留；bytes 累计。"""

    def __init__(self, path: str):
        self.path = path
        self.offset = 0
        self.bytes = 0
        self.errors_by_type: dict[str, int] = {}
        self.last_error: str | None = None
        self._buf = b""

    def note(self, kind: str | None, line: str) -> None:
        if kind:
            self.errors_by_type[kind] = self.errors_by_type.get(kind, 0) + 1
            self.last_error = line

    def poll(self) -> list[str]:
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return []
        if size < self.offset:
            self.offset = 0
            self._buf = b""
        if size == self.offset:
            return []
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                data = f.read(min(size - self.offset, 1 << 20))
        except OSError:
            return []
        if not data:
            return []
        self.offset += len(data)
        self.bytes += len(data)
        self._buf += data
        lines = self._buf.split(b"\n")
        self._buf = lines.pop()  # 尾部不完整行保留
        out = []
        for raw in lines:
            s = raw.decode("utf-8", errors="replace").strip()
            if s:
                out.append(s)
        return out

    def summary(self) -> dict:
        return {"bytes": self.bytes, "errorsByType": dict(self.errors_by_type), "lastError": self.last_error}
