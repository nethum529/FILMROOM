#!/bin/sh
# Filmroom installer. Safe to run again over an existing install.
#
# Usage: scripts/install.sh [target-dir]
#
# Target directory defaults to $HOME/.local/share/filmroom.
# Environment overrides:
#   FILMROOM_DIR       target directory
#   FILMROOM_REPO_URL  git remote to clone from
#   FILMROOM_BRANCH    branch to track, default "main"
#   FILMROOM_EXTRAS    pip extras to install, default "semantic"
#   FILMROOM_MCP_NAME  server name for claude mcp add, default "filmroom"
set -eu

REPO_URL="${FILMROOM_REPO_URL:-https://github.com/nethum529/Filmroom.git}"
BRANCH="${FILMROOM_BRANCH:-main}"
EXTRAS="${FILMROOM_EXTRAS:-semantic}"
MCP_NAME="${FILMROOM_MCP_NAME:-filmroom}"
INSTALL_DIR="${1:-${FILMROOM_DIR:-$HOME/.local/share/filmroom}}"
VENV="$INSTALL_DIR/.venv"

say() { printf '%s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

sha256_file() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | cut -d' ' -f1
    else
        shasum -a 256 "$1" | cut -d' ' -f1
    fi
}

# 1. check system requirements
command -v git >/dev/null 2>&1 || die "git not found. Install git, then run this script again."
command -v python3 >/dev/null 2>&1 || die "python3 not found. Install Python 3.10 or newer, then run this script again."
if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
    die "python 3.10 or newer is required, found $(python3 --version 2>&1)"
fi

say "== Filmroom install =="
say "target: $INSTALL_DIR"

# 2. get the code
if [ -d "$INSTALL_DIR/.git" ]; then
    say "existing checkout found, resetting it to origin/$BRANCH"
    git -C "$INSTALL_DIR" fetch origin
    git -C "$INSTALL_DIR" reset --hard "origin/$BRANCH" >/dev/null
elif [ -e "$INSTALL_DIR" ]; then
    die "$INSTALL_DIR exists but is not a Filmroom checkout. Remove it or pass another directory."
else
    say "cloning $REPO_URL"
    mkdir -p "$(dirname "$INSTALL_DIR")"
    git clone --branch "$BRANCH" --single-branch "$REPO_URL" "$INSTALL_DIR"
fi

# 3. create or reuse the virtual environment
if [ ! -x "$VENV/bin/python" ]; then
    say "creating virtual environment in $VENV"
    if ! python3 -m venv "$VENV"; then
        rm -rf "$VENV"
        die "could not create the virtual environment. On Debian or Ubuntu run: sudo apt install python3-venv, then run this script again."
    fi
else
    say "reusing virtual environment in $VENV"
fi

# 4. install the project. Not editable on purpose: updates go through update.sh.
LOG="$VENV/install.log"
say "installing reel-watcher with extra '$EXTRAS'. This can take a few minutes."
if ! "$VENV/bin/python" -m pip install --upgrade pip >"$LOG" 2>&1; then
    tail -n 30 "$LOG" >&2
    die "pip upgrade failed. Full log: $LOG"
fi
if [ -n "$EXTRAS" ]; then
    SPEC=".[$EXTRAS]"
else
    SPEC="."
fi
if ! (cd "$INSTALL_DIR" && "$VENV/bin/python" -m pip install "$SPEC") >>"$LOG" 2>&1; then
    tail -n 30 "$LOG" >&2
    die "pip install failed. Full log: $LOG"
fi

# record what was installed, so update.sh can detect dependency changes
git -C "$INSTALL_DIR" rev-parse HEAD >"$VENV/installed-commit.txt"
sha256_file "$INSTALL_DIR/pyproject.toml" >"$VENV/pyproject.sha256"

# 5. register the MCP server with Claude Code
BIN="$VENV/bin/reel-watcher"
[ -x "$BIN" ] || die "reel-watcher entry point not found at $BIN"

if command -v claude >/dev/null 2>&1; then
    say "registering MCP server '$MCP_NAME' with Claude Code (user scope)"
    if claude mcp get "$MCP_NAME" >/dev/null 2>&1; then
        say "'$MCP_NAME' is already registered, replacing the old entry"
        claude mcp remove "$MCP_NAME" -s user >/dev/null 2>&1 || true
    fi
    if ! claude mcp add "$MCP_NAME" -s user "$BIN" >/dev/null; then
        die "claude mcp add failed. You can register manually with: claude mcp add $MCP_NAME -s user $BIN"
    fi
else
    say "claude CLI not found, skipping MCP registration."
    say "Register later with: claude mcp add $MCP_NAME -s user $BIN"
fi

# 6. health check
say "running health check:"
cd "$INSTALL_DIR"
if ! "$VENV/bin/python" - <<'PY'
import server

report = server.health_check()
for name, info in report.items():
    ok = info.get("ok", info.get("found", False))
    detail = str(info.get("error", "")).replace("\n", " ")
    line = "ok: " + name if ok else "problem: " + name
    if detail:
        line += " (" + detail + ")"
    print(line)

print("cache database: " + report["cache_db"].get("path", "?"))
PY
then
    die "health check could not run. The server failed to import."
fi
cd - >/dev/null
say "(problems above are optional setup steps like browser logins, see README)"

say ""
say "Done. Restart Claude Code so it loads the new MCP server."
