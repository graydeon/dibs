"""End-to-end tests: a private daemon, real clients and real systemd scopes.

They use their own socket, config, log and scope names, so a running dibsd is not
touched. Skipped where there is no systemd user session that can cap jobs.
"""
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
UID = os.getuid()
CTRL = f"/sys/fs/cgroup/user.slice/user-{UID}.slice/user@{UID}.service/cgroup.controllers"
BUS = os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{UID}"), "bus")

SHIM = """
import importlib.machinery, importlib.util
loader = importlib.machinery.SourceFileLoader("dibs", {path!r})
dibs = importlib.util.module_from_spec(importlib.util.spec_from_loader("dibs", loader))
loader.exec_module(dibs)
dibs.SOCK, dibs.UNIT = {sock!r}, {unit!r}
dibs.main()
"""


def why_not():
    try:
        with open(CTRL) as f:
            if not {"cpu", "memory"} <= set(f.read().split()):
                return "cpu and memory controllers are not delegated"
    except OSError:
        return "no systemd user session with cgroup v2"
    if not os.path.exists(BUS):
        return "no user D-Bus"
    if subprocess.run(["systemctl", "--user", "list-units"], capture_output=True).returncode:
        return "systemd user manager not reachable"


def systemctl(*args):
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True).stdout.strip()


SKIP = why_not()


