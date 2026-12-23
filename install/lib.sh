# Shared by the claudezilla-go installers (sourced; bash).
#
# Binaries are installed to a versioned, read-only directory:
#   ${XDG_DATA_HOME:-~/.local/share}/claudezilla-go/<version>/bin/{claudezilla-host,claudezilla-mcp}
# with a "current" symlink, so later edits to the checkout never change what
# Firefox or Claude Code run, and upgrades don't need re-registration.

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
EXT_ID="claudezilla-go@wrouesnel.github.io"
NM_NAME="claudezilla_go"
VERSION="$(sed -n 's/.*"version": *"\([^"]*\)".*/\1/p' "$SRC/extension/manifest.json" | head -1)"
case "$(uname -s)" in
  Linux)  NM_DIR="$HOME/.mozilla/native-messaging-hosts"; DATA="${XDG_DATA_HOME:-$HOME/.local/share}" ;;
  Darwin) NM_DIR="$HOME/Library/Application Support/Mozilla/NativeMessagingHosts"; DATA="$HOME/Library/Application Support" ;;
  *) echo "Unsupported OS: $(uname -s)"; exit 1 ;;
esac
BASE="$DATA/claudezilla-go"
DEST="$BASE/$VERSION"
CURRENT="$BASE/current"

# Build the binaries (needs Go), or use prebuilt ones in $CLAUDEZILLA_BIN_DIR.
build_binaries() {
  BIN_SRC="${CLAUDEZILLA_BIN_DIR:-}"
  if [[ -z "$BIN_SRC" && -f "$SRC/RELEASE" ]]; then
    BIN_SRC="$SRC/bin"   # unpacked release archive: prebuilt for this platform
    local want have
    want="$(sed -n 's/^platform=//p' "$SRC/RELEASE")"
    have="$(uname -s | tr A-Z a-z)/$(uname -m | sed 's/^x86_64$/amd64/; s/^aarch64$/arm64/')"
    [[ "$want" == "$have" ]] || { echo "Error: this release archive is for $want, but this machine is $have."; exit 1; }
    echo "== Using the release's prebuilt binaries ($want)"
  fi
  if [[ -z "$BIN_SRC" ]]; then
    command -v go >/dev/null || { echo "Error: Go not found. Install Go, or set CLAUDEZILLA_BIN_DIR to prebuilt binaries."; exit 1; }
    BIN_SRC="$SRC/bin"
    echo "== Building claudezilla-host and claudezilla-mcp ($(go version | awk '{print $3}'))"
    (cd "$SRC" && CGO_ENABLED=0 go build -trimpath -ldflags "-s -w" -o "$BIN_SRC/" ./cmd/...)
  fi
  for b in claudezilla-host claudezilla-mcp; do
    [[ -x "$BIN_SRC/$b" ]] || { echo "Error: $BIN_SRC/$b missing"; exit 1; }
  done
}

install_binaries() {
  echo "== Installing binaries to $DEST (read-only)"
  if [[ -d "$DEST" ]]; then chmod -R u+w "$DEST"; rm -rf "$DEST"; fi
  install -d -m 0755 "$DEST/bin"
  install -m 0555 "$BIN_SRC/claudezilla-host" "$BIN_SRC/claudezilla-mcp" "$DEST/bin/"
  chmod 0555 "$DEST/bin" "$DEST"
  ln -sfn "$VERSION" "$CURRENT"
  HOST_BIN="$CURRENT/bin/claudezilla-host"
  MCP_BIN="$CURRENT/bin/claudezilla-mcp"
}

