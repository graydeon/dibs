#!/usr/bin/env python3
"""Compare responsiveness under dibs, under plain nice, and with neither.

  ./demo.py raw     four builds at once, each with one busy process per CPU
  ./demo.py nice    the same four builds under `nice -n19`
  ./demo.py dibs    the same four builds through `dibs run`

While they run, a small fixed piece of work is timed over and over. It stands in
for a desktop app reacting to a key press.
"""
import os, statistics, subprocess, sys, time

JOBS = 4
CPUS = len(os.sched_getaffinity(0))
WORK = f"""
import os
for _ in range({CPUS}):
    if os.fork() == 0:
        for _ in range(60_000_000): pass
        os._exit(0)
for _ in range({CPUS}): os.wait()
"""


def probe():
    t = time.perf_counter()
    for _ in range(500_000):
        pass
    return (time.perf_counter() - t) * 1000


if sys.argv[1:] not in (["raw"], ["nice"], ["dibs"]):
    sys.exit(__doc__)
build = [sys.executable, "-c", WORK]
if sys.argv[1] == "nice":
    build = ["nice", "-n19", *build]
if sys.argv[1] == "dibs":
    build = ["dibs", "run", "--est", "1m", "--cpus", str(max(1, (CPUS - 2) // 2)), "--mem", "256M", "--", *build]

idle = statistics.median(probe() for _ in range(50))
start, times = time.time(), []
builds = [subprocess.Popen(build, stderr=subprocess.DEVNULL) for _ in range(JOBS)]
while any(b.poll() is None for b in builds):
    times.append(probe())
    time.sleep(0.05)
if any(b.returncode for b in builds):
    sys.exit("a build failed; is dibs installed and running?")
times.sort()
print(f"{sys.argv[1]}: {JOBS} builds x {CPUS} processes on {CPUS} CPUs, done in {time.time() - start:.0f}s")
print(f"  small task: {idle:.0f} ms idle, {statistics.median(times):.0f} ms typical, "
      f"{times[int(len(times) * 0.95)]:.0f} ms at worst (95th percentile)")
