#!/usr/bin/python3 -I
"""Claude development guard. Read subscription windows without a model turn."""
import argparse
import ctypes
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import time

WINDOWS = {"five_hour": 5 * 3600, "seven_day": 7 * 86400}
TTL = 300
RETRY = 60
ACTIVITY_GRACE = 30 * 60
LIMIT_MB = 352
WIN = os.name == "nt"
SESSION = re.compile(r"[a-fA-F0-9-]{36}")
PROVIDERS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
             "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK",
             "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")


def live_process(pid, start):
    """Reject stale registrations, including recycled process IDs."""
    if type(pid) is not int or not 0 < pid < 2**31 or not start:
        return False
    if WIN:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = ctypes.c_void_p(kernel.OpenProcess(0x1000, False, pid))
        if not handle:
            return False
        try:
            times = [ctypes.c_ulonglong() for _ in range(4)]
            code = ctypes.c_ulong()
            return bool(kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times))
                        and str(times[0].value) == str(start)
                        and kernel.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value == 259)
        finally:
            kernel.CloseHandle(handle)
    task = Path("/proc") / str(pid)
    try:
        fields = (task / "stat").read_text().rsplit(")", 1)[1].split()
        return task.stat().st_uid == os.getuid() and fields[0] != "Z" and fields[19] == str(start)
    except (OSError, IndexError):
        return False


def recent_message(path, now):
    """Inspect only recent transcript tails. Never copy or print message data."""
    if path.is_symlink() or path.stat().st_mtime < now - ACTIVITY_GRACE:
        return False
    with path.open("rb") as stream:
        start = max(0, stream.seek(0, os.SEEK_END) - 131072)
        stream.seek(start)
        lines = stream.read(131072).splitlines()
    for line in reversed(lines[1 if start else 0:]):
        try:
            event = json.loads(line)
            if event.get("type") not in ("assistant", "user") or event.get("isApiErrorMessage"):
                continue
            when = dt.datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00"))
            if when.tzinfo and 0 <= now - when.timestamp() < ACTIVITY_GRACE:
                return True
        except (ValueError, AttributeError, KeyError, TypeError, OverflowError, OSError):
            continue
    return False


def session_key(sid):
    return hashlib.sha256(sid.encode()).hexdigest()[:10]


def worker_states(home):
    """Find the registered shell hook without executing settings or hook commands."""
    try:
        data = json.loads((home / ".claude/settings.json").read_text(encoding="utf-8-sig"))
        for rule in data.get("hooks", {}).get("PreToolUse", []):
            if not isinstance(rule, dict):
                continue
            for hook in rule.get("hooks", []):
                if not isinstance(hook, dict):
                    continue
                try:
                    command = hook.get("command")
                    if not isinstance(command, str) or "local_slots.py" not in command:
                        continue
                    args = shlex.split(command)
                except (TypeError, ValueError):
                    continue
                if len(args) != 6 or args[1:4] != ["-I", "-B", "-S"] or args[-1] != "hook":
                    continue
                script = Path(args[-2])
                if script.name != "local_slots.py" or not script.is_absolute() or str(script).startswith("\\\\"):
                    continue
                if script.is_file() and not script.is_symlink():
                    # A registered worker may have moved its state to a different drive.
                    yield (script.parent / "state").resolve()
    except (OSError, AttributeError, ValueError, TypeError, RuntimeError):
        return


def shell_pending(home, wanted):
    result = set()
    for state in worker_states(home):
        slots = state / "slots"
        if slots.is_symlink():
            continue
        for path in slots.glob("*"):
            if not re.fullmatch(r"[a-f0-9]{32}\.(?:wait|live)", path.name):
                continue
            try:
                if path.is_symlink() or not path.is_file() or path.stat().st_size > 512:
                    continue
                ticket = json.loads(path.read_bytes())
                sid = wanted.get(ticket.get("sourceSession"))
                if not sid or not live_process(ticket["pid"], ticket["birth"]):
                    continue
                if path.suffix == ".live" or live_process(ticket["waiter"], ticket["started"]):
                    result.add(sid)
            except (OSError, AttributeError, ValueError, KeyError, TypeError):
                continue
    return result


