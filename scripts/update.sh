#!/bin/sh
# Update an existing Filmroom install from origin main.
#
# Refuses to run when the checkout has local commits or uncommitted changes.
# Never touches the transcript cache.
#
# Usage: scripts/update.sh [install-dir]
#
# Install directory defaults to $HOME/.local/share/filmroom.
# Environment overrides:
#   FILMROOM_DIR     install directory
#   FILMROOM_BRANCH  branch to track, must match install.sh
#   FILMROOM_EXTRAS  pip extras, must match what install.sh used
set -eu

BRANCH="${FILMROOM_BRANCH:-main}"
EXTRAS="${FILMROOM_EXTRAS:-semantic}"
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

[ -d "$INSTALL_DIR/.git" ] || die "no Filmroom checkout at $INSTALL_DIR. Run scripts/install.sh first."
[ -x "$VENV/bin/python" ] || die "no virtual environment at $VENV. Run scripts/install.sh first."

say "updating Filmroom at $INSTALL_DIR"
git -C "$INSTALL_DIR" fetch origin

# refuse when the working tree is dirty, the venv does not count
DIRTY="$(git -C "$INSTALL_DIR" status --porcelain | grep -v '\.venv/' || true)"
if [ -n "$DIRTY" ]; then
    printf '%s\n' "$DIRTY" >&2
    die "uncommitted changes listed above. Commit or discard them, then run update again."
fi

LOCAL_COUNT="$(git -C "$INSTALL_DIR" rev-list --count "origin/$BRANCH..HEAD")"
if [ "$LOCAL_COUNT" -gt 0 ]; then
    git -C "$INSTALL_DIR" log --oneline "origin/$BRANCH..HEAD" >&2
    die "the checkout has local commits not on origin/$BRANCH, listed above. Push or reset them, then run update again."
fi

OLD="$(git -C "$INSTALL_DIR" rev-parse HEAD)"
NEW="$(git -C "$INSTALL_DIR" rev-parse "origin/$BRANCH")"

if [ "$OLD" = "$NEW" ]; then
    say "already up to date at $(git -C "$INSTALL_DIR" rev-parse --short HEAD)"
else
    SUBJECT="$(git -C "$INSTALL_DIR" log -1 --format='%s' "$NEW")"
    git -C "$INSTALL_DIR" merge --ff-only "$NEW" >/dev/null
    say "updated $OLD -> $NEW"
    say "new commit: $SUBJECT"
fi

# reinstall only when dependencies may have changed
NEW_SHA="$(sha256_file "$INSTALL_DIR/pyproject.toml")"
OLD_SHA=""
if [ -f "$VENV/pyproject.sha256" ]; then
    OLD_SHA="$(cat "$VENV/pyproject.sha256")"
fi

LOG="$VENV/install.log"
if [ -n "$EXTRAS" ]; then
    SPEC=".[$EXTRAS]"
else
    SPEC="."
fi
if [ "$OLD_SHA" != "$NEW_SHA" ]; then
    say "pyproject.toml changed since the last install, reinstalling dependencies. This can take a few minutes."
    if ! (cd "$INSTALL_DIR" && "$VENV/bin/python" -m pip install "$SPEC") >"$LOG" 2>&1; then
        tail -n 30 "$LOG" >&2
        die "pip install failed. Full log: $LOG"
    fi
elif [ "$OLD" != "$NEW" ]; then
    say "code changed, refreshing the installed package"
    if ! (cd "$INSTALL_DIR" && "$VENV/bin/python" -m pip install --no-deps ".") >"$LOG" 2>&1; then
        tail -n 30 "$LOG" >&2
        die "pip install failed. Full log: $LOG"
    fi
else
    say "nothing to reinstall"
fi
printf '%s\n' "$NEW_SHA" >"$VENV/pyproject.sha256"

say "transcript cache untouched."
say "Restart Claude Code so it runs the new code."
