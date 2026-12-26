#!/usr/bin/env python3
"""Unit tests for dibs scheduler logic. No daemon, no systemd: everything mocked."""
import asyncio
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import resource
import tempfile
import unittest
from unittest import mock

_here = os.path.dirname(os.path.abspath(__file__))
_loader = importlib.machinery.SourceFileLoader("dibs", os.path.join(_here, "dibs"))
dibs = importlib.util.module_from_spec(importlib.util.spec_from_loader("dibs", _loader))
_loader.exec_module(dibs)

GiB = 1 << 30


class W:  # fake asyncio StreamWriter
    def __init__(self):
        self.msgs = []

    def write(self, b):
        self.msgs.append(b)

    async def drain(self):
        pass

    def close(self):
        pass

    def text(self):
        return b"".join(self.msgs).decode()


class SchedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 1_000_000.0
        self.avail = 64 * GiB
        self.used = {}
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ctl = mock.Mock(return_value=True)
        for p in (mock.patch.object(dibs.time, "time", lambda: self.now),
                  mock.patch.multiple(dibs, CPU_CAP=4, MEM_RESERVE=6 * GiB, SHORT_MAX=900, AGE_PROMOTE=1800,
                                      FREEZE_AFTER=20, FREEZE_BUDGET=3600, mem_available=lambda: self.avail,
                                      mem_used=lambda unit: self.used.get(unit, 0),
                                      meminfo=lambda key: 64 * GiB,  # else tests depend on this machine's RAM
                                      user_systemctl=self.ctl, LOG=os.path.join(self.tmp.name, "jobs.jsonl"))):
            p.start()
            self.addCleanup(p.stop)
        self.sched = dibs.Sched()

    def add(self, cpus, est=60, long=False, mem=GiB, state="queued", started=None):
        req = {"cpus": cpus, "mem": mem, "est": est, "long": long,
               "label": "t", "cmd": "true", "cwd": "/tmp"}
        j = dibs.Job(self.sched.next_id, req, W())
        self.sched.next_id += 1
        j.state, j.started = state, started
        self.sched.jobs[j.id] = j
        return j

    async def test_1_short_before_long(self):
        a = self.add(4, state="running", started=self.now)
        l = self.add(4, est=3600)
        self.now += 10
        s = self.add(4, est=60)
        del self.sched.jobs[a.id]
        self.assertTrue(l.long)
        await self.sched.tick()
        self.assertEqual(s.state, "granted")
        self.assertEqual(l.state, "queued")

    async def test_2_backfill(self):
        self.add(2, state="running", started=self.now)
        h = self.add(4)
        self.now += 10
        b = self.add(2)
        await self.sched.tick()
        self.assertEqual(b.state, "granted")
        self.assertEqual(h.state, "queued")

    async def test_2b_head_waited_blocks_backfill(self):
        self.add(2, state="running", started=self.now)
        h = self.add(4)
        self.now += 601
        b = self.add(2)
        await self.sched.tick()
        self.assertEqual(b.state, "queued")
        self.assertEqual(h.state, "queued")

    async def test_2c_head_short_of_memory_does_not_block_an_idle_machine(self):
        self.avail = 8 * GiB
        h = self.add(1, mem=4 * GiB)
        self.now += 601
        b = self.add(1)
        await self.sched.tick()
        self.assertEqual((h.state, b.state), ("queued", "granted"))
        c = self.add(1)  # with b running, the head keeps its place as before
        await self.sched.tick()
        self.assertEqual((h.state, c.state), ("queued", "queued"))

    async def test_impossible_memory_is_refused(self):
        req = {"op": "submit", "cmd": "true", "cwd": "/tmp", "cpus": 1, "est": 60, "long": False, "label": "t"}
        for mem, refused in ((10 * GiB + 1, True), (10 * GiB, False)):
            with self.subTest(mem=mem), mock.patch.object(dibs, "meminfo", lambda key: 16 * GiB):
                r, w = asyncio.StreamReader(), W()
                r.feed_data((json.dumps({**req, "mem": mem}) + "\n").encode())
                r.feed_eof()
                await asyncio.wait_for(self.sched.client(r, w), 5)
                self.assertEqual("refused: --mem is more than the 10.0G" in w.text(), refused)
                self.assertEqual('"op": "queued"' in w.text(), not refused)

    async def test_waiting_for_memory_is_announced(self):
        req = {"op": "submit", "cmd": "true", "cwd": "/tmp", "cpus": 1, "est": 60, "long": False, "label": "t"}
        self.avail = 9 * GiB   # 3 GiB above the reserve
        for mem, waits in ((4 * GiB, True), (2 * GiB, False)):
            with self.subTest(mem=mem):
                r, w = asyncio.StreamReader(), W()
                r.feed_data((json.dumps({**req, "mem": mem}) + "\n").encode())
                r.feed_eof()
                await asyncio.wait_for(self.sched.client(r, w), 5)
                self.assertEqual("waiting for memory: needs 4.0G plus the 6.0G reserve, 9.0G is available" in w.text(), waits)

    def test_default_mem_fits_a_small_machine(self):
        for total, want in ((64 * GiB, 4 * GiB), (4 * GiB, 2 * GiB)):
            with self.subTest(total=total), mock.patch.object(dibs, "meminfo", lambda key, t=total: t), \
                    mock.patch.object(dibs, "load_config"), mock.patch.object(dibs, "run", mock.Mock()) as run, \
                    mock.patch.object(dibs.asyncio, "run"), mock.patch.object(dibs.sys, "argv", ["dibs", "run", "true"]):
                dibs.main()
                self.assertEqual(run.call_args.args[0].mem, want)

    async def test_3_long_promoted(self):
        a = self.add(4, state="running", started=self.now)
        l = self.add(4, est=3600)
        self.now += 10
        s = self.add(4)
        self.assertFalse(l.short_now())
        self.now += dibs.AGE_PROMOTE + 1
        self.assertTrue(l.short_now())
        del self.sched.jobs[a.id]
        await self.sched.tick()
        self.assertEqual(l.state, "granted")
        self.assertEqual(s.state, "queued")

    async def test_4_overrun(self):
        j = self.add(2, est=60, state="running", started=self.now)
        self.now += 60 * 1.5 + 121
        await self.sched.tick()
        self.assertTrue(j.long)
        self.assertIn("long lane", j.writer.text())

    async def test_5_freeze_newest_long(self):
        l1 = self.add(2, est=3600, state="running", started=self.now)
        self.now += 10
        l2 = self.add(2, est=3600, state="running", started=self.now)
        self.now += 10
        s = self.add(2)
        self.now += dibs.FREEZE_AFTER + 1
        await self.sched.tick()
        self.assertEqual(l2.state, "frozen")
        self.assertEqual(l1.state, "running")
        self.assertIn(("freeze", f"dibs-{l2.id}.scope"), [c.args for c in self.ctl.mock_calls])
        await self.sched.tick()
        self.assertEqual(s.state, "granted")
        self.assertEqual(l2.state, "frozen")
        s.state = "done"
        del self.sched.jobs[s.id]
        await self.sched.tick()
        self.assertEqual(l2.state, "running")

    async def test_5b_short_job_waiting_for_memory_does_not_keep_a_job_frozen(self):
        l = self.add(4, est=3600, state="frozen", started=self.now)
        l.frozen_since = self.now
        self.avail = 8 * GiB
        s = self.add(4, mem=4 * GiB)
        self.now += dibs.FREEZE_AFTER + 1
        await self.sched.tick()
        self.assertEqual((l.state, s.state), ("running", "queued"))
        await self.sched.tick()
        self.assertEqual(l.state, "running")  # and it is not frozen again while memory is short
        self.avail = 64 * GiB  # now only CPU is missing
        await self.sched.tick()
        self.assertEqual((l.state, s.state), ("frozen", "queued"))
        await self.sched.tick()
        self.assertEqual((l.state, s.state), ("frozen", "granted"))

    async def test_5c_newer_long_job_does_not_overtake_a_frozen_one(self):
        old = self.add(4, est=3600, state="frozen", started=self.now)
        old.frozen_since = self.now
        s = self.add(1, state="running", started=self.now)
        new = self.add(2, est=3600)
        s2 = self.add(1)
        await self.sched.tick()
        self.assertEqual((new.state, s2.state), ("queued", "granted"))
        del self.sched.jobs[s.id], self.sched.jobs[s2.id]
        await self.sched.tick()
        self.assertEqual((old.state, new.state), ("running", "queued"))
        del self.sched.jobs[old.id]
        await self.sched.tick()
        self.assertEqual(new.state, "granted")

    async def test_6_freeze_budget(self):
        self.add(2, est=3600, state="running", started=self.now)
        l2 = self.add(2, est=3600, state="frozen", started=self.now)
        l2.frozen_since = self.now
        self.add(2)
        self.now += dibs.FREEZE_AFTER + 1  # short job now "stuck"; cap still full
        await self.sched.tick()
        self.assertEqual(l2.state, "frozen")  # sanity: still within budget
        self.now += dibs.FREEZE_BUDGET + 1
        await self.sched.tick()
        self.assertEqual(l2.state, "running")  # thawed, not refrozen in same tick

    async def test_7_mem_reserve(self):
        self.avail = 8 * GiB
        big = self.add(1, mem=4 * GiB)
        small = self.add(1, mem=1 * GiB)
        await self.sched.tick()
        self.assertEqual(big.state, "queued")
        self.assertEqual(small.state, "granted")

    async def test_7b_jobs_granted_together_do_not_share_the_same_free_memory(self):
        self.avail = 16 * GiB   # reserve is 6: room for one 6G job, not two
        a, b = self.add(1, mem=6 * GiB), self.add(1, mem=6 * GiB)
        await self.sched.tick()
        self.assertEqual((a.state, b.state), ("granted", "queued"))
        a.state, a.started = "running", self.now
        self.avail, self.used[a.unit] = 11 * GiB, 5 * GiB   # a has taken 5 of its 6
        await self.sched.tick()
        self.assertEqual(b.state, "queued")
        del self.sched.jobs[a.id]
        self.avail = 16 * GiB
        await self.sched.tick()
        self.assertEqual(b.state, "granted")

    async def test_7c_memory_a_job_already_uses_is_not_counted_twice(self):
        self.avail = 13 * GiB   # of 20 free before, a 8G job now uses 7
        a = self.add(1, mem=8 * GiB, state="running", started=self.now)
        self.used[a.unit] = 7 * GiB
        b = self.add(1, mem=6 * GiB)
        await self.sched.tick()
        self.assertEqual(b.state, "granted")   # 13 - 1 promised - 6 = 6, the reserve

    async def test_9_done_frozen_cleanup(self):
        r = asyncio.StreamReader()
        req = {"op": "submit", "cmd": "sleep 9", "cwd": "/tmp", "cpus": 1, "mem": GiB,
               "est": 60, "long": False, "label": "t"}
        r.feed_data((json.dumps(req) + "\n").encode())
        r.feed_data(b'{"op":"started"}\n')
        task = asyncio.ensure_future(self.sched.client(r, W()))
        for _ in range(50):
            await asyncio.sleep(0.01)
            if self.sched.jobs and all(j.state == "running" for j in self.sched.jobs.values()):
                break
        (j,) = self.sched.jobs.values()
        j.state, j.frozen_since = "frozen", self.now  # CMD died while frozen
        r.feed_data(b'{"op":"done","code":-15}\n')
        r.feed_eof()
        await asyncio.wait_for(task, 5)
        calls = [c.args for c in self.ctl.mock_calls]
        self.assertIn(("thaw", f"dibs-{j.id}.scope"), calls)
        self.assertIn(("stop", "--no-block", f"dibs-{j.id}.scope"), calls)
        self.assertNotIn(j.id, self.sched.jobs)

    async def grant_order(self):
        """Labels in the order granted, with each granted job finishing before the next tick."""
        order = []
        while self.sched.jobs:
            await self.sched.tick()
            granted = [j for j in self.sched.jobs.values() if j.state == "granted"]
            self.assertEqual(len(granted), 1)
            order.append(granted[0].id)
            del self.sched.jobs[granted[0].id]
        return order

    async def test_order_short_lane_then_submission(self):
        ids = {}
        for name, kw in (("long1", {"est": 3600}), ("short1", {"est": 600}), ("flagged", {"est": 60, "long": True}),
                         ("short2", {"est": 60}), ("long2", {"est": 3600})):
            ids[name] = self.add(4, **kw).id
            self.now += 1
        # By lane, then by submission: a smaller --est does not jump ahead within the short lane.
        self.assertEqual(await self.grant_order(),
                         [ids[n] for n in ("short1", "short2", "long1", "flagged", "long2")])

    async def test_order_ties_are_fifo(self):
        ids = [self.add(4).id for _ in range(5)]  # all submitted at the same instant
        self.assertEqual(await self.grant_order(), ids)

    async def test_failed_freeze_leaves_job_running(self):
        long = self.add(4, est=3600, state="running", started=self.now)
        short = self.add(4)
        self.now += dibs.FREEZE_AFTER + 1
        self.ctl.return_value = False  # e.g. the scope just exited
        await self.sched.tick()
        self.assertEqual((long.state, short.state), ("running", "queued"))

    async def test_job_leaving_during_tick(self):
        slow = self.add(1, state="running", started=self.now)
        other = self.add(1, state="running", started=self.now)

        async def drain():  # the other client disconnects while we write to this one
            self.sched.jobs.pop(other.id, None)
        slow.writer.drain = drain
        self.now += 1000
        await self.sched.tick()
        self.assertTrue(slow.long)

    async def test_full_disk_does_not_stop_the_scheduler(self):
        long = self.add(4, est=3600, state="running", started=self.now)
        short = self.add(4)
        self.now += dibs.FREEZE_AFTER + 1
        with mock.patch.object(dibs, "LOG", "/dev/full"), contextlib.redirect_stderr(io.StringIO()) as err:
            await self.sched.tick()
            await self.sched.tick()
        self.assertEqual((long.state, short.state), ("frozen", "granted"))
        self.assertIn(f"frozen of job {long.id} not logged", err.getvalue())

    def test_disk_filling_mid_line_leaves_no_partial_line(self):
        j = self.add(1)
        self.sched.log(j, "submitted")
        size = os.path.getsize(dibs.LOG)
        limit = resource.getrlimit(resource.RLIMIT_FSIZE)
        resource.setrlimit(resource.RLIMIT_FSIZE, (size + 10, limit[1]))  # stands in for the last free bytes
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                self.sched.log(j, "granted")
        finally:
            resource.setrlimit(resource.RLIMIT_FSIZE, limit)
        self.sched.log(j, "started")
        with open(dibs.LOG) as f:
            self.assertEqual([json.loads(ln)["event"] for ln in f], ["submitted", "started"])

    def test_recover_thaws_and_skips_used_ids(self):
        listing = "dibs-7.scope loaded active running make\ndibs-12.scope loaded active running make\n"
        with mock.patch.object(dibs.subprocess, "run", return_value=mock.Mock(stdout=listing)):
            self.sched.recover()
        self.assertEqual([c.args for c in self.ctl.mock_calls],
                         [("thaw", "dibs-7.scope"), ("thaw", "dibs-12.scope")])
        self.assertEqual(self.sched.next_id, 13)

    def test_size(self):
        for n, want in ((512 << 20, "512M"), (GiB, "1G"), (4 * GiB, "4G"), (int(1.9 * GiB), "1.9G"), (1000 * GiB, "1000G")):
            self.assertEqual(dibs.size(n), want)

    def test_scope_cmd_old_and_new_systemd(self):
        for usage, expected in (("--expand-environment=BOOL", True), ("--scope", False)):
            with mock.patch.object(dibs.subprocess, "run", return_value=mock.Mock(stdout=usage)):
                cmd = dibs.scope_cmd("dibs-1", 2, GiB, ["echo", "$HOME"])
            self.assertEqual("--expand-environment=no" in cmd, expected)
            self.assertEqual(cmd[-3:], ["--", "echo", "$HOME"])

    def test_reserve_is_a_share_of_the_containers_ram(self):
        # In LXC /proc/meminfo is the container's, while sysconf reports the host's RAM.
        fake = "MemTotal:        6291456 kB\nMemFree:         5000000 kB\nMemAvailable:    5767168 kB\n"
        fresh = importlib.util.module_from_spec(importlib.util.spec_from_loader("dibs", _loader))
        with mock.patch("builtins.open", mock.mock_open(read_data=fake)):
            _loader.exec_module(fresh)
            self.assertEqual(fresh.MEM_RESERVE, 6 * GiB // 10)
            self.assertEqual(fresh.mem_available(), 5632 << 20)

    def test_8_config(self):
        cfg = os.path.join(self.tmp.name, "config.toml")
        with open(cfg, "w") as f:
            f.write("cpu_cap = 0\n")
        with mock.patch.object(dibs, "CONFIG", cfg):
            with self.assertRaises(SystemExit) as cm:
                dibs.load_config()
            self.assertIn("cpu_cap", str(cm.exception))
        with open(cfg, "w") as f:
            f.write('cpu_cap = 3\nmem_reserve = "2G"\nfreeze_after = "5s"\n')
        with mock.patch.object(dibs, "CONFIG", cfg):
            dibs.load_config()
        self.assertEqual(dibs.CPU_CAP, 3)
        self.assertEqual(dibs.MEM_RESERVE, 2 * GiB)
        self.assertEqual(dibs.FREEZE_AFTER, 5)

    def test_11_no_bus_exits(self):
        with mock.patch.object(dibs.os.path, "exists", return_value=False):
            with self.assertRaises(SystemExit) as cm:
                asyncio.run(dibs.daemon())
        self.assertIn("dbus-user-session", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