def relay_pending(home, sid, now):
    # Match subscriptions, including followed jobs, to their original commit.
    digest = hashlib.sha256(sid.encode()).hexdigest()
    for root in (home / ".local/state").glob("*-checks"):
        folder = root / "notifications" / digest
        try:
            if folder.resolve() != folder:
                continue
        except (OSError, RuntimeError):
            continue
        for bucket in ("records", "batch"):
            directory = folder / bucket
            if directory.is_symlink():
                continue
            for item in directory.glob("*"):
                if not re.fullmatch("[a-f0-9]{16}", item.name):
                    continue
                try:
                    path = root / (item.name + ".json")
                    if item.is_symlink() or path.is_symlink() or item.stat().st_size > 128 or path.stat().st_size > 65536:
                        continue
                    if not item.is_file() or not path.is_file():
                        continue
                    commit, _, mode = item.read_text().partition("\n")
                    if mode not in ("", "wake"):
                        continue
                    job = json.loads(path.read_bytes())
                    if not re.fullmatch("[a-f0-9]{40}", commit) or job["id"] != item.name or job["commit"] != commit:
                        continue
                    if job["status"] == "queued" or (job["status"] == "running" and job.get("expires", 0) > now):
                        return True
                except (OSError, AttributeError, TypeError, ValueError, KeyError):
                    continue
    return False


def activity(home, now):
    """One share per live interactive parent, including its agents."""
    root = home / ".claude"
    current = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    active = {current: "caller"} if SESSION.fullmatch(current) else {}
    quiet = set()
    for path in (root / "sessions").glob("*.json"):
        try:
            if path.is_symlink():
                continue
            session = json.loads(path.read_bytes())
            sid = session["sessionId"]
            if (not SESSION.fullmatch(sid) or sid in active or session.get("kind") != "interactive"
                    or session.get("entrypoint") not in ("claude-vscode", "cli")
                    or not live_process(session["pid"], session.get("procStart"))):
                continue
            # A stalled live process can stop updating its registry for a whole turn.
            # Only PID + process birth time establish liveness. Keep a grace period
            # for idle markers that can lag behind queued work under pressure.
            if session.get("status") == "busy":
                active[sid] = "busy"
                continue
            quiet.add(sid)
            for main in (root / "projects").glob("*/" + sid + ".jsonl"):
                if main.is_symlink() or main.parent.is_symlink():
                    continue
                agents = main.with_suffix("") / "subagents"
                if recent_message(main, now) or (not agents.is_symlink() and any(
                        recent_message(p, now) for p in agents.glob("*.jsonl"))):
                    active[sid] = "recent"
                    break
        except (OSError, ValueError, IndexError, AttributeError, KeyError, TypeError, OverflowError):
            continue
    # A passive watcher can run indefinitely. Only outstanding checks
    # extend an idle parent's share beyond the message grace period.
    quiet.difference_update(active)
    if quiet:
        if WIN:
            waiting = shell_pending(home, {session_key(sid): sid for sid in quiet})
        else:
            waiting = {sid for sid in quiet if relay_pending(home, sid, now)}
        for sid in waiting:
            active[sid] = "worker"
    return active


def active_sessions(home, now):
    return len(activity(home, now))


def extension_cli(home):
    base = home / (".vscode/extensions" if WIN else ".vscode-server/extensions")
    for item in json.loads((base / "extensions.json").read_text()):
        if item.get("identifier", {}).get("id", "").lower() != "anthropic.claude-code":
            continue
        folder = item.get("relativeLocation", "")
        if re.fullmatch(r"anthropic\.claude-code-\d+\.\d+\.\d+[-.\w]*", folder):
            binary = base / folder / "resources/native-binary" / ("claude.exe" if WIN else "claude")
            if binary.is_file() and os.access(binary, os.X_OK) and binary.resolve().is_relative_to(base.resolve()):
                return binary
    raise ValueError("Missing extension")


def enough_memory():
    if WIN:
        # MEMORYSTATUSEX, including the two initial DWORDs.
        memory = (ctypes.c_ulonglong * 8)()
        memory[0] = ctypes.sizeof(memory)
        return bool(ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memory))
                    and memory[2] >= 768 * 2**20)
    mem = Path("/proc/meminfo").read_text().split("MemAvailable:")[1]
    if int(mem.split()[0]) < 768 * 1024:
        return False
    # The short-lived probe has its own scope under the same user slice.
    parent = Path("/sys/fs/cgroup/user.slice") / f"user-{os.getuid()}.slice"
    limit = (parent / "memory.max").read_text().strip()
    return limit == "max" or int(limit) - int((parent / "memory.current").read_text()) >= LIMIT_MB * 2**20


