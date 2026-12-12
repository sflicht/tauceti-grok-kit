#!/usr/bin/env python3
"""tcpack: keep TauCeti's CI build outputs in compressed, read-only squashfs layers.

Lake's artifact store (LAKE_CACHE_DIR) gets:
  artifacts/<hash>.<ext>          -> symlink to /t/Lnnnn/<archive>/<hash>.<ext> (inside a squashfs)
  outputs/TauCeti/<input>.json    -> the CI output description (a small real file)
Lake "restores" an artifact into .lake/build by hard-linking the store name; link(2) does not
follow symlinks, so the build tree gets another name for the same symlink inode: no bytes, no
new inode, and Lean reads the olean through the symlink from the squashfs.

Subcommands: prepare (worker hook), ingest, populate, mount, gc, status.
"""
import argparse, concurrent.futures, contextlib, fcntl, json, os, re, shutil, sqlite3, subprocess, sys, tempfile, time, urllib.request
from pathlib import Path

# Reuse tauceti_worker from the uv tool env (its python has the package installed).
_uv_py = Path.home() / ".local/share/uv/tools/tauceti/bin/python"
if os.environ.get("TAUCETI_PY"):
    _uv_py = Path(os.environ["TAUCETI_PY"])
if _uv_py.exists() and Path(sys.executable).resolve() != _uv_py.resolve() and not os.environ.get("TCPACK_REEXEC"):
    os.environ["TCPACK_REEXEC"] = "1"
    os.execv(str(_uv_py), [str(_uv_py), os.path.abspath(__file__), *sys.argv[1:]])
for _sp in sorted((Path.home() / ".local/share/uv/tools/tauceti/lib").glob("python3.*/site-packages")):
    sys.path.insert(0, str(_sp))
if os.environ.get("TAUCETI_SITE_PACKAGES"):
    sys.path.insert(0, os.environ["TAUCETI_SITE_PACKAGES"])
from tauceti_worker import expanded_cache as ec  # noqa: E402  (SCHEMA, descriptions, native, hashes)

PACK = Path(os.environ.get("TCPACK_DIR", os.path.join(os.environ.get("TAUCETI_PACK_DIR", "/workspace/tcpack-pack"))))          # layers + index (few inodes)
WORK = Path(os.environ.get("TCPACK_WORK", "/mnt/tcpack/meta/tcpack"))   # staging + helper (inode-rich fs)
MNT = Path(os.environ.get("TCPACK_MOUNTS", "/t"))
CHUNK = int(os.environ.get("TCPACK_CHUNK", "4000"))
LEVEL = os.environ.get("TCPACK_ZSTD_LEVEL", "15")
GC_GIB = float(os.environ.get("TCPACK_GC_GIB", "20"))      # compact when layers exceed this
KEEP_REVS = int(os.environ.get("TCPACK_KEEP_REVS", "6"))    # revisions whose outputs stay live (two workers use up to 4)
CACHE = "https://cache.taucetiproject.org"
REPO = "TauCetiProject/TauCeti"
SCOPE = "TauCeti"


HASH_RE = re.compile(r"[0-9a-f]{16}")


def log(msg):
    print(time.strftime("%H:%M:%S"), "tcpack:", msg, flush=True)


