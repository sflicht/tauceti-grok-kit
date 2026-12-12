# Design notes

Condensed from the working deployment's notes. Numbers are measurements on one VM and vary with the library revision.

## Why packing

Native layout, one revision, approximate minimum:

| item | bytes | inodes |
|---|---|---|
| TauCeti sources (checkout) | 0.9 GB | 78k |
| TauCeti CI outputs, expanded | 42.1 GiB (72% `.olean.private`) | 536k files, 1-1.6M with Lake `.hash`/store |
| same, packed (tcpack) | 12.2 GiB | ~17 layer files on the host |
| Mathlib + dependency build (not packed) | ~7.5 GB + 0.5 GB | ~158k |

Packed, a full worker round completed inside a 48 GB / 200k-inode filesystem (peak 33.5 GB, 81 host inodes); the stock layout cannot.

## Pieces

- **Layers**: zstd-15 squashfs, one per 4000 CI archives, owned by the running user so `chmod` through the view is allowed. Index in `index.sqlite` (layer ids only, no absolute paths, so the directory can move).
- **meta.img**: sparse ext4 (`-N 6000000 -I 512 -O inline_data`), attached with `losetup --direct-io=on` (nested loop devices without direct I/O stalled), mounted `noatime,discard,noinit_itable`. It holds the ~1.6M inodes the worker needs, which then do not count against any host inode limit.
- **View**: one overlay per worker over all live layers, with `metacopy=on`. Lake's `Cache.saveArtifact` chmods cached files; the overlay turns that into a 0-byte metadata copy-up instead of a read-only error. Each layer is passed as a separate `lowerdir+=` option because a single `lowerdir=` string over 256 bytes is rejected.
- **Store**: `tcpack prepare` writes Lake's artifact store as mappings plus `artifacts/<hash>.<ext>` symlinks into the view. Lake restores by hard-linking, which does not follow symlinks, so no bytes are copied.
- **Mathlib seeding**: the worker sets `LAKE_ARTIFACT_CACHE=1`, which made Lake copy the Mathlib build into the round's overlay and store (about 3 copies). `seed_mathlib` writes mappings and symlinks for the shared Mathlib pool entry, so Lake takes its restore path.
- **GC**: above `TCPACK_GC_GIB` (20) keep artifacts of the `TCPACK_KEEP_REVS` (6) most recently used revisions; layers below 60% live are repacked in batches. Layers still stacked by any view are skipped and retried later. `prepare` holds an exclusive lock, so workers never overlap in prepare or GC.
- **Local pruner**: real files the worker built itself in the Lake store are capped by `TCPACK_LOCAL_CACHE_GIB`; symlinks are never touched, and mappings naming pruned artifacts are removed so Lake rebuilds instead of failing.
- **Multi-worker**: each worker has its own view (`TCPACK_VIEW`) and staging dir (`TCPACK_WORK`).

## Persistence across VM replacement

`/workspace` and the home directory are copied to a replacement VM; `/mnt/bot`, apt packages and mounts are not. The layers therefore live in `/workspace/tcpack-pack`. `mount-tcpack.sh` rebuilds the rest: it reinstalls tools, recreates an empty `meta.img` if missing, restores directories and cache symlinks, mounts the views, and with `--start` starts the manager. The first `prepare` after a rebuild repacks only the mappings.

## Cleanup

`cleanup-disk.sh` removes only unreferenced items older than 24 h: unused elan toolchains, unreferenced Mathlib build sources/entries, and `/t/L*` mounts that no view stacks and the index does not call live. It ends with `fstrim` of the meta filesystem and never signals processes. If the pack directory was moved, old loop mounts stay bound to the deleted files and hold their space; `--rebind-deleted` verifies the identical copy and switches the read-only loop device to it with `LOOP_CHANGE_FD`, online. `--remount-views` is a fallback that refuses to run while anything uses `/t`.

## Risks and caveats

- A pull request with a very large downstream rebuild cone (thousands of modules, ~2-3 MB each) can still approach the disk budget.
- `meta.img` is sparse, so the outer filesystem can fill before meta reports full.
- The hook patch is overwritten by worker upgrades; re-run `install.sh`.
- `tcpack.py` reuses `tauceti_worker` internals, so pin the worker commit and test after upgrades.
- Mathlib is not packed (~7.5 GB per toolchain); a Mathlib bump doubles that until the old build is evicted.
