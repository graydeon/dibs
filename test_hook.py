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
]
MENTIONS = [
    "dibs ls",
    "grep 'dibs run' README.md",
    "cat > notes.md <<'E'\nit's inside a `dibs run` command\nE\ngh release create",
    "cat > job.sh <<E\ndibs run -- make\nE",
    "cat <<-\"END\"\n\tdibs run -- make\n\tEND",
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

    def test_background_call_is_left_alone(self):
        self.assertFalse(moved("dibs run -- make", run_in_background=True))


if __name__ == "__main__":
    unittest.main()
