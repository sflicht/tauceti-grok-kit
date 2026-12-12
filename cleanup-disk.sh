#!/usr/bin/env bash
# cleanup-disk.sh - automated, idempotent disk cleanup for the TauCeti worker box (tcpack layout).
#
#   $TAUCETI_KIT_DIR/cleanup-disk.sh [--dry-run] [--rebind-deleted] [--remount-views]
#                                          [--min-age-hours N] [--low-gb N] [--no-trim]
#
# Steps (each safe to repeat; nothing is touched while it is referenced or younger than --min-age-hours):
#   1. Unused elan toolchains          (elan toolchain uninstall)
#   2. Unreferenced mathlib-builds     (sources/<rev> + entries/<key> under cache-tauceti)
#   3. Orphaned /t/L* squashfs mounts  (not a lowerdir of any /t overlay view and not 'live' in index.sqlite)
#   4. /t/L* mounts whose backing file is "(deleted)" but still stacked by /t/v, /t/v-w2:
#        reports reclaimable GB; --rebind-deleted swaps the loop device's backing file to the identical
#        copy under the pack dir with LOOP_CHANGE_FD (online, no unmount, workers undisturbed; content is
#        cmp-verified first); --remount-views is the heavier fallback and only runs when nothing uses /t.
#   5. fstrim of the sparse meta image filesystem, with before/after numbers.
# Never cd into checkouts; never kills or signals any process.
# Exit: 0 ok, 1 error, 3 ok but HOST_FS still below --low-gb (default 15) after cleanup.
# Portable: locations are env-overridable (HOST_FS, META_MNT, META_IMG, PACK_DIR, VIEW_MNT, CHECKOUTS, ...).
set -uo pipefail
cd /workspace 2>/dev/null || cd /
export PATH=$HOME/.elan/bin:$PATH:/sbin:/usr/sbin
if [ -z "${LOG_FILE:-}" ]; then LOG_FILE=$HOME/.local/state/tauceti-cleanup.log; fi
export LOG_FILE
mkdir -p "$(dirname "$LOG_FILE")"
exec python3 - "$@" <<'PY'
import argparse, fcntl, glob, json, os, re, shutil, sqlite3, subprocess, sys, time

E = os.environ.get
HOST_FS  = E("HOST_FS", "/mnt/bot")   # filesystem holding meta.img (override if different)
META_MNT = E("META_MNT", E("TAUCETI_MOUNT", "/mnt/tcpackm"))
META_IMG = E("META_IMG", E("TAUCETI_META_IMG", "/mnt/bot/tcpack/meta.img"))
PACK_DIR = E("PACK_DIR", E("TAUCETI_PACK_DIR", "/workspace/tcpack-pack"))
VIEW_MNT = E("VIEW_MNT", E("TAUCETI_VIEW_ROOT", "/t"))
CHECKOUTS = E("CHECKOUTS", META_MNT + "/checkouts")
MB_ROOT  = E("MATHLIB_BUILDS", META_MNT + "/cache-tauceti/mathlib-builds/v4")
TOOLCHAINS = E("ELAN_TOOLCHAINS", os.path.expanduser("~/.elan/toolchains"))
PROJECT_GLOB = E("PROJECT_GLOB", "/workspace/*/lean-toolchain")
MOUNT_SCRIPT = E("MOUNT_SCRIPT", os.path.join(E("TAUCETI_KIT_DIR", "/workspace/tauceti-grok-kit"), "mount-tcpack.sh"))
LOG_FILE = E("LOG_FILE")
GB = 1e9

ap = argparse.ArgumentParser(prog="cleanup-disk.sh")
ap.add_argument("--dry-run", action="store_true", help="report only; change nothing (fstrim included)")
ap.add_argument("--rebind-deleted", action="store_true", help="online-swap loop backing files of (deleted) layers to the identical live copy")
ap.add_argument("--remount-views", action="store_true", help="fallback: unmount+remount all /t layers/views, only if nothing uses them")
ap.add_argument("--min-age-hours", type=float, default=24)
ap.add_argument("--low-gb", type=float, default=15)
ap.add_argument("--no-trim", action="store_true")
A = ap.parse_args()
NOW = time.time()
MIN_AGE = A.min_age_hours * 3600
DRY = A.dry_run
errors = []
warns = []

