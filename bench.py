#!/usr/bin/env python3
"""Compare dibs with the plain tools. Linux, systemd user session, no root.

  bench.py builds MODE   four real `make` builds of zstd at once
  bench.py short MODE    one long build is running, then a short one arrives
  bench.py memory MODE   four jobs that each fill 1.3 GB, on a 4 GB machine, beside an "editor" holding 500 MB
  bench.py all N         every mode of all three, N rounds, order rotated each round

Run it in a throwaway VM, not on your own machine: it rewrites ~/.config/dibs/config.toml, restarts dibsd,
and `memory` calls sudo to count the kernel's kills.

Prints one JSON line per run. While the work runs, two small things are timed about four times a second:
  shell  `git status` in the same login session as the work (what an agent or a person in a terminal feels)
  app    a fixed piece of arithmetic in its own systemd scope (what another desktop app feels)
"""
import json, os, shutil, statistics, subprocess, sys, tempfile, time

HOME = os.path.expanduser("~")
SRC = f"{HOME}/src/zstd-1.5.7"
DIBS = f"{HOME}/.local/bin/dibs"
CONFIG = f"{HOME}/.config/dibs/config.toml"
SCOPE = ["systemd-run", "--user", "--scope", "--quiet", "--collect"]
QUIET = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def make(tree, j):
    return ["make", "-C", f"{tree}/programs", f"-j{j}", "zstd"]


def dibs(cpus, est, *cmd, mem="1G", long=False):
    return [DIBS, "run", "--est", est, "--cpus", str(cpus), "--mem", mem, *(["--long"] if long else []), "--", *cmd]


BUILDS = {   # mode: command for one build
    "idle": lambda t: ["sleep", "20"],
    "raw": lambda t: make(t, 4),
    "nice": lambda t: ["nice", "-n19", *make(t, 4)],
    "low-j": lambda t: make(t, 1),
    "flock": lambda t: ["flock", "/tmp/bench.lock", *make(t, 4)],
    "slice-quota": lambda t: [*SCOPE, "--slice=bench.slice", *make(t, 4)],
    "slice-idle": lambda t: [*SCOPE, "--slice=bench.slice", *make(t, 4)],
    "dibs": lambda t: dibs(2, "5m", *make(t, 2)),
    "dibs-cap4": lambda t: dibs(4, "5m", *make(t, 4)),
}
def long_job(t, j):
    return ["make", "-C", t, "-f", "long.mk", f"-j{j}"]


def short_job(t, j):   # zstd's decompression library: 13 CPU seconds, against about 240 for the long job
    return ["make", "-C", f"{t}/lib", f"-j{j}", "ZSTD_LIB_COMPRESSION=0", "ZSTD_LEGACY_SUPPORT=0", "libzstd.a"]


SHORT = {   # mode: (long command, short command)
    "raw": lambda a, b: (long_job(a, 4), short_job(b, 4)),
    "nice": lambda a, b: (["nice", "-n19", *long_job(a, 4)], short_job(b, 4)),
    "flock": lambda a, b: (["flock", "/tmp/bench.lock", *long_job(a, 4)], ["flock", "/tmp/bench.lock", *short_job(b, 4)]),
    "dibs": lambda a, b: (dibs(2, "1h", *long_job(a, 2)), dibs(2, "1m", *short_job(b, 2))),
    "dibs-cap4": lambda a, b: (dibs(4, "1h", *long_job(a, 4)), dibs(4, "1m", *short_job(b, 4))),
}
HOG = "import sys,time\nb=bytearray()\nfor _ in range({mb}//50): b+=b'x'*(50<<20); time.sleep(.1)\ntime.sleep({hold})"


def hog(mb, hold=10):
    return [sys.executable, "-c", HOG.format(mb=mb, hold=hold)]


MEMORY = {
    "raw": lambda: hog(1300),
    "nice": lambda: ["nice", "-n19", *hog(1300)],
    "flock": lambda: ["flock", "/tmp/bench.lock", *hog(1300)],
    "dibs": lambda: dibs(1, "1m", *hog(1300), mem="1400M"),              # two at a time under the default cap of 2
    "dibs-race": lambda: dibs(1, "1m", *hog(1700), mem="1800M"),         # honest, but two do not fit beside the editor
    "dibs-too-little": lambda: dibs(1, "1m", *hog(1300), mem="600M"),    # asks for less than it uses
}


def cap(n):
    if n is None:
        if os.path.exists(CONFIG):
            os.unlink(CONFIG)
    else:
        os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
        with open(CONFIG, "w") as f:
            f.write(f"cpu_cap = {n}\n")
    subprocess.run(["systemctl", "--user", "restart", "dibsd"], check=True)


APP = """
import time
while True:
    t = time.perf_counter()
    for _ in range(500_000): pass
    print((time.perf_counter() - t) * 1000, flush=True)
    time.sleep(.25)
"""


