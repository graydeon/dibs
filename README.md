![dibs: heavy jobs take a number, short ones go first](assets/banner.png)

# dibs: a queue for heavy commands on one Linux machine

For people who run several coding agents on one Linux computer, where the builds and tests they start together run it out of memory. Put `dibs run` in front of a heavy command: it waits for its turn, then runs with a hard CPU and memory limit. Short jobs go first, and a long job is frozen to let one through. No root. **Linux with systemd only**, one user.

![Two terminals. A long build runs under dibs; a short build arrives, the long one is frozen, the short one finishes, the long one carries on.](assets/demo.gif)

Two real builds on a 4-CPU machine. `freeze_after` is set to 5s here to keep the recording short; the default is 20s.

```bash
curl -fsSL https://raw.githubusercontent.com/graydeon/dibs/main/install.sh | bash
dibs run --est 10m --cpus 2 --mem 2G -- make -j2
```

## Do you need it?

If your only problem is a slow desktop while builds use the CPU, **no: use `nice -n19 make`.** It needs no install, and in the test below it kept the machine about as responsive as dibs did, without making the builds wait. dibs is for jobs that do not fit in memory together, and for short jobs stuck behind long ones in a queue.

| 4-CPU, 4 GB Debian 13 VM, no swap | nothing | `nice -n19` | `flock`, one at a time | dibs, default | dibs, `cpu_cap = 4` |
|---|---|---|---|---|---|
| Four builds at once: all done after | 97 s | 97 s | 102 s | **156 s** | 89 s |
| `git status` meanwhile (10 ms when idle) | 37 ms | 14 ms | 22 ms | 9 ms | 13 ms |
| Short build, started during a long one: done after | 9 s | 6 s | 61 s | 31 s | 29 s |
| Four 1.3 GB jobs beside a 500 MB program: finished | 2 of 4 | 2 of 4 | 4 of 4, 57 s | 4 of 4, 30 s | not run |