logf = open(LOG_FILE, "a")
def log(msg, level="INFO"):
    line = "%s cleanup-disk[%s]%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S %Z"), level, " DRY" if DRY else "", msg)
    print(line, flush=True); logf.write(line + chr(10)); logf.flush()

def sh(cmd, check=False, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, check=check, **kw)

def free_gb(p):
    try:
        s = os.statvfs(p); return s.f_bavail * s.f_frsize / GB
    except OSError:
        return float("nan")

def img_alloc_gb():
    try: return os.stat(META_IMG).st_blocks * 512 / GB
    except OSError: return float("nan")

def snapshot(tag):
    log("%s: %s free %.2f GB | %s free %.2f GB | meta.img allocated %.2f GB" % (tag, HOST_FS, free_gb(HOST_FS), META_MNT, free_gb(META_MNT), img_alloc_gb()))
    return free_gb(HOST_FS), free_gb(META_MNT), img_alloc_gb()

lock = open(os.path.expanduser("~/.local/state/tauceti-cleanup.lock"), "w")
try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    print("another cleanup-disk.sh is running; exiting"); sys.exit(0)

log("start args=%s" % " ".join(sys.argv[1:]))
before = snapshot("before")

# ================= 1. toolchains =================
def tc_name(d):    return d.replace("---", ":").replace("--", "/")
def tc_tail(s):    return re.split(r"[:]|---", s)[-1].strip()