def query(home, directory):
    if not enough_memory():
        return {}
    # Match the extension's experimental /usage control request. Never send a
    # user message, start a conversation, or execute project hooks or tools.
    request = {"type": "control_request", "request_id": "limits",
               "request": {"subtype": "get_usage", "skip_behaviors": True}}
    cmd = [str(extension_cli(home)), "-p",
           "--output-format", "stream-json", "--input-format", "stream-json", "--verbose",
           "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--tools", "",
           "--no-session-persistence", "--setting-sources", "", "--disable-slash-commands"]
    if WIN:
        names = ("SYSTEMROOT", "WINDIR", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "HOMEDRIVE",
                 "HOMEPATH", "TEMP", "TMP", "COMSPEC", "PATH", "PATHEXT", "USERNAME",
                 "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432")
    else:
        cmd = ["/usr/bin/systemd-run", "--user", "--quiet", "--scope", "--collect",
               "--expand-environment=no", "-p", f"MemoryMax={LIMIT_MB}M", "-p", "CPUQuota=50%",
               "--", "/usr/bin/timeout", "-k", "2s", "15s", *cmd]
        names = ("USER", "LANG", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
    env = {k: os.environ[k] for k in names if k in os.environ}
    if not WIN:
        env.update(HOME=str(home), PATH="/usr/bin:/bin")
    env["CLAUDE_USAGE_PROBE"] = "1"
    result = subprocess.run(cmd, input=json.dumps(request) + "\n", text=True, cwd=directory,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=22, env=env,
                            creationflags=subprocess.CREATE_NO_WINDOW if WIN else 0)
    if result.returncode == 0:
        for line in result.stdout.splitlines():
            msg = json.loads(line)
            reply = msg.get("response", {})
            if (msg.get("type") == "control_response" and reply.get("request_id") == "limits"
                    and reply.get("subtype") == "success"):
                body = reply["response"]
                if body.get("rate_limits_available") is True:
                    return body.get("rate_limits") or {}
    return {}


def windows(limits, now):
    """Whitelist only valid percentages and future, timezone-aware resets."""
    out = {}
    for key, duration in WINDOWS.items():
        try:
            value = limits[key]["utilization"]
            if type(value) not in (float, int) or not 0 <= value <= 100:
                continue
            if limits[key]["resets_at"] is None and value == 0:
                out[key] = {"utilization": 0, "resets_at": None}
                continue
            reset = dt.datetime.fromisoformat(limits[key]["resets_at"].replace("Z", "+00:00"))
            if reset.tzinfo and now < reset.timestamp() <= now + duration + 300:
                out[key] = {"utilization": value, "resets_at": reset.astimezone(dt.timezone.utc).isoformat()}
        except (KeyError, AttributeError, TypeError, ValueError, OverflowError, OSError):
            continue
    return out


def stamp(home):
    # Invalidate the cache on login changes. Never open or parse credentials.
    try:
        return (home / ".claude/.credentials.json").stat().st_mtime_ns
    except FileNotFoundError:
        return None


def lock_cache(lock):
    if WIN:
        import msvcrt
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def snapshot(home, cached_only):
    directory = home / (".claude/shared/usage/cache" if WIN else ".cache/claude-vscode-usage")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.resolve() != directory or (not WIN and directory.stat().st_mode & 0o077):
        return {}, None
    path = directory / "limits.json"
    with (directory / "lock").open("ab") as lock:
        deadline = time.monotonic() + 8
        while True:
            try:
                lock_cache(lock)
                break
            except (BlockingIOError, PermissionError):
                if cached_only or time.monotonic() >= deadline:
                    return {}, None
                time.sleep(0.2)
        now = int(time.time())
        login = stamp(home)
        try:
            cache = json.loads(path.read_text())
            fetched = cache["at"]
            valid = windows(cache["limits"], now)
            if (cache["login"] == login and type(fetched) is int
                    and 0 <= now - fetched < (TTL if valid else RETRY)
                    and len(valid) == len(cache["limits"])):
                return valid, fetched
        except (OSError, ValueError, KeyError, TypeError):
            pass
        if cached_only:
            return {}, None
        try:
            limits = windows(query(home, directory), time.time())
        except (OSError, subprocess.SubprocessError, ValueError, AttributeError, KeyError, IndexError, TypeError):
            limits = {}
        if login != stamp(home):
            return {}, None
        now = int(time.time())
        with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as tmp:
            json.dump({"at": now, "login": login, "limits": limits}, tmp)
        os.replace(tmp.name, path)
        return limits, now


def report(limits, fetched, now, active=1, separate=False):
    parts = []
    level = 0 if len(limits) == 2 else 1
    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        if key not in limits:
            parts.append(label + " unknown")
            continue
        left = 100 - limits[key]["utilization"]
        share = left / max(1, active)
        reset_at = limits[key]["resets_at"]
        reset = dt.datetime.fromisoformat(reset_at) if reset_at else None
        time_left = (reset.timestamp() - now) / WINDOWS[key] if reset else 1
        if share <= 5:
            level = 2
        elif share <= 20 or left < 65 * time_left:
            level = max(level, 1)
        per = f", {math.floor(share * 10) / 10:g}% each" if active > 1 else ""
        until = f"{reset:%b %d %H:%M} UTC" if reset else "reset pending"
        parts.append(f"{label} {left:g}% left{per}, {until}")
    if not limits:
        return "Claude plan 5h and 7d unknown. Work conservatively. Do not poll."
    age = f"{max(0, int(now - fetched))}s old"
    balances = " | ".join(parts)
    if separate:
        return f"Saved Claude.ai login only (separate from configured provider) | {balances} | {age}"
    pace = ("normal", "conserve", "checkpoint")[level] if active else "no active sessions"
    return f"Claude plan | {balances} | {active} active here | {pace} | {age}"


def other_provider(home):
    settings = home / ".claude/settings.json"
    data = json.loads(settings.read_text(encoding="utf-8-sig")) if settings.exists() else {}
    return bool(data.get("apiKeyHelper") or any(os.environ.get(k) or data.get("env", {}).get(k)
                                               for k in PROVIDERS))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--activity", action="store_true", help="Show local session shares and reasons offline")
    mode.add_argument("--cached", action="store_true", help="SessionStart hint only, no network request")
    mode.add_argument("--subscription", action="store_true", help="Show the separate saved Claude.ai login")
    mode.add_argument("--disable-pacing", action="store_true", help="Disable usage reads and pacing for this login")
    mode.add_argument("--enable-pacing", action="store_true", help="Restore usage reads and pacing")
    args = parser.parse_args()
    if os.environ.get("CLAUDE_USAGE_PROBE"):
        return
    home = Path.home()
    if Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude") != home / ".claude":
        print("Claude plan unknown for a custom login directory.")
        return
    disabled = home / ".claude/shared/usage/pacing-disabled"
    if args.disable_pacing:
        disabled.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        disabled.touch(mode=0o600, exist_ok=True)
    if args.enable_pacing:
        disabled.unlink(missing_ok=True)
        print("Claude usage pacing enabled.")
        return
    if disabled.exists():
        print("Claude usage pacing disabled. Skip plan checks and pacing instructions.")
        return
    if args.activity:
        counted = activity(home, time.time())
        print(f"{len(counted)} active here")
        for sid, reason in sorted(counted.items()):
            print(session_key(sid), reason)
        return
    try:
        separate = other_provider(home)
        if separate and not args.subscription:
            print("Configured provider 5h and 7d unknown. Use --subscription only for the separate saved Claude.ai login.")
            return
        limits, fetched = snapshot(home, args.cached)
        now = time.time()
        count = active_sessions(home, now) if limits and not separate else 0
    except (OSError, ValueError, TypeError, AttributeError):
        print("Claude plan 5h and 7d unknown. Work conservatively. Do not poll.")
        return
    if args.cached and fetched is None:
        print("Check both shared Claude plan limits with claude-usage before substantial work.")
    else:
        print(report(limits, fetched, now, count, separate))


if __name__ == "__main__":
    main()
