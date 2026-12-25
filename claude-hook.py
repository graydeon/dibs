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
# Best effort, not a shell parser. Drop heredoc bodies, unless a shell runs them, then comments
# and quoted text, so that text which only mentions dibs run is not a call. Then match dibs run in
# command position: line start or after ; & | && || ( `, with assignments and words like time before it.
HEREDOC = re.compile(r"""^(.*(?<!<)<<-?[ \t]*(["']?)([\w.-]+)\2.*)\n(?:.*\n)*?[ \t]*\3[ \t]*$""", re.M)
SHELL = re.compile(r"(^|[;&|(])\s*(\S*/)?(ba|da|z)?sh\b[^;&|]*<<")
# In one pass, so that a quote in a comment or a # in quotes starts nothing.
QUOTED = re.compile(r"""\\.|(?<![^\s;&|()`])\#.*|'[^']*'|"((?:\\[\s\S]|[^"\\])*)\"""")
CALL = re.compile(r"""(^|[;&|(`])\s*
    ( \w+\+?=\S*\s+                                    # CC=clang
    | (time|timeout|env|nice|nohup|exec|command|if|then|else|elif|while|until|do|!|\{)\s+
      ((-\S+|\d\S*|[A-Z][A-Z0-9_]*)\s+)*               # their options: -k 5s 10m, -s KILL, -u VAR
    )*
    (\S*/)?dibs\s+run\b""", re.M | re.X)


def unquote(m):
    """What is left of a comment, an escaped character or a quoted string."""
    if m[0][0] in "#\\":
        return ""
    if re.fullmatch(r"[\w$~{}./+-]+", m[0][1:-1]):   # one plain word, such as "$HOME/.local/bin/dibs"
        return m[0][1:-1]
    # Double quotes still run $(...) and `...`.
    return "''" + "".join(re.findall(r"\$\([^)]*|`[^`]*", re.sub(r"\\.", "", m[1] or "")))


cmd = t.get("command", "").replace("\\\n", " ")
cmd = HEREDOC.sub(lambda m: m[0] if SHELL.search(m[1]) else m[1], cmd)
cmd = QUOTED.sub(unquote, cmd)
if e.get("tool_name") == "Bash" and not t.get("run_in_background") and CALL.search(cmd):
    # No permissionDecision: normal permission rules still judge the rewritten call.
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "updatedInput": {**t, "run_in_background": True},
        "additionalContext": "dibs run was moved to the background. Do not poll or tail it: "
            "when it exits you are re-invoked automatically with its full output and exit code.",
    }}))