def referenced_toolchains():
    refs = {}   # tail -> reason
    def add(tok, why):
        tok = tok.strip()
        if tok: refs.setdefault(tc_tail(tok), why)
    # (a) running processes: exe / cmdline mentioning a toolchain dir, ELAN_TOOLCHAIN in env
    for p in glob.glob("/proc/[0-9]*"):
        try:
            blob = " ".join([os.readlink(p + "/exe") if os.path.islink(p + "/exe") else "",
                             open(p + "/cmdline", "rb").read().replace(b"\0", b" ").decode("utf8", "replace")])
        except OSError: continue
        for m in re.finditer(r"/toolchains/([^/\s]+)/", blob):
            add(tc_name(m.group(1)), "running process %s" % os.path.basename(p))
        try:
            for kv in open(p + "/environ", "rb").read().split(b"\0"):
                if kv.startswith(b"ELAN_TOOLCHAIN="): add(kv[15:].decode(), "ELAN_TOOLCHAIN of pid %s" % os.path.basename(p))
        except OSError: pass
    # (b) worker checkouts, (c) workspace projects, plus mathlib sources' own pins
    files = glob.glob(CHECKOUTS + "/*/*/lean-toolchain") + glob.glob(PROJECT_GLOB) + glob.glob(MB_ROOT + "/sources/*/*/lean-toolchain")
    for f in files:
        try: add(open(f).read().split()[0], "pinned by " + f)
        except (OSError, IndexError): pass
    # (d) elan default and directory overrides
    for cmd in (["elan", "default"], ["elan", "override", "list"]):
        r = sh(cmd)
        for m in re.finditer(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+|\bv?[0-9]+[.][0-9]+[.][0-9]+(?:-rc[0-9]+)?\b|\b(?:stable|beta|nightly)\b", r.stdout):
            add(m.group(0), " ".join(cmd))
    # extra safety: revisions tcpack used recently still point at their toolchain
    try:
        c = sqlite3.connect("file:%s/index.sqlite?mode=ro" % PACK_DIR, uri=True, timeout=5)
        for tc, used in c.execute("select toolchain, used from revisions"):
            if tc and used and NOW - used < MIN_AGE: add(tc, "tcpack revision used <%gh ago" % A.min_age_hours)
    except sqlite3.Error as e:
        log("could not read tcpack revisions (%s); relying on other signals" % e, "WARN")
    return refs

def step_toolchains():
    log("== 1. elan toolchains ==")
    if not os.path.isdir(TOOLCHAINS): log("no toolchain dir"); return
    refs = referenced_toolchains()
    freed = 0
    for d in sorted(os.listdir(TOOLCHAINS)):
        path = os.path.join(TOOLCHAINS, d)
        if not os.path.isdir(path): continue
        size = int(sh(["du", "-sk", path]).stdout.split()[0] or 0) * 1024
        age = NOW - os.stat(path).st_mtime
        why = refs.get(tc_tail(tc_name(d)))
        if why: log("keep %s (%.1f GB): referenced - %s" % (d, size / GB, why))
        elif age < MIN_AGE: log("keep %s (%.1f GB): modified %.1f h ago (< %g h)" % (d, size / GB, age / 3600, A.min_age_hours))
        else:
            name = tc_name(d)
            log("UNINSTALL %s (%.1f GB, unreferenced, %.1f h old)" % (name, size / GB, age / 3600))
            if not DRY:
                r = sh(["elan", "toolchain", "uninstall", name])
                if r.returncode: errors.append("elan uninstall " + name); log("uninstall failed: " + r.stderr.strip()[-300:], "ERROR")
                else: freed += size
    log("toolchains: freed %.2f GB" % (freed / GB))

# ================= 2. mathlib builds =================
def step_mathlib():
    log("== 2. mathlib-builds ==")
    src_root, ent_root = MB_ROOT + "/sources", MB_ROOT + "/entries"
    if not os.path.isdir(src_root) and not os.path.isdir(ent_root): log("no mathlib-builds dir"); return
    used_sources = {}
    for link in glob.glob(CHECKOUTS + "/*/*/.lake/packages/*"):
        if not os.path.islink(link): continue
        m = re.match(re.escape(os.path.realpath(src_root)) + r"/([^/]+)", os.path.realpath(link))
        if m: used_sources.setdefault(m.group(1), link)
    def mtime(p):
        try: return os.lstat(p).st_mtime
        except OSError: return NOW
    def du(p): return int(sh(["du", "-sk", p]).stdout.split()[0] or 0) * 1024
    ent_rev = {}
    for e in glob.glob(ent_root + "/*"):
        try: ent_rev[e] = json.load(open(e + "/ready.json"))["spec"]["closure"]["mathlib"]
        except Exception: ent_rev[e] = None
    freed = [0]
    def remove(p, size):
        log("REMOVE %s (%.2f GB)" % (p, size / GB))
        if DRY: return
        sh(["chmod", "u+w", os.path.dirname(p)]); sh(["chmod", "-R", "u+w", p])
        r = sh(["rm", "-rf", "--one-file-system", p])
        if os.path.exists(p): errors.append("rm " + p); log("could not fully remove %s: %s" % (p, r.stderr.strip()[-200:]), "ERROR")
        else: freed[0] += size
    keep_revs = set(used_sources)
    for e, rev in sorted(ent_rev.items()):
        size = du(e); age = NOW - max(mtime(e), mtime(e + "/ready.json"))
        if rev is None: log("keep %s: unreadable ready.json (not clearly stale)" % e, "WARN")
        elif rev in used_sources: log("keep entry %s (%.1f GB): mathlib %s in use via %s" % (os.path.basename(e)[:12], size / GB, rev[:10], used_sources[rev]))
        elif age < MIN_AGE: keep_revs.add(rev); log("keep entry %s: modified %.1f h ago" % (os.path.basename(e)[:12], age / 3600))
        else: remove(e, size)
    for s in sorted(glob.glob(src_root + "/*")):
        rev = os.path.basename(s); size = du(s); age = NOW - mtime(s)
        if rev in keep_revs: log("keep source %s (%.2f GB): in use / paired with a kept entry" % (rev[:10], size / GB))
        elif age < MIN_AGE: log("keep source %s: modified %.1f h ago" % (rev[:10], age / 3600))
        else: remove(s, size)
    log("mathlib-builds: freed %.2f GB" % (freed[0] / GB))

# ================= 3/4. /t/L* mounts =================
def layer_state():
    try:
        c = sqlite3.connect("file:%s/index.sqlite?mode=ro" % PACK_DIR, uri=True, timeout=5)
        return {int(i): s for i, s in c.execute("select id,state from layers")}
    except sqlite3.Error as e:
        log("index.sqlite unreadable (%s): orphan unmounts disabled this run" % e, "WARN"); return None

def mount_table():
    mounts, lowers = {}, {}
    pat = re.compile("^" + re.escape(VIEW_MNT) + "/L([0-9]+)$")
    for l in open("/proc/self/mountinfo").read().splitlines():
        p = l.split(); f = l.split(" - ", 1)[1].split()
        m = pat.match(p[4])
        if m and f[0] == "squashfs": mounts[int(m.group(1))] = f[1]
        if f[0] == "overlay" and p[4].startswith(VIEW_MNT + "/"):
            for o in f[2].split(","):
                if o.startswith("lowerdir+="): lowers.setdefault(o[10:], set()).add(p[4])
                elif o.startswith("lowerdir="):
                    for x in o[9:].split(":"): lowers.setdefault(x, set()).add(p[4])
    return mounts, lowers

def loop_backing():
    out = {}
    for l in sh(["sudo", "-n", "losetup", "-l", "-n", "-O", "NAME,BACK-FILE"]).stdout.splitlines():
        p = l.split(None, 1)
        if len(p) == 2: out[p[0]] = p[1].strip()
    return out

def dev_bytes(dev):
    try: return int(open("/sys/block/%s/size" % os.path.basename(dev)).read()) * 512
    except OSError: return 0

def step_mounts():
    log("== 3. orphaned %s/L* mounts ==" % VIEW_MNT)
    state = layer_state(); mounts, lowers = mount_table(); back = loop_backing()
    log("%d layer mounts; %d stacked by views %s" % (len(mounts), sum(1 for i in mounts if "%s/L%04d" % (VIEW_MNT, i) in lowers), sorted({v for s in lowers.values() for v in s})))
    freed = 0
    if state is not None:
        for i, dev in sorted(mounts.items()):
            mp = "%s/L%04d" % (VIEW_MNT, i)
            if mp in lowers: continue
            deleted = "(deleted)" in back.get(dev, "")
            st = state.get(i, "absent")
            if st == "live": log("note %s is in no view but index says live (next 'tcpack mount' restacks it); left alone" % mp); continue
            sz = dev_bytes(dev)
            log("UNMOUNT orphan %s (%s, index state=%s, backing %s, %.2f GB)" % (mp, dev, st, back.get(dev, "?"), sz / GB))
            if not DRY:
                r = sh(["sudo", "-n", "umount", "-l", mp])
                if r.returncode: errors.append("umount " + mp); log(r.stderr.strip(), "ERROR")
                elif deleted: freed += sz
    mi = open("/proc/self/mountinfo").read()
    for dev, bf in sorted(back.items()):
        if re.search(r"/layers/L[0-9]+[.]sqfs", bf) and "(deleted)" in bf and (" " + dev + " ") not in mi and (" " + dev + chr(10)) not in mi:
            log("DETACH leaked loop %s -> %s (%.2f GB)" % (dev, bf, dev_bytes(dev) / GB))
            if not DRY:
                sz = dev_bytes(dev); r = sh(["sudo", "-n", "losetup", "-d", dev])
                if r.returncode: errors.append("losetup -d " + dev); log(r.stderr.strip(), "ERROR")
                else: freed += sz
    log("orphan mounts: freed ~%.2f GB" % (freed / GB))

CHANGE_FD = """
import fcntl, os, sys
lf = os.open(sys.argv[1], os.O_RDONLY); nf = os.open(sys.argv[2], os.O_RDONLY)
fcntl.ioctl(lf, 0x4C06, nf)
"""

def busy_users():
    me = os.getpid(); users = []
    for p in glob.glob("/proc/[0-9]*"):
        pid = int(os.path.basename(p))
        if pid == me: continue
        hit = False
        try:
            for fd in glob.glob(p + "/fd/*") + [p + "/cwd", p + "/root"]:
                try:
                    if os.readlink(fd).startswith(VIEW_MNT + "/"): hit = True; break
                except OSError: pass
            if not hit:
                for l in open(p + "/maps"):
                    if (" " + VIEW_MNT + "/") in l: hit = True; break
        except OSError: continue
        if hit:
            try: users.append((pid, open(p + "/comm").read().strip()))
            except OSError: pass
    return users

def step_deleted():
    log("== 4. (deleted)-backed layers still stacked by views ==")
    mounts, lowers = mount_table(); back = loop_backing()
    cand = []
    for i, dev in sorted(mounts.items()):
        mp = "%s/L%04d" % (VIEW_MNT, i)
        if "(deleted)" in back.get(dev, "") and mp in lowers: cand.append((i, dev, dev_bytes(dev)))
    total = sum(c[2] for c in cand)
    log("%d layers held via deleted backing files: %.2f GB reclaimable (L%s)" % (len(cand), total / GB, ", L".join("%04d" % c[0] for c in cand[:3]) + (" ..." if len(cand) > 3 else "")))
    if not cand: return
    if not (A.rebind_deleted or A.remount_views):
        log("reclaim online with --rebind-deleted (identical copies exist under %s/layers; no unmount, workers keep running)" % PACK_DIR)
        log("fallback: 'tauceti-wrapper workers drain', then --remount-views, then restart the manager")
        return
    if A.rebind_deleted:
        freed = 0
        for i, dev, sz in cand:
            new = "%s/layers/L%04d.sqfs" % (PACK_DIR, i)
            roname = "/sys/block/%s/ro" % os.path.basename(dev)
            ro = open(roname).read().strip() if os.path.exists(roname) else "?"
            if not os.path.isfile(new) or os.path.getsize(new) != sz or ro != "1":
                log("skip L%04d: replacement missing / size differs / device not read-only (ro=%s)" % (i, ro), "WARN"); continue
            if DRY: log("would verify (cmp) and rebind %s -> %s (%.2f GB)" % (dev, new, sz / GB)); continue
            r = sh(["sudo", "-n", "nice", "-n", "19", "cmp", dev, new])
            if r.returncode: errors.append("cmp L%04d" % i); log("L%04d differs from its replacement (%s); NOT rebinding" % (i, (r.stdout or r.stderr).strip()), "ERROR"); continue
            r = sh(["sudo", "-n", "python3", "-c", CHANGE_FD, dev, new])
            if r.returncode: errors.append("rebind L%04d" % i); log("LOOP_CHANGE_FD failed for %s: %s" % (dev, r.stderr.strip()[-200:]), "ERROR"); continue
            now = loop_backing().get(dev, "?")
            if now != new: errors.append("verify L%04d" % i); log("L%04d backing is %s after rebind" % (i, now), "ERROR"); continue
            freed += sz; log("rebound %s -> %s (%.2f GB released)" % (dev, new, sz / GB))
        log("rebind-deleted: released ~%.2f GB" % (freed / GB))
    if A.remount_views:
        users = busy_users()
        if users:
            log("NOT remounting: processes use %s: %s; run 'tauceti-wrapper workers drain', wait for rounds to end, retry" % (VIEW_MNT, users[:8]), "WARN")
        elif DRY: log("would unmount all views/layers and re-run %s" % MOUNT_SCRIPT)
        else:
            for v in sorted({v for s in lowers.values() for v in s}): sh(["sudo", "-n", "umount", "-l", v])
            for i in mounts: sh(["sudo", "-n", "umount", "-l", "%s/L%04d" % (VIEW_MNT, i)])
            r = sh([MOUNT_SCRIPT])
            log("remount via %s rc=%d %s" % (MOUNT_SCRIPT, r.returncode, r.stdout.strip()[-200:]), "INFO" if r.returncode == 0 else "ERROR")
            if r.returncode: errors.append("remount-views")

# ================= 5. fstrim =================
def step_trim():
    log("== 5. fstrim %s ==" % META_MNT)
    if A.no_trim: log("skipped (--no-trim)"); return
    if DRY: log("would run: sudo fstrim -v %s" % META_MNT); return
    r = sh(["sudo", "-n", "fstrim", "-v", META_MNT])
    log("fstrim rc=%d %s" % (r.returncode, (r.stdout + r.stderr).strip()), "INFO" if r.returncode == 0 else "ERROR")
    if r.returncode: errors.append("fstrim")

for step in (step_toolchains, step_mathlib, step_mounts, step_deleted, step_trim):
    try: step()
    except Exception as e:
        errors.append(step.__name__); log("%s crashed: %r" % (step.__name__, e), "ERROR")

after = snapshot("after")
log("delta: %s %+.2f GB | %s %+.2f GB | meta.img %+.2f GB" % (HOST_FS, after[0] - before[0], META_MNT, after[1] - before[1], after[2] - before[2]))
if after[0] < A.low_gb: warns.append("low-disk"); log("%s has only %.1f GB free (< %g GB)" % (HOST_FS, after[0], A.low_gb), "WARN")
status = "error" if errors else ("low-disk" if warns else "ok")
log("RESULT: %s%s" % (status, (" errors=" + ",".join(errors)) if errors else ""))
sys.exit(1 if errors else (3 if warns else 0))
PY
