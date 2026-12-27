#!/bin/bash
# Update the jukebox software safely. Run nightly by jukebox-update.timer, or by hand:
#
#   sudo deploy/update.sh                      update this repo and music-screen-api
#   sudo deploy/update.sh install-node-modules (re)install Node dependencies only
#
# For each repo: fetch; if there is something new, fast-forward to it, reinstall dependencies
# that changed, restart, and check the jukebox is healthy. If it isn't, go back to the version
# that worked (keeping any local edits) and remember the bad one so it isn't tried again until something newer arrives.
#
# The whole script is one function called on the last line, so bash has read all of it before
# the update replaces this file.

main() {
  set -uo pipefail
  source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
  [[ $EUID -eq 0 ]] || die "Run with sudo: sudo $0"
  load_env

  STATE_DIR=/var/lib/jukebox
  mkdir -p "$STATE_DIR"

  # Only one update at a time
  exec 9>"$STATE_DIR/update.lock"
  flock -n 9 || die "Another update is running"

  case "${1:-}" in
    install-node-modules)
      install_node_modules || die "npm install failed"
      commit_node_modules
      return
      ;;
    "") ;;
    *) die "Unknown command $1" ;;
  esac

  update_app
  update_downloads
  if [[ "$DISPLAY_MODE" != none && "$UPDATE_SCREEN" == 1 && -d "$SCREEN_DIR/.git" ]]; then
    update_screen
  fi
  cleanup
}

# --- Node dependencies, installed into a staging folder and swapped in ------------------------

# npm ci into a staging folder, for the package files of commit $1 (default: the working tree)
install_node_modules() {
  local staging="$APP_DIR/.staging" file
  rm -rf "$staging"
  as_user mkdir -p "$staging"
  for file in package.json package-lock.json; do
    if [[ -n "${1:-}" ]]; then
      as_user git -C "$APP_DIR" show "$1:$file" | as_user tee "$staging/$file" >/dev/null || return 1
    else
      as_user cp "$APP_DIR/$file" "$staging/"
    fi
  done
  log "Installing Node dependencies"
  if ! (cd "$staging" && as_user npm ci --omit=dev --no-audit --no-fund --loglevel=error); then
    rm -rf "$staging"
    return 1
  fi
}

# Swap the staged node_modules in, keeping the old one until the update is known good
commit_node_modules() {
  rm -rf "$APP_DIR/node_modules.old"
  if [[ -d "$APP_DIR/node_modules" ]]; then
    mv "$APP_DIR/node_modules" "$APP_DIR/node_modules.old"
  fi
  mv "$APP_DIR/.staging/node_modules" "$APP_DIR/node_modules"
  rm -rf "$APP_DIR/.staging"
}

restore_node_modules() {
  if [[ -d "$APP_DIR/node_modules.old" ]]; then
    rm -rf "$APP_DIR/node_modules"
    mv "$APP_DIR/node_modules.old" "$APP_DIR/node_modules"
  fi
}

cleanup() {
  rm -rf "$APP_DIR/node_modules.old" "$APP_DIR/.staging"
}

# --- git ------------------------------------------------------------------------------------

# Fetch; print the upstream commit if it is new and not known bad, else nothing (messages go to
# stderr so they aren't mistaken for the commit)
new_commit() { # dir name
  local dir="$1" name="$2"
  if ! as_user git -C "$dir" fetch --quiet; then
    warn "$name: couldn't check for updates (no network?)"
    return
  fi
  local head upstream
  head="$(as_user git -C "$dir" rev-parse HEAD)"
  if ! upstream="$(as_user git -C "$dir" rev-parse '@{u}' 2>/dev/null)"; then
    warn "$name: the current branch doesn't track a remote branch, so it can't be updated"
    return
  fi
  if [[ "$head" == "$upstream" ]] || as_user git -C "$dir" merge-base --is-ancestor "$upstream" HEAD; then
    log "$name: up to date" >&2
    return
  fi
  if [[ "$(cat "$STATE_DIR/bad-$name" 2>/dev/null)" == "$upstream" ]]; then
    log "$name: skipping ${upstream:0:7}, which failed before" >&2
    return
  fi
  echo "$upstream"
}

# Fast-forward; fails if there are local changes in the way
fast_forward() { # dir name
  if ! as_user git -C "$1" merge --ff-only --quiet '@{u}'; then
    warn "$2: couldn't fast-forward (local changes?): skipping. 'git status' in $1 shows why."
    return 1
  fi
}

changed() { # dir old new paths...
  local dir="$1" old="$2" new="$3"
  shift 3
  ! as_user git -C "$dir" diff --quiet "$old" "$new" -- "$@"
}

# --- health ---------------------------------------------------------------------------------