@unittest.skipIf(SKIP, SKIP)
class IntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp, self.procs = tmp.name, []
        self.unit = f"dibstest{os.getpid()}"
        self.env = {**os.environ, "XDG_CONFIG_HOME": self.tmp, "XDG_STATE_HOME": self.tmp}
        os.mkdir(self.path("dibs"))
        with open(self.path("dibs/config.toml"), "w") as f:
            f.write('cpu_cap = 1\nmem_reserve = "1M"\nfreeze_after = "0s"\n')
        self.shim = self.path("shim.py")
        with open(self.shim, "w") as f:
            f.write(SHIM.format(path=os.path.join(HERE, "dibs"), sock=self.path("sock"), unit=self.unit))
        self.addCleanup(self.kill_all)
        self.start_daemon()

    def path(self, name):
        return os.path.join(self.tmp, name)

    def kill_all(self):
        systemctl("thaw", f"{self.unit}-*.scope")
        systemctl("kill", "--signal=KILL", f"{self.unit}-*.scope")
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.communicate()

    def dibs(self, *args):
        p = subprocess.Popen([sys.executable, self.shim, *args], env=self.env, text=True,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.procs.append(p)
        return p

    def start_daemon(self):
        self.daemon = self.dibs("daemon")
        self.until(lambda: self.jobs() is not None, "daemon answers")

    def run_job(self, cmd, *opts):
        return self.dibs("run", "--est", "1m", "--cpus", "1", "--mem", "64M", *opts, "--", "bash", "-c", cmd)

    def jobs(self):
        """State of each job by label, or None if the daemon does not answer."""
        r = subprocess.run([sys.executable, self.shim, "ls"], env=self.env, capture_output=True, text=True)
        if r.returncode:
            return None
        return {} if r.stdout == "idle\n" else {ln.split("  ")[-2]: ln.split()[1] for ln in r.stdout.splitlines()}

    def until(self, cond, what, timeout=20):
        end = time.monotonic() + timeout
        while not cond():
            self.assertLess(time.monotonic(), end, f"timed out waiting until {what}")
            time.sleep(0.1)

    def frozen_long_job(self, cmd):
        """A long job that a short job has frozen. Returns both clients."""
        long = self.run_job(cmd, "--long", "--label", "long")
        self.until(lambda: (self.jobs() or {}).get("long") == "running", "long job runs")
        short = self.run_job("sleep 60", "--label", "short")
        self.until(lambda: self.jobs() == {"long": "frozen", "short": "running"}, "long job is frozen")
        return long, short

    def scope(self, n, prop):
        return systemctl("show", f"{self.unit}-{n}.scope", "-p", prop, "--value")

    def test_exit_codes_and_output(self):
        for cmd, code in (("echo out; echo err >&2", 0), ("exit 7", 7), ("kill -TERM $$", 143), ("kill -KILL $$", 137)):
            with self.subTest(cmd=cmd):
                p = self.run_job(cmd)
                out, err = p.communicate(timeout=20)
                self.assertEqual(p.returncode, code, err)
                if code == 0:
                    self.assertEqual(out, "out\n")
                    self.assertIn("err\n", err)
        self.until(lambda: self.jobs() == {}, "failed jobs give their license back")

    def test_command_is_not_rewritten(self):
        out, _ = self.run_job("x=1; echo ${x} ${NOPE:-default}; [ $$ -gt 1 ] && echo pid").communicate(timeout=20)
        self.assertEqual(out, "1 default\npid\n")

    def test_scope_is_capped(self):
        p = self.run_job("sleep 60")
        self.until(lambda: self.jobs() == {"bash": "running"} and self.scope(1, "ActiveState") == "active", "job runs")
        self.assertEqual(self.scope(1, "CPUQuotaPerSecUSec"), "1s")
        self.assertEqual(self.scope(1, "MemoryHigh"), str(64 << 20))
        self.assertEqual(self.scope(1, "MemoryMax"), str(96 << 20))
        p.terminate()
        p.communicate(timeout=20)
        self.assertEqual(p.returncode, 143)

    def test_killed_client_frees_license_and_scope(self):
        p = self.run_job("sleep 60")
        self.until(lambda: self.jobs() == {"bash": "running"} and self.scope(1, "ActiveState") == "active", "job runs")
        p.kill()
        self.until(lambda: self.jobs() == {}, "license is free")
        self.until(lambda: self.scope(1, "ActiveState") == "inactive", "scope is gone")
        self.assertEqual(self.run_job("true").wait(20), 0)

    def test_leftover_processes_are_stopped(self):
        self.assertEqual(self.run_job("setsid sleep 60 >/dev/null 2>&1 &").wait(20), 0)
        self.until(lambda: self.scope(1, "ActiveState") == "inactive", "scope is gone")

    def test_interrupting_a_frozen_job_ends_it(self):
        # With a handler, the signal stays pending until the scope is thawed.
        long, _ = self.frozen_long_job("trap 'exit 5' TERM; while :; do sleep 0.1; done")
        long.send_signal(signal.SIGINT)
        long.communicate(timeout=10)
        self.assertEqual(long.returncode, 5)

    def test_nohup_job_survives_hangup(self):
        # 130: the signal came after CMD started but before the client had noted that.
        for nohup, codes in (((), (129, 130, 143)), (("nohup",), (7,))):
            with self.subTest(nohup=nohup):
                up, go = self.path("up" + "".join(nohup)), self.path("go" + "".join(nohup))
                p = subprocess.Popen([*nohup, sys.executable, self.shim, "run", "--est", "1m", "--cpus", "1", "--mem", "64M",
                                      "--", "bash", "-c", f"touch {up}; while [ ! -e {go} ]; do sleep 0.1; done; exit 7"],
                                     env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     start_new_session=True)
                self.procs.append(p)
                self.until(lambda: os.path.exists(up), "job runs")
                os.killpg(p.pid, signal.SIGHUP)  # what a closing terminal does: client and CMD both get it
                if nohup:
                    time.sleep(1)
                    self.assertIsNone(p.poll())
                    open(go, "w").close()
                _, err = p.communicate(timeout=20)
                self.assertIn(p.returncode, codes, err)

    def test_running_job_survives_daemon_restart(self):
        p = self.run_job(f"while [ ! -e {self.path('go')} ]; do sleep 0.1; done; exit 7")
        self.until(lambda: self.jobs() == {"bash": "running"} and self.scope(1, "ActiveState") == "active", "job runs")
        self.daemon.terminate()
        self.daemon.wait(10)
        self.start_daemon()
        # A new job must not reuse the surviving job's scope name.
        new = self.run_job("exit 3")
        _, err = new.communicate(timeout=20)
        self.assertEqual(new.returncode, 3, err)
        self.assertIsNone(p.poll(), "surviving job was killed")
        open(self.path("go"), "w").close()
        _, err = p.communicate(timeout=20)
        self.assertEqual(p.returncode, 7, err)
        self.assertNotIn("Traceback", err)

    def test_queued_job_fails_when_daemon_stops(self):
        self.run_job("sleep 60", "--label", "first")
        self.until(lambda: self.jobs() == {"first": "running"}, "first job runs")
        queued = self.run_job(f"touch {self.path('ran')}", "--label", "second")
        self.until(lambda: (self.jobs() or {}).get("second") == "queued", "second job is queued")
        self.daemon.terminate()
        _, err = queued.communicate(timeout=20)
        self.assertEqual(queued.returncode, 1)
        self.assertIn("scheduler went away", err)
        self.assertFalse(os.path.exists(self.path("ran")))

    def test_stopping_daemon_thaws_frozen_jobs(self):
        self.frozen_long_job("sleep 60")
        self.daemon.terminate()
        self.assertEqual(self.daemon.wait(10), 0)
        self.assertFalse(os.path.exists(self.path("sock")))
        self.until(lambda: self.scope(1, "FreezerState") == "running", "long job is thawed")

    def test_crashed_daemon_thaws_on_restart(self):
        self.frozen_long_job("sleep 60")
        self.daemon.kill()
        self.daemon.wait(10)
        self.assertEqual(self.scope(1, "FreezerState"), "frozen")
        self.start_daemon()
        self.until(lambda: self.scope(1, "FreezerState") == "running", "long job is thawed")

    def test_impossible_memory_is_refused(self):
        p = self.run_job("echo ran", "--mem", "1000T")
        out, err = p.communicate(timeout=20)
        self.assertEqual((p.returncode, out), (1, ""))
        self.assertIn("refused: --mem", err)
        self.assertNotIn("went away", err)

    def test_terminating_a_job_after_daemon_restart_stops_its_children(self):
        p = self.run_job("sleep 60 & wait")
        self.until(lambda: self.jobs() == {"bash": "running"} and self.scope(1, "ActiveState") == "active", "job runs")
        self.daemon.terminate()
        self.daemon.wait(10)
        self.start_daemon()
        p.terminate()
        p.communicate(timeout=20)
        self.assertEqual(p.returncode, 143)
        self.until(lambda: self.scope(1, "ActiveState") == "inactive", "scope is gone")

    def test_long_commands(self):
        for n in range(3):   # together over 64 KiB, asyncio's limit for one line
            self.run_job("sleep 60 #" + "x" * 30_000, "--label", f"j{n}")
        self.until(lambda: len(self.jobs() or {}) == 3, "dibs ls lists them all")
        self.kill_all()
        self.start_daemon()
        p = self.run_job("exit 7 #" + "x" * 100_000)
        _, err = p.communicate(timeout=20)
        self.assertEqual(p.returncode, 7, err)

    def test_nested_run_uses_the_outer_jobs_license(self):
        # The outer job holds the only CPU. Queued, the inner one would get it frozen, itself included.
        inner = f"{sys.executable} {self.shim} run --est 1m --cpus 1 --mem 64M -- "
        p = self.run_job(inner + "'echo inner; exit 4'", "--long")
        out, err = p.communicate(timeout=20)
        self.assertEqual((p.returncode, out), (4, "inner\n"), err)
        _, err = self.run_job(inner + "/no/such/program x").communicate(timeout=20)
        self.assertNotIn("Traceback", err)
        # SIGPIPE must end CMD as it does outside dibs, although Python ignores it.
        p = self.run_job(inner + "yes | head -n 1; exit ${PIPESTATUS[0]}")
        self.assertEqual((p.communicate(timeout=20)[0], p.returncode), ("y\n", 141))

    def test_second_daemon_leaves_the_first_alone(self):
        second = self.dibs("daemon")
        _, err = second.communicate(timeout=10)
        self.assertEqual(second.returncode, 1)
        self.assertIn("already running", err)
        self.assertEqual(self.jobs(), {})

    def test_daemon_stops_when_its_socket_is_gone(self):
        os.unlink(self.path("sock"))
        self.daemon.terminate()
        self.assertEqual(self.daemon.wait(10), 0)

    def test_single_argument_is_a_program_or_shell_text(self):
        prog = self.path("a program")
        with open(prog, "w") as f:
            f.write("#!/bin/sh\necho hi\n")
        os.chmod(prog, 0o755)
        for arg, want in ((prog, "hi\n"), ("echo;echo", "\n\n"), ("echo a b", "a b\n"), ("true", "")):
            with self.subTest(arg=arg):
                p = self.dibs("run", "--est", "1m", "--cpus", "1", "--mem", "64M", "--", arg)
                out, err = p.communicate(timeout=20)
                self.assertEqual((p.returncode, out), (0, want), err)

    def test_bad_mem_is_refused(self):
        for mem in ("lots", "0.5", "0", "4", "0.5M"):
            with self.subTest(mem=mem):
                p = self.run_job("echo ran", "--mem", mem)
                out, err = p.communicate(timeout=20)
                self.assertEqual((p.returncode, out), (2, ""), err)
                self.assertIn("argument --mem: ", err)
                self.assertIn("e.g. 512M, 8G", err)

    def test_runs_from_a_bare_environment(self):   # cron, su
        for var in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
            self.env.pop(var, None)
        p = self.run_job("exit 7")
        _, err = p.communicate(timeout=20)
        self.assertEqual(p.returncode, 7, err)

    def test_daemon_tells_systemd_when_it_is_ready(self):
        with open(os.path.join(HERE, "dibsd.service")) as f:
            self.assertIn("\nType=notify\n", f.read())
        self.daemon.terminate()
        self.daemon.wait(10)
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.bind(self.path("notify"))
            s.settimeout(10)
            self.env["NOTIFY_SOCKET"] = self.path("notify")
            self.dibs("daemon")
            self.assertEqual(s.recv(100), b"READY=1")
        self.assertEqual(self.jobs(), {})

    def test_events_are_logged(self):
        self.run_job("exit 7").communicate(timeout=20)
        self.until(lambda: self.jobs() == {}, "job is gone")
        with open(self.path("dibsq/jobs.jsonl")) as f:
            events = [json.loads(ln) for ln in f]
        self.assertEqual([e["event"] for e in events], ["submitted", "granted", "started", "done"])
        self.assertEqual(events[-1]["code"], 7)


if __name__ == "__main__":
    unittest.main()
