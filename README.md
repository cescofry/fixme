# fixme

A tiny terminal tool for [Herdr](https://herdr.dev): when a command fails, run
`fixme` and it hands the command plus its terminal output to an interactive
[pi](https://github.com/badlogic/pi-mono) session in a fresh Herdr tab, ready
to diagnose the error.

## How it works

1. Verifies it is running inside a Herdr-managed pane (`HERDR_ENV=1`);
   otherwise it exits with an error.
2. Reads the last command from shell history — preferring
   [atuin](https://atuin.sh) scoped to the current shell session (atuin
   records commands immediately, while zsh only flushes its histfile on shell
   exit), falling back to parsing the zsh/bash/fish history file. Its own
   invocations are skipped.
3. Reads the current pane's output buffer via `herdr pane read` and slices it
   from the command launch to the end of the buffer (trimming the `fixme`
   invocation itself).
4. Saves the command, working directory, and captured output to a context
   file in the temp directory.
5. Opens a new Herdr tab in the same working directory, starts a pi session
   in it (model set by the `PI_MODEL` constant), and prompts it to analyze
   the output, identify the root cause, and propose a fix — without changing
   any files until you give the go-ahead.

From the new tab you decide what to do with the investigation.

## Usage

```sh
make build        # any command that fails
fixme             # infer the failed command from history
fixme -- CMD...   # or pass the command explicitly
```

## Install

Copy the script onto your `PATH` and make it executable:

```sh
install -m 755 fixme.py ~/.local/bin/fixme
```

## Requirements

- Running inside a Herdr pane (`herdr` CLI on `PATH`)
- Python 3.10+
- `pi` installed (started via `herdr agent start --kind pi`)
- Optional: `atuin` for reliable per-session history

## Configuration

Edit the constants at the top of `fixme.py`:

| Constant | Default | Purpose |
| --- | --- | --- |
| `PI_MODEL` | `gpt-5.6-sol` | Model passed to pi via `--model` |
| `BUFFER_LINES` | `4000` | Pane scrollback lines requested from Herdr |
| `FALLBACK_TAIL_LINES` | `400` | Tail size used when the command is not found in the buffer |

## Limitations

- Only output still present in Herdr's scrollback is captured; output from
  alternate-screen TUIs or beyond the scrollback limit is lost.
- History inference assumes the failing command was the last non-`fixme`
  command in the current shell session.
