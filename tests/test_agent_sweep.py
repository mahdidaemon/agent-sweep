"""Runs the real program against a throwaway temp root and fake processes. The fake browser has a name no real
process uses, so --apply cannot touch anything else on the machine running the tests."""
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parent.parent / "agent-sweep"
NAME = f"fakechrome{os.getpid()}"
HOURS = 1.0 / 3600  # one second


class Sandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.root = self.base / "tmp"
        self.sessions = self.root / "claude"
        self.transcripts = self.base / "transcripts"
        self.root.mkdir()
        self.config = self.base / "config.toml"
        self.config.write_text(f"""
[browsers]
names = ["{NAME}"]
min_age_minutes = 0
keep_profiles = ["{self.base}/keep"]
[sessions]
root = "{self.sessions}"
transcripts = ["{self.transcripts}"]
idle_hours = {HOURS}
[tmp]
root = "{self.root}"
""")

    def write(self, path, text="x"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def run_tool(self, *args):
        env = {**os.environ, "AGENT_SWEEP_CONFIG": str(self.config)}
        env.pop("CLAUDE_CONFIG_DIR", None)
        r = subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout


class Tmp(Sandbox):
    def test_stale_files_go_live_ones_stay(self):
        stale = self.write(self.root / "old" / "a b.log")
        lock = self.write(self.root / "x.lock")
        held = self.write(self.root / "held with space.txt")
        done = self.write(self.sessions / "-proj" / "done" / "scratchpad" / "notes.md")
        brief = self.write(self.sessions / "s" / "123" / "scratchpad" / "brief.md")
        talked = self.write(self.sessions / "-proj" / "talked" / "old.md")
        handle = held.open()
        self.addCleanup(handle.close)
        time.sleep(1.5)
        fresh = self.write(self.root / "fresh.txt")
        self.write(brief.parent / "progress.log")               # the session is still working
        self.write(self.transcripts / "p" / "talked.jsonl")     # this one only talks
        everything = (stale, lock, held, done, brief, talked, fresh)

        out = self.run_tool("tmp", "--hours", str(HOURS))
        self.assertIn("[dry run]", out)
        self.assertTrue(all(f.exists() for f in everything))

        applied = self.run_tool("tmp", "--hours", str(HOURS), "--apply")
        self.assertNotIn("stale file:", applied)
        self.assertEqual([f.name for f in everything if not f.exists()], ["a b.log", "notes.md"])


class UnmappedSessions(Sandbox):
    """A session folder whose name is not its transcript's (/tmp/claude-<uid>/s/<number>)."""

    def test_mentioned_by_a_recent_transcript_is_kept(self):
        self.config.write_text(self.config.read_text().replace(f"idle_hours = {HOURS}", "idle_hours = 0.0005"))
        live = self.write(self.sessions / "s" / "123" / "scratchpad" / "brief.md")
        gone = self.write(self.sessions / "s" / "1234" / "scratchpad" / "brief.md")
        time.sleep(2.5)
        self.write(self.transcripts / "p" / "abc" / "subagents" / "agent-1.jsonl", f'{{"cwd": "{live.parent}"}}')
        for command in (["tmp", "--hours", str(HOURS)], ["ram"]):
            self.run_tool(*command, "--apply")
            self.assertTrue(live.exists(), command)
        self.assertFalse(gone.exists())

    def test_without_any_transcript_it_waits_the_session_delay(self):
        self.config.write_text(self.config.read_text().replace(f"idle_hours = {HOURS}", "idle_hours = 1"))
        quiet = self.write(self.sessions / "s" / "555" / "notes.md")
        time.sleep(1.5)
        self.run_tool("tmp", "--hours", str(HOURS), "--apply")
        self.assertTrue(quiet.exists())


class Service(Sandbox):
    def test_the_main_process_of_a_service_is_not_an_orphan(self):
        link = self.base / NAME
        link.symlink_to(sys.executable)
        unit = f"agent-sweep-test-{os.getpid()}"
        try:
            r = subprocess.run(["systemd-run", "--user", "--quiet", "--collect", f"--unit={unit}", str(link), "-c",
                                "import time; time.sleep(60)", "--headless", f"--user-data-dir={self.root}/svc"],
                               capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            self.skipTest("no systemd user manager")
        if r.returncode:
            self.skipTest("no systemd user manager")
        self.addCleanup(subprocess.run, ["systemctl", "--user", "stop", unit], capture_output=True)
        time.sleep(0.5)
        show = subprocess.run(["systemctl", "--user", "show", "-p", "MainPID", "--value", unit],
                              capture_output=True, text=True)
        pid = int(show.stdout)
        self.assertGreater(pid, 0)
        self.assertNotIn(f"pid {pid},", self.run_tool("ram"))


class Orphans(Sandbox):
    def orphan(self, profile):
        """A process named like the browser whose parent has exited."""
        profile.mkdir(parents=True, exist_ok=True)
        child = [NAME, "-c", "import time; time.sleep(60)", "--headless", f"--user-data-dir={profile}"]
        launcher = ("import subprocess, sys; print(subprocess.Popen(sys.argv[1:], executable=sys.executable, "
                    "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True).pid)")
        r = subprocess.run([sys.executable, "-c", launcher, *child], capture_output=True, text=True, check=True)
        pid = int(r.stdout)
        self.addCleanup(self.kill, pid)
        time.sleep(0.5)
        parent = int(Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[1])
        if Path(f"/proc/{parent}/comm").read_text().strip() not in ("systemd", "init") and parent != 1:
            self.skipTest("orphans are adopted by another subreaper here")
        return pid

    @staticmethod
    def kill(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    @staticmethod
    def alive(pid):
        try:
            return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
        except OSError:
            return False

    def test_orphan_is_listed_then_stopped_and_its_profile_removed(self):
        profile = self.root / "profile"
        kept = self.orphan(self.base / "keep" / "everyday")
        pid = self.orphan(profile)
        mine = subprocess.Popen([NAME, "-c", "import time; time.sleep(60)", "--headless",
                                 f"--user-data-dir={self.root}/driven"], executable=sys.executable)
        self.addCleanup(mine.wait)
        self.addCleanup(mine.kill)

        out = self.run_tool("ram")
        self.assertIn(f"[dry run] orphaned browser: pid {pid},", out)
        self.assertTrue(self.alive(pid))

        self.run_tool("ram", "--apply")
        self.assertFalse(self.alive(pid))
        self.assertFalse(profile.exists())
        self.assertTrue(self.alive(kept), "protected profile")
        self.assertIsNone(mine.poll(), "its parent is alive")

    def test_browser_of_a_finished_session(self):
        session = self.sessions / "-proj" / "gone"
        pid = self.orphan(session / "scratchpad" / "profile")
        time.sleep(1.5)
        self.write(session / "scratchpad" / "profile" / "Cache")   # the browser keeps writing its own profile
        self.run_tool("tmp", "--hours", str(HOURS), "--apply")
        self.assertFalse(self.alive(pid))


class Servers(Orphans):
    """Preview servers. The program has a name of its own, so --apply cannot reach a real one."""
    test_orphan_is_listed_then_stopped_and_its_profile_removed = None
    test_browser_of_a_finished_session = None

    def setUp(self):
        super().setUp()
        self.name = f"fakeserver{os.getpid()}"
        with self.config.open("a") as f:
            f.write(f'[servers]\ncommands = ["{self.name} -m http.server*"]\nidle_hours = {HOURS}\n')

    def serve(self, log=None, shell=False, **env):
        """An orphaned `http.server` on a free port, or one under an orphaned shell: (pid, port)."""
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        launcher = ("import subprocess, sys; out = open(sys.argv[1], 'a'); print(subprocess.Popen(sys.argv[2:], "
                    "executable=sys.executable, stdout=out, stderr=out, start_new_session=True).pid)")
        server = [self.name, "-m", "http.server", str(port), "--bind", "127.0.0.1"]
        if shell:
            launcher = launcher.replace("executable=sys.executable, ", "")
            script = '(exec -a "$0" "$1" "${@:2}") & wait'
            server = ["bash", "-c", script, server[0], sys.executable, *server[1:]]
        r = subprocess.run([sys.executable, "-c", launcher, str(log or os.devnull), *server], capture_output=True,
                           text=True, check=True, cwd=self.base,
                           env={**os.environ, "CLAUDE_CODE_SESSION_ID": "", **env})
        pid = int(r.stdout)
        if shell:
            self.addCleanup(self.kill, pid)
            time.sleep(0.5)
            wrapper, pid = pid, int(Path(f"/proc/{pid}/task/{pid}/children").read_text().split()[0])
            self.assertNotEqual(wrapper, pid)
        self.addCleanup(self.kill, pid)
        top = wrapper if shell else pid
        parent = int(Path(f"/proc/{top}/stat").read_text().rpartition(")")[2].split()[1])
        if Path(f"/proc/{parent}/comm").read_text().strip() not in ("systemd", "init") and parent != 1:
            self.skipTest("orphans are adopted by another subreaper here")
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                return pid, port
            except OSError:
                time.sleep(0.05)
        self.fail("the server did not start")

    def test_a_forgotten_server_is_listed_then_stopped_and_one_in_use_stays(self):
        pid, port = self.serve()
        browsed, browsed_port = self.serve()
        client = socket.create_connection(("127.0.0.1", browsed_port))
        self.addCleanup(client.close)
        log = self.base / "requests.log"
        read, _ = self.serve(log=log)
        ours, _ = self.serve(CLAUDE_CODE_SESSION_ID="abc")
        time.sleep(1.5)
        self.write(log, "GET /")
        self.write(self.transcripts / "p" / "abc" / "subagents" / "agent-1.jsonl")

        out = self.run_tool("ram")
        self.assertIn(f"[dry run] forgotten preview server: pid {pid}, port {port},", out)
        self.assertEqual(out.count("preview server"), 1, out)
        self.assertTrue(self.alive(pid))

        self.write(log, "GET /")
        self.write(self.transcripts / "p" / "abc" / "subagents" / "agent-1.jsonl")
        self.run_tool("ram", "--apply")
        self.assertFalse(self.alive(pid))
        self.assertTrue(self.alive(browsed), "a page is connected")
        self.assertTrue(self.alive(read), "its log has just changed")
        self.assertTrue(self.alive(ours), "its session is still working")

    def test_a_shell_that_only_waits_for_the_server_does_not_hide_it(self):
        pid, port = self.serve(shell=True)
        time.sleep(1.5)
        self.assertIn(f"pid {pid}, port {port},", self.run_tool("ram"))
        self.run_tool("ram", "--apply")
        self.assertFalse(self.alive(pid))

    def test_a_server_whose_shell_has_a_living_parent_stays(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        script = f'(exec -a {self.name} "{sys.executable}" -m http.server {port} --bind 127.0.0.1) & wait'
        mine = subprocess.Popen(["bash", "-c", script], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(mine.wait)
        self.addCleanup(mine.kill)
        time.sleep(0.5)
        pid = int(Path(f"/proc/{mine.pid}/task/{mine.pid}/children").read_text().split()[0])
        self.addCleanup(self.kill, pid)
        time.sleep(1.5)
        self.run_tool("ram", "--apply")
        self.assertTrue(self.alive(pid))

    def test_a_young_server_stays(self):
        self.config.write_text(self.config.read_text().replace(
            f'http.server*"]\nidle_hours = {HOURS}', 'http.server*"]\nidle_hours = 1'))
        pid, _ = self.serve()
        time.sleep(1.5)
        self.run_tool("ram", "--apply")
        self.assertTrue(self.alive(pid))

    def test_a_server_started_with_systemd_run_counts_too(self):
        link = self.base / self.name
        link.symlink_to(sys.executable)
        unit = f"agent-sweep-test-server-{os.getpid()}"
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        try:
            r = subprocess.run(["systemd-run", "--user", "--quiet", "--collect", f"--unit={unit}", str(link), "-m",
                                "http.server", str(port), "--bind", "127.0.0.1"],
                               capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            self.skipTest("no systemd user manager")
        if r.returncode:
            self.skipTest("no systemd user manager")
        self.addCleanup(subprocess.run, ["systemctl", "--user", "stop", unit], capture_output=True)
        time.sleep(2.5)
        self.assertIn(f"port {port},", self.run_tool("ram"))

    def test_nothing_is_stopped_without_commands(self):
        self.config.write_text(self.config.read_text().split("[servers]")[0])
        pid, _ = self.serve()
        time.sleep(1.5)
        self.run_tool("ram", "--apply")
        self.assertTrue(self.alive(pid))

    def test_a_pattern_that_would_match_everything_is_refused(self):
        for commands in ('"python* -m http.server*"', '["*http.server*"]', '[""]'):
            self.config.write_text(f"[servers]\ncommands = {commands}\n")
            r = subprocess.run([sys.executable, str(TOOL), "ram"], capture_output=True, text=True,
                               env={**os.environ, "AGENT_SWEEP_CONFIG": str(self.config)})
            self.assertEqual(r.returncode, 1, commands)
            self.assertIn("starting with a program name", r.stderr)


class Config(Sandbox):
    def test_unknown_key_is_refused(self):
        self.config.write_text("[tmp]\nrot = '/'\n")
        r = subprocess.run([sys.executable, str(TOOL), "tmp"], capture_output=True, text=True,
                           env={**os.environ, "AGENT_SWEEP_CONFIG": str(self.config)})
        self.assertIn("unknown keys", r.stderr)



class Verbs(unittest.TestCase):
    """install, uninstall, doctor, config against a throwaway HOME and a fake systemctl that records its calls."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.calls = self.home / "systemctl.log"
        fake = self.home / "bin" / "systemctl"
        fake.parent.mkdir()
        fake.write_text(f'#!/bin/sh\necho "$@" >> "{self.calls}"\n')
        fake.chmod(0o755)
        self.env = {**os.environ, "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home / ".config"),
                    "PATH": f"{fake.parent}{os.pathsep}{os.environ['PATH']}"}
        self.env.pop("AGENT_SWEEP_CONFIG", None)
        self.units = self.home / ".config" / "systemd" / "user"

    def run_tool(self, *args):
        return subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True, env=self.env,
                              timeout=60)

    def test_install_writes_units_and_enables_only_on_request(self):
        self.assertEqual(self.run_tool("install").returncode, 0)
        timer = self.units / "agent-sweep-ram.timer"
        self.assertIn("OnUnitActiveSec=15min", timer.read_text())
        self.assertIn(f'ExecStart="{TOOL}" ram --apply', (self.units / "agent-sweep-ram.service").read_text())
        self.assertNotIn("enable", self.calls.read_text())
        self.run_tool("install", "--enable")
        self.assertIn("enable --now agent-sweep-ram.timer agent-sweep-tmp.timer", self.calls.read_text())

    def test_what_the_owner_wrote_is_kept(self):
        config = self.home / ".config" / "agent-sweep" / "config.toml"
        config.parent.mkdir(parents=True)
        config.write_text("[tmp]\nidle_hours = 9\n")
        self.units.mkdir(parents=True)
        mine = self.units / "agent-sweep-tmp.timer"
        mine.write_text("[Timer]\nOnCalendar=daily\n")
        self.run_tool("install")
        ours = self.units / "agent-sweep-ram.timer"
        ours.write_text(ours.read_text() + "# edited\n")
        self.run_tool("install")
        self.run_tool("uninstall")
        self.assertEqual(config.read_text(), "[tmp]\nidle_hours = 9\n")
        self.assertEqual(mine.read_text(), "[Timer]\nOnCalendar=daily\n")
        self.assertIn("# edited", ours.read_text())
        self.assertFalse((self.units / "agent-sweep-ram.service").exists())

    def test_doctor_reports_a_broken_config_without_a_traceback(self):
        self.assertEqual(self.run_tool("doctor").returncode, 0)
        config = self.home / ".config" / "agent-sweep" / "config.toml"
        config.parent.mkdir(parents=True)
        config.write_text("[tmp\n")
        done = self.run_tool("doctor", "--json")
        self.assertEqual(done.returncode, 1)
        self.assertIn("failure", done.stdout)
        self.assertNotIn("Traceback", done.stderr)


if __name__ == "__main__":
    unittest.main()