@contextlib.contextmanager
def locked():
    PACK.mkdir(parents=True, exist_ok=True)
    with open(PACK / "lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def db():
    c = sqlite3.connect(PACK / "index.sqlite", timeout=600)
    c.executescript(
        """
        pragma journal_mode=wal;
        create table if not exists layers(id integer primary key, bytes integer, raw integer, created real, state text);
        create table if not exists artifacts(name text primary key, layer integer, dir text, size integer);
        create table if not exists mappings(input text primary key, data text);
        create table if not exists revisions(rev text primary key, toolchain text, ingested real, used real);
        create table if not exists revinputs(rev text, input text, primary key(rev, input));
        """
    )
    return c


def layer_file(i):
    return PACK / "layers" / f"L{i:04d}.sqfs"


def layer_mount(i):
    return MNT / f"L{i:04d}"


def sudo(*args):
    subprocess.run(["sudo", "-n", *args], check=True)


def mounted():
    out = set()
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        out.add(line.split()[4])
    return out


VIEW = Path(os.environ.get("TCPACK_VIEW", str(MNT / "v")))   # per-worker view: /t/v (worker1), /t/v-w2 (worker2)


def view_lowers():
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        parts = line.split()
        if parts[4] == str(VIEW):
            opts = line.split(" - ", 1)[1].split()[2]
            # Each layer is passed as its own lowerdir+= (a single lowerdir= string over 256 bytes
            # is rejected by the kernel's fsconfig, which capped the view at 28 layers).
            got = [o[len("lowerdir+="):] for o in opts.split(",") if o.startswith("lowerdir+=")]
            got += [o[len("lowerdir="):] for o in opts.split(",") if o.startswith("lowerdir=")]
            return ":".join(got)
    return None


def mount_all(c):
    """Mount every live layer, then one writable view over all of them at /t/v.

    The view is an overlay with metacopy=on: Lake chmods an artifact it finds already cached
    (Cache.saveArtifact), which a squashfs refuses (EROFS); through the view the chmod copies up
    metadata only (one small inode in the upper, no data). Artifact paths in the view are
    <archive>/<name>, the same whichever layer holds them, so store symlinks never change."""
    have = mounted()
    live = [i for (i,) in c.execute("select id from layers where state='live' order by id desc")]
    for i in live:
        m = layer_mount(i)
        if str(m) in have:
            continue
        sudo("mkdir", "-p", str(m))
        sudo("mount", "-t", "squashfs", "-o", "loop,ro,nodev,nosuid", str(layer_file(i)), str(m))
    if not live:
        return
    lowers = ":".join(str(layer_mount(i)) for i in live)
    current = view_lowers()
    if current == lowers:
        return
    if current is not None:
        subprocess.run(["sudo", "-n", "umount", "-l", str(VIEW)], check=True)
    # A lazily detached view may still hold its upper; overlayfs refuses an upper in use, so each
    # view gets a fresh upper (it only ever holds chmod metadata copy-ups). Old ones are dropped
    # once nothing is mounted on them.
    gens = sorted(int(p.name[5:]) for p in WORK.glob("view-*") if p.name[5:].isdigit())
    gen = (gens[-1] + 1) if gens else 1
    for g in gens:
        old = WORK / f"view-{g}"
        r = subprocess.run(["sudo", "-n", "rm", "-rf", "--one-file-system", str(old)], capture_output=True)
    upper, work = WORK / f"view-{gen}" / "upper", WORK / f"view-{gen}" / "work"
    upper.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    sudo("mkdir", "-p", str(VIEW))
    sudo("mount", "-t", "overlay", "overlay", "-o",
         "".join(f"lowerdir+={l}," for l in lowers.split(":")) + f"upperdir={upper},workdir={work},metacopy=on,redirect_dir=on,nodev,nosuid", str(VIEW))


def toolchain_dir(tc):
    return tc.replace("/", "--").replace(":", "---")


def git(cwd, *args):
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    return p.stdout.strip() if p.returncode == 0 else ""


def fetch(url, timeout=60):
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "curl/8.14.1"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if attempt == 3:
                raise
        except OSError:
            if attempt == 3:
                raise
        time.sleep(2 * (attempt + 1))


def revision_url(rev, tc):
    return f"{CACHE}/revisions/{REPO}/tc/{toolchain_dir(tc)}/{rev}.jsonl"


def published(checkout, ref, max_revs=100):
    """Nearest revision on `ref`'s first-parent history with published CI outputs and the same
    dependency pins (lake-manifest.json + lean-toolchain) as `ref` itself."""
    pins = (git(checkout, "show", f"{ref}:lake-manifest.json"), git(checkout, "show", f"{ref}:lean-toolchain"))
    tc = pins[1].strip()
    for rev in git(checkout, "rev-list", f"--max-count={max_revs}", ref).splitlines():
        if (git(checkout, "show", f"{rev}:lake-manifest.json"), git(checkout, "show", f"{rev}:lean-toolchain")) != pins:
            return None, tc  # older revisions have other dependencies: their outputs cannot match
        body = fetch(revision_url(rev, tc))
        if body is not None:
            return (rev, body), tc
    return None, tc


def parse_jsonl(body):
    rows = []
    for line in body.decode().splitlines()[1:]:
        if line.strip():
            key, archive = json.loads(line)
            if ec.HASH.fullmatch(key) and ec.ARTIFACT.fullmatch(archive) and archive.endswith(".ltar"):
                rows.append((key, archive))
    return rows


def leantar(checkout):
    env = dict(os.environ, LEAN_PATH="")
    prefix = subprocess.check_output(["lean", "--print-prefix"], cwd=checkout, env=env, text=True, timeout=30).strip()
    return Path(prefix) / "bin/leantar"


def hash_all(program, paths, workdir):
    out = {}
    for i in range(0, len(paths), 400):
        out.update(ec.hashes(program, paths[i : i + 400], workdir))
    return out


def ingest(c, checkout, rev, tc, body):
    rows = parse_jsonl(body)
    c.executemany("insert or ignore into revinputs values(?,?)", [(rev, k) for k, _ in rows])
    c.execute("insert or ignore into revisions values(?,?,?,?)", (rev, tc, time.time(), time.time()))
    c.commit()
    have = {k for (k,) in c.execute("select input from mappings")}
    todo = {}
    for key, archive in rows:
        if key not in have:
            todo.setdefault(archive, []).append(key)
    if not todo:
        log(f"revision {rev[:12]}: all {len(rows)} outputs already packed")
        return
    log(f"revision {rev[:12]}: {len(todo)} of {len(rows)} module archives to pack")
    WORK.mkdir(parents=True, exist_ok=True)
    program = ec.native(checkout, dict(os.environ), WORK / "helper-pool")
    tar = leantar(checkout)
    items = sorted(todo.items())
    for start in range(0, len(items), CHUNK):
        pack_chunk(c, checkout, items[start : start + CHUNK], program, tar)


def pack_chunk(c, checkout, items, program, tar):
    t0 = time.time()
    staging = Path(tempfile.mkdtemp(dir=WORK, prefix="stage-"))
    try:
        dl, x, layer = staging / "dl", staging / "x", staging / "layer"
        for d in (dl, x, layer):
            d.mkdir()

        def get(archive):
            data = fetch(f"{CACHE}/artifacts/{REPO}/{archive[:-5]}.art")
            if data is None:
                raise RuntimeError(f"archive {archive} missing on the cache service")
            (dl / archive).write_bytes(data)

        with concurrent.futures.ThreadPoolExecutor(32) as pool:
            list(pool.map(get, [a for a, _ in items]))
        t1 = time.time()
        got = hash_all(program, [dl / a for a, _ in items], staging)
        for a, _ in items:
            if got[str(dl / a)] != a[:-5]:
                raise RuntimeError(f"archive hash mismatch: {a}")
        jobs = []
        for a, keys in items:
            base = x / a[:-5]
            (base / "lib").mkdir(parents=True)
            (base / "ir").mkdir()
            jobs.append(dict(file=str(dl / a), hash=keys[0], base=[str(base / "lib"), str(base / "ir")]))
        subprocess.run([str(tar), "--jobs", "8", "-x", "-j", "-"], input=json.dumps(jobs), text=True, check=True, capture_output=True, timeout=1800)
        shutil.rmtree(dl)
        files = [p for p in x.rglob("*") if p.is_file() and p.suffix != ".trace"]
        computed = hash_all(program, files, staging)
        known = {n for (n,) in c.execute("select name from artifacts")}
        new_layer = (c.execute("select coalesce(max(id),0)+1 from layers").fetchone()[0])
        art_rows, map_rows, raw = {}, [], 0
        for a, keys in items:
            base = x / a[:-5]
            traces = list(base.rglob("*.trace"))
            if len(traces) != 1:
                raise RuntimeError(f"{a}: expected one module trace")
            data = json.loads(traces[0].read_text())["outputs"]
            data.pop("l", None)
            names = set(ec.descriptions(data))
            present = {}
            for p in base.rglob("*"):
                if str(p) in computed:
                    present[computed[str(p)] + "." + p.name.split(".", 1)[1]] = p
            if set(present) != names:
                raise RuntimeError(f"{a}: outputs disagree with the trace ({sorted(names ^ set(present))})")
            for name, p in present.items():
                if name in known or name in art_rows:
                    continue
                d = layer / a[:-5]
                d.mkdir(exist_ok=True)
                size = p.stat().st_size
                os.replace(p, d / name)
                os.chmod(d / name, 0o444)
                art_rows[name] = (name, new_layer, a[:-5], size)
                raw += size
            for k in keys:
                map_rows.append((k, json.dumps(dict(schemaVersion=ec.SCHEMA, service=None, data=data), separators=(",", ":"))))
        shutil.rmtree(x)
        t2 = time.time()
        if art_rows:
            (PACK / "layers").mkdir(parents=True, exist_ok=True)
            target = layer_file(new_layer)
            tmp = target.with_suffix(".tmp")
            subprocess.run(["mksquashfs", str(layer), str(tmp), "-noappend", "-comp", "zstd", "-Xcompression-level", LEVEL,
                            "-b", "1M", "-no-xattrs", "-force-uid", str(os.getuid()), "-force-gid", str(os.getgid()), "-quiet", "-no-progress", "-processors", str(os.cpu_count())],
                           check=True, stdout=subprocess.DEVNULL)
            if str(layer_mount(new_layer)) in mounted():  # orphan of an interrupted run reusing this id
                subprocess.run(["sudo", "-n", "umount", "-l", str(layer_mount(new_layer))], check=True)
            os.replace(tmp, target)
            c.execute("insert into layers values(?,?,?,?, 'live')", (new_layer, target.stat().st_size, raw, time.time()))
            c.executemany("insert or replace into artifacts values(?,?,?,?)", list(art_rows.values()))
            mount_all(c)
        c.executemany("insert or replace into mappings values(?,?)", map_rows)
        c.commit()
        sq = layer_file(new_layer).stat().st_size if art_rows else 0
        log(f"packed {len(items)} archives: {len(art_rows)} new artifacts, {raw/2**30:.2f} GiB raw -> {sq/2**30:.2f} GiB "
            f"(download+verify {t1-t0:.0f}s, unpack+hash {t2-t1:.0f}s, squash {time.time()-t2:.0f}s)")
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def populate(c, store, revs, checkout=None):
    """Write CI mappings and artifact symlinks for `revs` into Lake's store (idempotent)."""
    arts = store / "artifacts"
    outs = store / "outputs" / SCOPE
    arts.mkdir(parents=True, exist_ok=True)
    outs.mkdir(parents=True, exist_ok=True)
    where = {n: (l, d) for n, l, d in c.execute("select name, layer, dir from artifacts")}
    existing = {}
    with os.scandir(arts) as it:
        for e in it:
            existing[e.name] = e
    q = ",".join("?" * len(revs))
    rows = c.execute(f"select distinct m.input, m.data from revinputs r join mappings m on m.input=r.input where r.rev in ({q})", revs).fetchall()
    wrote = linked = relinked = 0
    ci = {}
    done = set()
    for key, text in rows:
        row = json.loads(text)
        ci[key] = row["data"]
        path = outs / (key + ".json")
        try:
            same = path.read_text() == text
        except FileNotFoundError:
            same = False
        if not same:
            tmp = path.with_name("." + key + ".tmp")
            tmp.write_text(text)
            os.replace(tmp, path)
            wrote += 1
        for name in ec.descriptions(row["data"]):
            if name in done:
                continue
            done.add(name)
            layer, d = where[name]
            target = f"{VIEW}/{d}/{name}"
            e = existing.get(name)
            if e is not None:
                if not e.is_symlink():
                    continue  # a local build with the same content hash: Lake's own file
                if os.readlink(e.path) == target:
                    continue
                tmp = arts / ("." + name + ".tmp")
                with contextlib.suppress(FileNotFoundError):
                    tmp.unlink()
                os.symlink(target, tmp)
                os.replace(tmp, arts / name)
                relinked += 1
            else:
                os.symlink(target, arts / name)
                linked += 1
    log(f"store {store}: {len(rows)} CI mappings ({wrote} written), {linked} artifact links added, {relinked} re-pointed")
    if checkout is not None:
        remove_dangling(Path(checkout) / ".lake/build", set(where))
        try:
            from tauceti_worker.canonical_store import Guard
            report = {}
            ec.drop_disagreeing_traces(checkout, ci, report, guard=Guard())
        except Exception as error:  # maintenance only
            log(f"trace check deferred: {error}")


def remove_dangling(build, known=None):
    """Build-tree names for symlinks whose layer was retired: delete them (and their .hash) so
    Lake restores fresh links instead of tripping over a dangling name.

    A link into this worker's view is dangling exactly when its artifact is in no live layer
    (`known` = names in the index): decided from readlink(2) alone, with no stat through the
    overlay (which took minutes for ~1M links). Anything else is checked with exists()."""
    if not build.is_dir():
        return
    prefix = str(VIEW) + "/"
    n = 0
    for here, dirs, files in os.walk(build):
        for f in files:
            p = os.path.join(here, f)
            try:
                t = os.readlink(p)
            except OSError:
                continue  # not a symlink
            dead = (os.path.basename(t) not in known) if (known is not None and t.startswith(prefix)) else not os.path.exists(p)
            if dead:
                os.unlink(p)
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(p + ".hash")
                n += 1
    if n:
        log(f"removed {n} dangling build-tree links under {build}")


def gc(c, force=False):
    total = sum(b for (b,) in c.execute("select bytes from layers where state='live'"))
    if not force and total < GC_GIB * 2**30:
        return
    keep = [r for (r,) in c.execute("select rev from revisions order by used desc limit ?", (KEEP_REVS,))]
    q = ",".join("?" * len(keep))
    live = set()
    for (text,) in c.execute(f"select distinct m.data from revinputs r join mappings m on m.input=r.input where r.rev in ({q})", keep):
        live.update(ec.descriptions(json.loads(text)["data"]))
    log(f"gc: layers {total/2**30:.1f} GiB; keeping {len(keep)} revisions, {len(live)} live artifacts")
    layers = c.execute("select id, bytes, raw from layers where state='live' order by id").fetchall()
    retire = []
    for lid, bytes_, raw in layers:
        rows = c.execute("select name, dir, size from artifacts where layer=?", (lid,)).fetchall()
        live_raw = sum(s for n, d, s in rows if n in live)
        if raw and live_raw / raw < 0.6:
            retire.append((lid, [(n, d, s) for n, d, s in rows if n in live]))
    if not retire:
        return
    # Repack live artifacts of retired layers in ~3 GiB raw batches. Store symlinks name
    # /t/v/<archive>/<name>, which does not depend on the layer, so a retired layer is dropped
    # (view remounted without it, file deleted) as soon as its live artifacts sit in a new layer:
    # the disk peak stays at the current layers plus one batch.
    staging = Path(tempfile.mkdtemp(dir=WORK, prefix="gc-"))
    try:
        batch, raw, pending = [], 0, []
        def drop(lids):
            for lid in lids:
                c.execute("delete from artifacts where layer=?", (lid,))
                c.execute("update layers set state='retired' where id=?", (lid,))
            c.commit()
            mount_all(c)
            release_layers(c)
        def flush():
            nonlocal batch, raw, pending
            if batch:
                new_layer = c.execute("select coalesce(max(id),0)+1 from layers").fetchone()[0]
                layer = staging / "layer"
                for n, d, s, src in batch:
                    (layer / d).mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(src, layer / d / n)
                target = layer_file(new_layer)
                subprocess.run(["mksquashfs", str(layer), str(target), "-noappend", "-comp", "zstd", "-Xcompression-level", LEVEL,
                                "-b", "1M", "-no-xattrs", "-force-uid", str(os.getuid()), "-force-gid", str(os.getgid()), "-quiet", "-no-progress"], check=True, stdout=subprocess.DEVNULL)
                c.execute("insert into layers values(?,?,?,?, 'live')", (new_layer, target.stat().st_size, raw, time.time()))
                c.executemany("update artifacts set layer=? where name=?", [(new_layer, n) for n, *_ in batch])
                c.commit()
                mount_all(c)
                shutil.rmtree(layer)
            drop(pending)
            batch, raw, pending = [], 0, []
        for lid, rows in retire:
            for n, d, s in rows:
                batch.append((n, d, s, layer_mount(lid) / d / n))
                raw += s
            pending.append(lid)
            if raw > 3 * 2**30:
                flush()
        flush()
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    c.execute(f"delete from revinputs where rev not in ({q})", keep)
    c.execute(f"delete from revisions where rev not in ({q})", keep)
    c.execute("delete from mappings where input not in (select input from revinputs)")
    c.commit()
    log(f"gc: retired layers {[l for l, _ in retire]}")


def release_retired(c, stores):
    """Detach and delete retired layers, then drop store symlinks of dead revisions."""
    release_layers(c)


def views_referencing(layer):
    """Mount points of tcpack overlay views (other workers' included) that still list `layer` as a lower."""
    users = []
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        parts = line.split()
        fields = line.split(" - ", 1)
        if len(fields) < 2 or fields[1].split()[0] != "overlay" or not parts[4].startswith(str(MNT) + "/"):
            continue
        lowers = []
        for o in fields[1].split()[2].split(","):
            if o.startswith("lowerdir+="):
                lowers.append(o[len("lowerdir+="):])
            elif o.startswith("lowerdir="):
                lowers += o[len("lowerdir="):].split(":")
        if str(layer) in lowers:
            users.append(parts[4])
    return users


def release_layers(c):
    """Detach and delete retired layers, except those another worker's view still stacks: that view
    is remounted without them at its owner's next prepare, so they are retried then."""
    for (lid,) in c.execute("select id from layers where state='retired'").fetchall():
        m = layer_mount(lid)
        users = views_referencing(m)
        if users:
            log(f"retired layer {lid} still used by {', '.join(users)}; kept until that view is remounted")
            continue
        if str(m) in mounted():
            subprocess.run(["sudo", "-n", "umount", "-l", str(m)])
        layer_file(lid).unlink(missing_ok=True)
        c.execute("update layers set state='deleted' where id=?", (lid,))
    c.commit()


def live_sets(c, revs=None):
    """(input keys, artifact names) of the revisions in `revs` (default: all still in the index)."""
    where = ""
    args = []
    if revs is not None:
        where = " where r.rev in (%s)" % ",".join("?" * len(revs))
        args = list(revs)
    inputs = {k for (k,) in c.execute("select distinct r.input from revinputs r" + where, args)}
    names = set()
    for (text,) in c.execute("select distinct m.data from revinputs r join mappings m on m.input=r.input" + where, args):
        names.update(ec.descriptions(json.loads(text)["data"]))
    return inputs, names


RECENT = ".tcpack-revs.json"   # per store: the revisions of its last two prepares (newest first)


def recent_revs(store):
    try:
        groups = json.loads((Path(store) / RECENT).read_text())
    except (OSError, ValueError):
        return None
    return sorted({r for g in groups for r in g})


def remember_revs(store, revs, keep_groups=2):
    try:
        groups = json.loads((Path(store) / RECENT).read_text())
    except (OSError, ValueError):
        groups = []
    groups = [sorted(revs)] + [g for g in groups if g != sorted(revs)]
    tmp = Path(store) / (RECENT + ".tmp")
    tmp.write_text(json.dumps(groups[:keep_groups]))
    os.replace(tmp, Path(store) / RECENT)


def retire_revisions(c, keep_n=None):
    """Forget all but the `keep_n` most recently used revisions (cheap: index rows only; layer bytes
    are reclaimed by gc). Without this, every new CI revision leaves its mappings and links in the
    store for ever and the inode count of the store grows with the number of revisions seen."""
    keep = [r for (r,) in c.execute("select rev from revisions order by used desc limit ?", (keep_n or KEEP_REVS,))]
    q = ",".join("?" * len(keep))
    n = c.execute(f"select count(*) from revisions where rev not in ({q})", keep).fetchone()[0]
    if n:
        c.execute(f"delete from revinputs where rev not in ({q})", keep)
        c.execute(f"delete from revisions where rev not in ({q})", keep)
        c.execute("delete from mappings where input not in (select input from revinputs)")
        c.commit()
        log(f"retired {n} old revisions from the index (keeping {len(keep)})")


def prune_store(c, store, extra_inputs=(), extra_names=(), dry=False, revs=None):
    """Bound the inodes of a Lake store: keep CI mappings and artifact links of live revisions only.

    * Live = the mappings of the revisions of this store's last two prepares (`revs`, remembered in
      the store itself; a worker's round only ever needs its own HEAD and base revisions), so the
      store's size does not depend on how many revisions the pack has seen or on the other worker.
    * outputs/*/*.json whose key is not a live input are deleted unless they belong to something
      other than CI (a Mathlib mapping from seed_mathlib, or a local build: it names a real file or
      a link outside this worker's view). Mappings whose artifacts are all gone are deleted too
      (Lake would fail on them; with no mapping it rebuilds).
    * artifact symlinks into this view are kept iff the name is live (or needed by a kept non-CI
      mapping). Decided from readlink(2) and an in-memory set: no stat through the overlay.
    * links elsewhere (the Mathlib pool) are dropped when they dangle. Real files are never
      touched here (prune_local_artifacts bounds them).
    Everything is derived from the index, so it is safe at any time except that a round in flight
    needs its own revisions' mappings: they are live because prepare marks them used first."""
    arts, outs = Path(store) / "artifacts", Path(store) / "outputs"
    if not arts.is_dir():
        return
    t0 = time.time()
    live_in, live_names = live_sets(c, revs)
    live_in |= set(extra_inputs)
    live_names |= set(extra_names)
    for key in extra_inputs:  # protected revisions: the mapping files themselves say what they need
        for sub in (outs.iterdir() if outs.is_dir() else ()):
            with contextlib.suppress(OSError):
                live_names.update(ARTIFACT_NAME.findall((sub / f"{key}.json").read_text()))
    prefix = str(VIEW) + "/"
    needed, dropped_json, kept_json = set(), 0, 0
    if outs.is_dir():
        for sub in outs.iterdir():
            if not sub.is_dir():
                continue
            with os.scandir(sub) as it:
                files = [(e.name, e.path) for e in it if e.name.endswith(".json") and not e.name.startswith(".")]
            for name, path in files:
                if name[:-5] in live_in:
                    continue
                try:
                    names = ARTIFACT_NAME.findall(Path(path).read_text())
                except OSError:
                    continue
                keep = False
                for n in names:
                    try:
                        t = os.readlink(arts / n)
                    except FileNotFoundError:
                        continue
                    except OSError:
                        keep = True  # a real file: a local build
                        break
                    if not t.startswith(prefix):
                        keep = True  # Mathlib pool link
                        break
                if keep:
                    needed.update(names)
                    kept_json += 1
                else:
                    dropped_json += 1
                    if not dry:
                        os.unlink(path)
    live_names |= needed
    dropped_links = kept_links = 0
    with os.scandir(arts) as it:
        entries = [(e.name, e.path) for e in it if e.is_symlink()]
    for name, path in entries:
        t = os.readlink(path)
        if t.startswith(prefix):
            dead = name not in live_names
        else:
            dead = not os.path.exists(path)
        if dead:
            dropped_links += 1
            if not dry:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(path)
        else:
            kept_links += 1
    log(f"{'would prune' if dry else 'pruned'} store {store}: {dropped_json} mappings and {dropped_links} links dropped, "
        f"{len(live_in)} live inputs, {kept_links} links and {kept_json} non-CI mappings kept ({time.time()-t0:.0f}s)")


def clean_scratch():
    """Leftovers of interrupted runs: staging / gc dirs older than a day, stale temp names."""
    for pattern in ("stage-*", "gc-*"):
        for d in WORK.glob(pattern):
            if time.time() - d.stat().st_mtime > 86400:
                shutil.rmtree(d, ignore_errors=True)


MATHLIB_EXT = {"olean": "lib", "olean.server": "lib", "olean.private": "lib", "ilean": "lib", "ir": "lib",
               "ir.sig": "lib", "ltar": "lib", "c": "ir", "bc": "ir"}


def seed_mathlib(store, checkout):
    """Point Lake's store at the shared Mathlib entry, so Lake never copies Mathlib.

    With LAKE_ARTIFACT_CACHE on, Lake's first run over the worker's Mathlib view finds no store
    mapping for a Mathlib module and caches its outputs: it chmods each file in the view (the
    rootless overlay copies the whole file into the round's upper) and copies it into the store
    (a hard link cannot leave the overlay). That came to ~6 GB of upper plus ~6 GB of store
    copies. With a mapping per module (the entry's own trace outputs) and store symlinks to the
    entry's files, Lake takes its restore path, finds the file already in the build directory and
    uses it as is: no chmod, no copy, no new file."""
    link = checkout / ".lake" / "packages" / "mathlib"
    if not link.is_symlink():
        return
    target = Path(os.readlink(link))
    rev, pool = target.parent.name, target.parents[2]
    toolchain = (checkout / "lean-toolchain").read_text().strip().rsplit(":", 1)[-1].lstrip("v")
    mappings = links = 0
    for ready in sorted((pool / "entries").glob("*/ready.json")):
        try:
            spec = json.loads(ready.read_text())["spec"]
        except (OSError, ValueError, KeyError):
            continue
        if spec.get("closure", {}).get("mathlib") != rev or f"version {toolchain}," not in spec.get("abi", ""):
            continue
        for pkg in sorted(p for p in (ready.parent / "build").iterdir() if p.is_dir()):
            outdir = store / "outputs" / pkg.name
            outdir.mkdir(parents=True, exist_ok=True)
            lib = pkg / "lib" / "lean"
            for root_, _, files in os.walk(lib):
                for f in files:
                    if not f.endswith(".trace"):
                        continue
                    trace = Path(root_) / f
                    try:
                        t = json.loads(trace.read_text())
                        key, data = t["depHash"], t["outputs"]
                    except (OSError, ValueError, KeyError, TypeError):
                        continue
                    if not isinstance(data, dict) or not HASH_RE.fullmatch(key):
                        continue
                    rel = trace.relative_to(lib).with_suffix("")
                    srcs = {}
                    for name in ec.descriptions(data):
                        h, ext = name.split(".", 1)
                        base = (lib if MATHLIB_EXT.get(ext) == "lib" else pkg / "ir") / rel
                        src = Path(str(base) + "." + ext)
                        try:
                            ok = MATHLIB_EXT.get(ext) and (Path(str(src) + ".hash")).read_text().strip().zfill(16) == h
                        except OSError:
                            ok = False
                        if not ok:
                            break
                        srcs[name] = src
                    else:
                        out = outdir / f"{key}.json"
                        if not out.exists():
                            out.write_text(json.dumps(dict(schemaVersion=ec.SCHEMA, service=None, data=data), separators=(",", ":")))
                            mappings += 1
                        for name, src in srcs.items():
                            dst = store / "artifacts" / name
                            if not os.path.lexists(dst):
                                dst.parent.mkdir(parents=True, exist_ok=True)
                                os.symlink(src, dst)
                                links += 1
    log(f"store {store}: Mathlib closure {rev[:12]}: {mappings} mappings, {links} artifact links added")



ARTIFACT_NAME = re.compile(r"[0-9a-f]{16}\.[a-z.]+")
LOCAL_GIB = float(os.environ.get("TCPACK_LOCAL_CACHE_GIB", "4.0"))   # cap on locally built (non-CI) store files


def prune_local_artifacts(store, cap_gib=None):
    """Bound the regular files in the Lake store (outputs the worker's own builds cached).

    The worker's Lake prune is switched off (TAUCETI_LAKE_PRUNE=0), and CI outputs are symlinks
    into the layers, so only locally built artifacts are real files here. Symlinks are never
    touched (populate / release_retired own them). Above the cap, delete oldest-mtime regular files
    until the total is at most 75% of it. An output mapping that names a pruned artifact is
    deleted with it: Lake would otherwise fail on the mapping ("artifact not found in cache"),
    while with no mapping it simply rebuilds the module."""
    cap = (LOCAL_GIB if cap_gib is None else cap_gib) * 2**30
    arts = Path(store) / "artifacts"
    if not arts.is_dir():
        return 0
    files, total = [], 0
    with os.scandir(arts) as it:
        for e in it:
            if e.is_symlink() or not e.is_file(follow_symlinks=False):
                continue
            st = e.stat(follow_symlinks=False)
            files.append((st.st_mtime, e.name, st.st_size))
            total += st.st_size
    if total <= cap:
        log(f"local artifacts: {len(files)} files, {total/2**20:.0f} MiB (cap {cap/2**20:.0f} MiB)")
        return 0
    files.sort()
    target, pruned, freed = 0.75 * cap, set(), 0
    for _, name, size in files:
        if total - freed <= target:
            break
        try:
            os.unlink(arts / name)
        except FileNotFoundError:
            pass
        pruned.add(name)
        freed += size
    dropped = 0
    outputs = Path(store) / "outputs"
    for out in outputs.glob("*/*.json") if outputs.is_dir() else ():
        try:
            if any(n in pruned for n in ARTIFACT_NAME.findall(out.read_text())):
                out.unlink()
                dropped += 1
        except OSError:
            continue
    log(f"local artifacts: pruned {len(pruned)} of {len(files)} files, {freed/2**20:.0f} MiB (was {total/2**20:.0f} MiB, "
        f"cap {cap/2**20:.0f} MiB); dropped {dropped} output mappings")
    return len(pruned)


def prepare(args):
    checkout = Path(args.checkout).resolve()
    store = Path(os.environ["LAKE_CACHE_DIR"])
    with locked():
        c = db()
        mount_all(c)
        revs = []
        for ref in ("HEAD", "origin/" + os.environ.get("TAUCETI_BASE_BRANCH", "main")):
            hit, tc = published(checkout, ref)
            if hit is None:
                log(f"{ref}: no published outputs with the same dependencies in the last 100 commits")
                continue
            rev, body = hit
            log(f"{ref}: using CI outputs of {rev[:12]}")
            ingest(c, checkout, rev, tc, body)
            c.execute("update revisions set used=? where rev=?", (time.time(), rev))
            c.commit()
            revs.append(rev)
        if not revs:
            log("no usable CI outputs")
            return 3
        retire_revisions(c)
        gc(c)
        populate(c, store, revs, checkout)
        seed_mathlib(store, checkout)
        remember_revs(store, revs)
        prune_store(c, store, revs=recent_revs(store))
        release_retired(c, [store])
        prune_local_artifacts(store)
        clean_scratch()
        status(c)
    return 0


def status(c):
    rows = c.execute("select state, count(*), coalesce(sum(bytes),0), coalesce(sum(raw),0) from layers group by state").fetchall()
    for state, n, b, r in rows:
        log(f"layers {state}: {n}, {b/2**30:.2f} GiB packed ({r/2**30:.2f} GiB raw)")
    log(f"artifacts {c.execute('select count(*) from artifacts').fetchone()[0]}, mappings {c.execute('select count(*) from mappings').fetchone()[0]}, "
        f"revisions {[r[:12] for (r,) in c.execute('select rev from revisions order by used desc')]}")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare"); p.add_argument("--checkout", required=True)
    p = sub.add_parser("ingest"); p.add_argument("--checkout", required=True); p.add_argument("--rev", required=True)
    p = sub.add_parser("populate"); p.add_argument("--store", required=True); p.add_argument("--rev", action="append", required=True); p.add_argument("--checkout")
    sub.add_parser("mount"); sub.add_parser("status")
    p = sub.add_parser("gc"); p.add_argument("--force", action="store_true")
    p = sub.add_parser("prune"); p.add_argument("--store", required=True); p.add_argument("--dry-run", action="store_true")
    p.add_argument("--protect", action="append", default=[], help="full revision whose mappings/links must survive (a round in flight)")
    p.add_argument("--checkout")
    p.add_argument("--seed", action="append", default=[], help="comma-separated revision prefixes of one past prepare (newest first); records them in the store")
    a = ap.parse_args()
    if a.cmd == "prepare":
        return prepare(a)
    with locked():
        c = db()
        if a.cmd == "mount":
            mount_all(c)
        elif a.cmd == "status":
            status(c)
        elif a.cmd == "ingest":
            tc = git(a.checkout, "show", f"{a.rev}:lean-toolchain").strip()
            body = fetch(revision_url(a.rev, tc))
            if body is None:
                raise SystemExit("revision not published")
            mount_all(c)
            ingest(c, Path(a.checkout), a.rev, tc, body)
            status(c)
        elif a.cmd == "populate":
            mount_all(c)
            populate(c, Path(a.store), a.rev, a.checkout)
        elif a.cmd == "gc":
            gc(c, force=a.force)
            status(c)
        elif a.cmd == "prune":
            ins = set()
            for rev in a.protect:
                tc = git(a.checkout, "show", f"{rev}:lean-toolchain").strip()
                body = fetch(revision_url(rev, tc))
                if body is None:
                    raise SystemExit(f"revision {rev} not published")
                ins.update(key for key, _ in parse_jsonl(body))
            revs = None
            if a.seed:
                groups = []
                for g in a.seed:
                    full = []
                    for pre in g.split(","):
                        hit = [r for (r,) in c.execute("select rev from revisions where rev like ?", (pre + "%",))]
                        if len(hit) != 1:
                            raise SystemExit(f"revision prefix {pre}: {len(hit)} matches")
                        full.append(hit[0])
                    groups.append(sorted(full))
                if not a.dry_run:
                    (Path(a.store) / RECENT).write_text(json.dumps(groups[:2]))
                revs = sorted({r for g in groups[:2] for r in g})
            else:
                revs = recent_revs(a.store)
            if revs is None:
                raise SystemExit("store has no recorded revisions yet (run a prepare or pass --seed)")
            prune_store(c, Path(a.store), ins, (), dry=a.dry_run, revs=revs)
    return 0


if __name__ == "__main__":
    sys.exit(main())
