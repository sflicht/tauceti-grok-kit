#!/usr/bin/env bash
# install.sh - idempotent setup of the Tau Ceti packed-store kit on a fresh Grok Bot VM.
#   ./install.sh [--no-apt] [--no-patch] [--commit SHA]
# Installs the kit into TAUCETI_KIT_DIR (default: this repo's directory), links wrappers into
# ~/.local/bin, installs the Tau Ceti worker pinned to the tested commit, applies the packed-store
# hook patch, and verifies syntax. It never starts, stops or edits running workers, and never
# writes ~/.config/tauceti/workers.toml (copy workers.toml.example yourself).
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
KIT_DIR="${TAUCETI_KIT_DIR:-$HERE}"
COMMIT="${TAUCETI_WORKER_COMMIT:-b173e6be1b646929e6081286f4fd5cad7e4d4b0d}"
DO_APT=1; DO_PATCH=1
while [ $# -gt 0 ]; do
  case "$1" in
    --no-apt) DO_APT=0 ;;
    --no-patch) DO_PATCH=0 ;;
    --commit) COMMIT=$2; shift ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done
export PATH="$HOME/.local/bin:$HOME/.elan/bin:$PATH:/sbin:/usr/sbin"
log() { echo "install: $*"; }

# 1. system packages
if [ "$DO_APT" = 1 ]; then
  missing=()
  for c in tmux git curl mksquashfs mkfs.ext4; do command -v "$c" >/dev/null || missing+=("$c"); done
  if [ ${#missing[@]} -gt 0 ]; then
    log "installing apt packages (missing: ${missing[*]})"
    sudo apt-get update && sudo apt-get install -y tmux git curl squashfs-tools e2fsprogs util-linux
  fi
fi
command -v losetup >/dev/null || log "WARNING: losetup not found"
kver=$(uname -r | cut -d. -f1,2)
log "kernel $(uname -r) (tcpack needs >= 6.8 for overlay lowerdir+=)"

# 2. uv
if ! command -v uv >/dev/null; then
  log "installing uv"; curl -LsSf https://astral.sh/uv/install.sh | sh
fi
export PATH="$HOME/.local/bin:$PATH"

# 3. Tau Ceti worker, pinned
SITE=$(ls -d "$HOME"/.local/share/uv/tools/tauceti/lib/python3.*/site-packages 2>/dev/null | head -1 || true)
CUR=""
[ -n "$SITE" ] && [ -f "$SITE/tauceti-0.1.0.dist-info/direct_url.json" ] && CUR=$(python3 -c "import json,sys;print(json.load(open(sys.argv[1]))['vcs_info']['commit_id'])" "$SITE/tauceti-0.1.0.dist-info/direct_url.json" || true)
if [ "$CUR" != "$COMMIT" ]; then
  log "installing tauceti at $COMMIT (current: ${CUR:-none})"
  uv tool install --python 3.13 "git+https://github.com/TauCetiProject/TauCetiWorker@$COMMIT"
  SITE=$(ls -d "$HOME"/.local/share/uv/tools/tauceti/lib/python3.*/site-packages | head -1)
else
  log "tauceti already at $COMMIT"
fi

# 4. packed-store hook patch (re-applied if a worker upgrade removed it)
if [ "$DO_PATCH" = 1 ]; then
  P="$HERE/patches/agents-packed-store.diff"
  if grep -q 'TAUCETI_PACKED_STORE' "$SITE/tauceti_worker/agents.py"; then
    log "agents.py hook already present"
  elif (cd "$SITE" && patch -p1 --dry-run --forward < "$P" >/dev/null 2>&1); then
    (cd "$SITE" && patch -p1 --forward < "$P" >/dev/null)
    log "applied agents.py hook patch"
  else
    log "ERROR: hook patch does not apply cleanly to $SITE/tauceti_worker/agents.py"; exit 1
  fi
fi

# 5. kit files + wrappers
mkdir -p "$KIT_DIR" "$HOME/.local/bin"
if [ "$(cd "$KIT_DIR" && pwd)" != "$HERE" ]; then
  for f in tcpack.py mount-tcpack.sh cleanup-disk.sh; do cp "$HERE/$f" "$KIT_DIR/$f"; done
fi
chmod +x "$KIT_DIR/tcpack.py" "$KIT_DIR/mount-tcpack.sh" "$KIT_DIR/cleanup-disk.sh"
for f in tauceti-wrapper tauceti-manager-start; do
  if [ -e "$HOME/.local/bin/$f" ] && ! cmp -s "$HERE/$f" "$HOME/.local/bin/$f"; then
    log "WARNING: ~/.local/bin/$f exists and differs; leaving it (backup it and rerun to replace)"
  else
    install -m 755 "$HERE/$f" "$HOME/.local/bin/$f"
  fi
done

# 6. verification
bash -n "$KIT_DIR/mount-tcpack.sh" "$KIT_DIR/cleanup-disk.sh" "$HERE/tauceti-wrapper" "$HERE/tauceti-manager-start"
python3 -m py_compile "$KIT_DIR/tcpack.py"
"$HOME/.local/share/uv/tools/tauceti/bin/python" -c "import tauceti_worker.expanded_cache, tauceti_worker.canonical_store" || { log "ERROR: tauceti_worker imports used by tcpack are missing"; exit 1; }
log "ok. Next: copy workers.toml.example to ~/.config/tauceti/workers.toml, edit it, run $KIT_DIR/mount-tcpack.sh --start"