healthy() { # services...
  local wait=60
  log "Waiting ${wait}s to check the jukebox is healthy"
  sleep "$wait"
  local service ok=0
  for service in "$@"; do
    if ! systemctl is-active --quiet "$service"; then
      warn "$service isn't running after the update"
      journalctl -u "$service" -n 20 --no-pager >&2 || true
      ok=1
    fi
  done
  if [[ " $* " == *" sonos-http-api "* ]]; then
    local api
    api="$(setting sonos_http_api http://127.0.0.1:5005)"
    if ! curl -fsS -m 10 "${api%/}/zones" >/dev/null; then
      warn "The Sonos HTTP API isn't answering after the update"
      ok=1
    fi
  fi
  if [[ " $* " == *" jukebox-display "* ]] && ! curl -fsS -m 10 http://127.0.0.1:8080/status >/dev/null; then
    warn "The display isn't answering after the update"
    ok=1
  fi
  return $ok
}

restart() {
  local service
  for service in "$@"; do
    systemctl restart "$service" || true
  done
}

# --- this repo ------------------------------------------------------------------------------

update_app() {
  local new
  new="$(new_commit "$APP_DIR" app)"
  [[ -n "$new" ]] || return 0
  local old
  old="$(as_user git -C "$APP_DIR" rev-parse HEAD)"
  log "app: updating ${old:0:7} -> ${new:0:7}"
  as_user git -C "$APP_DIR" log --oneline "$old..$new" | head -20

  local node_deps=0 py_deps=0 units=0
  changed "$APP_DIR" "$old" "$new" package.json package-lock.json && node_deps=1
  changed "$APP_DIR" "$old" "$new" controls/requirements.txt && py_deps=1
  changed "$APP_DIR" "$old" "$new" deploy/systemd deploy/system && units=1

  # Download new Node dependencies before touching anything, so no network means no change
  if ((node_deps)) && ! install_node_modules "$new"; then
    warn "app: couldn't install the new dependencies; staying on ${old:0:7}"
    return 0
  fi

  fast_forward "$APP_DIR" app || return 0
  ((node_deps)) && commit_node_modules
  ((py_deps)) && install_python_deps
  if ((units)); then
    "$APP_DIR/deploy/install.sh" units
  else
    restart $(jukebox_services)
  fi

  if healthy $(jukebox_services); then
    log "app: updated to ${new:0:7}"
    rm -f "$STATE_DIR/bad-app"
    return 0
  fi

  warn "app: ${new:0:7} isn't healthy, rolling back to ${old:0:7}"
  echo "$new" >"$STATE_DIR/bad-app"
  as_user git -C "$APP_DIR" reset --keep --quiet "$old"
  ((node_deps)) && restore_node_modules
  ((py_deps)) && install_python_deps
  if ((units)); then
    "$APP_DIR/deploy/install.sh" units
  else
    restart $(jukebox_services)
  fi
}

install_python_deps() {
  [[ -x "$APP_DIR/.venv/bin/pip" ]] || return 0
  as_user "$APP_DIR/.venv/bin/pip" install --quiet --disable-pip-version-check --no-deps \
    -r "$APP_DIR/controls/requirements.txt" || warn "Couldn't install the controls' Python packages"
}

# yt-dlp: the BBC changes its site now and then, and only an up-to-date yt-dlp keeps up. It's
# run afresh for each download, so nothing needs restarting.
update_downloads() {
  [[ "$ENABLE_CARDS" == 1 && -x "$APP_DIR/.venv-downloads/bin/pip" ]] || return 0
  as_user "$APP_DIR/.venv-downloads/bin/pip" install --quiet --disable-pip-version-check \
    --upgrade yt-dlp mutagen || warn "Couldn't update yt-dlp"
}

# --- music-screen-api -----------------------------------------------------------------------

update_screen() {
  local new
  new="$(new_commit "$SCREEN_DIR" screen)"
  [[ -n "$new" ]] || return 0
  local old
  old="$(as_user git -C "$SCREEN_DIR" rev-parse HEAD)"
  log "screen: updating ${old:0:7} -> ${new:0:7}"
  fast_forward "$SCREEN_DIR" screen || return 0

  # Only the kiosk display is ours to restart and check
  [[ "$DISPLAY_MODE" == kiosk ]] || return 0
  restart jukebox-display
  if healthy jukebox-display; then
    log "screen: updated to ${new:0:7}"
    rm -f "$STATE_DIR/bad-screen"
    return 0
  fi
  warn "screen: ${new:0:7} isn't healthy, rolling back to ${old:0:7}"
  echo "$new" >"$STATE_DIR/bad-screen"
  as_user git -C "$SCREEN_DIR" reset --keep --quiet "$old"
  restart jukebox-display
}

main "$@"
