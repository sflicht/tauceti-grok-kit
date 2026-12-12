# tauceti-grok-kit

SquashFS packed-store (tcpack), automated cleanup, and Grok Bot VM kit for Tau Ceti Lean 4 workers.

The public [TauCetiWorker](https://github.com/TauCetiProject/TauCetiWorker) runs AI agents (here: the Codex CLI) that review and author pull requests for the Tau Ceti Lean library. Its build cache is large: one revision of compiled TauCeti outputs is about 42 GiB expanded and more than a million small files. This kit stores those outputs in compressed, read-only squashfs layers and lets the worker read them through symlinks, so a worker fits on a modest VM disk and survives VM replacement. See [DESIGN.md](DESIGN.md).

## Contents

| file | purpose |
|---|---|
| `tcpack.py` | packed-store manager: `prepare`, `ingest`, `populate`, `mount`, `gc`, `status` |
| `mount-tcpack.sh` | self-healing, idempotent mount; run after any VM replacement; `--start` also launches the manager |
| `cleanup-disk.sh` | automated disk cleanup (unused toolchains, stale Mathlib builds, orphan layer mounts, `(deleted)` layer mounts) |
| `tauceti-wrapper` | runs `tauceti` with a persistent runtime dir and without a limited `GITHUB_TOKEN` |
| `tauceti-manager-start` | starts the worker manager in tmux session `tauceti-manager` |
| `patches/agents-packed-store.diff` | 2-hunk hook in `tauceti_worker/agents.py` that calls `tcpack.py prepare` when `TAUCETI_PACKED_STORE` is set |
| `workers.toml.example` | example worker config for the packed layout |
| `install.sh` | idempotent installer |

## Requirements

Linux >= 6.8 (overlay `lowerdir+=`), passwordless `sudo`, loop devices, overlayfs with `metacopy`, Python 3.13 via `uv`, `tmux`, `squashfs-tools`, `e2fsprogs`. Codex CLI and `elan` (Lean) must be installed and signed in separately. About 70 GB of free disk is recommended for the packed layout.

## Install

```sh
git clone https://github.com/sflicht/tauceti-grok-kit /workspace/tauceti-grok-kit
cd /workspace/tauceti-grok-kit
./install.sh
cp workers.toml.example ~/.config/tauceti/workers.toml   # then edit GITHUB_ACCOUNT / MODEL
./mount-tcpack.sh --start
```

`install.sh` pins the worker to the tested commit `b173e6be`. Re-run it after any worker upgrade: upgrades overwrite the hook patch.

## Layout and environment

| piece | default | env var |
|---|---|---|
| kit | `/workspace/tauceti-grok-kit` | `TAUCETI_KIT_DIR` |
| squashfs layers + index (survives VM replacement) | `/workspace/tcpack-pack` | `TAUCETI_PACK_DIR` / `TCPACK_DIR` |
| sparse 64 GB ext4 image | `/mnt/bot/tcpack/meta.img` | `TAUCETI_META_IMG` |
| image mount (checkouts, Mathlib pool, Lake stores) | `/mnt/tcpackm` | `TAUCETI_MOUNT` |
| layer mounts and overlay views | `/t`, views `/t/v`, `/t/v-w2` | `TAUCETI_VIEW_ROOT` / `TCPACK_MOUNTS`, `TCPACK_VIEW` |

## Operations

- After a VM replacement: `/workspace/tauceti-grok-kit/mount-tcpack.sh --start`. It reinstalls missing tools, recreates an empty `meta.img` if it is gone, remounts layers and views, and starts the manager.
- Every few hours: `/workspace/tauceti-grok-kit/cleanup-disk.sh --rebind-deleted` (exit 0 ok, 1 error, 3 ok but host disk still below 15 GB free; `--dry-run` reports only).
- After moving the pack directory, run `cleanup-disk.sh --rebind-deleted` so old loop mounts stop holding deleted files.
- Never `cd` into worker checkouts under `/mnt/tcpackm/checkouts`; use absolute paths. Drain workers before changing config or unmounting.

## License

MIT, see [LICENSE](LICENSE). The Tau Ceti worker itself is a separate project with its own license.