write_nm_manifest() {
  echo "== Native messaging manifest"
  local manifest
  manifest="$(cat <<JSON
{
  "name": "$NM_NAME",
  "description": "claudezilla-go browser automation bridge",
  "path": "$HOST_BIN",
  "type": "stdio",
  "allowed_extensions": ["$EXT_ID"]
}
JSON
)"
  # Firefox 147+ on Linux keeps a new user's profiles in $XDG_CONFIG_HOME/mozilla,
  # but only while ~/.mozilla doesn't exist: if it appears, even empty, Firefox
  # switches back to it and the existing profiles are no longer found. Firefox
  # still reads per-user native messaging manifests only from
  # ~/.mozilla/native-messaging-hosts, so with that layout the manifest has to
  # go in the system directories instead, which needs root.
  if [[ "$(uname -s)" == Linux && ! -e "$HOME/.mozilla" && -d "${XDG_CONFIG_HOME:-$HOME/.config}/mozilla" ]]; then
    local staged="$BASE/$NM_NAME.json" d todo=()
    printf '%s\n' "$manifest" > "$staged"
    chmod 0644 "$staged"
    echo "   Firefox uses ${XDG_CONFIG_HOME:-~/.config}/mozilla, so not creating ~/.mozilla;"
    echo "   the manifest goes in the system directories."
    # Mozilla's builds look in /usr/lib/mozilla, or /usr/lib64/mozilla where
    # built that way: install to both.
    for d in /usr/lib/mozilla/native-messaging-hosts /usr/lib64/mozilla/native-messaging-hosts; do
      cmp -s "$staged" "$d/$NM_NAME.json" || todo+=("$d")
    done
    NM_DIR=/usr/lib/mozilla/native-messaging-hosts
    if (( ${#todo[@]} == 0 )); then
      echo "   already installed in /usr/lib{,64}/mozilla/native-messaging-hosts"
    elif sudo -n true 2>/dev/null; then
      for d in "${todo[@]}"; do sudo install -D -m 0644 "$staged" "$d/$NM_NAME.json"; done
      echo "   installed in ${todo[*]}"
    else
      NM_NEEDS_ROOT=1
      echo "   [ACTION] Needs root once (later upgrades don't change it). Run:"
      for d in "${todo[@]}"; do echo "     sudo install -D -m 0644 '$staged' '$d/$NM_NAME.json'"; done
    fi
    return
  fi
  install -d -m 0755 "$NM_DIR"
  printf '%s\n' "$manifest" > "$NM_DIR/$NM_NAME.json"
  chmod 0644 "$NM_DIR/$NM_NAME.json"
}

# add_permissions <settings.json> <rule>...: add allow rules, dropping any
# older per-tool rules for the same server.
add_permissions() {
  python3 -I - "$@" <<'PY'
import json, os, sys, tempfile
path, rules = sys.argv[1], sys.argv[2:]
data = json.load(open(path)) if os.path.exists(path) else {}
allow = data.setdefault("permissions", {}).setdefault("allow", [])
for rule in rules:
    if rule not in allow:
        allow.append(rule)
os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".")
with os.fdopen(fd, "w") as f:
    json.dump(data, f, indent=2); f.write("\n")
if os.path.exists(path):
    os.chmod(tmp, os.stat(path).st_mode & 0o777)
os.replace(tmp, path)
PY
}

# Copy (not link) the claudezilla-browser skill for Claude Code, so later edits
# to the checkout don't change it.
# install_skill [agent]: with "agent", the skill describes the agent host's own
# headless browser instead of the user's Firefox, so agents that also have a
# skill for the user's desktop browser pick the right one.
install_skill() {
  local dest="$HOME/.claude/skills/claudezilla-browser"
  echo "== Skill claudezilla-browser -> $dest"
  [[ -L "$dest" ]] && rm -f "$dest"
  install -d -m 0755 "$dest"
  if [[ "${1:-}" == agent ]]; then
    python3 -I - "$SRC/plugin/skills/claudezilla-browser/SKILL.md" "$dest/SKILL.md" <<'PY'
import sys
src, dst = sys.argv[1:]
text = open(src).read()
desc_old = next(l for l in text.splitlines() if l.startswith("description: "))
intro_old = next(l for l in text.splitlines() if l.startswith("Claudezilla drives the user's real Firefox"))
desc = ("description: Drive this machine's own headless Firefox, the agent browser, through the "
        "claudezilla MCP tools (mcp__claudezilla__firefox_*) — read pages as ref snapshots, act by ref, "
        "take vision-sized screenshots, run JavaScript. It has none of the user's logins or tabs. Use it "
        "for any web task that doesn't need the user's own signed-in sessions or open tabs; for those, "
        "use the skill for the user's desktop browser if there is one.")
intro = ("Claudezilla drives a headless Firefox that runs on this machine for agents (`firefox_*` tools): "
         "open tabs, navigate, read pages, click, type, run JavaScript and take screenshots. It is not "
         "the user's browser: it has none of their logins, and no tabs of theirs to attach. Sign-ins "
         "made here persist in its own profile, and `firefox_evaluate` is enabled. Other agents on this "
         "machine share it, so the etiquette below still applies.")
eval_old = next(l for l in text.splitlines() if l.startswith("- `firefox_evaluate` stays disabled"))
eval_new = "- `firefox_evaluate` is enabled here. Prefer the other tools where they do the job; use evaluate for what they can't."
text = text.replace(desc_old, desc, 1).replace(intro_old, intro, 1).replace(eval_old, eval_new, 1)
with open(dst, "w") as f:
    f.write(text)
PY
    chmod 0644 "$dest/SKILL.md"
  else
    install -m 0644 "$SRC/plugin/skills/claudezilla-browser/SKILL.md" "$dest/SKILL.md"
  fi
}

# Run local post-install hooks: each executable file in
# ${XDG_CONFIG_HOME:-~/.config}/claudezilla/post-install.d, in name order. Use them
# for anything that has to follow an upgrade, such as re-registering the new
# binaries with something that pinned the old ones. Each hook gets the paths in
# its environment; a failing hook is reported but doesn't fail the install.
run_post_install_hooks() {
  local dir="${XDG_CONFIG_HOME:-$HOME/.config}/claudezilla/post-install.d" hook rc
  [[ -d "$dir" ]] || return 0
  for hook in "$dir"/*; do
    [[ -f "$hook" && -x "$hook" ]] || continue
    echo "== Post-install hook $(basename "$hook")"
    CLAUDEZILLA_SRC="$SRC" CLAUDEZILLA_VERSION="$VERSION" CLAUDEZILLA_DEST="$DEST" CLAUDEZILLA_HOST_BIN="$HOST_BIN" \
      CLAUDEZILLA_MCP_BIN="$MCP_BIN" "$hook" && rc=0 || rc=$?
    (( rc == 0 )) || echo "   [WARN] $(basename "$hook") failed (exit $rc)"
  done
}