class Probes:
    def __enter__(self):
        self.shell, self.out = [], tempfile.TemporaryFile("w+")
        self.app = subprocess.Popen([*SCOPE, sys.executable, "-c", APP], stdout=self.out, stderr=subprocess.DEVNULL)
        return self

    def step(self):
        t = time.perf_counter()
        subprocess.run(["git", "-C", SRC, "status", "--short"], **QUIET)
        self.shell.append((time.perf_counter() - t) * 1000)
        time.sleep(.25)

    def __exit__(self, *_):
        self.app.kill()
        self.app.wait()

    def result(self):
        self.out.seek(0)
        app = [float(x) for x in self.out.read().split()]
        return {name: {"median": round(statistics.median(v)), "p95": round(sorted(v)[int(len(v) * .95)]),
                       "max": round(max(v)), "n": len(v)} for name, v in (("shell_ms", self.shell), ("app_ms", app))}


def trees(n):
    base = tempfile.mkdtemp(prefix="bench-", dir=HOME)
    return base, [shutil.copytree(SRC, f"{base}/{i}", ignore=shutil.ignore_patterns(".git")) for i in range(n)]


def watch(p, start, procs, limit=600):
    """Seconds until each process ended, probing meanwhile."""
    ends = {}
    while len(ends) < len(procs) and time.time() - start < limit:
        p.step()
        for i, b in enumerate(procs):
            if i not in ends and b.poll() is not None:
                ends[i] = round(time.time() - start, 1)
    for b in procs:
        if b.poll() is None:
            b.terminate()
            b.wait()
    return [ends.get(i) for i in range(len(procs))]


def builds(mode):
    subprocess.run(["systemctl", "--user", "set-property", "--runtime", "bench.slice",
                    *(["CPUQuota=200%", "CPUWeight="] if mode == "slice-quota" else ["CPUQuota=", "CPUWeight=idle"])],
                   check=True)
    base, ts = trees(4)
    start = time.time()
    with Probes() as p:
        procs = [subprocess.Popen(BUILDS[mode](t), **QUIET) for t in ts]
        ends = watch(p, start, procs)
    shutil.rmtree(base)
    return {"finished_s": ends, "all_s": max(e or 9999 for e in ends), "codes": [b.returncode for b in procs], **p.result()}


def short(mode):
    base, (a, b) = trees(2)
    with open(f"{a}/long.mk", "w") as f:   # the zstd program built three times over
        f.write("all: ; +for i in 1 2 3; do $(MAKE) -C programs clean; $(MAKE) -C programs zstd; done\n")
    with Probes() as p:
        la, sb = SHORT[mode](a, b)
        start = time.time()
        long_ = subprocess.Popen(la, **QUIET)
        while time.time() - start < 10:
            p.step()
        s0 = time.time()
        quick = subprocess.Popen(sb, **QUIET)
        while quick.poll() is None:
            p.step()
        took = round(time.time() - s0, 1)
        ends = watch(p, start, [long_])
    shutil.rmtree(base)
    return {"short_s": took, "long_s": ends[0], "codes": [quick.returncode, long_.returncode], **p.result()}


def memory(mode):
    kills = "journalctl -k -b --no-pager -o cat 2>/dev/null | grep -c 'Killed process'"

    def count():
        return int(subprocess.run(["sudo", "sh", "-c", kills], capture_output=True, text=True).stdout or 0)

    before = count()
    editor = subprocess.Popen(hog(500, hold=9999))
    time.sleep(3)
    start = time.time()
    with Probes() as p:
        procs = [subprocess.Popen(MEMORY[mode](), **QUIET) for _ in range(4)]
        ends = watch(p, start, procs, limit=180)
    alive = editor.poll() is None
    editor.kill()
    editor.wait()
    codes = [b.returncode for b in procs]
    return {"finished_s": ends, "ok": sum(e is not None and c == 0 for e, c in zip(ends, codes)), "codes": codes,
            "oom_kills": count() - before, "editor_alive": alive, **p.result()}


KINDS = {"builds": (BUILDS, builds), "short": (SHORT, short), "memory": (MEMORY, memory)}


def one(kind, mode, **extra):
    cap(4 if mode.endswith("cap4") else None)
    with open("/proc/stat") as f:
        steal0, total0 = (lambda v: (v[7], sum(v[:8])))([int(x) for x in f.readline().split()[1:]])
    r = KINDS[kind][1](mode)
    with open("/proc/stat") as f:
        steal1, total1 = (lambda v: (v[7], sum(v[:8])))([int(x) for x in f.readline().split()[1:]])
    print(json.dumps({"kind": kind, "mode": mode, **extra, **r,
                      "steal_pct": round(100 * (steal1 - steal0) / (total1 - total0), 1)}), flush=True)


if len(sys.argv) != 3 or sys.argv[1] not in [*KINDS, "all"]:
    sys.exit(__doc__)
if sys.argv[1] == "all":
    for r in range(int(sys.argv[2])):
        for kind, (modes, _) in KINDS.items():
            ms = list(modes)
            for m in ms[r % len(ms):] + ms[:r % len(ms)]:
                one(kind, m, round=r + 1)
else:
    one(sys.argv[1], sys.argv[2])
