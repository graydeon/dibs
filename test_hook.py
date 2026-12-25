"""claude-hook.py moves real `dibs run` calls to the background and ignores mentions."""
import json
import os
import subprocess
import sys
import unittest

HOOK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "claude-hook.py")
CALLS = [
    "dibs run -- make",
    "cd src && ~/.local/bin/dibs run -- make",
    "echo \"it's\"; dibs run -- make",
    "cat <<'E' > notes\ntext\nE\ndibs run -- make",
    "cat <<E | tee notes && dibs run -- make\ntext\nE",
    "cat <<-E\n\ttext\n\tE\ndibs run -- make",
    "cat <<< word\ndibs run -- make",
    "bash <<'E'\ndibs run -- make\nE",
    "CC=clang CFLAGS='-O2 -g' dibs run -- make",
    "time dibs run -- make",
    "time -p dibs run -- make",
    "timeout 10m dibs run -- make",
    "timeout -k 5s -s KILL 10m dibs run -- make",
    "env -u CC CXX=g++ dibs run -- make",
    "if dibs run -- make; then echo ok; fi",
    "if true; then dibs run -- make; fi",
    "for t in a b; do dibs run -- make $t; done",
    "! dibs run -- make",
    "{ dibs run -- make; }",
    '"$HOME/.local/bin/dibs" run -- make',
    "'/opt/dibs' run -- make",
    'out="$(dibs run -- make)"',
    'echo "result: $(dibs run -- "make all")"',
    'echo "`dibs run -- make`"',
    "# don't rush\ndibs run -- 'make all'",
    "make clean  # it's stale\ndibs run -- 'make all'",
    "echo '# not a comment'; dibs run -- make",
    "echo it\\'s; dibs run -- 'make all'",
    "echo $((1<<n))\ndibs run -- make",
    "cat <<A <<B\na\nA\nb\nB\ndibs run -- make",
    "N=$(nproc) dibs run -- make",
    "if true\nthen\n\n  dibs run -- make\nfi",
    "cd src && \\\n  dibs run \\\n  --est 5m -- make",
]
MENTIONS = [
    "dibs ls",
    "grep 'dibs run' README.md",
    "cat > notes.md <<'E'\nit's inside a `dibs run` command\nE\ngh release create",
    "cat > job.sh <<E\ndibs run -- make\nE",
    "cat <<-\"END\"\n\tdibs run -- make\n\tEND",
    "# dibs run -- make",
    "make  # then; dibs run -- make",
    "echo time dibs run",
    "git commit -m \"it's slow; dibs run -- make\"",
    "git commit -m \"use \\`dibs run\\` here\"",
    "git commit -m \"$(cat <<'E'\nit's a note;\ndibs run -- make\nE\n)\"",
    "echo \"\\$(dibs run)\"",
    "cat <<A <<B\na\nA\ndibs run -- make\nB",
    "grep -n \"dibs\" run.log",
    "echo 'time' 'dibs run -- make'",
    "man dibs; echo $#; ls run",
]


def moved(command, **kw):
    event = {"tool_name": "Bash", "tool_input": {"command": command, **kw}}
    out = subprocess.run([sys.executable, HOOK], input=json.dumps(event), capture_output=True, text=True, check=True).stdout
    return bool(out) and json.loads(out)["hookSpecificOutput"]["updatedInput"] == {
        "command": command, **kw, "run_in_background": True}


class HookTests(unittest.TestCase):
    def test_calls_are_moved(self):
        for c in CALLS:
            with self.subTest(c):
                self.assertTrue(moved(c))

    def test_mentions_are_ignored(self):
        for c in MENTIONS:
            with self.subTest(c):
                self.assertFalse(moved(c))

    def test_odd_input_is_fast(self):
        for piece in ("\n", "A=1 ", "A=1\n", "A=1;", "time -k 5 ", "time -k 5\n", "$(", "`", '\\"', "\"'", "<<E ", "<<E\n",
                      "(sh ", ";a/", "&& "):
            for start in ("", '"', "cat <<E "):
                with self.subTest(start=start, piece=piece):
                    command = start + piece * (100_000 // len(piece))
                    out = subprocess.run([sys.executable, HOOK], input=json.dumps(
                        {"tool_name": "Bash", "tool_input": {"command": command}}), capture_output=True, text=True, timeout=5)
                    self.assertEqual((out.returncode, out.stdout), (0, ""))

    def test_background_call_is_left_alone(self):
        self.assertFalse(moved("dibs run -- make", run_in_background=True))


if __name__ == "__main__":
    unittest.main()
