"""Offline tests for the Remote SSH usage helper. No real Claude invocation."""
import base64
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from guard import blocked

ROOT = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("usage", ROOT / "claude-usage.py")
usage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(usage)
NOW = 1800000000


def window(used, seconds):
    reset = usage.dt.datetime.fromtimestamp(NOW + seconds, usage.dt.timezone.utc)
    return {"utilization": used, "resets_at": reset.isoformat(), "unrelated": "private"}


def limits(short=12, week=34):
    return {"five_hour": window(short, 14400), "seven_day": window(week, 345600)}


class Usage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()

    def test_remaining_utc_and_pace(self):
        def line(a, b):
            return usage.report(usage.windows(limits(a, b), NOW), NOW, NOW)
        self.assertIn("5h 88% left", line(12, 34))
        self.assertIn("7d 66% left", line(12, 34))
        self.assertIn("UTC | 1 active here | normal", line(12, 34))
        for pair in [(80, 0), (0, 80), (50, 1), (0, 70)]:
            self.assertIn("conserve", line(*pair))
        for pair in [(95, 0), (1, 95), (100, 100)]:
            self.assertIn("checkpoint", line(*pair))
        self.assertIn("5h 0% left", line(100, 0))

    def test_shares_on_either_window_and_separate_provider(self):
        for a, b in [(60, 0), (0, 60)]:
            valid = usage.windows(limits(a, b), NOW)
            line = usage.report(valid, NOW, NOW, 2)
            self.assertIn("40% left, 20% each", line)
            self.assertIn("2 active here | conserve", line)
            self.assertIn("checkpoint", usage.report(valid, NOW, NOW, 8))
            self.assertNotIn("each", usage.report(valid, NOW, NOW, 0))
            self.assertNotIn("checkpoint", usage.report(valid, NOW, NOW, 8, separate=True))
        inactive = usage.windows({"five_hour": {"utilization": 0, "resets_at": None}}, NOW)
        self.assertIn("100% left, reset pending", usage.report(inactive, NOW, NOW))
        self.assertFalse(usage.windows({"five_hour": {"utilization": 2, "resets_at": None}}, NOW))

    def test_gateway_is_separate(self):
        folder = self.home / ".claude"
        folder.mkdir()
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(usage.other_provider(self.home))
            (folder / "settings.json").write_text('{"env":{"ANTHROPIC_BASE_URL":"custom"}}')
            self.assertTrue(usage.other_provider(self.home))
            with patch.object(Path, "home", return_value=self.home), patch.object(usage, "snapshot") as call, \
                    patch("sys.argv", ["claude-usage"]), patch("builtins.print") as output:
                usage.main()
                call.assert_not_called()
                self.assertIn("separate", output.call_args.args[0])

    def test_live_handle_matches_start_time(self):
        if usage.WIN:
            stamp = usage.ctypes.c_ulonglong()
            more = [usage.ctypes.c_ulonglong() for _ in range(3)]
            kernel = usage.ctypes.windll.kernel32
            self.assertTrue(kernel.GetProcessTimes(usage.ctypes.c_void_p(-1),
                            *(usage.ctypes.byref(t) for t in [stamp, *more])))
            start = stamp.value
        elif Path("/proc/self/stat").is_file():
            start = Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]
        else:
            self.skipTest("Only Linux and Windows session registries supported")
        self.assertTrue(usage.live_process(os.getpid(), start))
        self.assertFalse(usage.live_process(os.getpid(), 1))
        self.assertFalse(usage.live_process(2147483647, 1))

    def test_active_roots_and_agent_activity(self):
        root = self.home / ".claude"
        records = root / "sessions"
        records.mkdir(parents=True)
        project = root / "projects/example"
        project.mkdir(parents=True)
        def register(n, status="busy", pid=1, updated=NOW):
            sid = str(n) * 36
            data = dict(sessionId=sid, pid=pid, procStart="123", status=status, updatedAt=updated*1000,
                        kind="interactive", entrypoint="claude-vscode")
            (records / f"{n}-{pid}.json").write_text(json.dumps(data))
            return project / (sid + ".jsonl")
        def message(path, seconds, error=False):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(dict(type="assistant", isApiErrorMessage=error,
                                            timestamp=window(1, -seconds)["resets_at"])))
            os.utime(path, (NOW, NOW))
        register(1)
        register(1, pid=2)
        register(2, pid=9)
        register(3, updated=NOW-3600)
        message(register(4, "idle"), 15)
        message(register(5, "idle"), 1500)
        message(register(6, "idle"), 12, True)
        parent = register(7, "idle")
        message(parent, 2000)
        message(register(9, "idle"), 1800)
        for name in ("a", "b"):
            message(parent.with_suffix("") / "subagents" / (name + ".jsonl"), 60)
        with patch.object(usage, "live_process", side_effect=lambda p, s: p != 9), \
                patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "1"*36}):
            self.assertEqual(usage.active_sessions(self.home, NOW), 5)
            os.environ["CLAUDE_CODE_SESSION_ID"] = "8"*36
            self.assertEqual(usage.active_sessions(self.home, NOW), 6)
            os.environ["CLAUDE_CODE_SESSION_ID"] = ""
            self.assertEqual(usage.active_sessions(self.home, NOW+1900), 2)

    def quiet_session(self, pid=101, start=100):
        root = self.home / ".claude/sessions"
        root.mkdir(parents=True, exist_ok=True)
        sid = f"{pid:036x}"
        (root / f"{pid}.json").write_text(json.dumps(dict(
            sessionId=sid, pid=pid, procStart=start, status="idle", updatedAt=(NOW-7200)*1000,
            kind="interactive", entrypoint="claude-vscode")))
        return sid

    @patch.dict(os.environ, {}, clear=True)
    @patch.object(usage, "WIN", True)
    @patch.object(usage, "live_process", new=lambda pid, start: start == 100)
    def test_windows_running_and_waiting_tickets_keep_one_share(self):
        sid = self.quiet_session()
        self.quiet_session(102)
        script = self.home / "worker folder/local_slots.py"
        slots = script.parent / "state/slots"
        slots.mkdir(parents=True)
        script.touch()
        hook = {"command": f'python -I -B -S "{script.as_posix()}" hook'}
        settings = {"hooks": {"PreToolUse": [{"hooks": [{"command": None}, hook]}]}}
        (self.home / ".claude/settings.json").write_text(json.dumps(settings))
        ticket = dict(sourceSession=usage.session_key(sid), pid=7, birth=100, waiter=8, started=100)
        waiting = slots / ("a"*32 + ".wait")
        running = slots / ("b"*32 + ".live")
        waiting.write_text(json.dumps(ticket))
        self.assertEqual(usage.activity(self.home, NOW), {sid: "worker"})
        running.write_text(json.dumps(ticket))
        self.assertEqual(usage.active_sessions(self.home, NOW), 1)
        waiting.write_text(json.dumps(dict(ticket, started=99)))
        self.assertEqual(usage.activity(self.home, NOW), {sid: "worker"})
        running.write_text(json.dumps(dict(ticket, birth=99)))
        self.assertFalse(usage.activity(self.home, NOW))
        running.write_text(json.dumps(ticket))
        self.quiet_session(start=99)
        self.assertFalse(usage.activity(self.home, NOW))

    @patch.dict(os.environ, {}, clear=True)
    @patch.object(usage, "WIN", False)
    @patch.object(usage, "live_process", new=lambda pid, start: True)
    def test_vps_counts_only_current_subscriptions(self):
        sid = self.quiet_session()
        self.quiet_session(102)
        root = self.home / ".local/state/claude-checks"
        folder = root / "notifications" / usage.hashlib.sha256(sid.encode()).hexdigest()
        jid, commit = "1"*16, "a"*40
        for bucket in ("batch", "records"):
            (folder / bucket).mkdir(parents=True)
            (folder / bucket / jid).write_text(commit + "\nwake")
        path = root / (jid + ".json")
        for status, expires, expected in [("queued", 0, 1), ("running", NOW+5, 1),
                                           ("running", NOW, 0), ("passed", 0, 0), ("failed", 0, 0)]:
            path.write_text(json.dumps(dict(id=jid, commit=commit, status=status, expires=expires)))
            self.assertEqual(usage.active_sessions(self.home, NOW), expected)
        path.write_text(json.dumps(dict(id=jid, commit="b"*40, status="queued")))
        self.assertFalse(usage.activity(self.home, NOW))
        path.write_text("{")
        self.assertFalse(usage.activity(self.home, NOW))

    @patch.dict(os.environ, {}, clear=True)
    @patch.object(usage, "live_process", new=lambda pid, start: start == 100)
    def test_idle_watcher_grace_and_resumed_work(self):
        sid = self.quiet_session()
        path = self.home / ".claude/projects/example" / (sid + ".jsonl")
        path.parent.mkdir(parents=True)
        def event(kind, when):
            with path.open("a") as stream:
                stream.write(json.dumps(dict(type=kind, timestamp=window(1, when)["resets_at"])) + "\n")
            os.utime(path, (NOW + when, NOW + when))

        event("assistant", -1800)
        self.assertEqual(usage.activity(self.home, NOW-1), {sid: "recent"})
        # Monitor progress can touch the transcript without a conversation turn.
        event("progress", 0)
        self.assertEqual(usage.activity(self.home, NOW), {})
        event("assistant", 1)
        self.assertEqual(usage.activity(self.home, NOW+1), {sid: "recent"})
        self.assertEqual(usage.activity(self.home, NOW+1801), {})
        record = self.home / ".claude/sessions/101.json"
        data = json.loads(record.read_bytes())
        record.write_text(json.dumps(dict(data, status="busy")))
        self.assertEqual(usage.activity(self.home, NOW+1801), {sid: "busy"})

    @patch.dict(os.environ, {}, clear=True)
    @patch.object(usage, "live_process", new=lambda pid, start: start == 100)
    def test_activity_report_is_offline_and_omits_idle_sessions(self):
        self.quiet_session()
        sid = self.quiet_session(102)
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": sid}), \
                patch.object(Path, "home", return_value=self.home), patch.object(usage, "snapshot") as query, \
                patch("sys.argv", ["claude-usage", "--activity"]), patch("builtins.print") as output:
            usage.main()
            output.assert_any_call("1 active here")
            output.assert_any_call(usage.session_key(sid), "caller")
            query.assert_not_called()

    def test_pacing_switch_precedes_any_query(self):
        with patch.object(Path, "home", return_value=self.home), patch.dict(os.environ, {}, clear=True), \
                patch.object(usage, "snapshot", return_value=({}, None)) as snapshot, \
                patch.object(usage, "active_sessions") as sessions, patch("builtins.print") as output:
            def invoke(*args):
                with patch("sys.argv", ["claude-usage", *args]):
                    usage.main()
            invoke("--cached")
            snapshot.assert_called_once_with(self.home, True)
            snapshot.reset_mock()
            for args in [("--disable-pacing",), ("--disable-pacing",), (), ("--cached",), ("--subscription",)]:
                invoke(*args)
                self.assertIn("disabled", output.call_args.args[0])
            invoke("--enable-pacing")
            invoke("--enable-pacing")
            snapshot.assert_not_called()
            sessions.assert_not_called()
            invoke()
            snapshot.assert_called_once_with(self.home, False)

    def test_missing_malformed_and_expired(self):
        for bad in [None, True, -1, 101, "25", float("nan"), float("inf")]:
            valid = usage.windows(limits(bad, 15), NOW)
            self.assertEqual(set(valid), {"seven_day"})
            self.assertIn("5h unknown", usage.report(valid, NOW, NOW))
            self.assertIn("conserve", usage.report(valid, NOW, NOW))
        for bad in [None, {}, window(12, 0), window(12, 20000),
                    {"utilization": 5, "resets_at": "2029-01-01T12:00:00"}]:
            self.assertFalse(usage.windows({"five_hour": bad}, NOW))
        self.assertNotIn("%", usage.report({}, None, NOW))

    def test_control_request_and_filter(self):
        reply = {"request_id": "limits", "subtype": "success",
                 "response": {"rate_limits_available": True, "rate_limits": limits()}}
        def message(data):
            return json.dumps({"type": "control_response", "response": data}) + "\n"
        result = subprocess.CompletedProcess([], 0, message(dict(reply, request_id="other")) + message(reply))
        with patch.object(usage, "extension_cli", return_value="/example/claude"), \
                patch.object(usage, "enough_memory", return_value=True), \
                patch.dict(os.environ, {"SECRET_EXAMPLE": "private"}), \
                patch.object(subprocess, "run", return_value=result) as run:
            self.assertEqual(usage.query(self.home, self.home), limits())
            options = run.call_args.kwargs
            request = json.loads(options["input"])
            self.assertEqual(request["type"], "control_request")
            self.assertEqual(request["request"], {"subtype": "get_usage", "skip_behaviors": True})
            self.assertNotIn("SECRET_EXAMPLE", options["env"])
            self.assertIn("--no-session-persistence", run.call_args.args[0])
            if usage.WIN:
                self.assertEqual(options["creationflags"], subprocess.CREATE_NO_WINDOW)
            else:
                self.assertIn("MemoryMax=352M", run.call_args.args[0])
            self.assertEqual(options["stderr"], subprocess.DEVNULL)
            for data in [dict(reply, request_id="other"), dict(reply, subtype="error"),
                         dict(reply, response={"rate_limits_available": False, "rate_limits": limits()})]:
                result.stdout = message(data)
                self.assertEqual(usage.query(self.home, self.home), {})

    def test_avoids_probe_under_pressure(self):
        with patch.object(usage, "enough_memory", return_value=False), patch.object(subprocess, "run") as run:
            self.assertEqual(usage.query(self.home, self.home), {})
            run.assert_not_called()

    def test_extension_manifest_and_path(self):
        base = self.home / (".vscode/extensions" if usage.WIN else ".vscode-server/extensions")
        folder = "anthropic.claude-code-2.1.353-linux-x64"
        cli = base / folder / "resources/native-binary" / ("claude.exe" if usage.WIN else "claude")
        cli.parent.mkdir(parents=True)
        cli.touch(mode=0o700)
        with patch.object(os, "access", return_value=True):
            for name in ["../" + folder, folder]:
                (base / "extensions.json").write_text(json.dumps([
                    {"identifier": {"id": "anthropic.claude-code"}, "relativeLocation": name}]))
                if name == folder:
                    self.assertEqual(usage.extension_cli(self.home), cli)
                else:
                    with self.assertRaises(ValueError):
                        usage.extension_cli(self.home)

    def test_guard_installs_once(self):
        self.assertFalse(blocked("claude-usage"))
        setup = (ROOT / "protect-vps.sh").read_text()
        script = setup[setup.index("usage_src="):setup.index("hooks=settings")]
        script += setup[setup.index("startup=hooks"):setup.index("if not any('.local/bin'")]
        source = (ROOT / "claude-usage.py").read_bytes()
        script = script.replace("INSERT_USAGE_BASE64", base64.b64encode(source).decode())
        files = {}
        hooks = {"SessionStart": [{"hooks": [{"command": "existing"}]}]}
        env = dict(usage="helper", base64=base64, hooks=hooks,
                   put=lambda p, s, mode: files.update({p: (s, mode)}))
        for _ in range(2):
            exec(script, env)
        self.assertEqual(files["helper"], (source.decode(), 0o700))
        self.assertEqual(len(hooks["SessionStart"]), 2)
        self.assertEqual(hooks["SessionStart"][1]["hooks"][0]["command"], '"$HOME/.local/bin/claude-usage" --cached')

    def test_shared_cache_reset_backoff_and_login(self):
        cache = self.home / (".claude/shared/usage/cache" if usage.WIN else ".cache/claude-vscode-usage")
        cache.mkdir(parents=True, mode=0o700)
        with patch.object(usage.time, "time", return_value=NOW) as clock, \
                patch.object(usage, "query", return_value=dict(limits(), five_hour=window(12, 30))) as query, \
                patch.object(usage, "stamp", return_value=1) as stamp:
            def read(cached=False):
                return usage.snapshot(self.home, cached)[0]
            self.assertFalse(read(True))
            query.assert_not_called()
            self.assertEqual(read(), read())
            query.assert_called_once()
            self.assertNotIn("private", (cache / "limits.json").read_text())
            clock.return_value = NOW + 30
            self.assertFalse(read(True))
            query.return_value = limits()
            self.assertTrue(read())
            stamp.return_value = 2
            self.assertFalse(read(True))
            self.assertTrue(read())
            clock.return_value += usage.TTL
            query.side_effect = subprocess.TimeoutExpired("probe", 22)
            self.assertFalse(read())
            self.assertFalse(read())
            self.assertEqual(query.call_count, 4)
            clock.return_value += usage.RETRY
            self.assertFalse(read())
            self.assertEqual(query.call_count, 5)
