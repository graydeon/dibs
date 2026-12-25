![dibs: heavy jobs take a number, short ones go first](assets/banner.png)

# dibs: a turn-based queue for heavy jobs on one machine

**Linux with systemd only.** It does not run on macOS, Windows or distributions without systemd; see [Requirements](#requirements).

AI agents and scripts happily start five `make -j16` at the same time and freeze the desktop. `dibs run` makes heavy commands (builds, test suites, video exports) wait for a license and run inside a capped systemd scope, so they take turns instead of all starting at once. Short jobs go first, and the machine stays usable.

If you only need a queue for shell commands, pueue and task-spooler are mature and worth a look. dibs is for one machine shared by people and agents: it caps each job's CPU and memory with cgroups, runs short jobs first, freezes a long job so a short one can get through, and its example hook keeps an agent from blocking on a foreground job.

A real run, with the CPU cap set to 2 and `freeze_after` to 5s: a long job holds both CPUs, a short job arrives, the long one is frozen, the short one runs, the long one is thawed. Both terminals' status lines are merged here in time order.

```
[dibs] ticket #1 (long lane), 0 ahead
[dibs] licensed after 0m00s: 2 cpus, 512M mem
[dibs] ticket #2 (short lane), 0 ahead
[dibs] frozen: short job #2 needs CPU
[dibs] licensed after 0m08s: 2 cpus, 512M mem
short-done
[dibs] exit 0 after 0m08s total
[dibs] thawed after 0m02s frozen in total
```

Measured on the author's desktop: 338 jobs in its first three days, 32 freezes, longest wait 17m35s.

## Requirements

- Linux with a systemd user session, cgroup v2, and the `cpu` and `memory` controllers delegated to the user manager. Debian 13 and recent Ubuntu do this by default. Check with `cat /sys/fs/cgroup/user.slice/user-$(id -u).slice/user@$(id -u).service/cgroup.controllers`.
- The user D-Bus session bus, which dibs needs to freeze and stop scopes. Desktop installs have it; on a minimal or server install run `sudo apt install dbus-user-session && systemctl --user daemon-reload && systemctl --user start dbus.socket` (Debian and Ubuntu). Without it, the installer stops and says so.
- Python 3.11 or newer. No other dependencies.

## Install

```bash
curl -fsSL https://raw.githubusercontent.com/graydeon/dibs/main/install.sh | bash
```

Or read it first: `curl -fsSLO https://raw.githubusercontent.com/graydeon/dibs/main/install.sh`, look at it, then `bash install.sh`.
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

## See the difference

`demo.py` starts four fake builds at once, each with one busy process per CPU, and keeps timing a small fixed task that stands in for a desktop app reacting to a key press. From a clone, with dibs installed:

```bash
./demo.py raw     # before: all four at once. Expect the machine to feel slow for a while
./demo.py dibs    # after: the same four through dibs run
```

On a clean 4-CPU Debian 13 VM, where the default cap is 2:

```
raw: 4 builds x 4 processes on 4 CPUs, done in 14s
  small task: 14 ms idle, 54 ms typical, 74 ms at worst (95th percentile)
dibs: 4 builds x 4 processes on 4 CPUs, done in 42s
  small task: 15 ms idle, 29 ms typical, 39 ms at worst (95th percentile)
```

The small task is about twice as fast under dibs. The price is throughput: the builds only get the capped CPUs, so here they took three times as long. The default cap leaves 2 threads free, which is half of a 4-CPU machine but an eighth of a 16-CPU one.

## Usage

```bash
dibs run --est 20m --cpus 8 --mem 16G -- make -j8
dibs run --long --cpus 8 --mem 8G -- 'ffmpeg -i talk.mov talk.mp4 && ffmpeg -i demo.mov demo.mp4'
dibs ls                  # queued and running jobs
dibs run --help          # shows this machine's CPU cap
```

- `--est` is the expected runtime (`90s`, `10m`, `2h`). `--cpus` and `--mem` are what the job reserves and is capped to. Defaults: `--est 10m --cpus 4 --mem 4G` (`--cpus` defaults to the cap if that is below 4, `--mem` to half the RAM if that is below 4G). The numbers above suit a 16-thread, 32 GB machine; more CPUs than the cap or more memory than the machine can grant is an error.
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
- One machine. It is not a cluster scheduler.
- Memory is checked against what is free at the moment of the grant. Jobs granted seconds apart can together ask for more than the machine has, because the first has not allocated its share yet. Each is still held to its own `MemoryMax`.
- A job that asks for more memory than total RAM minus the reserve can never run, so it is refused with exit code 1. One that asks for more than is free right now waits until it is, and says so if that is the case when it is submitted.

## Tests

`python3 -m unittest` runs everything, in about 20 seconds. `test_dibs.py` checks the scheduler decisions with systemd mocked. `test_integration.py` runs a private daemon with real clients and scopes; it uses its own socket and scope names, so an installed dibsd is not touched, and it is skipped where there is no systemd user session.

Also by me: [homenet](https://github.com/graydeon/homenet) · [sbx](https://github.com/graydeon/sbx) · [Mousa](https://github.com/graydeon/mousa)

## License

MIT