Medians of three runs; builds are zstd 1.5.7 with `make -j4` (`-j2` under default dibs). In the last row the kernel killed the other two jobs. dibs does worse when two jobs that do not fit start together, or when `--mem` is too low: see [Limits](#limits). The default cap leaves 2 CPU threads free, which is half of this machine and costs that much speed; on 16 threads it is an eighth. [bench.py](bench.py) is the test, and `./demo.py raw`, `nice` and `dibs` are a one-minute version.

## Similar tools

- [Robosled](https://github.com/robosled/robosled) is the better choice for most people: macOS, Linux and WSL2, no daemon, learns how much memory each command needs, reruns a job when memory runs short, and has plugins for Claude Code and Codex.
- [pueue](https://github.com/Nukesor/pueue) is a mature, cross-platform command queue with groups, dependencies, and pause and resume by hand. [task-spooler](https://github.com/justanhduc/task-spooler) is a smaller one.
- [agent-jobq](https://github.com/AmirrezaYousefzadeh/agent-jobq) also freezes jobs, goes by the memory they really use, and serves several users. It needs root.
- `nice`, `flock`, a lower `make -j` and `systemd-run --user --scope -p MemoryMax=2G` are already installed.

What dibs adds: a CPU and a memory limit on every job, and freezing a long job for a short one, without root.

## Requirements

- Linux with a systemd user session, cgroup v2, and the `cpu` and `memory` controllers delegated to the user manager. Debian 13 and recent Ubuntu do this by default. Check with `cat /sys/fs/cgroup/user.slice/user-$(id -u).slice/user@$(id -u).service/cgroup.controllers`.
- The user D-Bus session bus, which dibs needs to freeze and stop scopes. Desktop installs have it; on a minimal or server install run `sudo apt install dbus-user-session && systemctl --user daemon-reload && systemctl --user start dbus.socket` (Debian and Ubuntu). Without it, the installer stops and says so.
- Python 3.11 or newer. No other dependencies.

## Install

The line at the top installs it. To read it first: `curl -fsSLO https://raw.githubusercontent.com/graydeon/dibs/main/install.sh`, look at it, then `bash install.sh`.
From a clone: `git clone https://github.com/graydeon/dibs && cd dibs && ./install.sh`.

Manual install:

```bash
install -Dm755 dibs ~/.local/bin/dibs        # ~/.local/bin must be on PATH
install -Dm644 dibsd.service ~/.config/systemd/user/dibsd.service
systemctl --user daemon-reload
systemctl --user enable --now dibsd
dibs run --est 1m --cpus 1 --mem 512M -- echo ok
```

To update, run the installer again. Running jobs survive the daemon restart; queued ones exit 1 and have to be submitted again. When updating from v0.1.0, wait until `dibs ls` says `idle`: its running jobs lose their exit code.

On a machine without a desktop login, run `sudo loginctl enable-linger $USER` once so the user session (and the daemon) keeps running after you log out.

### Uninstall

```bash
systemctl --user disable --now dibsd; rm -f ~/.local/bin/dibs ~/.config/systemd/user/dibsd.service; systemctl --user daemon-reload
```

Running jobs finish. The job log (`~/.local/state/dibsq`) and your config (`~/.config/dibs`) are left in place; delete them if you do not want them.

## Usage

```bash
dibs run --est 20m --cpus 8 --mem 16G -- make -j8
dibs run --long --cpus 8 --mem 8G -- 'ffmpeg -i talk.mov talk.mp4 && ffmpeg -i demo.mov demo.mp4'
dibs ls                  # queued and running jobs
dibs run --help          # shows this machine's CPU cap
```

- `--est` is the expected runtime (`90s`, `10m`, `2h`). `--cpus` and `--mem` are what the job reserves and is capped to. Defaults: `--est 10m --cpus 4 --mem 4G`, less on a small machine. The numbers above suit 16 threads and 32 GB; more CPUs than the cap or more memory than the machine can grant is an error.
- `--long` puts the job in the long lane whatever its estimate. `--label` names it in `dibs ls`.
- A single argument that is not a program runs through `bash -c`.
- A `dibs run` inside a job does not queue again: it runs at once, under the outer job's license and caps.
- Do not queue long-running servers. Run those as their own units.

## How results come back

`dibs run` holds a ticket open with the daemon, waits for its license, then runs the command itself inside `dibs-<id>.scope` with `CPUQuota` set to the CPUs requested, `MemoryHigh` to the memory requested and `MemoryMax` to 1.5 times that. Stdout, stderr and the exit code are the command's own, so whatever called `dibs run` gets the result directly. dibs's own status lines go to stderr with the prefix `[dibs]`.

When the command exits, anything it left running in its scope is stopped. If the client dies (Ctrl-C, killed, terminal closed), the daemon stops its scope, thawing it first if frozen, and frees the license. To let a job outlive its terminal, start it with `nohup dibs run ... &`.

If the daemon stops or crashes, running commands carry on, and `dibs run` still returns their output and exit code. Frozen ones are thawed when the daemon stops, or when it starts again after a crash. The restarted daemon does not count these leftover jobs against the CPU cap, and does not stop one whose client is killed outright (`kill -9`). Jobs still in the queue exit 1 without running.

## Policy

The timings below are the defaults; see Config.

- Capacity is counted from what jobs request, not measured load. Running jobs together may request up to the CPU cap. A job is also only granted if `MemAvailable` minus its request stays at or above the memory reserve.
- Short lane: `--est` up to 15m. Short jobs go first. A long job that has waited 30m counts as short.
- A job that runs past 1.5 times its estimate plus 2m moves to the long lane, and the client prints a note.
- Freezing: if a short job has waited 20s for CPU, the newest running long job is frozen with the cgroup freezer. Its memory stays allocated. It is thawed when no short job is waiting for CPU; one that waits for memory does not count, since freezing frees none. While any job is frozen, no new long job starts, so a newer one cannot take its CPUs. A job is never frozen for more than 60m in total.
- Backfill: smaller jobs further down the queue may start ahead of a bigger head job, until the head has waited 10m. If nothing is running they may still start, because then the head is waiting for memory that dibs does not control.

Every event is logged as one JSON line to `~/.local/state/dibsq/jobs.jsonl`. If that write fails, for example on a full disk, the line is lost and the daemon says so on stderr (`journalctl --user -u dibsd`); jobs are not affected.

## Config

None is needed. The CPU cap defaults to the thread count minus 2 (at least 1), and the memory reserve to 10% of RAM. To change those or the lane timings above, copy [config.example.toml](https://raw.githubusercontent.com/graydeon/dibs/main/config.example.toml) to `~/.config/dibs/config.toml`, edit it, and run `systemctl --user restart dibsd`. An unknown key or bad value stops dibs with a message naming the key.

## Agents

An agent calling `dibs run` in the foreground blocks until the job ends and then gets its output and exit code, within whatever tool timeout it has.

For Claude Code, [claude-hook.py](https://raw.githubusercontent.com/graydeon/dibs/main/claude-hook.py) is an example PreToolUse hook. The installer does not install it: download it and make it executable (`chmod +x`). It rewrites a `dibs run` that is not a background Bash call to use `run_in_background: true`, without granting permission. It reads the command with patterns, not a shell parser, so it is best effort: it sees through assignments, `time`, `timeout`, `env`, `if`, quotes and comments, but not a call inside a script, `bash -c '...'` or `eval`. Claude Code re-invokes the agent when a background command exits, so the job's full output arrives as its next message, with no polling and no tool timeout. Add it to `~/.claude/settings.json`:

```json
{
  "hooks": {
    "PreToolUse": [
      { "matcher": "Bash", "hooks": [{ "type": "command", "command": "/path/to/claude-hook.py" }] }
    ]
  }
}
```

## Limits

- It only governs jobs started through `dibs run`. Other processes are invisible to it, apart from the live memory check.
- **Jobs that start together can still run out of memory.** Memory is checked against what is free at the moment of the grant, and a job granted a second ago has not used its share yet. In the test machine above, four jobs that each asked for 1.8 GB and used 1.7 GB were granted two at a time; the kernel killed two of the four. For such jobs, ask for enough `--cpus` that only one fits under the cap.
- **Ask for enough `--mem`.** A job that needs more than it asked for is slowed, and without swap it can all but stop instead of failing: four 1.3 GB jobs started with `--mem 600M` had not finished after 3 minutes.
- A frozen job keeps its memory.
- `--est` is taken on trust. A wrong one puts the job in the wrong lane until it overruns.
- A job that asks for more memory than total RAM minus the reserve can never run, so it is refused with exit code 1. One that asks for more than is free right now waits until it is, and says so if that is the case when it is submitted.

## Tests

`python3 -m unittest` runs everything, in about 20 seconds. `test_dibs.py` checks the scheduler decisions with systemd mocked. `test_integration.py` runs a private daemon with real clients and scopes; it uses its own socket and scope names, so an installed dibsd is not touched, and it is skipped where there is no systemd user session.

Also by me: [homenet](https://github.com/graydeon/homenet) · [sbx](https://github.com/graydeon/sbx) · [Mousa](https://github.com/graydeon/mousa)

## License

MIT
