# Settings

Nothing is required. `~/.config/agent-sweep/config.toml` (or the file named by `AGENT_SWEEP_CONFIG`) replaces the defaults key by key. A list replaces the default list, so repeat the entries you want to keep. `{uid}` and `~` are expanded.

```toml
[browsers]
names = ["chrome", "chrome-headless-shell", "headless_shell", "chromium", "chromium-browser"]
min_age_minutes = 120
keep_profiles = ["~/.config", "~/.var", "~/snap"]   # never touched

[sessions]
root = "/tmp/claude-{uid}"
project_globs = ["-*", "s"]
transcripts = ["~/.claude/projects"]                 # add the folder of each other agent profile
idle_hours = 48

[tmp]
root = "/tmp"
idle_hours = 6
keep = ["*/.X11-unix/*", "*/.ICE-unix/*", "*/tmux-*", "*.lock"]

[servers]
commands = []                                        # preview servers to stop once forgotten (none by default)
idle_hours = 24
session_env = "CLAUDE_CODE_SESSION_ID"               # variable naming the agent session that started the server

# Helper daemons to stop when the browser they drive is gone (none by default).
[[daemons]]
arg = "browser_harness.daemon"   # an argument that identifies the daemon
url_env = "BU_CDP_URL"           # environment variable holding its DevTools URL
name_env = "BU_NAME"             # optional, shown in the report
```

`CLAUDE_CONFIG_DIR/projects` is added to the transcript folders when that variable is set. A timer does not inherit it: list those folders in `transcripts`.

## Preview servers

An agent starts `python3 -m http.server` to show you a page, and the server outlives it. List the commands you consider throwaway:

```toml
[servers]
commands = ["python* -m http.server*"]
```

Each entry is a glob on the whole command line, the program without its folder, and must start with a program name. `agent-sweep ram` then stops such a server when all of this is true:

- it is orphaned (the process that launched it is gone; a shell that only waits for it does not count) and has no systemd unit file; one started with `systemd-run` counts as forgotten too;
- it has been up for `idle_hours`, and nothing is connected to its port now;
- the file it logs to, if any, has not changed for `idle_hours`;
- the agent session named in its environment (`session_env`), if any, has written nothing for `idle_hours`.

The report gives the folder and the command line, to start it again.
