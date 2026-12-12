#!/bin/bash
# Self-healing + idempotent. Run after any box restart / VM replacement:
#   $TAUCETI_KIT_DIR/mount-tcpack.sh [--start]  (default kit dir /workspace/tauceti-grok-kit)
# Ensures tools, the packed squashfs store at /workspace/tcpack-pack (survives VM replacement),
# the sparse meta.img (recreated empty if missing) mounted at /mnt/tcpackm, the cache symlinks,
# the tcpack views (/t/v, /t/v-w2) and, with --start, the tauceti-manager tmux session.
set -euo pipefail
export PATH=$HOME/.elan/bin:$PATH:/sbin:/usr/sbin
START=0; [ "${1:-}" = "--start" ] && START=1
KIT_DIR="${TAUCETI_KIT_DIR:-/workspace/tauceti-grok-kit}"
PACK="${TAUCETI_PACK_DIR:-/workspace/tcpack-pack}"
IMG="${TAUCETI_META_IMG:-/mnt/bot/tcpack/meta.img}"
MNT="${TAUCETI_MOUNT:-/mnt/tcpackm}"
VR="${TAUCETI_VIEW_ROOT:-/t}"
IMG_DIR=$(dirname "$IMG")
ME=$(id -un)
log() { echo "mount-tcpack: $*"; }

# 1. tools
if ! command -v mkfs.ext4 >/dev/null || ! command -v mksquashfs >/dev/null; then
  log "installing e2fsprogs squashfs-tools"
  sudo apt-get update && sudo apt-get install -y e2fsprogs squashfs-tools
fi

# 2. pack dir (also keep the old path working as a compat symlink for in-flight processes)
mkdir -p "$PACK"
# (compat symlink for processes started before the pack dir moved; harmless when absent)
if [ ! -e "$IMG_DIR/pack" ] && [ -d "$IMG_DIR" ]; then ln -s "$PACK" "$IMG_DIR/pack"; fi

# 3. meta image
if [ ! -e "$IMG" ]; then
  log "creating $IMG"
  sudo mkdir -p "$IMG_DIR"; sudo chown "$ME":"$ME" "$IMG_DIR"
  truncate -s 64G "$IMG"
  mkfs.ext4 -F -N 6000000 -I 512 -O inline_data "$IMG"
  sudo chown "$ME":"$ME" "$IMG"
fi
sudo mkdir -p "$MNT" "$VR"
if ! mountpoint -q "$MNT"; then
  dev=$(sudo losetup -j "$IMG" -O NAME -n | head -1 || true)
  [ -n "$dev" ] || dev=$(sudo losetup --find --show --direct-io=on "$IMG")
  sudo losetup --direct-io=on "$dev" 2>/dev/null || true
  sudo mount -o noatime,discard,noinit_itable "$dev" "$MNT"
fi
[ "$(stat -c %U "$MNT")" = "$ME" ] || sudo chown "$ME":"$ME" "$MNT"

# 4. dirs on meta
for d in checkouts tcpack tcpack-w2 w1-lake w1-mathlib w2-lake w2-mathlib cache-tauceti; do
  [ -d "$MNT/$d" ] || { sudo mkdir -p "$MNT/$d"; sudo chown "$ME":"$ME" "$MNT/$d"; }
done

# 5. symlinks (never clobber a non-empty real directory)
link() { # link <path> <target>
  local p=$1 t=$2
  mkdir -p "$(dirname "$p")"
  if [ -L "$p" ]; then
    [ "$(readlink "$p")" = "$t" ] || { log "repointing $p -> $t"; ln -sfn "$t" "$p"; }
  elif [ -e "$p" ]; then
    if [ -d "$p" ] && [ -z "$(ls -A "$p")" ]; then rmdir "$p" && ln -s "$t" "$p"
    else log "WARNING: $p is a non-empty real path; leaving it alone"; fi
  else ln -s "$t" "$p"; fi
}
S=$HOME/.local/share/tauceti
link $S/checkouts $MNT/checkouts
link $S/state/worker1/home/.cache/lake $MNT/w1-lake
link $S/state/worker1/home/.cache/mathlib $MNT/w1-mathlib
link $S/state/worker2/home/.cache/lake $MNT/w2-lake
link $S/state/worker2/home/.cache/mathlib $MNT/w2-mathlib
link $HOME/.cache/tauceti $MNT/cache-tauceti

# 6. squashfs layers + overlay views
export TCPACK_DIR="$PACK" TCPACK_MOUNTS="$VR"
T="$KIT_DIR/tcpack.py"
TCPACK_WORK=$MNT/tcpack TCPACK_VIEW="$VR/v" "$T" mount
TCPACK_WORK=$MNT/tcpack-w2 TCPACK_VIEW="$VR/v-w2" "$T" mount

# 7. optionally start the manager
if [ "$START" = 1 ] && ! tmux has-session -t tauceti-manager 2>/dev/null; then
  log "starting tauceti-manager"; "$HOME/.local/bin/tauceti-manager-start"
fi
log ok
