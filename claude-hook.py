#!/usr/bin/env python3
"""Claude Code PreToolUse hook: `dibs run` must go through a background Bash call.

A background command re-invokes the agent when it exits, so the job's output and
exit code come back into the same thread as its next message. A foreground call
would block the turn and hit the Bash timeout, so a foreground call is rewritten to
a background one. The rewrite never grants permission.
"""
import json, re, sys

e = json.load(sys.stdin)
t = e.get("tool_input") or {}
# Drop heredoc bodies, unless a shell runs them, then quoted text, so that text which only
# mentions dibs run is not a call. Then match dibs run in command position (line start or
# after ; & | && || ( `).
HEREDOC = re.compile(r"""^(.*(?<!<)<<-?[ \t]*(["']?)([\w.-]+)\2.*)\n(?:.*\n)*?[ \t]*\3[ \t]*$""", re.M)
SHELL = re.compile(r"(^|[;&|(])\s*(\S*/)?(ba|da|z)?sh\b[^;&|]*<<")
cmd = HEREDOC.sub(lambda m: m[0] if SHELL.search(m[1]) else m[1], t.get("command", ""))
cmd = re.sub(r"'[^']*'|\"(\\.|[^\"\\])*\"", "''", cmd)
if (e.get("tool_name") == "Bash" and not t.get("run_in_background")
        and re.search(r"(^|[;&|(`]|\n)\s*(\S*/)?dibs\s+run\b", cmd, re.M)):
    # No permissionDecision: normal permission rules still judge the rewritten call.
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "updatedInput": {**t, "run_in_background": True},
        "additionalContext": "dibs run was moved to the background. Do not poll or tail it: "
            "when it exits you are re-invoked automatically with its full output and exit code.",
    }}))
