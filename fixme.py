#!/usr/bin/env python3
"""fixme — analyze the output of the last failed command with pi, inside herdr.

Workflow:
  1. Verify we are running inside a herdr-managed pane (HERDR_ENV=1).
  2. Read the last command from the shell history (skipping fixme itself).
  3. Read the current pane's output buffer via `herdr pane read` and slice it
     from the command invocation to the end of the buffer.
  4. Open a new herdr tab.
  5. Start an interactive pi session in that tab and prompt it to analyze the
     command output (assumed to contain an error). The user continues from
     there.

Usage:
  fixme              # infer the last command from shell history
  fixme -- CMD...    # explicitly pass the command instead of using history
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TOOL_NAME = "fixme"
PI_MODEL = "gpt-5.6-sol"
BUFFER_LINES = 4000
FALLBACK_TAIL_LINES = 400


def die(msg: str, code: int = 1) -> "NoReturn":  # noqa: F821
    print(f"{TOOL_NAME}: error: {msg}", file=sys.stderr)
    sys.exit(code)


# ---------------------------------------------------------------------------
# herdr CLI helpers
# ---------------------------------------------------------------------------

def herdr_raw(*args: str) -> str:
    """Run a herdr CLI command and return its raw stdout."""
    exe = shutil.which("herdr")
    if not exe:
        die("`herdr` binary not found in PATH")
    proc = subprocess.run(
        [exe, *args], capture_output=True, text=True
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        die(f"`herdr {' '.join(args)}` failed: {detail}")
    return proc.stdout


def herdr(*args: str) -> dict:
    """Run a herdr CLI command and return the parsed JSON result."""
    out = herdr_raw(*args).strip()
    if not out:
        return {}
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        die(f"unexpected non-JSON output from `herdr {' '.join(args)}`:\n{out[:500]}")
    return data.get("result", data)


def require_herdr_env() -> tuple[str, str]:
    if os.environ.get("HERDR_ENV") != "1":
        die("not running inside herdr (HERDR_ENV != 1)")
    workspace = os.environ.get("HERDR_WORKSPACE_ID")
    pane = os.environ.get("HERDR_PANE_ID")
    if not workspace or not pane:
        die("herdr pane context missing (HERDR_WORKSPACE_ID / HERDR_PANE_ID)")
    return workspace, pane


# ---------------------------------------------------------------------------
# Shell history
# ---------------------------------------------------------------------------

def _unmetafy(data: bytes) -> bytes:
    """Undo zsh histfile metafication (0x83 escape, next byte XOR 0x20)."""
    out = bytearray()
    i = 0
    while i < len(data):
        b = data[i]
        if b == 0x83 and i + 1 < len(data):
            out.append(data[i + 1] ^ 0x20)
            i += 2
        else:
            out.append(b)
            i += 1
    return bytes(out)


def _history_file() -> Path | None:
    hist = os.environ.get("HISTFILE")
    if hist and Path(hist).expanduser().is_file():
        return Path(hist).expanduser()
    shell = Path(os.environ.get("SHELL", "")).name
    home = Path.home()
    candidates: list[Path] = []
    if shell == "zsh":
        candidates = [home / ".zsh_history", home / ".histfile"]
    elif shell == "bash":
        candidates = [home / ".bash_history"]
    elif shell == "fish":
        candidates = [home / ".local/share/fish/fish_history"]
    else:
        candidates = [home / ".zsh_history", home / ".bash_history"]
    for c in candidates:
        if c.is_file():
            return c
    return None


def _parse_zsh_history(raw: bytes) -> list[str]:
    text = _unmetafy(raw).decode("utf-8", errors="replace")
    entries: list[str] = []
    ext_re = re.compile(r"^: \d+:\d+;(.*)$", re.DOTALL)
    current: str | None = None
    for line in text.split("\n"):
        m = ext_re.match(line)
        if m:
            if current is not None:
                entries.append(current)
            current = m.group(1)
        elif current is not None and current.endswith("\\"):
            # multiline entry continuation
            current = current[:-1] + "\n" + line
        elif current is not None:
            entries.append(current)
            current = line  # non-extended format line
        else:
            current = line
    if current is not None:
        entries.append(current)
    return [e.strip() for e in entries if e.strip()]


def _parse_fish_history(raw: bytes) -> list[str]:
    entries = []
    for line in raw.decode("utf-8", errors="replace").split("\n"):
        if line.startswith("- cmd: "):
            entries.append(line[len("- cmd: "):].strip())
    return entries


def _parse_bash_history(raw: bytes) -> list[str]:
    return [
        l.strip()
        for l in raw.decode("utf-8", errors="replace").split("\n")
        if l.strip() and not re.match(r"^#\d+$", l.strip())
    ]


def _last_command_from_atuin() -> str | None:
    """Prefer atuin: it records commands immediately (zsh only flushes its
    histfile on shell exit) and can scope to the current shell session."""
    exe = shutil.which("atuin")
    if not exe:
        return None
    argsets = [["history", "list", "--cmd-only", "--session"]] if os.environ.get(
        "ATUIN_SESSION"
    ) else []
    argsets.append(["history", "list", "--cmd-only"])
    for args in argsets:
        proc = subprocess.run([exe, *args], capture_output=True, text=True)
        if proc.returncode != 0:
            continue
        entries = [l for l in proc.stdout.split("\n") if l.strip()]
        for entry in reversed(entries):
            words = entry.split()
            first_word = Path(words[0]).name if words else ""
            if first_word == TOOL_NAME:
                continue
            return entry.strip()
    return None


def last_command_from_history() -> str:
    cmd = _last_command_from_atuin()
    if cmd:
        return cmd
    hist = _history_file()
    if hist is None:
        die(
            "could not locate a shell history file; "
            f"pass the command explicitly: {TOOL_NAME} -- <command...>"
        )
    raw = hist.read_bytes()
    name = hist.name
    if "zsh" in name or "histfile" in name.lower():
        entries = _parse_zsh_history(raw)
    elif "fish" in name:
        entries = _parse_fish_history(raw)
    else:
        entries = _parse_bash_history(raw)

    for entry in reversed(entries):
        first_word = Path(entry.split()[0]).name if entry.split() else ""
        if first_word == TOOL_NAME:
            continue  # skip our own invocation(s)
        return entry
    die(
        "no usable command found in shell history; "
        f"pass it explicitly: {TOOL_NAME} -- <command...>"
    )


# ---------------------------------------------------------------------------
# Pane buffer
# ---------------------------------------------------------------------------

def read_pane_buffer(pane_id: str) -> str:
    out = herdr_raw(
        "pane", "read", pane_id,
        "--source", "recent-unwrapped",
        "--lines", str(BUFFER_LINES),
        "--format", "text",
    )
    # `herdr pane read` may emit either a JSON envelope with a `text` field
    # or the pane text directly; accept both.
    stripped = out.strip()
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
            data = data.get("result", data)
            if isinstance(data, dict) and isinstance(data.get("text"), str):
                return data["text"]
        except json.JSONDecodeError:
            pass
    if not stripped:
        die("pane read returned no text")
    return out


def slice_output(buffer: str, command: str) -> str:
    """Extract output from the last invocation of `command` to the end of the
    buffer, trimming our own fixme invocation off the tail."""
    lines = buffer.split("\n")

    # Trim trailing lines belonging to the fixme invocation itself.
    end = len(lines)
    for i in range(len(lines) - 1, -1, -1):
        if re.search(rf"(^|[\s;&|]){re.escape(TOOL_NAME)}(\s|$)", lines[i]):
            end = i
            break

    # Find the last prompt line containing the command before `end`.
    needle = command.split("\n")[0].strip()
    start = None
    for i in range(end - 1, -1, -1):
        if needle and needle in lines[i]:
            start = i
            break

    if start is None:
        # Fallback: just take the tail of the buffer.
        tail = lines[max(0, end - FALLBACK_TAIL_LINES):end]
        return "\n".join(tail).strip()

    return "\n".join(lines[start:end]).strip()


# ---------------------------------------------------------------------------
# pi session in a new tab
# ---------------------------------------------------------------------------

def write_context_file(command: str, cwd: str, output: str) -> Path:
    fd, path = tempfile.mkstemp(prefix="fixme-", suffix=".md")
    with os.fdopen(fd, "w") as f:
        f.write(
            f"# fixme context\n\n"
            f"## Command\n\n```\n{command}\n```\n\n"
            f"## Working directory\n\n`{cwd}`\n\n"
            f"## Terminal output (from command launch to end of buffer)\n\n"
            f"```\n{output}\n```\n"
        )
    return Path(path)


def open_pi_tab(workspace_id: str, command: str, context_file: Path, cwd: str) -> None:
    tab = herdr(
        "tab", "create",
        "--workspace", workspace_id,
        "--cwd", cwd,
        "--label", "fixme",
        "--focus",
    )
    root_pane = tab.get("root_pane") or {}
    pane_id = root_pane.get("pane_id")
    tab_id = (tab.get("tab") or {}).get("tab_id", "?")
    if not pane_id:
        die(f"tab created ({tab_id}) but no root pane id returned")

    agent_name = f"fixme-{int(time.time()) % 100000}"
    herdr(
        "agent", "start", agent_name, "--kind", "pi", "--pane", pane_id,
        "--", "--model", PI_MODEL,
    )

    prompt = (
        f"I just ran this command and it appears to have failed:\n\n"
        f"    {command}\n\n"
        f"The full terminal output (from the command launch to the end of the "
        f"buffer) is saved in {context_file}. Read that file, analyze the "
        f"output, identify the error and its root cause, and propose a fix. "
        f"Do not change any files yet — report your findings and wait for my "
        f"go-ahead."
    )
    herdr("agent", "prompt", agent_name, prompt)

    print(f"{TOOL_NAME}: pi session '{agent_name}' started in tab {tab_id}")
    print(f"{TOOL_NAME}: context saved to {context_file}")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main() -> None:
    args = sys.argv[1:]
    if args and args[0] in ("-h", "--help"):
        print(__doc__.strip())
        return

    workspace_id, pane_id = require_herdr_env()

    if args:
        if args[0] == "--":
            args = args[1:]
        if not args:
            die(f"no command given after --; usage: {TOOL_NAME} -- <command...>")
        command = " ".join(args)
    else:
        command = last_command_from_history()

    buffer = read_pane_buffer(pane_id)
    output = slice_output(buffer, command)
    if not output:
        die("could not extract any output from the pane buffer")

    cwd = os.getcwd()
    context_file = write_context_file(command, cwd, output)
    open_pi_tab(workspace_id, command, context_file, cwd)


if __name__ == "__main__":
    main()
