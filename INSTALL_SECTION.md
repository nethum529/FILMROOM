## Install

One command. Needs Python 3.10 or newer, git, and Claude Code.

```bash
curl -fsSL https://raw.githubusercontent.com/nethum529/Filmroom/main/scripts/install.sh | sh
```

The script clones this repo to `~/.local/share/filmroom`, installs the server with the semantic extra into its own virtual environment, registers it with Claude Code, and runs a health check. It is safe to run again over an existing install.

## Update

```bash
~/.local/share/filmroom/scripts/update.sh
```

The update fast forwards your checkout to origin main and reinstalls only what changed. It never touches your transcript cache at `~/.cache/reel-watcher/`. Restart Claude Code after updating.
