#!/usr/bin/env python3
"""calvaire · an add-only archive of WhatsApp chats from an iPhone.

The phone's real backup stays on iCloud. calvaire makes its own short-lived
local backup, takes the WhatsApp part out, and deletes the rest.

Two sources (D-15). WhatsApp keeps its chat database out of every phone
backup, so the messages come from WhatsApp for Mac (a linked device, its
own copy of the chats). The media comes from the phone backup.

One run:
  1. find the iPhone (USB first, then Wi-Fi)
  2. make a local backup into calvaire's own folder (idevicebackup2)
  3. copy WhatsApp for Mac's chat database and export it
  4. copy every WhatsApp media file from the phone backup into the archive,
     and link each one to its message where chat and file size match
  5. merge the export into the archive: messages and media are only added
  6. rebuild the HTML view from the archive record
  7. verify each media file of the backup by its bytes, in the archive and in
     an add-only second copy in iCloud Drive (D-19)
  8. delete the local backup and the work folder
  9. with a vault set: the new media goes up as tar bundles, each one read
     back and proven before the ledger names it (record/vault.tsv)
 10. the last line: `clear` (every file held twice, and in the vault; no
     vault set is always `hold`, B3) or `hold` (any doubt)

The archive lives in CALVAIRE_ARCHIVE_DIR, else config "archive_dir".
Nothing in the archive is ever deleted by this script.
"""

import datetime as dt
import fcntl
import getpass
import hashlib
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

HOME = Path.home()
CACHE = HOME / "Library/Caches/calvaire"
# a guard kept on the Mac, outside the sync folder: the pinned device and
# the size of the record, so a vanished or shrunk record is caught
LOCAL_DIR = Path(os.environ.get(
    "CALVAIRE_LOCAL_DIR", HOME / "Library/Application Support/calvaire"))


def load_config():
    """config.json on the Mac: {"backup_dir": ..., "backup_image": ...}."""
    try:
        return json.loads((LOCAL_DIR / "config.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception:
        raise SystemExit("config-unreadable")


def configured_backup_dir():
    """CALVAIRE_BACKUP_DIR, else config "backup_dir", else the cache."""
    env = os.environ.get("CALVAIRE_BACKUP_DIR")
    if env:
        return Path(env)
    if load_config().get("backup_dir"):
        return Path(load_config()["backup_dir"])
    return CACHE / "backup"


def configured_image():
    """CALVAIRE_BACKUP_IMAGE, else config "backup_image", else none.

    A disk image on a drive. Its own APFS format stores small files tightly,
    where an exFAT drive gives every file a whole block (1 MB on a large drive).
    """
    env = os.environ.get("CALVAIRE_BACKUP_IMAGE")
    if env:
        return Path(env)
    value = load_config().get("backup_image")
    return Path(value) if value else None


try:
    BACKUP_ROOT = configured_backup_dir()
except SystemExit:
    BACKUP_ROOT = None  # config.json unreadable: the import goes on, the run stops on it
MARKER = ".calvaire-backups"  # calvaire deletes only inside a folder that carries this
BACKUP_TIMEOUT_S = 4 * 3600
WORK_ROOT = Path(os.environ.get("CALVAIRE_WORK_ROOT") or CACHE)  # the lock lives here
ARCHIVE_NAME = "calvaire"
FINDER_BACKUPS = HOME / "Library/Application Support/MobileSync"
KEYCHAIN_SERVICE = "calvaire"
KEYCHAIN_ACCOUNT = "iphone-backup"
DOMAIN = "AppDomainGroup-group.net.whatsapp.WhatsApp.shared"
# WhatsApp for Mac's own chat database; reading it needs Full Disk Access
MAC_DB = HOME / "Library/Group Containers/group.net.whatsapp.WhatsApp.shared/ChatStorage.sqlite"
APPLE_EPOCH = 978307200  # WhatsApp's dates count from 1 Jan 2001
# a phone file is saved at or after its message: received files when they
# download, sent ones as they go. SLACK allows for clocks and ordering.
MATCH_SLACK_S = 600
CHAT_WINDOW_S = 30 * 86400  # chat and size match: file within 30 days of the message
SIZE_WINDOW_S = 86400  # size alone: within one day, and only in one-to-one chats
# WhatsApp message types that carry a file, read off the Mac database on
# 19 nov 2026: image, video, audio, document, gif, sticker and three more
# file-bearing kinds. Link previews and other text kinds are left out.
FILE_KINDS = (1, 2, 3, 8, 11, 15, 20, 23, 24)
MISSING = "The media is missing"  # the exporter's own marker, matched as data
MIN_FREE_GB = 5
FLOOR_GB = 3  # the backup stops if free space falls under this
SPARE_GB = 2
TMP_NAME = ".calvaire-tmp.part"
PREV_RECORD = "record/chats.prev.json"  # kept on the Mac only (D-22)  # the one temp file name in any media folder


class Stop(Exception):
    """A run ends with a one-word status."""

    def __init__(self, status, code=1):
        super().__init__(status)
        self.status = status
        self.code = code


def log(key, value):
    # keys padded to 16, and never fewer than one space before the dot
    print(f"{time.strftime('%H:%M:%S')} {key:<15} · {value}", flush=True)


# ---------- places ----------

def archive_dir():
    """CALVAIRE_ARCHIVE_DIR, else config "archive_dir", else stop: no guessed place."""
    override = os.environ.get("CALVAIRE_ARCHIVE_DIR") or load_config().get("archive_dir")
    if override:
        return Path(override).expanduser()
    raise Stop("no-archive-dir")


def same_place(a, b):
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def overlaps(a, b):
    """True when one folder is, or is inside, the other.

    Names alone miss a folder spelt in another letter case (APFS ignores
    case) or reached through a firmlink, so the folders themselves are
    compared too, up each parent chain.
    """
    if a == b or a in b.parents or b in a.parents:
        return True
    return any(same_place(p, y) for x, y in ((a, b), (b, a)) for p in (x, *x.parents))


def check_backup_root(root, others=()):
    """calvaire deletes its backups, so its folder must be its own.

    It must be an absolute path, away from Finder's backups (and the place
    Finder's Backup symlink points to), away from calvaire's other folders,
    and either new, empty, or already carrying calvaire's marker file.
    Returns the resolved folder, with the marker in place.
    """
    root = Path(root).expanduser()
    if not root.is_absolute():
        raise Stop("backup-dir-not-absolute")
    r = root.resolve()
    finder = {FINDER_BACKUPS.resolve(), (FINDER_BACKUPS / "Backup").resolve()}
    if any(overlaps(r, f) for f in finder):
        raise Stop("backup-dir-is-finder")
    if any(overlaps(r, Path(o).expanduser().resolve()) for o in others):
        raise Stop("backup-dir-overlaps")
    # a folder on a drive needs the drive plugged in; never make the
    # folder on the Mac's own disk in its place
    parts = r.parts
    if len(parts) >= 3 and parts[1] == "Volumes":
        mount = Path(*parts[:3])
        if not os.path.ismount(mount):
            raise Stop("no-backup-drive")
    if r.exists():
        if not r.is_dir():
            raise Stop("backup-dir-not-calvaire")
        if not (r / MARKER).is_file():
            if any(r.iterdir()):
                raise Stop("backup-dir-not-calvaire")
    r.mkdir(parents=True, exist_ok=True)
    (r / MARKER).touch()
    return r


WORK_MARKER = ".calvaire-work"


def wipe_work(work):
    """Wipe the work folder, but only one calvaire made."""
    if not work.is_dir() or work.is_symlink():
        return
    if (work / WORK_MARKER).is_file():
        # the marker goes last, so a kill part way leaves a folder that
        # still says it is calvaire's
        for child in work.iterdir():
            if child.name == WORK_MARKER:
                continue
            try:
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
            except OSError:
                pass  # it stays, and the check below keeps the marker with it
        if any(c.name != WORK_MARKER for c in work.iterdir()):
            return  # a child stayed: the marker stays too, so the next run tries again
        try:
            (work / WORK_MARKER).unlink(missing_ok=True)
        except OSError:
            return
    try:
        if not any(work.iterdir()):
            work.rmdir()  # an empty folder is nobody's data
    except OSError:
        pass


def demote(status, code, key, e):
    """A clean-up step at the end of a run failed: one mark, and a done run is
    done no more (so the word is hold and the vault step is skipped).
    Returns (status, code)."""
    if isinstance(e, KeyboardInterrupt):
        log(key, "interrupted")
        return "interrupted", 130
    log(key, f"error-{type(e).__name__}")
    if status.startswith("done"):
        return f"error-{type(e).__name__}", 1
    return status, code or 1


IMAGE_VOLNAME = "calvaire-backup"
IMAGE_SIZE_GB = 60  # the most it may grow to; it takes only what it holds


def drive_mounted(path):
    parts = Path(path).parts
    if len(parts) >= 3 and parts[1] == "Volumes":
        return os.path.ismount(Path(*parts[:3]))
    return True


def attach_image(image):
    """Mount calvaire's disk image (made on first use). Returns its mount point."""
    image = Path(image).expanduser()
    if not image.is_absolute():
        raise Stop("backup-image-not-absolute")
    if not drive_mounted(image):
        raise Stop("no-backup-drive")
    if not image.exists():
        r = subprocess.run(["hdiutil", "create", "-size", f"{IMAGE_SIZE_GB}g",
                            "-type", "SPARSEBUNDLE", "-fs", "APFS",
                            "-volname", IMAGE_VOLNAME, str(image)],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise Stop("image-create-failed")
        log("image", "created")
    r = subprocess.run(["hdiutil", "attach", "-plist", "-nobrowse", "-owners", "on",
                        str(image)], capture_output=True)
    if r.returncode != 0:
        raise Stop("image-attach-failed")
    try:
        entities = plistlib.loads(r.stdout).get("system-entities", [])
    except Exception:
        entities = []
    points = [e["mount-point"] for e in entities if e.get("mount-point")]
    if not points:
        raise Stop("image-attach-failed")
    return Path(points[0])


def detach_image(mount, image, compact=True):
    """Unmount the image, then, with `compact` (a backup was deleted this
    run), give its freed space back to the drive."""
    r = subprocess.run(["hdiutil", "detach", str(mount)], capture_output=True)
    if r.returncode != 0:
        time.sleep(5)
        r = subprocess.run(["hdiutil", "detach", "-force", str(mount)], capture_output=True)
    if r.returncode != 0:
        log("image", "still-mounted")
        return
    if not compact:
        log("image", "detached")
        return
    start = time.monotonic()
    subprocess.run(["hdiutil", "compact", str(image)], capture_output=True)
    log("image", f"detached · compact {time.monotonic() - start:.0f} s")


def delete_backup(folder):
    """Delete one calvaire backup. True when it is gone."""
    folder = Path(folder)
    # the folder must be a plain child of the marked folder: no `..`, no slash
    if folder.name in ("", ".", "..") or "/" in folder.name or folder.is_symlink() \
            or folder.resolve().parent != folder.parent.resolve() \
            or not (folder.parent / MARKER).is_file():
        return False
    shutil.rmtree(folder, ignore_errors=True)
    return not folder.exists()


def free_gb(path):
    return shutil.disk_usage(path).free / 1e9


def tree_bytes(path):
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def wipe(path):
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)


# ---------- held: the same bytes, proven by a hash ----------

HASHES = "hashes.tsv"  # archive media: phone path · bytes · sha256, written at copy time
SECOND_HASHES = "second.tsv"  # second copy: archive path · bytes · sha256, written at copy time
ICLOUD_DRIVE = HOME / "Library/Mobile Documents/com~apple~CloudDocs"
DATALESS = getattr(stat, "SF_DATALESS", 0x40000000)
CONFLICT = ("conflict",)  # one path with two hashes in a list: never held


def fsync_file(path):
    """Push one finished file to disk, so a rename never names a short file."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def is_placeholder(path):
    """True when a cloud folder keeps only a stub of the file.

    A read would download it, so a stub is never read to check it.
    """
    return bool(getattr(os.lstat(path), "st_flags", 0) & DATALESS)


NOT_UTF8 = re.compile("[\udc80-\udcff]")  # a byte that did not decode, kept by surrogateescape


def tsv_rows(path, bad=None):
    """Each line of a tab list, split on tabs. A line holding a byte that is not
    UTF-8 is skipped alone, so a torn letter never hides the rows after it;
    each one skipped is added to `bad` when it is given."""
    with open(path, encoding="utf-8", errors="surrogateescape") as f:
        for line in f:
            if NOT_UTF8.search(line):
                if bad is not None:
                    bad.append(line)
                continue
            yield line.rstrip("\n").split("\t")


def read_hashes(path, bad=None, doubt=None):
    """{path: (bytes, sha256)} from an add-only hash list.

    A bad line is skipped and a path with two different hashes is CONFLICT,
    so a doubtful entry never proves a file held. A row whose size is not
    ASCII digits proves nothing and is skipped, so a good row added later
    heals its path; its path goes into `doubt` when it is given.
    """
    out = {}
    try:
        for parts in tsv_rows(path, bad):
            if len(parts) != 3 or not parts[0] or len(parts[2]) != 64:
                continue
            if not re.fullmatch(r"[0-9]+", parts[1]):
                if doubt is not None:
                    doubt.add(parts[0])
                continue
            value = (int(parts[1]), parts[2])
            out[parts[0]] = value if out.get(parts[0], value) == value else CONFLICT
    except OSError:
        pass
    return out


def append_hashes(path, rows):
    """Add {path: (bytes, sha256, ...)} to a hash list. Lines are only ever added."""
    rows = {k: v for k, v in rows.items()
            if not any(c in x for x in (k, *map(str, v)) for c in "\t\n\r")}
    if not rows:
        return
    with open(path, "a+b") as g:  # a torn last line must not swallow the next row
        g.seek(0, os.SEEK_END)
        torn = g.tell() > 0 and (g.seek(-1, os.SEEK_END), g.read(1))[1] != b"\n"
    with open(path, "a", encoding="utf-8") as f:
        if torn:
            f.write("\n")
        for k, v in rows.items():
            f.write("\t".join((k, *map(str, v))) + "\n")
        f.flush()
        os.fsync(f.fileno())


def held_copy(path, size, want, recorded):
    """True when `path` holds the bytes whose sha256 is `want`.

    A stub in a cloud folder is never read: it counts only by the hash
    calvaire wrote when it copied the file. Every doubt is False.
    """
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or st.st_size != size:
        return False
    if is_placeholder(path):
        return recorded == (size, want)
    if recorded not in (None, (size, want)):
        return False
    try:
        return sha256_file(path) == want
    except OSError:
        return False


# ---------- the phone ----------

def tool(name):
    path = shutil.which(name) or f"/opt/homebrew/bin/{name}"
    if not os.path.exists(path):
        raise Stop("no-backup-tool")
    return path


def connected_phones(network=False):
    r = subprocess.run([tool("idevice_id"), "-n" if network else "-l"],
                       capture_output=True, text=True)
    # a device id is letters, digits and dashes; anything else is never used
    # as a folder name (it would let a delete reach outside the marked folder)
    return [line.strip() for line in r.stdout.splitlines()
            if re.fullmatch(r"[0-9A-Za-z_-]{1,64}", line.strip())]


def pick_phone(pinned=None):
    """Return (udid, over_wifi). USB first, then Wi-Fi."""
    wanted = (os.environ.get("CALVAIRE_DEVICE") or pinned or "").lower()
    for network in (False, True):
        phones = connected_phones(network)
        if wanted:
            match = [p for p in phones if p.lower() == wanted]
            if match:
                return match[0], network
            continue
        if len({p.lower() for p in phones}) > 1:
            raise Stop("many-devices")
        if phones:
            return phones[0], network
    raise Stop("no-phone")


def make_backup(udid, network):
    BACKUP_ROOT.mkdir(parents=True, exist_ok=True)
    os.chmod(BACKUP_ROOT, 0o700)
    args = [tool("idevicebackup2"), "-u", udid]
    if network:
        args.append("-n")
    args += ["backup", str(BACKUP_ROOT)]
    # watch the disk while the backup runs; a full disk can freeze the Mac
    p = subprocess.Popen(args)
    start = time.monotonic()
    while True:
        try:
            p.wait(timeout=5)
            break
        except subprocess.TimeoutExpired:
            pass
        if free_gb(BACKUP_ROOT) < FLOOR_GB:
            p.terminate()
            p.wait()
            raise Stop("disk-full")
        if time.monotonic() - start > BACKUP_TIMEOUT_S:
            p.terminate()
            p.wait()
            raise Stop("backup-timeout")
    if p.returncode != 0:
        raise Stop("backup-failed")


def newest_backup(pinned=None):
    """Return (folder, backup time, device name, device id) of the newest
    finished backup in calvaire's backup folder.

    With no pin: one device only, or CALVAIRE_DEVICE names it. Two devices
    with no pin stop the run, so an iPad or another person's phone never
    mixes in.
    """
    if not BACKUP_ROOT.exists():
        raise Stop("no-backup")
    try:
        entries = list(BACKUP_ROOT.iterdir())
    except PermissionError:
        raise Stop("no-disk-access")
    found = []
    for d in entries:
        info, manifest = d / "Info.plist", d / "Manifest.db"
        if d.is_symlink() or not (info.is_file() and manifest.is_file()):
            continue
        try:
            with open(info, "rb") as f:
                p = plistlib.load(f)
        except Exception:
            continue
        when = p.get("Last Backup Date")
        if not isinstance(when, dt.datetime):
            continue
        device_id = str(p.get("Unique Identifier") or p.get("Target Identifier")
                        or d.name).lower()
        found.append((d, when, p.get("Device Name", ""), device_id))
    if not found:
        raise Stop("no-backup")
    wanted = (os.environ.get("CALVAIRE_DEVICE") or pinned or "").lower()
    if wanted:
        found = [b for b in found if b[3] == wanted]
        if not found:
            raise Stop("device-missing")
    elif len({b[3] for b in found}) > 1:
        raise Stop("many-devices")
    best = max(found, key=lambda b: b[1])
    if not backup_finished(best[0]):
        raise Stop("backup-unfinished")
    return best


def backup_finished(folder):
    """Info.plist's date is written when a backup starts, so only
    Status.plist saying "finished" proves the backup is whole."""
    try:
        with open(folder / "Status.plist", "rb") as f:
            return plistlib.load(f).get("SnapshotState") == "finished"
    except Exception:
        return False


# ---------- the export ----------

def keychain_password():
    r = subprocess.run(
        ["security", "find-generic-password",
         "-s", KEYCHAIN_SERVICE, "-a", KEYCHAIN_ACCOUNT, "-w"],
        capture_output=True, text=True)
    if r.returncode != 0:
        raise Stop("no-password")
    return r.stdout.rstrip("\n")


def run_exporter(argv, cwd):
    """Run the exporter in this process. Its password prompt reads the Keychain."""
    from Whatsapp_Chat_Exporter import __main__ as wts
    real_getpass = getpass.getpass
    getpass.getpass = lambda prompt="": keychain_password()
    old_cwd, old_argv = os.getcwd(), sys.argv
    os.chdir(cwd)
    sys.argv = ["wtsexporter", "--no-banner", *argv]
    try:
        wts.main()
    except SystemExit as e:
        if e.code not in (None, 0):
            raise Stop(f"exporter-{e.code}")
    finally:
        os.chdir(old_cwd)
        sys.argv = old_argv
        getpass.getpass = real_getpass


# ---------- the messages: WhatsApp for Mac ----------

def mac_db_path():
    return Path(os.environ.get("CALVAIRE_MAC_DB") or MAC_DB)


def snapshot_mac_db(src, dest_dir):
    """Copy WhatsApp for Mac's database into the work folder, read-only.

    SQLite's own backup reads one consistent state of the database and its
    -wal file, even while WhatsApp writes. The source is opened read-only.
    The copy is then checked; a failed check tries once more.
    """
    import sqlite3
    if not src.exists():
        raise Stop("no-mac-db")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    for attempt in (1, 2):
        if dest.exists():
            dest.unlink()
        try:
            source = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
            copy = sqlite3.connect(dest)
            try:
                source.backup(copy)
                ok = copy.execute("pragma quick_check").fetchone()[0] == "ok"
            finally:
                copy.close()
                source.close()
        except (PermissionError, sqlite3.OperationalError) as e:
            if attempt == 2 or "auth" in str(e).lower() or isinstance(e, PermissionError):
                raise Stop("no-disk-access")
            ok = False
        except sqlite3.DatabaseError:
            ok = False
        if ok:
            return dest
        time.sleep(5)
    raise Stop("mac-db-unreadable")


def mac_summary(db):
    """(message count, newest message date) of a WhatsApp database."""
    import sqlite3
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    n, newest = con.execute("select count(*), max(ZMESSAGEDATE) from ZWAMESSAGE").fetchone()
    con.close()
    when = dt.datetime.fromtimestamp(newest + APPLE_EPOCH, dt.timezone.utc) if newest else None
    return n, when


def mac_media_rows(db):
    """Every media message in the Mac database: (message row, chat, size, unix time)."""
    import sqlite3
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    kinds = ",".join(str(k) for k in FILE_KINDS)
    rows = con.execute(f"""
        select m.Z_PK, s.ZCONTACTJID, mi.ZFILESIZE, m.ZMESSAGEDATE
        from ZWAMEDIAITEM mi
        join ZWAMESSAGE m on m.Z_PK = mi.ZMESSAGE
        join ZWACHATSESSION s on s.Z_PK = m.ZCHATSESSION
        where m.ZMESSAGETYPE in ({kinds})""").fetchall()
    con.close()
    return [(pk, jid, size or 0, (date or 0) + APPLE_EPOCH) for pk, jid, size, date in rows]


def export_mac(db, work):
    """Export the Mac database into work/out/result.json (no media)."""
    (work / DOMAIN).mkdir(exist_ok=True)  # the exporter wants a media folder
    run_exporter(["-i", "-d", str(db), "-m", DOMAIN, "-o", "out",
                  "-j", "out/result.json", "--no-html"], work)
    result = work / "out" / "result.json"
    if not result.is_file():
        raise Stop("export-empty")
    add_stanzas(db, result)
    return work / "out"


def add_stanzas(db, result):
    """Put WhatsApp's full message id on each exported message, as "stanza".

    The exporter cuts the id (ZSTANZAID) to 17 characters for key_id, so two
    messages can share it. It keys each message of a chat by its row in the
    Mac database (`current_chat.add_message(message_pk, message)`, where
    message_pk is ZWAMESSAGE.Z_PK), so a result.json key is str(Z_PK). The
    full id is taken only when that row's id starts with the message's
    key_id. `db` is the work copy of the Mac database. The id is never
    printed. Returns the count of messages that got one.
    """
    import sqlite3
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            ids = dict(con.execute(
                "select Z_PK, ZSTANZAID from ZWAMESSAGE where ZSTANZAID is not null"))
        finally:
            con.close()
        data = json.loads(result.read_text(encoding="utf-8"))
    except (OSError, ValueError, sqlite3.Error):
        raise Stop("stanza-unreadable")
    n = 0
    for chat in data.values():
        messages = chat.get("messages") if isinstance(chat, dict) else None
        for key, msg in (messages or {}).items():
            if not (isinstance(key, str) and key.isdigit() and str(int(key)) == key
                    and isinstance(msg, dict)):
                continue  # not a row number: a call, keyed by its own call id
            full = ids.get(int(key))
            if isinstance(full, str) and full and msg.get("key_id") == full[:17]:
                msg["stanza"] = full
                n += 1
    part = result.with_name(result.name + ".part")
    with open(part, "w", encoding="utf-8") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(part, result)
    return n


# ---------- the media: the phone backup ----------

MEDIA_PREFIXES = ("Message/Media/", "Media/")  # chat media, then profile photos
UNKNOWN_SIZE = -1  # the backup's index did not say; never held
THUMB = ".thumb"  # a small preview; kept only when its full file is not in the backup
# verify hashes an encrypted file up to this size in memory, with no hash.part
# write; the library holds about 3 times the file while it decrypts
HASH_IN_MEMORY = 256 * 2**20


class PhoneBackup:
    """Read WhatsApp's media files out of a phone backup, encrypted or not."""

    def __init__(self, folder, scratch=None):
        """`scratch`: the folder the library's decrypted index goes into (the
        run's work folder, wiped every run), in place of the Mac's $TMPDIR."""
        import sqlite3
        import tempfile
        self.folder = folder
        self.why = {}  # media(): the reason for each file with no size
        with open(folder / "Manifest.plist", "rb") as f:
            self.encrypted = bool(plistlib.load(f).get("IsEncrypted"))
        if self.encrypted:
            from iphone_backup_decrypt import EncryptedBackup
            # the library makes its temp folder in __init__ with tempfile.mkdtemp()
            old = tempfile.tempdir
            try:
                if scratch is not None:
                    tempfile.tempdir = str(scratch)
                self.eb = EncryptedBackup(backup_directory=str(folder),
                                          passphrase=keychain_password(),
                                          cleanup=True, check_same_thread=False)
            finally:
                tempfile.tempdir = old
            try:
                self.eb.test_decryption()
            except Exception:
                self.drop_index()
                raise Stop("wrong-password")
            self.con = self.eb._temp_manifest_db_conn
            try:
                # the library's lookup (relativePath = ? AND flags = 1) walks every
                # file row for every file unless SQLite has statistics
                self.con.execute("analyze")
            except Exception:
                pass
        else:
            self.con = sqlite3.connect(f"file:{folder / 'Manifest.db'}?mode=ro", uri=True)

    def media(self):
        """[(path in the backup, size, unix time)] for WhatsApp's media files.

        A size that cannot be read is UNKNOWN_SIZE: that file is never held.
        A size of 0 is trusted only when the backup stores no bytes for it.
        `self.why` gets the reason for each UNKNOWN_SIZE file: `bad-name`;
        `no-size-stored` (the backup stores bytes for it, or that cannot be
        told); `no-size-empty` (the backup stores nothing for it).
        """
        out, self.why = [], {}
        for rel, file_id, blob in self.con.execute(
                "select relativePath, fileID, file from Files where domain = ? and flags = 1",
                (DOMAIN,)):
            if not rel.startswith(MEDIA_PREFIXES):
                continue
            if "\\" in rel or "\0" in rel or any(p in ("", ".", "..") for p in rel.split("/")):
                out.append((rel, UNKNOWN_SIZE, 0))  # never written; the run holds
                self.why[rel] = "bad-name"
                continue
            try:
                info = plistlib.loads(blob)["$objects"][1]
                size, when = int(info["Size"]), int(info.get("LastModified", 0))
            except Exception:
                size, when = UNKNOWN_SIZE, 0
            if size == 0:
                # the rule of a missing size: only nothing stored (no blob, or 0
                # bytes) is trusted as empty; bytes or a failed look is a doubt
                reason = self.stored_reason(file_id)
                if reason != "no-size-empty":
                    size = UNKNOWN_SIZE
                    self.why[rel] = reason
            elif size == UNKNOWN_SIZE:
                self.why[rel] = self.stored_reason(file_id)
            out.append((rel, size, when))
        return drop_covered_thumbs(out)

    def stored_reason(self, file_id):
        """Does the backup store bytes for a file whose size the index lacks?
        Nothing stored (no file, or 0 bytes) is `no-size-empty`. Bytes, or any
        doubt (a strange id, a failed look), is `no-size-stored`."""
        try:
            if not isinstance(file_id, str) or not re.fullmatch(r"[0-9a-fA-F]{6,}", file_id):
                return "no-size-stored"
            return "no-size-stored" if os.lstat(self.folder / file_id[:2] / file_id).st_size \
                else "no-size-empty"
        except FileNotFoundError:
            return "no-size-empty"
        except Exception:
            return "no-size-stored"

    def blob(self, rel):
        """Where an unencrypted backup keeps one file's bytes."""
        file_id = self.con.execute(
            "select fileID from Files where domain = ? and relativePath = ?",
            (DOMAIN, rel)).fetchone()[0]
        return self.folder / file_id[:2] / file_id

    def extract(self, rel, dest):
        if self.encrypted:
            self.eb.extract_file(relative_path=rel, domain_like=DOMAIN,
                                 output_filename=str(dest))
            return
        shutil.copy2(self.blob(rel), dest)

    def sha256(self, rel, size, scratch):
        """The sha256 of one file's bytes in the backup.

        An encrypted file up to HASH_IN_MEMORY is decrypted in memory and
        hashed there, with no write. A larger one is decrypted into
        `scratch`, hashed, then removed. A wrong length raises: not held.
        """
        if size == 0:
            return hashlib.sha256(b"").hexdigest()
        if not self.encrypted:
            return sha256_file(self.blob(rel))
        if 0 < size <= HASH_IN_MEMORY:
            data = self.eb.extract_file_as_bytes(rel, domain_like=DOMAIN)
            if len(data) != size:
                raise ValueError("size")
            return hashlib.sha256(data).hexdigest()
        tmp = scratch / "hash.part"
        try:
            self.extract(rel, tmp)
            if tmp.stat().st_size != size:
                raise ValueError("size")
            return sha256_file(tmp)
        finally:
            if tmp.exists():
                tmp.unlink()

    def close(self):
        """Let go of the backup's index, so the disk image can unmount."""
        try:
            self.con.close()
        except Exception:
            pass
        if self.encrypted:
            self.drop_index()

    def drop_index(self):
        """Remove the library's decrypted index and its temp folder, once. The
        library's own warning names a path, so its print never reaches Terminal."""
        import contextlib
        import io
        if not getattr(self.eb, "_cleanup_option", False):
            return
        self.eb._cleanup_option = False  # done here; the library's own exit skips it
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                self.eb._cleanup()
        except Exception:
            pass


def drop_covered_thumbs(files):
    """Drop a .thumb only when a full file with bytes (size > 0) is in the list;
    an empty full file, or one whose size the index does not give, never covers
    it. Keep every other .thumb.

    The full file of `a/x.thumb` is `a/x.<any ending>`; of `a/x.jpg.thumb`, `a/x.jpg`.
    """
    full = set()
    for rel, size, _ in files:
        if rel.endswith(THUMB) or not (isinstance(size, int) and size > 0):
            continue
        full.add(rel)
        head, dot, ending = rel.rpartition(".")
        if dot and head and "/" not in ending:
            full.add(head)
    return [f for f in files if not f[0].endswith(THUMB) or f[0][:-len(THUMB)] not in full]


def chat_of(rel):
    """The chat a phone media path belongs to: Message/Media/<chat>/..."""
    parts = rel.split("/")
    return parts[2] if len(parts) > 3 else ""


def match_media(mac_rows, phone_files):
    """Link phone media files to Mac messages. Returns {message row: path}.

    The two devices name their copies differently, so a file and a message
    are paired only when exactly one of each shares a key, and the file was
    saved at or after the message:
      1. same chat and size, file within CHAT_WINDOW_S of the message
      2. what is left in one-to-one chats (the Mac may name a person by a
         private id where the phone uses the number): size alone, file
         within SIZE_WINDOW_S
    A wrong link would be kept for good, so anything less sure stays
    unlinked. An unlinked file is still archived.
    """
    from collections import defaultdict
    links = {}
    person = ("lid", "s.whatsapp.net")

    def in_time(m, p, window):
        return m[3] - MATCH_SLACK_S <= p[2] <= m[3] + window

    # a Mac row with no size may own any file near its time; a pair that
    # such a row could also claim is doubtful, so it stays unlinked
    import bisect
    unsized = defaultdict(list)
    for r in mac_rows:
        if not r[2]:
            unsized[r[1]].append(r[3])
    for times in unsized.values():
        times.sort()
    every_unsized = sorted(t for times in unsized.values() for t in times)

    def doubtful(times, p, window):
        i = bisect.bisect_left(times, p[2] - window)
        return i < len(times) and times[i] <= p[2] + MATCH_SLACK_S

    def unique_pairs(macs, phones, key_m, key_p):
        by_m, by_p = defaultdict(list), defaultdict(list)
        for r in macs:
            by_m[key_m(r)].append(r)
        for p in phones:
            by_p[key_p(p)].append(p)
        return [(by_m[k][0], by_p[k][0]) for k in by_m
                if len(by_m[k]) == 1 and len(by_p.get(k, ())) == 1]

    for m, p in unique_pairs(mac_rows, phone_files,
                             lambda r: (r[1], r[2]), lambda p: (chat_of(p[0]), p[1])):
        if m[2] and in_time(m, p, CHAT_WINDOW_S) \
                and not doubtful(unsized.get(m[1], []), p, CHAT_WINDOW_S):
            links[str(m[0])] = p[0]
    used = set(links.values())
    left_m = [r for r in mac_rows if str(r[0]) not in links
              and r[1].rsplit("@", 1)[-1] in person]
    left_p = [p for p in phone_files if p[0] not in used
              and chat_of(p[0]).rsplit("@", 1)[-1] in person]
    for m, p in unique_pairs(left_m, left_p, lambda r: r[2], lambda p: p[1]):
        if m[2] and in_time(m, p, SIZE_WINDOW_S) \
                and not doubtful(every_unsized, p, SIZE_WINDOW_S):
            links[str(m[0])] = p[0]
    return links


def path_clash(folder, root):
    """True when `folder`, or a folder above it up to `root`, is there but is not
    a plain folder (a file, or a link)."""
    p = Path(folder)
    while p != Path(root) and p != p.parent:
        if p.is_symlink() or (p.exists() and not p.is_dir()):
            return True
        p = p.parent
    return False


def archive_phone_media(phone, files, media_root, hash_file=None, why=None):
    """Copy media files the archive does not hold yet. Never overwrite, never delete.

    Returns (added, bytes, failed paths, {path: sha256 of the copy}). Each
    copy is hashed on the Mac before it takes its name, and the hash goes
    into `hash_file` at once. A file that cannot be read whole is skipped
    and tried again next run; it never stops the messages. `why`, a dict,
    gets one short reason per failed path.
    """
    added = added_bytes = 0
    failed = set()
    copied = {}
    if why is None:
        why = {}
    for rel, size, _ in files:
        if size < 0:
            failed.add(rel)
            why[rel] = getattr(phone, "why", {}).get(rel, "no-size")
            continue
        d = media_root / rel
        if d.exists():
            # the Mac's disk ignores letter case, the phone's does not: a file
            # whose name differs only in case is another file, not this one.
            # verify_held holds it only through its own side copy
            if d.name not in os.listdir(d.parent):
                why[rel] = "case-twin"
            continue
        if path_clash(d.parent, media_root):
            # a file sits where a folder of this path goes: never moved to make room
            failed.add(rel)
            why[rel] = "path-clash"
            continue
        part = d.with_name(TMP_NAME)
        try:
            d.parent.mkdir(parents=True, exist_ok=True)
            if size == 0:
                part.write_bytes(b"")  # an empty file has no key to decrypt with
            else:
                phone.extract(rel, part)
            if part.stat().st_size != size:
                raise ValueError("size")
            digest = sha256_file(part)
        except Exception as e:
            failed.add(rel)
            why[rel] = "copy-" + type(e).__name__
            if part.exists():
                part.unlink()
            continue
        fsync_file(part)
        os.replace(part, d)
        copied[rel] = digest
        if hash_file is not None:
            append_hashes(hash_file, {rel: (size, digest)})
        added += 1
        added_bytes += size
    return added, added_bytes, failed, copied


def second_dir(others=()):
    """The second copy: CALVAIRE_SECOND_DIR, else calvaire/ in iCloud Drive.

    None when it cannot be used: iCloud Drive is off (no parent folder),
    the folder is refused, or it overlaps one of calvaire's other folders.
    """
    env = os.environ.get("CALVAIRE_SECOND_DIR")
    root = Path(env).expanduser() if env else ICLOUD_DRIVE / ARCHIVE_NAME
    if not root.is_absolute():
        return None
    try:
        if not root.parent.is_dir():
            return None
        r = root.resolve()
        # one copy per cloud: never inside the archive, never in any
        # File Provider's folder
        if any(overlaps(r, Path(o).expanduser().resolve())
               for o in (*others, HOME / "Library/CloudStorage")):
            return None
        r.mkdir(exist_ok=True)
        os.listdir(r)
    except OSError:
        return None
    return r


def same_disk(a, b):
    """True when `a` and `b` are on one disk. Any doubt is True."""
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        return True


def inside(path, root):
    """True when `path`, with every link followed, lies inside `root`."""
    try:
        return Path(os.path.realpath(path)).is_relative_to(Path(os.path.realpath(root)))
    except (OSError, ValueError):
        return False


CLONE_NOFOLLOW = 0x0001  # clonefile(2): a link is cloned as a link, never followed


def clone_file(src, part):
    """An APFS clone of regular file `src` at `part` (clonefile): the blocks are
    shared, no bytes are written. A stale `part` is removed first; a link is
    never followed. False on any error, and no `part` is left."""
    try:
        if not stat.S_ISREG(os.lstat(src).st_mode):
            return False
        if os.path.lexists(part):
            os.unlink(part)
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        libc.clonefile.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32)
        if libc.clonefile(os.fsencode(src), os.fsencode(part), CLONE_NOFOLLOW) == 0 \
                and stat.S_ISREG(os.lstat(part).st_mode):
            return True
    except Exception:
        pass
    try:
        os.unlink(part)
    except OSError:
        pass
    return False


def copy_checked(src, dst, root, want=None, replace=False, spare=None, clone=False):
    """Copy one file into the second copy. Returns its sha256, or None.

    Both files are hashed while both are on the Mac: the source (or `want`,
    its known hash) and the copy. A stub is never read. A held file is never
    overwritten; with `replace`, only by a file with at least as many bytes.
    With `clone` (B9), an APFS clone first (clone_file); any error, the plain copy.
    """
    part = dst.with_name(TMP_NAME)
    try:
        size = os.lstat(src).st_size
        if is_placeholder(src):
            return None
        # a link inside the second copy must not lead out of it (or back to the archive)
        if not inside(dst.parent, root) or same_place(src, dst):
            return None
        if os.path.lexists(dst) and (not replace or os.lstat(dst).st_size > size):
            return None
        if free_gb(root) < size / 1e9 + (SPARE_GB if spare is None else spare):
            return None
        if want is None:
            want = sha256_file(src)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not (clone and clone_file(src, part)):
            shutil.copy2(src, part)
        if sha256_file(part) != want:
            raise ValueError("bytes")
        if os.path.lexists(dst) and (not replace or os.lstat(dst).st_size > size):
            raise FileExistsError(dst)
        fsync_file(part)
        os.replace(part, dst)
        return want
    except Exception:
        try:
            part.unlink()
        except OSError:
            pass
        return None


def disk_rel(media_root, rel, names):
    """`rel` with each folder part named as the Mac's disk names it (a folder
    the disk folds by letter case holds the phone's other folder too). The
    last name stays as the phone gives it. `names` caches each folder's
    listing. None on any doubt: no such folder, or no single entry that is it.
    """
    parts = rel.split("/")
    cur, out = media_root, []
    for part in parts[:-1]:
        try:
            if cur not in names:
                names[cur] = set(os.listdir(cur))
            if part in names[cur]:
                name = part
            else:
                ino = os.lstat(cur / part).st_ino
                hits = [n for n in names[cur] if os.lstat(cur / n).st_ino == ino]
                if len(hits) != 1:
                    return None
                name = hits[0]
        except OSError:
            return None
        out.append(name)
        cur = cur / name
    return "/".join(out + parts[-1:])


def old_at(rel, at):
    """The name the code before disk_rel gave the place `at` of phone path
    `rel`: the phone's own folder names, `at`'s last name (a side copy too)."""
    return "/".join(rel.split("/")[:-1] + at.split("/")[-1:])


def row_or_old(recorded, key, old, here, there):
    """The hash row of `key`. With no row under `key` (never a CONFLICT or
    any other row), the row under `old`, the key the code before disk_rel
    wrote, but only when `there` (its place) is the very file `here` is."""
    if key in recorded or old == key or not same_place(there, here):
        return recorded.get(key)
    return recorded.get(old)


def side_copy(phone, rel, size, want, media_root, hash_file, disk=None):
    """The archive holds other bytes at `disk` (`rel` as the Mac's disk names
    it). Never touch them (D-17): add the phone's bytes beside them as
    `<disk>.calvaire-<sha12>`, proven by hash. Returns the new name, or None.
    """
    disk = rel if disk is None else disk
    d = media_root / disk
    try:
        st = os.lstat(d)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or is_placeholder(d):
        return None
    alt = f"{disk}.calvaire-{want[:12]}"
    dst = media_root / alt
    if not os.path.lexists(dst):
        part = dst.with_name(TMP_NAME)
        try:
            # the archive is on the Mac's disk: a side copy keeps the Mac floor too
            if free_gb(media_root) < size / 1e9 + MIN_FREE_GB:
                log("side copy", "disk-full")
                return None
            if size == 0:
                part.write_bytes(b"")
            else:
                phone.extract(rel, part)
            if part.stat().st_size != size or sha256_file(part) != want:
                raise ValueError("bytes")
            fsync_file(part)
            os.replace(part, dst)
        except Exception:
            try:
                part.unlink()
            except OSError:
                pass
            return None
        append_hashes(hash_file, {alt: (size, want)})
    return alt if held_copy(dst, size, want, None) else None


def verify_held(phone, files, media_root, hash_file, scratch, copied=None, second=None,
                places=None, clone=False):
    """Walk the backup's own media list. Returns ({path: sha256} held in the
    archive, {path: sha256} held in the second copy too).

    A file copied this run was hashed at copy time. Any other file is hashed
    again in the backup. A missing file, a wrong size, wrong bytes, an
    unreadable file, or a stub with no matching hash is not held.
    `second` is (folder, its hash list) or None. A file missing there is
    copied from the archive, add-only.
    `places`, a dict, gets {phone path: the path that holds its bytes}: the
    file itself, or its `.calvaire-<sha12>` side copy. `clone`: copy_checked's.
    """
    copied = copied or {}
    recorded = read_hashes(hash_file)
    held, held2, new = {}, {}, {}
    names = {}  # folder: its exact names, read once per call
    taken = {}  # archive place: the phone path held there
    if second is not None:
        root2, hash_file2 = second
        recorded2 = read_hashes(hash_file2)
    for rel, size, _ in files:
        if size < 0:
            continue
        try:
            want = copied.get(rel) or phone.sha256(rel, size, scratch)
        except Exception:
            continue
        # where the phone's bytes are held in the archive, by the names the
        # disk gives its folders, so places match what the vault walk sees
        at = disk_rel(media_root, rel, names)
        if at is None:
            continue
        # a name the Mac's disk folds onto another file (a case twin) is never
        # held there: only its own exactly named side copy holds it. A place
        # another phone path holds already (a folder twin) is never shared
        d = media_root / at
        try:
            if d.parent not in names:
                names[d.parent] = set(os.listdir(d.parent))
            exact = d.name in names[d.parent]
        except OSError:
            exact = False
        # a row written before disk_rel sits under the phone's folder names
        was = old_at(rel, at)
        row = row_or_old(recorded, at, was, d, media_root / was)
        if not exact or taken.get(at, rel) != rel \
                or not held_copy(d, size, want, row):
            at = side_copy(phone, rel, size, want, media_root, hash_file, at)
            if at is None or taken.get(at, rel) != rel:
                continue
            log("side copy", "+1")
        taken[at] = rel
        held[rel] = want
        if places is not None:
            places[rel] = at
        if at not in recorded:
            new[at] = (size, want)  # a file held from before hashes were kept
        if second is None:
            continue
        key = f"view/{DOMAIN}/{at}"
        dst = root2 / key
        if not inside(dst, root2) or same_place(media_root / at, dst):
            continue  # a second copy that is the archive in disguise holds nothing
        if os.path.lexists(dst):
            was = f"view/{DOMAIN}/{old_at(rel, at)}"
            ok = held_copy(dst, size, want, row_or_old(recorded2, key, was, dst, root2 / was))
            if ok and key not in recorded2:
                append_hashes(hash_file2, {key: (size, want)})
        else:
            # iCloud sits on the Mac's disk: the Mac floor holds here too (A2)
            ok = copy_checked(media_root / at, dst, root2, want, spare=MIN_FREE_GB,
                              clone=clone) == want
            if ok:
                append_hashes(hash_file2, {key: (size, want)})
        if ok:
            held2[rel] = want
    append_hashes(hash_file, new)
    return held, held2


def newest_dated(names, path):
    """The newest dated copy of `path` among `names`: `<stem>.<YYYY-MM-DDTHHMMSS><suffix>`,
    by its stamp. None when there is none."""
    rx = re.compile(rf"^{re.escape(path.stem)}\.\d{{4}}-\d{{2}}-\d{{2}}T\d{{6}}{re.escape(path.suffix)}$")
    found = [n for n in names if rx.fullmatch(n)]
    return max(found) if found else None  # one stem and suffix: the name sorts by its stamp


def same_dated_copy(src, dst):
    """True when the newest dated copy beside `dst` is a regular file, not a
    stub, with the bytes of `src`. Any doubt (a stub, an OSError) is False:
    the copy is written."""
    try:
        name = newest_dated(os.listdir(dst.parent), dst)
        if name is None:
            return False
        sib = dst.parent / name
        st = os.lstat(sib)
        if not stat.S_ISREG(st.st_mode) or is_placeholder(sib) \
                or st.st_size != os.lstat(src).st_size:
            return False
        return sha256_file(sib) == sha256_file(src)
    except OSError:
        return False


def mirror(archive, second, hash_file, parts, clone=False):
    """Copy the archive's `parts` (view, record) into the second copy, add-only.

    Nothing there is ever deleted. Media is never overwritten. A page or a
    record file is replaced only by one with at least as many bytes; a
    smaller one goes beside it under a dated name. `clone`: media as APFS
    clones (copy_checked). Returns (copied, failed).
    """
    copied = failed = 0
    stamp = dt.datetime.now().strftime("%Y-%m-%dT%H%M%S")
    media = Path("view") / DOMAIN
    spare = MIN_FREE_GB  # iCloud sits on the Mac's disk: the Mac floor holds here too (A2)
    for part in parts:
        for root, _, names in os.walk(archive / part):
            for name in names:
                if name == TMP_NAME:
                    continue
                src = Path(root) / name
                rel = src.relative_to(archive)
                if rel.as_posix() == PREV_RECORD:
                    continue  # a safety copy of the record: 84 MB, rebuilt each run (D-22)
                dst = second / rel
                try:
                    sst = os.lstat(src)
                    dst_st = os.lstat(dst) if os.path.lexists(dst) else None
                except OSError:
                    failed += 1
                    continue
                if not stat.S_ISREG(sst.st_mode):
                    continue
                if rel.is_relative_to(media):
                    if dst_st is not None:
                        continue
                    digest = copy_checked(src, dst, second, spare=spare, clone=clone)
                    if digest:
                        append_hashes(hash_file, {rel.as_posix(): (sst.st_size, digest)})
                elif dst_st is not None and dst_st.st_size == sst.st_size and (
                        is_placeholder(dst) or sha256_file(src) == sha256_file(dst)):
                    continue  # the pages are rebuilt each run: same bytes, new time
                else:
                    if dst_st is not None and sst.st_size < dst_st.st_size:
                        if same_dated_copy(src, dst):
                            continue  # these bytes are already beside it, dated
                        dst = dst.with_name(f"{dst.stem}.{stamp}{dst.suffix}")
                    digest = copy_checked(src, dst, second, replace=True, spare=spare)
                if digest:
                    copied += 1
                else:
                    failed += 1
    return copied, failed


def write_held(path, files, held):
    """record/held.tsv: per chat, the files held, their bytes, the newest file date."""
    from collections import defaultdict
    rows = defaultdict(lambda: [0, 0, 0])
    for rel, size, when in files:
        if rel in held:
            r = rows[chat_of(rel) or rel.split("/", 1)[0]]
            r[0] += 1
            r[1] += size
            r[2] = max(r[2], when)
    part = path.with_name(path.name + ".part")
    with open(part, "w", encoding="utf-8") as f:
        f.write("chat\tfiles\tbytes\tnewest\n")
        for chat in sorted(rows):
            n, nbytes, newest = rows[chat]
            day = dt.datetime.fromtimestamp(newest, dt.timezone.utc).strftime("%Y-%m-%d") \
                if newest else ""
            f.write(f"{chat}\t{n}\t{nbytes}\t{day}\n")
    os.replace(part, path)


def write_unheld(path, files, held, why):
    """record/unheld.tsv: each file of the backup the archive does not hold, and why.

    Written every run, so it says what the last run left. The reason is one
    word: what the copy raised, or `verify` when the copy passed but the check did not.
    """
    part = path.with_name(path.name + ".part")
    with open(part, "w", encoding="utf-8") as f:
        f.write("path\tsize\treason\n")
        for rel, size, _ in files:
            if rel not in held and "\t" not in rel and "\n" not in rel and "\r" not in rel:
                f.write(f"{rel}\t{size}\t{why.get(rel, 'verify')}\n")
    os.replace(part, path)


OWED_FILE = "owed.tsv"  # record/: per media folder, what emptying it on the phone would lose
OWED_BEFORE = int(dt.datetime(2025, 9, 1, tzinfo=dt.timezone.utc).timestamp())  # D-25


def record_media_paths(chats):
    """Every `.data` of a media message in the record: the files it links."""
    return {msg.data for chat in chats.values() for _, msg in chat.items()
            if msg.media and isinstance(msg.data, str) and msg.data}


def write_owed(path, files, linked):
    """record/owed.tsv (a report only): one row per media folder of the backup,
    every file under Message/Media/ counted, held or not.

    `unlinked`: files no record message names. `before_sep25`: files dated
    before 1 Sep 2025 UTC, a date of 0 included. `oldest`: the oldest file
    date that is not 0. Sorted by bytes, largest first. No names.
    Returns (folders with unlinked or before_sep25 above 0, their bytes).
    """
    rows = {}
    for rel, size, when in files:
        if not rel.startswith(MEDIA_PREFIXES[0]):
            continue
        r = rows.setdefault(chat_of(rel) or "-", [0, 0, 0, 0, 0])
        r[0] += 1
        r[1] += max(size, 0)
        r[2] += rel not in linked
        r[3] += not when or when < OWED_BEFORE
        if when and (not r[4] or when < r[4]):
            r[4] = when
    owed = [r for r in rows.values() if r[2] or r[3]]
    part = path.with_name(path.name + ".part")
    try:
        with open(part, "w", encoding="utf-8") as f:
            f.write("folder\tfiles\tbytes\tunlinked\tbefore_sep25\toldest\n")
            for folder, (n, nbytes, unlinked, old, oldest) in sorted(
                    rows.items(), key=lambda kv: (-kv[1][1], kv[0])):
                if any(c in folder for c in "\t\n\r"):
                    folder = "-"
                day = dt.datetime.fromtimestamp(oldest, dt.timezone.utc).strftime("%Y-%m-%d") \
                    if oldest else ""
                f.write(f"{folder}\t{n}\t{nbytes}\t{unlinked}\t{old}\t{day}\n")
        os.replace(part, path)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    return len(owed), sum(r[1] for r in owed)


def link_media(chats, links):
    """Point each linked message at its archived phone file. Returns the count."""
    import mimetypes
    n = 0
    for chat in chats.values():
        for key, msg in chat.items():
            rel = links.get(str(key))
            if rel is None:
                continue
            if isinstance(msg.data, str) and msg.data and msg.data != MISSING \
                    and not msg.caption:
                msg.caption = msg.data  # a document's name stays with it
            msg.media = True
            msg.data = rel
            msg.mime = mimetypes.guess_type(rel)[0] or "application/octet-stream"
            msg.meta = False
            if not getattr(chat, "media_base", ""):
                chat.media_base = DOMAIN + "/"
            n += 1
    return n


# ---------- the record ----------

def load_record(path):
    """Read a record file into {jid: ChatStore}. A broken file stops the run.

    The exporter's Message.from_json drops fields it does not know, so the
    full id ("stanza", add_stanzas) is set again here from the file."""
    from Whatsapp_Chat_Exporter.data_model import ChatStore
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        chats = {}
        for jid, chat in data.items():
            store = ChatStore.from_json(chat)
            for key, raw in (chat.get("messages") or {}).items():
                full = raw.get("stanza") if isinstance(raw, dict) else None
                if isinstance(full, str) and full:
                    store.get_message(key).stanza = full
                    if raw.get("stanza_guess") is True:
                        store.get_message(key).stanza_guess = True
            chats[jid] = store
        return chats
    except Exception:
        raise Stop("record-unreadable")


def count(chats):
    return {jid: len(chat) for jid, chat in chats.items()}


def is_missing(msg):
    return msg is not None and msg.data == MISSING


def has_file(msg):
    return bool(msg is not None and msg.media and msg.data and not is_missing(msg))


def archive_key(row_key, msg):
    """The key a message is held under in the record.

    The exporter keys messages by the phone's database row number. A new
    phone or a reinstall renumbers rows, so the archive keys by WhatsApp's
    own message id (key_id) and the sender side instead. A message with no
    id falls back to the row number plus its time.
    """
    if msg.key_id:
        return f"{int(bool(msg.from_me))}:{msg.key_id}"
    return f"row:{row_key}:{msg.timestamp}"


def rekey(chat):
    """Re-key one exported chat by archive_key. Two messages never share a key."""
    held = {}
    for row_key, msg in chat.items():
        key = archive_key(row_key, msg)
        if key in held:
            key = f"{key}#row{row_key}"
        held[key] = msg
    chat._messages = held
    return chat


def plain_text(msg):
    return not msg.media and isinstance(msg.data, str) and bool(msg.data) \
        and msg.data != MISSING


def words(msg):
    """The words of a message: the text of a plain text, else the caption."""
    return (msg.data if plain_text(msg) else msg.caption) or None


def stanza_of(msg):
    """WhatsApp's full message id (add_stanzas), or None."""
    full = getattr(msg, "stanza", None)
    return full if isinstance(full, str) and full else None


DELETED = "Message deleted"  # the exporter's text for a message deleted for everyone


def new_words(held, new):
    """True when `new` carries words that `held` has in neither field
    (data, caption) and that the upgrade would not take. The exporter shows
    one of ZTEXT and ZTITLE per week, so the same row can come back with other
    words. A deleted message (DELETED, meta) brings no words."""
    w = words(new)
    if not w or (new.meta and new.data == DELETED):
        return False
    if w in (held.data, held.caption):
        return False
    # the upgrade (held none, new file) takes the caption when held has no words
    return not (has_file(new) and not has_file(held) and words(held) is None)


def key_collides(held, new):
    """True when two messages under one key (the exporter cuts WhatsApp's id
    short) are two messages.

    When both carry the full id ("stanza"), different ids are two messages,
    always. Equal ids are one message, except: the new one carries words the
    held one has in neither field (new_words), or the held one took its id by
    the rule below ("stanza_guess") and the two have different files. Then
    the new one is another entry: a duplicate, never a loss (D-17).

    When either lacks it (a message held before the full id was kept), they
    are the same message only when all hold:
      when one of them carries the id: the same sender and side (from_me);
        with neither, the sender is not compared (a name one week, a @lid
        number the next)
      the same time (None equals None)
      the same words: the caption of media, the text of a plain text
        (None and "" equal)
      files that agree: the same file, or at most one has a file
    The kind (media or plain text) is not compared: a linked document held as
    media with caption C comes back from the next export as plain text C.

    For the same message, merge_chats keeps or upgrades (D-03): held file, new
    none (the phone dropped it): keep held; held none, new file: file fields
    only. Anything else is two messages: at worst a duplicate, never a loss
    (D-17).
    """
    a, b = stanza_of(held), stanza_of(new)
    if a and b:
        if a != b:
            return True
        if getattr(held, "stanza_guess", False) and has_file(held) and has_file(new) \
                and held.data != new.data:
            return True
        return new_words(held, new)
    if (a or b) and (bool(held.from_me) != bool(new.from_me)
                     or (held.sender or None) != (new.sender or None)):
        return True  # an id is never taken from, or given to, another sender
    if held.timestamp != new.timestamp:
        return True
    if words(held) != words(new):
        return True
    return has_file(held) and has_file(new) and held.data != new.data


def merge_chats(old, new):
    """Add the new export into the old record. Returns (added, upgraded).

    `old` is keyed by archive_key already; `new` is a fresh export.
    Rules:
      a chat seen for the first time is added whole
      a message seen for the first time is added
      a message already held is kept as it is, so a phone that lost the
        media (or the message) never wipes what the archive holds
      one exception: a held message with no media file is replaced when
        the new export has the file (media missing, or not yet downloaded)
      chat names and avatars take the newer value when there is one
      a key held by another message (key_collides) moves to <key>@<time>,
        then <key>@<time>~2, ~3 ... until it is free or holds the same message
      a held message with no full id ("stanza"), found the same as a new one
        with it, takes only "stanza" from it (and the file fields above, when
        that upgrade applies), marked "stanza_guess"; nothing else of the held
        message changes. When another message of the export under the same
        cut key matches the held one too, no id is taken: the new one is added
    """
    added = upgraded = 0
    for jid, nchat in new.items():
        rekey(nchat)
        if jid not in old:
            old[jid] = nchat
            added += len(nchat)
            continue
        ochat = old[jid]
        peers = {}
        for m in nchat.values():
            if m.key_id:
                peers.setdefault((bool(m.from_me), m.key_id), []).append(m)

        def two(omsg, nmsg):
            if key_collides(omsg, nmsg):
                return True
            # an id is taken only when no other message of this export,
            # under the same cut key, matches the held one too
            # (a peer with the same full id is the same message: the Mac can
            # hold two rows of one id, and each held copy takes it)
            return bool(stanza_of(nmsg) and not stanza_of(omsg) and any(
                m is not nmsg and stanza_of(m) != stanza_of(nmsg)
                and not key_collides(omsg, m)
                for m in peers.get((bool(nmsg.from_me), nmsg.key_id), ())))
        for field in ("name", "type", "my_avatar", "their_avatar",
                      "their_avatar_thumb", "status"):
            value = getattr(nchat, field, None)
            if value:
                setattr(ochat, field, value)
        if not getattr(ochat, "media_base", "") and getattr(nchat, "media_base", ""):
            ochat.media_base = nchat.media_base
        for key, nmsg in nchat.items():
            omsg = ochat.get_message(key)
            if omsg is not None and two(omsg, nmsg):
                base = key = f"{key}@{nmsg.timestamp}"
                omsg = ochat.get_message(key)
                n = 1
                while omsg is not None and two(omsg, nmsg):
                    n += 1  # another message holds this key too: a further one
                    key = f"{base}~{n}"
                    omsg = ochat.get_message(key)
            if omsg is None:
                ochat.add_message(key, nmsg)
                added += 1
                continue
            if stanza_of(nmsg) and not stanza_of(omsg):
                omsg.stanza = stanza_of(nmsg)  # the full id only
                omsg.stanza_guess = True  # taken by the rule, not proof of one file
            if has_file(nmsg) and not has_file(omsg):
                # take the file only; every other held field stays as it is
                if isinstance(omsg.data, str) and omsg.data and omsg.data != MISSING \
                        and not omsg.caption:
                    omsg.caption = omsg.data
                if not omsg.caption and nmsg.caption:
                    omsg.caption = nmsg.caption  # the held one had none: nothing is lost
                omsg.media, omsg.data, omsg.mime, omsg.meta = \
                    True, nmsg.data, nmsg.mime, False
                upgraded += 1
    for chat in old.values():
        ordered = sorted(chat.items(), key=lambda kv: (kv[1].timestamp or 0, str(kv[0])))
        chat._messages = dict(ordered)
    return added, upgraded


def check_no_loss(before, after):
    for jid, n in before.items():
        if after.get(jid, 0) < n:
            raise Stop("merge-would-lose")
    if sum(after.values()) < sum(before.values()):
        raise Stop("merge-would-lose")


def write_record(chats, record_dir):
    """Write chats.json safely: a .part file first, the old one kept as chats.prev.json."""
    target = record_dir / "chats.json"
    part = record_dir / "chats.json.part"
    data = {jid: chat.to_json() for jid, chat in chats.items()}
    with open(part, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    load_record(part)  # read it back before it replaces anything
    if target.exists():
        prev = record_dir / "chats.prev.json"
        prev_part = record_dir / "chats.prev.json.part"
        shutil.copy2(target, prev_part)
        os.replace(prev_part, prev)  # never a torn safety copy
    os.replace(part, target)


def write_json_atomic(path, data):
    part = path.with_name(path.name + ".part")
    with open(part, "w", encoding="utf-8") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(part, path)


def read_json(path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        raise Stop("state-unreadable")


MEDIA_PARTS = ("Message", "Media")  # chat media and profile photos only
SKIP_SUFFIXES = (".sqlite", ".sqlite-wal", ".sqlite-shm", ".db", ".part")


def merge_media(src, dst):
    """Copy media files the archive does not hold yet. Never overwrite, never delete.

    A file that would take the Mac under MIN_FREE_GB is not copied; it is
    tried again next run (A2).
    """
    added = added_bytes = full = 0
    if not src.is_dir():
        return added, added_bytes
    disk = dst
    while not disk.exists():
        disk = disk.parent
    for root, _, files in os.walk(src):
        rel = Path(root).relative_to(src)
        if not rel.parts or rel.parts[0] not in MEDIA_PARTS:
            continue
        for name in files:
            if name.endswith(SKIP_SUFFIXES):
                continue
            s = Path(root) / name
            d = dst / rel / name
            if d.exists():
                continue
            size = s.stat().st_size
            if free_gb(disk) < size / 1e9 + MIN_FREE_GB:
                full += 1
                continue
            d.parent.mkdir(parents=True, exist_ok=True)
            part = d.with_name(TMP_NAME)
            shutil.copy2(s, part)
            os.replace(part, d)
            added += 1
            added_bytes += size
    if full:
        log("mac media", f"disk-full · {full}")
    return added, added_bytes


EXPORTS_DIR = "view/exports"  # chat exports from the phone, named by sha256, add-only
EXPORTS_FILE = "exports.tsv"  # record/: sha256 · bytes · source name · source mtime


def take_exports(archive):
    """Take WhatsApp chat exports (zips) into view/exports/, add-only.

    Dormant until config.json has "exports_from" (a glob); there is no
    default, so a test or a clone never reads a folder of the Mac. A match
    is taken only when it is a regular file, not a stub, a zip, and holds
    `_chat.txt`. Each goes to view/exports/<sha256[:16]>.zip by
    copy_checked (hashed on both sides), and record/exports.tsv gets a row
    the first time its sha256 is seen. The source is never moved or deleted.
    Returns (taken, held, skipped), or None when the key is not set.
    """
    try:
        pattern = load_config().get("exports_from")
    except SystemExit:  # config-unreadable: a mark here; the run's own reads still stop
        log("exports", "?")
        return None
    if not pattern or not isinstance(pattern, str):
        return None
    import glob
    import zipfile
    taken = held = skipped = 0
    rows_file = archive / "record" / EXPORTS_FILE
    try:
        known = {line.split("\t", 1)[0] for line in
                 rows_file.read_text(encoding="utf-8").splitlines()}
    except FileNotFoundError:
        known = set()
    for name in sorted(glob.glob(os.path.expanduser(pattern))):
        src = Path(name)
        try:
            st = os.lstat(src)
            if not stat.S_ISREG(st.st_mode) or is_placeholder(src) \
                    or not zipfile.is_zipfile(src):
                skipped += 1
                continue
            with zipfile.ZipFile(src) as z:
                if "_chat.txt" not in z.namelist():
                    skipped += 1
                    continue
            digest = sha256_file(src)
            dst = archive / EXPORTS_DIR / f"{digest[:16]}.zip"
            if os.path.lexists(dst):
                new = False
                if not held_copy(dst, st.st_size, digest, None):
                    skipped += 1  # other bytes at that name: kept as they are
                    continue
            elif copy_checked(src, dst, archive, digest) == digest:
                new = True
            else:
                skipped += 1
                continue
            if digest not in known:
                when = dt.datetime.fromtimestamp(st.st_mtime, dt.timezone.utc)
                append_hashes(rows_file, {digest: (st.st_size, src.name,
                                                   when.isoformat(timespec="seconds"))})
                known.add(digest)
            taken, held = taken + new, held + (not new)
        except Exception:  # OSError, PermissionError, a bad zip: any doubt skips it
            skipped += 1
    log("exports", f"taken {taken} · held {held} · skipped {skipped}")
    return taken, held, skipped


def view_record(record_file):
    """The record as the exporter names its pages: one page name per chat.

    The exporter names a page by the chat's name alone for old-style group ids
    (number-number@g.us), and APFS ignores letter case, so two chats can write
    one page and the later hides the first. Chats whose page name collides get
    a number added to the name (sorted by id), in a temporary copy.
    The record file itself is never changed. Returns (path, is_temporary).
    """
    from Whatsapp_Chat_Exporter.utility import get_file_name

    class Named:
        def __init__(self, name):
            self.name = name

    with open(record_file, encoding="utf-8") as f:
        data = json.load(f)
    pages = {}
    for jid, chat in data.items():
        try:
            page = get_file_name(jid, Named(chat.get("name")))[0].lower()
        except ValueError:
            continue
        pages.setdefault(page, []).append(jid)
    changed = False
    for page, jids in pages.items():
        if len(jids) < 2:
            continue
        for n, jid in enumerate(sorted(jids), start=1):
            data[jid]["name"] = f"{data[jid].get('name') or ''} #{n}".strip()
            changed = True
    if not changed:
        return record_file, False
    temp = record_file.with_name("chats.view.json.part")
    write_json_atomic(temp, data)
    return temp, True


def build_view(record_file, view_dir):
    """Rebuild the HTML pages from the whole record."""
    view_dir.mkdir(parents=True, exist_ok=True)
    source, temporary = view_record(record_file)
    try:
        run_exporter(["--import", "-j", str(source), "-o", str(view_dir)], view_dir)
    finally:
        if temporary:
            source.unlink(missing_ok=True)


# ---------- the gate word ----------

GATE_AGE_S = 2 * 3600  # Claude's pick (D-18 note): an older backup is hold
CLOCK_SLACK_S = 300  # a backup dated a little ahead of the Mac's clock


def has_chat_bytes(files, held, held2, waived=frozenset()):
    """True when one chat media file (Message/Media/) has bytes, is held in
    both copies and is not waived. A1: no chat bytes is a backup with no chats."""
    return any(rel.startswith(MEDIA_PREFIXES[0]) and size > 0 and rel in held
               and rel in held2 and rel not in waived for rel, size, _ in files)


def in_order(status, kept, failed, files, held, held2, waived=frozenset()):
    """A full run in order on the Mac: status `done`, not a kept backup, no
    failed copy, at least one chat media file with bytes held in both copies
    and not waived (Message/Media/; profile photos alone, an empty chat file
    or a waived thumb are a backup with no chats in it), archive and second
    copy hold every file. `waived` (from waived_paths) are the only files
    that may be failed and unheld."""
    waived = frozenset(waived)
    if status != "done" or kept or set(failed) - waived or not files or not held \
            or not has_chat_bytes(files, held, held2, waived):
        return False
    paths = {f[0] for f in files}
    return len(paths) == len(files) and waived <= paths and not waived & (set(held) | set(held2)) \
        and set(held) | waived == paths and set(held2) | waived == paths


WAIVED_FILE = "waived.tsv"  # record/: written by hand only (D-26): path · note
WAIVED_MAX = 50  # more rows than this: the whole waiver is ignored
WAIVED_MARK = "waived-empty"  # gate.tsv: a waived file (no-size-empty), no hash
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()  # a file with no bytes


def read_waived(archive, say=True):
    """The phone paths in record/waived.tsv. calvaire never writes this file.

    A line counts only as exactly `path<TAB>note`; any other line is ignored, so
    a torn line never widens the waiver. No file is an empty waiver. More than
    WAIVED_MAX lines (a rolled-over file) and the waiver is ignored whole.
    """
    try:
        lines = (Path(archive) / "record" / WAIVED_FILE).read_bytes().decode("utf-8").split("\n")
    except (OSError, UnicodeDecodeError):
        return frozenset()
    if lines[0] == "path\tnote":  # the header, only when it is exactly that
        lines = lines[1:]
    rows = [line for line in lines if line.strip()]
    if len(rows) > WAIVED_MAX:
        if say:
            log("waived", "too many")
        return frozenset()
    out = set()
    for line in rows:
        parts = line.split("\t")
        if len(parts) == 2 and parts[0] and safe_member(parts[0]):
            out.add(parts[0])
    return frozenset(out)


TORN_FLOOR = 16  # bytes of a path a line cut short must still show to be its row
TORN_OTHER = 2  # bytes of a path that may differ beside a byte that did not decode


def torn_row_of(line, path):
    """True when `line`, a hash-list line holding a byte that did not decode,
    could be `path`'s own row after damage. A byte that did not decode matches
    any byte. True when `path` sits anywhere in the line that way (a torn byte
    in the path, its tab or the newline before it), or with at most TORN_OTHER
    other bytes beside a byte that did not decode, or when the line ends
    inside `path` for at least TORN_FLOOR bytes (a write cut short)."""
    line = line.rstrip("\n")
    b = line.encode("utf-8", "surrogateescape")
    wild = []  # per byte of b: True when it did not decode
    for ch in line:
        if NOT_UTF8.match(ch):
            wild.append(True)
        else:
            wild.extend([False] * len(ch.encode("utf-8", "surrogateescape")))
    want = path.encode("utf-8", "surrogateescape")
    for o in range(len(b)):
        span = min(len(want), len(b) - o)
        if span < len(want) and span < TORN_FLOOR:
            break
        torn = other = 0
        for i in range(span):
            if wild[o + i]:
                torn += 1
            elif b[o + i] != want[i]:
                other += 1
                if other > TORN_OTHER:
                    break
        if other == 0 or (other <= TORN_OTHER and torn):
            return True
    return False


def waivable(rel, size, listed, reason):
    """One backup file the waiver may cover: listed by hand, a .thumb, a size
    the backup index does not give, and nothing stored for it in the backup
    (`no-size-empty`). Stored bytes or a bad name are never waived."""
    return rel in listed and size == UNKNOWN_SIZE and rel.endswith(THUMB) \
        and reason == "no-size-empty"


def waived_paths(archive, files, held, held2, why):
    """The backup files waived this run (D-26): waivable and held in neither copy."""
    try:
        listed = read_waived(archive)
    except Exception:
        return frozenset()
    return frozenset(rel for rel, size, _ in files
                     if waivable(rel, size, listed, why.get(rel))
                     and rel not in held and rel not in held2)


def young(backup_time, now=None):
    """True when the backup is at most GATE_AGE_S old now."""
    if backup_time is None:
        return False
    when = backup_time if backup_time.tzinfo else backup_time.replace(tzinfo=dt.timezone.utc)
    now = now or dt.datetime.now(dt.timezone.utc)
    return -CLOCK_SLACK_S <= (now - when).total_seconds() <= GATE_AGE_S


def as_utc(when):
    """A naive backup time is UTC (Info.plist), the same way young() reads it."""
    return when if when.tzinfo else when.replace(tzinfo=dt.timezone.utc)


def gate_age(backup_time, now=None):
    """`<minutes>/120 min`: the backup's age now against GATE_AGE_S, or `?`."""
    if backup_time is None:
        return "?"
    now = now or dt.datetime.now(dt.timezone.utc)
    mins = int((now - as_utc(backup_time)).total_seconds() // 60)
    return f"{mins}/{GATE_AGE_S // 60} min"


def mac_lag(backup_time, mac_newest):
    """Hours from WhatsApp for Mac's newest message to the backup, signed
    (positive: the Mac's newest is older than the backup), or `?`."""
    if backup_time is None or mac_newest is None:
        return "?"
    hours = (as_utc(backup_time) - as_utc(mac_newest)).total_seconds() / 3600
    return f"{hours:+.1f} h"


MAC_BEHIND_S = 6 * 3600  # D-29 (B1): the Mac's newest message may be this much older


def mac_out_of_step(backup_time, mac_count, mac_newest, seen):
    """None when WhatsApp for Mac is in step with the phone, else one word:
    `mac-behind` (its newest message is more than MAC_BEHIND_S older than the
    backup, or none, or unreadable) · `mac-shrank` (its count is not a number,
    or below `seen`, the count the last full run saw; with no stored count,
    only the time rule)."""
    try:
        if (as_utc(backup_time) - as_utc(mac_newest)).total_seconds() > MAC_BEHIND_S:
            return "mac-behind"
    except Exception:
        return "mac-behind"
    if type(mac_count) is not int or (seen is not None and (
            type(seen) is not int or mac_count < seen)):
        return "mac-shrank"
    return None


def backup_local(backup_time):
    """The backup time on the Mac's own clock: `YYYY-MM-DD HH:MM`, or `?`.
    A log line, so it never raises before the word."""
    try:
        return f"{as_utc(backup_time).astimezone():%Y-%m-%d %H:%M}"
    except Exception:
        return "?"


def gate(status, kept, backup_time, failed, files, held, held2, now=None, waived=frozenset()):
    """`clear` only when every media file of this backup is held, with the
    same bytes, in the archive and in the second copy. Every doubt is `hold`:
    a run that is not `done` · a kept backup (CALVAIRE_USE_EXISTING) · a
    backup older than GATE_AGE_S · a failed copy · no phone media · no chat
    media (profile photos alone) · a file
    one of the two copies lacks or holds with other bytes. A waived file
    (waived_paths) is the one exception.
    """
    if in_order(status, kept, failed, files, held, held2, waived) and young(backup_time, now):
        return "clear"
    return "hold"


def gate_line(word, backup_time):
    """The last line of a run: `clear · <backup time> UTC`, or `hold`."""
    if word == "clear":
        return f"clear · {backup_time:%Y-%m-%d %H:%M} UTC"
    return "hold"


def unheld_line(files, held, why, waived=frozenset()):
    """`N · <reason> <count> · …` from the data of unheld.tsv, or None when no
    file is unheld. A waived file shows as `waived`, and N leaves it out."""
    from collections import Counter
    c = Counter("waived" if rel in waived else why.get(rel, "verify")
                for rel, _, _ in files if rel not in held)
    if not c:
        return None
    return " · ".join([str(sum(c.values()) - c.get("waived", 0))]
                      + [f"{r} {n}" for r, n in sorted(c.items(), key=lambda x: (-x[1], x[0]))])


# ---------- the vault: a few big files, each proven by download ----------
#
# Each step packs the files of view/ the vault lacks into tar bundles, sends
# each one, reads it back once and checks every member by sha256. Only then
# a ledger row says "the vault holds this file". Nothing in the vault is
# ever deleted: rclone runs with copy verbs only.

VAULT_LEDGER = "vault.tsv"  # record/: archive path · bytes · sha256 · where (`loose` or a bundle)
BUNDLES_FILE = "bundles.tsv"  # record/: bundle name · bytes · sha256 · sha1, at proof time
GATE_FILE = "gate.tsv"  # record/: the last in-order full run, for `--vault`
SHOWN_FILE = "shown.tsv"  # record/: bundle name · UTC time of the first vault step that listed it with its proven bytes and sha1, add-only
NOT_SHOWN = "not-shown.tsv"  # record/ and LOCAL_DIR: path · sha256 · UTC time of each failed loose read-back, add-only
READING = "not-shown.reading.tsv"  # LOCAL_DIR: what a loose read-back reads, until its failures are listed
BUNDLE_ROW = "bundles/"  # not-shown.tsv: `bundles/<name>` · bundles.tsv bytes · UTC time, a failed read-back
INDEX_NAME = "calvaire-index.tsv"  # the first member of each bundle: path · bytes · sha256
BUNDLE_CAP = 500 * 10**6  # bytes of files per bundle; a larger file gets its own
BUNDLE_NAME = re.compile(r"\d{8}T\d{6}Z-\d{2,}-[0-9a-f]{12}\.tar")
SEED_SAMPLE = 100  # files of a seed read back whole
GATE_SAMPLE = 25  # loose files read back before each `clear`
AT_ONCE = 8  # read-backs run side by side; each rclone start costs time on a cloud vault
RCLONE_VERBS = ("copyto", "copy", "cat", "lsjson", "check")  # never a verb that deletes
RCLONE_FLAGS = ("--retries", "5", "--low-level-retries", "10",
                "--protondrive-replace-existing-draft=true")
RCLONE_BASE_S = 600  # each call gets this, plus one second per RCLONE_RATE bytes
RCLONE_RATE = 100_000
SEED_TIMEOUT_S = 24 * 3600  # one walk of the whole vault tree


def rclone_args(verb, args):
    """The one way calvaire builds an rclone call. Any verb not in RCLONE_VERBS stops."""
    if verb not in RCLONE_VERBS:
        raise Stop("rclone-verb")
    exe = os.environ.get("CALVAIRE_RCLONE") or shutil.which("rclone") or "/opt/homebrew/bin/rclone"
    if not os.path.exists(exe):
        raise Stop("no-rclone")
    return [exe, verb, *RCLONE_FLAGS, *map(str, args)]


def rclone_log():
    """rclone's own lines go to a file on the Mac, never to Terminal."""
    LOCAL_DIR.mkdir(parents=True, exist_ok=True)
    return open(LOCAL_DIR / "rclone.log", "ab")


def rclone(verb, *args, timeout=RCLONE_BASE_S, stdout=None):
    """Run rclone once. Returns its exit code, or None (a timeout, no start)."""
    cmd = rclone_args(verb, args)
    with rclone_log() as err:
        try:
            return subprocess.run(cmd, stdin=subprocess.DEVNULL,
                                  stdout=stdout or subprocess.DEVNULL, stderr=err,
                                  timeout=timeout).returncode
        except (subprocess.TimeoutExpired, OSError):
            return None


class _Tee:
    """A stream that hashes (sha256, or `algo`) and counts every byte read through it."""

    def __init__(self, raw, algo=hashlib.sha256):
        self.raw, self.h, self.n = raw, algo(), 0

    def read(self, n=-1):
        b = self.raw.read() if n is None or n < 0 else self.raw.read(n)
        self.h.update(b)
        self.n += len(b)
        return b

    def drain(self):
        while self.read(1 << 20):
            pass


def rclone_cat(path, consume, timeout):
    """Stream one vault file through `consume(stream)`.

    Returns (what consume returned, bytes read, sha256 of every byte), or
    None: a failed or late rclone, or consume found something wrong.
    """
    import threading
    cmd = rclone_args("cat", (path,))
    with rclone_log() as err:
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=err)
        except OSError:
            return None
        timer = threading.Timer(timeout, p.kill)
        timer.start()
        try:
            tee = _Tee(p.stdout)
            try:
                result = consume(tee)
                tee.drain()
            except Exception:
                result = None
            if p.poll() is None and result is None:
                p.kill()
            code = p.wait()
        finally:
            timer.cancel()
            if p.poll() is None:
                p.kill()
                p.wait()
            p.stdout.close()
    if code != 0 or result is None:
        return None
    return result, tee.n, tee.h.hexdigest()


def vault_place(archive=None):
    """CALVAIRE_VAULT, else config "vault", else None: no vault step.

    An rclone path (`remote:calvaire-archive`) or an absolute folder. Both
    go through rclone, the same way. A folder must not be in the archive.
    """
    value = os.environ.get("CALVAIRE_VAULT") or load_config().get("vault")
    if not value:
        return None
    value = str(value)
    if any(c in value for c in "\t\n\r\0"):
        raise Stop("vault-bad")
    if not value.startswith("/") and re.match(r"[A-Za-z0-9_][A-Za-z0-9_. -]*:", value):
        return value.rstrip("/") if not value.endswith(":") else value
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise Stop("vault-not-absolute")
    if not path.parent.is_dir():
        raise Stop("no-vault")  # a drive that is not mounted
    path = path.resolve()
    if archive is not None and overlaps(path, Path(archive).expanduser().resolve()):
        raise Stop("vault-overlaps")
    return str(path)


def vjoin(vault, *parts):
    return vault + ("" if vault.endswith((":", "/")) else "/") + "/".join(parts)


def good_where(where):
    """A ledger row's place: `loose`, or a whole bundle name. A row a crash cut
    short never ends in either, so it is never read as held."""
    return where == "loose" or BUNDLE_NAME.fullmatch(where) is not None


def read_ledger(path):
    """(vault place, {archive path: (bytes, sha256)}) from the ledger.

    The rules of read_hashes: a bad line is skipped, and a path with two
    different hashes is CONFLICT, never held. The first line names the vault
    the rows are about (`#` · place); two places make the place "".
    """
    place, out, damaged = None, {}, {}
    try:
        # a line that does not decode is skipped before the `#` check, so it
        # never sets or blanks the place
        for parts in tsv_rows(path):
            if len(parts) == 2 and parts[0] == "#":
                place = parts[1] if place in (None, parts[1]) else ""
                continue
            if len(parts) != 4 or not good_where(parts[3]) \
                    or not re.fullmatch(r"[0-9a-f]{64}", parts[2]):
                continue
            if not re.fullmatch(r"[0-9]+", parts[1]):
                damaged.setdefault(parts[0], set()).add((parts[2],))  # never a held claim
                continue
            value = (int(parts[1]), parts[2])
            out[parts[0]] = value if out.get(parts[0], value) == value else CONFLICT
    except OSError:
        pass
    return place, damaged_rows(out, damaged, 1)


def damaged_rows(out, damaged, at):
    """Rows whose size is not ASCII digits are a doubt about their own key only.
    A key with a good row becomes CONFLICT when a damaged row's hashes
    (`value[at:]`) differ from it; a key with no good row stays absent, so it
    is sent and proven again."""
    for key, hashes in damaged.items():
        v = out.get(key)
        if v is not None and v != CONFLICT and hashes != {v[at:]}:
            out[key] = CONFLICT
    return out


def ledger_bundles(archive):
    """Every bundle name a ledger row points at, whatever the row's other fields."""
    names = set()
    try:
        with open(archive / "record" / VAULT_LEDGER, encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.rstrip("\n").split("\t")
                if len(parts) == 4:
                    names.add(parts[3])
    except OSError:
        pass
    return names


def ledger_wheres(archive):
    """{archive path: {where}}: `loose`, or the bundles a ledger row names."""
    out = {}
    try:
        with open(archive / "record" / VAULT_LEDGER, encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.rstrip("\n").split("\t")
                if len(parts) == 4 and good_where(parts[3]):
                    out.setdefault(parts[0], set()).add(parts[3])
    except OSError:
        pass
    return out


PROVEN_AGAIN = "proven-again"  # bundles.tsv: a row read back whole again from the vault


def read_bundles(archive, damaged=None):
    """{bundle name: (bytes, sha256, sha1)} from bundles.tsv. Two different
    rows for one name are CONFLICT. `damaged`, a dict, gets {name: {(sha256,
    sha1)}} of the rows whose size is not ASCII digits. A row `proven-again ·
    name · bytes · sha256 · sha1` (heal_bundle_rows, a row that disagreed with
    the vault, proven whole again) wins over every other row of its name, the
    last one when there are more; its marker comes first, so a torn one is
    never read as a plain row."""
    out, again = {}, {}
    damaged = {} if damaged is None else damaged
    try:
        for parts in tsv_rows(archive / "record" / BUNDLES_FILE):
            if len(parts) == 5 and parts[0] == PROVEN_AGAIN:
                name, size, digest, sha1 = parts[1:]
                if BUNDLE_ASCII.fullmatch(name) and re.fullmatch(r"[0-9]+", size) \
                        and re.fullmatch(r"[0-9a-f]{64}", digest) \
                        and digest[:12] == name[-16:-4] \
                        and re.fullmatch(r"[0-9a-f]{40}", sha1):
                    again[name] = (int(size), digest, sha1)
                continue
            if len(parts) != 4 or not re.fullmatch(r"[0-9a-f]{64}", parts[2]) \
                    or not re.fullmatch(r"[0-9a-f]{40}", parts[3]):
                continue
            if not re.fullmatch(r"[0-9]+", parts[1]):
                damaged.setdefault(parts[0], set()).add((parts[2], parts[3]))
                continue
            value = (int(parts[1]), parts[2], parts[3])
            out[parts[0]] = value if out.get(parts[0], value) == value else CONFLICT
    except OSError:
        pass
    out = damaged_rows(out, damaged, 1)
    out.update(again)
    return out


def gate_wheres(archive, rows):
    """(bundle names, loose paths) the ledger gives the gate rows, or None
    when a row has no ledger row at all."""
    wheres = ledger_wheres(archive)
    names, loose = set(), set()
    for p, _ in rows:
        w = wheres.get(p)
        if not w:
            return None
        for x in w:
            (loose if x == "loose" else names).add(x if x != "loose" else p)
    return names, loose


def bundles_shown(archive, vault, names):
    """True when every named bundle is listed now with the bytes and sha1
    recorded at its proof. Any rclone failure is False."""
    if not names:
        return True
    recorded = read_bundles(archive)
    listed = rclone_list(vjoin(vault, "bundles"), sha1=True)
    if listed is None:
        return False
    for name in names:
        r = recorded.get(name)
        if r is None or r == CONFLICT or listed.get(name) != (r[0], r[2]):
            return False
    return True


def loose_shown(vault, ledger, loose, sticky=(), archive=None):
    """True when a sample of GATE_SAMPLE loose rows, and every `sticky` path
    (still_loose), read back whole, in one read-back. With `archive`, each
    path that fails is added to not-shown.tsv (add_not_shown), so a later
    word reads it again until a bundle holds it. A sticky path with no good
    ledger row fails unread.

    Before it reads, every path it will read is written to LOCAL_DIR/READING;
    the file goes only after the failures are in not-shown.tsv. So a failure
    that cannot be listed (a full disk, a read-only list, a ^C) is never
    forgotten: not_shown_listed lists what READING names, and the next word
    reads those paths back and moves them all into not-shown.tsv."""
    sticky = set(sticky)
    reading = LOCAL_DIR / READING
    left = []
    if archive is not None and os.path.lexists(reading):
        was = listed_in((reading,))
        if was is None:
            return False
        # a word before this one did not list its failures: all its paths are listed
        left = [(p, *v) for p, v in ledger.items() if v != CONFLICT and was(p)]
    if not loose and not sticky and not left:
        return True
    sample = set(pick_sample(sorted(loose), GATE_SAMPLE)) if loose else set()
    items, bad = [], []
    for p in sorted(sample | sticky):
        v = ledger.get(p)
        if v is None or v == CONFLICT:
            bad.append(p)
        else:
            items.append((p, *v))
    if archive is not None and items:
        when = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        LOCAL_DIR.mkdir(parents=True, exist_ok=True)
        append_hashes(reading, {rel: (digest, when) for rel, _, digest in items})
    failed = []
    ok = read_back(vault, items, failed) if items else True
    if archive is not None:
        if failed or left:
            add_not_shown(archive, failed + left)
        reading.unlink(missing_ok=True)
    return ok and not bad


def listed_in(files):
    """A test for the paths the lists `files` name, read as bytes: a row's
    first field, or, for a torn line with no tab, any path whose bytes start
    with it (a letter cut short keeps its bytes). A first field that does not
    decode lists every path that starts with the bytes before its first bad
    byte. None when a file is there but cannot be read."""
    names, frags = set(), []
    for path in files:
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            continue
        except OSError:
            return None
        for line in data.split(b"\n"):
            field, tab, _ = line.partition(b"\t")
            try:
                name = field.decode("utf-8")
            except UnicodeDecodeError as e:
                cut = not tab and e.end == len(field) and e.reason == "unexpected end of data"
                frags.append(field if cut else field[:e.start])
                continue
            if tab:
                names.add(name)
            elif field:
                frags.append(field)
    if not frags:
        return lambda p: p in names
    return lambda p: p in names or any(
        p.encode("utf-8", "surrogateescape").startswith(fr) for fr in frags)


def not_shown_paths(archive):
    """The two copies of not-shown.tsv: record/ and LOCAL_DIR. Every row goes to
    both and every reader takes the union, so one damaged copy never forgets a
    failure."""
    return archive / "record" / NOT_SHOWN, LOCAL_DIR / NOT_SHOWN


def add_listed(archive, rows):
    """Append not-shown.tsv rows to both copies. A copy that cannot be written
    never stops the other; the first error is raised after both were tried."""
    err = None
    for path in not_shown_paths(archive):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            append_hashes(path, rows)
        except OSError as e:
            err = err or e
    if err is not None:
        raise err


def not_shown_listed(archive):
    """A test for the paths either copy of not-shown.tsv lists, and
    LOCAL_DIR/READING names (listed_in). None when one is there but cannot be read."""
    return listed_in((*not_shown_paths(archive), LOCAL_DIR / READING))


def still_loose(archive, listed=None):
    """The paths not-shown.tsv (or READING) lists whose ledger rows are all
    `loose`: no bundle holds them yet. The ledger is add-only and a seed adds
    no row for a path it holds, so this is a path whose latest row is still
    `loose`. None when a list cannot be read."""
    listed = not_shown_listed(archive) if listed is None else listed
    if listed is None:
        return None
    return {p for p, w in ledger_wheres(archive).items() if w == {"loose"} and listed(p)}


def add_not_shown(archive, items):
    """Add each failed loose read-back, (path, bytes, sha256), to not-shown.tsv
    as path · sha256 · UTC time. Add-only."""
    when = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    add_listed(archive, {rel: (digest, when) for rel, _, digest in items})


STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


def bundle_failed(archive, name, marks=None):
    """A whole read-back of bundle `name`, which the ledger names, failed. Add
    `bundles/<name>` · bytes of bundles.tsv now · UTC time to not-shown.tsv,
    add-only. The byte count is a note only: only a later `proven` row in the
    same list clears the failure (bundle_proven). The row starts `bundles/`,
    never `view/`, so it is never an archive path. `marks`, a list, gets
    `bundles/<name>` first, so the word of this run holds even when the row
    cannot be written."""
    if marks is not None:
        marks.append(BUNDLE_ROW + name)
    try:
        at = (archive / "record" / BUNDLES_FILE).stat().st_size
    except FileNotFoundError:
        at = 0
    when = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    add_listed(archive, {BUNDLE_ROW + name: (at, when)})


PROVEN_MARK = "proven"  # not-shown.tsv: `bundles/<name>` · proven · UTC time, a good whole read-back


def bundle_proven(archive, name):
    """Bundle `name` was read back whole and proven, after its failures. Add
    `bundles/<name>` · `proven` · UTC time to not-shown.tsv, add-only: it
    clears every failure row of that name before it (line order, never a
    byte count)."""
    when = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    add_listed(archive, {BUNDLE_ROW + name: (PROVEN_MARK, when)})


def carries(line, row):
    """True when bytes `row` occur in `line` whole, or with one byte off."""
    if row in line:
        return True
    k = len(row) // 2
    for i in range(len(line) - len(row) + 1):
        # one byte off: the left half or the right half is whole
        if line[i:i + k] == row[:k] or line[i + k:i + len(row)] == row[k:]:
            if sum(a != b for a, b in zip(line[i:i + len(row)], row)) <= 1:
                return True
    return False


def bundles_shown_once(archive):
    """The bundle names shown.tsv lists: each was listed by the vault with its
    proven bytes and sha1 at a vault step. An empty set when it cannot be read."""
    try:
        return {r[0] for r in tsv_rows(archive / "record" / SHOWN_FILE) if len(r) == 2}
    except OSError:
        return set()


def bundles_unproven(archive, torn=None):
    """The bundles a ledger row names with a failed read-back in a copy of
    not-shown.tsv (bundle_failed) and no `proven` row of that name after it in
    the same copy (bundle_proven): each copy read alone, then the union; line
    order only, so a flipped digit never moves a failure.
    Each must be proven again, or its files held by a new bundle, before a
    word says clear. A list line that may be a bundle row cut short or
    damaged, or a whole row whose name is not a ledger name but differs from
    one in a single byte, is a failure of each name it can be, until a later
    row `bundles/` alone says the vault step listed those names again
    (reprove_bundles); they go into `torn`, a set. So is any line that is
    not a whole row and carries `bundles/<name>` anywhere, whole or one byte
    off (a flipped tab, a flipped letter of `bundles/`, a flipped newline that
    joined it to the line before). None when the list is there but cannot be
    read."""
    names = {w for ws in ledger_wheres(archive).values() for w in ws if w != "loose"}
    head, out = BUNDLE_ROW.encode(), set()
    rows = {n: head + n.encode("utf-8", "surrogateescape") for n in names}
    for path in not_shown_paths(archive):  # each copy alone, line order; the union
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            continue
        except OSError:
            return None
        failed, frags, near, inside = set(), [], [], set()
        for line in data.split(b"\n"):
            parts = line.split(b"\t")
            try:
                first, frag = parts[0].decode("utf-8"), parts[0]
            except UnicodeDecodeError as e:
                first, frag = None, parts[0][:e.start]
            if first is not None and first.startswith(BUNDLE_ROW) and len(parts) == 3 \
                    and (re.fullmatch(rb"[0-9]+", parts[1]) or parts[1] == PROVEN_MARK.encode()) \
                    and STAMP.fullmatch(parts[2].decode("latin-1")):
                name = first[len(BUNDLE_ROW):]
                if not name:
                    frags, near, inside = [], [], set()  # every torn line before it was listed again, whole
                elif parts[1] == PROVEN_MARK.encode():
                    failed.discard(name)
                else:
                    failed.add(name)
                    if name not in names:
                        near.append(name)  # one flipped byte of a ledger name
                continue
            if frag and (frag.startswith(head) or head.startswith(frag)):
                frags.append(frag)  # not an archive path's row, whole or cut short
            if not (len(parts) == 3 and not parts[0].startswith(head)
                    and re.fullmatch(rb"[0-9a-f]{64}", parts[1])
                    and STAMP.fullmatch(parts[2].decode("latin-1"))):
                # not a whole loose row either: `bundles/<name>` anywhere in it,
                # whole or one byte off, is a failure row one flip tore
                inside |= {n for n, r in rows.items() if n not in inside and carries(line, r)}
        for name in names:
            b = name.encode("utf-8", "surrogateescape")
            if name in inside or any((head + b).startswith(f) for f in frags) or any(
                    len(x) == len(b) and sum(p != q for p, q in zip(x, b)) == 1
                    for x in (n.encode("utf-8", "surrogateescape") for n in near)):
                failed.add(name)
                if torn is not None:
                    torn.add(name)
        out |= failed & names
    return out


def view_truth(archive):
    """{view path: sha256} the archive recorded when it took each file:
    hashes.tsv for the phone's media, exports.tsv for a chat export. A path
    with two hashes is left out."""
    out = {f"view/{DOMAIN}/{k}": v[1]
           for k, v in read_hashes(archive / "record" / HASHES).items() if v != CONFLICT}
    seen = {}
    try:
        for parts in tsv_rows(archive / "record" / EXPORTS_FILE):
            if parts and re.fullmatch(r"[0-9a-f]{64}", parts[0]):
                seen.setdefault(f"{EXPORTS_DIR}/{parts[0][:16]}.zip", set()).add(parts[0])
    except OSError:
        pass
    out.update({k: next(iter(v)) for k, v in seen.items() if len(v) == 1})
    return out


def damaged_sha(digest):
    """A ledger sha256 that is no bytes' sha256: not 64 hex letters."""
    return re.fullmatch(r"[0-9a-f]{64}", digest) is None


def bundles_superseded(archive, unproven, keys=None):
    """The `unproven` bundles whose every ledger row's file (path, sha256) has
    a ledger row naming another bundle that is not unproven. The word counts
    those files by that bundle. A row whose sha256 is damaged (damaged_sha)
    counts as held when such a bundle holds its path with the sha256 the
    archive recorded for it (view_truth). `keys`, a dict, gets each unproven
    bundle's (path, sha256) that no such bundle holds yet: only those go up
    again."""
    named, held = {}, {}
    try:
        for parts in tsv_rows(archive / "record" / VAULT_LEDGER):
            if len(parts) != 4 or not good_where(parts[3]):
                continue
            key = (parts[0], parts[2])
            named.setdefault(parts[3], set()).add(key)
            if parts[3] != "loose" and parts[3] not in unproven \
                    and re.fullmatch(r"[0-9]+", parts[1]) \
                    and re.fullmatch(r"[0-9a-f]{64}", parts[2]):
                held.setdefault(key, set()).add(parts[3])
    except OSError:
        return set()
    truth = None
    for n in unproven:
        for p, d in named.get(n, ()):
            if not held.get((p, d)) and damaged_sha(d):
                truth = view_truth(archive) if truth is None else truth
                if truth.get(p) and held.get((p, truth[p])):
                    held[(p, d)] = held[(p, truth[p])]  # the recorded bytes, held
    if keys is not None:
        for n in unproven:
            keys[n] = {k for k in named.get(n, ()) if not held.get(k)}
    return {n for n in unproven if named.get(n) and all(held.get(k) for k in named[n])}


def reprove_bundles(archive, vault, marks):
    """The vault step, before the outbox: each unproven bundle (bundles_unproven)
    whose files no other bundle holds yet is read back whole once against its
    bundles.tsv row, and against the vault's listing: the bytes and sha256
    of the row, and the sha1 the vault lists (what the word tests,
    bundles_shown). A good read adds a `proven-again` row with that sha1,
    which comes after the failure. Any other outcome, a listing that fails
    included, is listed again (bundle_failed). Returns
    (unproven, redo): the bundles still unproven, never sent again; and those
    of them whose files go into a new bundle under a new name. A torn list
    line is first listed again whole for each name it can start, then a row
    `bundles/` alone closes it."""
    torn = set()
    unproven = bundles_unproven(archive, torn)
    if torn:
        for name in sorted(torn):
            bundle_failed(archive, name)
        bundle_failed(archive, "")
        unproven = bundles_unproven(archive)
    if not unproven:
        return set(), set()
    redo = unproven - bundles_superseded(archive, unproven)
    recorded = read_bundles(archive)
    listed = rclone_list(vjoin(vault, "bundles"), sha1=True) if redo else None
    for name in sorted(redo):
        r = recorded.get(name)
        whole = None
        if r is not None and r != CONFLICT and r[1][:12] == name[-16:-4] \
                and listed is not None and listed.get(name, (None,))[0] == r[0]:
            whole = prove_whole(vault, name, r[0])
        if whole is not None and whole[1] == r[1] and whole[2] == listed[name][1]:
            # the sha1 of the bytes read, which the vault lists: the word tests that
            append_hashes(archive / "record" / BUNDLES_FILE,
                          {PROVEN_AGAIN: (name, r[0], r[1], whole[2])})
            bundle_proven(archive, name)
            unproven.discard(name)
        else:
            bundle_failed(archive, name, marks)
    return unproven, redo & unproven


def vault_still_holds(archive, vault, rows):
    """Look at the vault once, before a `clear`. True only when every bundle a
    gate row's ledger row names is listed now with the bytes and sha1 recorded
    at its proof, and a sample of GATE_SAMPLE loose rows reads back whole.
    Any rclone failure is False."""
    parts = gate_wheres(archive, rows)
    if parts is None:
        return False
    names, loose = parts
    ledger = vault_ledger(archive, vault)
    return bundles_shown(archive, vault, names) and loose_shown(vault, ledger, loose)


def vault_ledger(archive, vault):
    """The ledger's rows for this vault. A ledger about another vault stops."""
    place, rows = read_ledger(archive / "record" / VAULT_LEDGER)
    if place is None and not rows:
        return {}
    if place != vault:
        raise Stop("vault-changed")
    return rows


def append_ledger(archive, vault, rows):
    """Add {archive path: (bytes, sha256, where)} to the ledger. Add-only."""
    path = archive / "record" / VAULT_LEDGER
    place, held = read_ledger(path)
    if place is None and not held:
        rows = {"#": (vault,), **rows}
    elif place != vault:
        raise Stop("vault-changed")  # rows with no place are about no known vault
    append_hashes(path, rows)


def holds(ledger, path, digest):
    v = ledger.get(path)
    return v is not None and v != CONFLICT and v[1] == digest


def outbox_dir():
    """<LOCAL_DIR>/outbox, mode 0700: bundles wait here until the vault proves them."""
    box = LOCAL_DIR / "outbox"
    if box.is_symlink():
        raise Stop("outbox-not-calvaire")
    box.mkdir(parents=True, exist_ok=True)
    os.chmod(box, 0o700)
    return box


def vault_pending(archive, ledger, hashes, redo=frozenset()):
    """[(archive path, bytes)] under view/ the ledger does not hold with these
    bytes, or holds only `loose` while not-shown.tsv lists it (still_loose),
    or a path in `redo` (a ledger row names an unproven bundle), sorted.
    Never a top-level page, TMP_NAME, .DS_Store, a link or a stub (its flag
    is read, never its bytes). A name safe_member refuses is
    never bundled. Returns (pending, stubs, refused names)."""
    view = archive / "view"
    out, stubs, bad = [], 0, []
    if view.is_symlink() or not view.is_dir():
        return out, stubs, bad
    # a path a failed loose read-back listed, held only `loose`, is bundled
    sticky = still_loose(archive) or set()
    for root, dirs, names in os.walk(view):  # a linked folder is never entered
        dirs.sort()
        for name in names:
            if name in (TMP_NAME, ".DS_Store") or (root == str(view) and name.endswith(".html")):
                continue
            p = Path(root) / name
            rel = p.relative_to(archive).as_posix()
            if not safe_member(rel):
                bad.append(rel)  # cannot be a row: never bundled, counted as failed
                continue
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if is_placeholder(p):  # the flag only, never the bytes
                stubs += 1
                continue
            have = ledger.get(rel)
            phone = rel[len(f"view/{DOMAIN}/"):] if rel.startswith(f"view/{DOMAIN}/") else None
            known = hashes.get(phone) if phone else None
            if have is not None and (have == CONFLICT or (have[0] == st.st_size and (
                    known is None or known == have))) and rel not in sticky \
                    and rel not in redo:
                continue
            out.append((rel, st.st_size))
    out.sort()
    return out, stubs, bad


class _Changed(Exception):
    """A file's bytes changed while its bundle was written."""

    def __init__(self, path):
        super().__init__(path)
        self.path = path


class _HashWriter:
    def __init__(self, f):
        self.f, self.h = f, hashlib.sha256()

    def write(self, b):
        self.f.write(b)
        self.h.update(b)
        return len(b)


def tar_member(name, size, mtime):
    """A plain member: no owner name, no user id, read-only mode."""
    import tarfile
    ti = tarfile.TarInfo(name)
    ti.size, ti.mtime, ti.mode, ti.type = size, int(mtime), 0o644, tarfile.REGTYPE
    ti.uid = ti.gid = 0
    ti.uname = ti.gname = ""
    return ti


def build_bundle(archive, group, box, stamp, nn):
    """Write one bundle into the outbox. `group` is [(path, bytes, sha256)], sorted.

    The first member is calvaire-index.tsv. Each file is hashed again while it
    is written; other bytes raise _Changed and nothing is left behind. Built
    under a `.part` name, then renamed to <stamp>-<nn>-<sha12>.tar.
    """
    import io
    import tarfile
    index = "".join(f"{p}\t{n}\t{s}\n" for p, n, s in group).encode("utf-8")
    part = box / f"{stamp}-{nn:02d}.tar.part"
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as raw:
            w = _HashWriter(raw)
            with tarfile.open(fileobj=w, mode="w|", format=tarfile.PAX_FORMAT) as tar:
                tar.addfile(tar_member(INDEX_NAME, len(index), time.time()), io.BytesIO(index))
                for p, n, s in group:
                    try:
                        src = os.open(archive / p, os.O_RDONLY | os.O_NOFOLLOW)
                    except OSError:
                        raise _Changed(p)
                    with os.fdopen(src, "rb") as f:
                        st = os.fstat(f.fileno())
                        if not stat.S_ISREG(st.st_mode) or st.st_size != n \
                                or getattr(st, "st_flags", 0) & DATALESS:
                            raise _Changed(p)
                        r = _Tee(f)
                        try:
                            tar.addfile(tar_member(p, n, st.st_mtime), r)
                        except Exception:
                            raise _Changed(p)  # shorter than its size
                        if r.n != n or r.h.hexdigest() != s or f.read(1):
                            raise _Changed(p)
            raw.flush()
            os.fsync(raw.fileno())
        final = box / f"{stamp}-{nn:02d}-{w.h.hexdigest()[:12]}.tar"
        os.replace(part, final)
        return final
    except BaseException:
        part.unlink(missing_ok=True)
        raise


def parse_index(data):
    """[(path, bytes, sha256)] from a bundle's index, or None on any doubt."""
    rows, seen = [], set()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    lines = text.split("\n")  # never splitlines(): a name may hold U+2028 and the like
    if lines.pop() != "":
        return None
    for line in lines:
        parts = line.split("\t")
        if len(parts) != 3 or not re.fullmatch(r"[0-9]+", parts[1]) or parts[0] in seen \
                or not re.fullmatch(r"[0-9a-f]{64}", parts[2]) or not safe_member(parts[0]):
            return None
        seen.add(parts[0])
        rows.append((parts[0], int(parts[1]), parts[2]))
    return rows or None


def safe_member(name):
    """The one name check of the vault code: for vault_pending, a bundle's
    index, unpack and gate.tsv. It refuses only a tab, a newline, a carriage
    return, a NUL, an absolute path, and an empty, `.` or `..` part. A
    backslash is an ordinary character on this disk."""
    return not any(c in name for c in "\t\n\r\0") and not name.startswith("/") \
        and not any(p in ("", ".", "..") for p in name.split("/"))


def read_bundle(stream):
    """Walk a bundle as it streams. Returns its index rows when every member is
    the index's next row, a regular file of that size and sha256; else None."""
    import tarfile
    with tarfile.open(fileobj=stream, mode="r|") as tar:
        first = tar.next()
        if first is None or first.name != INDEX_NAME or not first.isreg():
            return None
        index = parse_index(tar.extractfile(first).read())
        if index is None:
            return None
        want = iter(index)
        while (m := tar.next()) is not None:  # `for m in tar` starts again at the index
            row = next(want, None)
            if row is None or m.name != row[0] or not m.isreg() or m.size != row[1]:
                return None
            f, h = tar.extractfile(m), hashlib.sha256()
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
            if h.hexdigest() != row[2]:
                return None
        if next(want, None) is not None:
            return None
    return index


def prove(vault, name, size, digest):
    """Read bundle `name` back from the vault once. Returns its index rows only
    when the vault gives back `size` bytes with sha256 `digest`, and every
    member matches the index. Else None."""
    got = rclone_cat(vjoin(vault, "bundles", name), read_bundle,
                     RCLONE_BASE_S + size / RCLONE_RATE)
    if got is None:
        return None
    rows, n, h = got
    return rows if (n, h) == (size, digest) else None


def prove_whole(vault, name, size):
    """Read bundle `name` back from the vault once, with no row to hold it to.
    Returns (index rows, sha256, sha1) only when the vault gives back `size`
    bytes and every member matches the index. Else None."""
    def consume(stream):
        tee = _Tee(stream, hashlib.sha1)
        rows = read_bundle(tee)
        if rows is None:
            return None
        tee.drain()
        return rows, tee.h.hexdigest()
    got = rclone_cat(vjoin(vault, "bundles", name), consume,
                     RCLONE_BASE_S + size / RCLONE_RATE)
    if got is None:
        return None
    (rows, sha1), n, digest = got
    return (rows, digest, sha1) if n == size else None


def send_bundle(archive, vault, tar, ledger, heal, marks=None):
    """Send one outbox bundle, prove it, then write its ledger rows and drop
    the outbox file. With `heal` (a bundle left by an earlier step), the vault
    is read first and the bundle sent again only when it is not proven.
    Returns the rows, or None; the bundle then stays in the outbox. A
    bundle the ledger names that fails its read-back is listed
    (bundle_failed, into `marks`)."""
    size = tar.stat().st_size
    digest, sha1 = two_hashes(tar)
    if digest[:12] != tar.name[-16:-4]:
        return None  # the outbox file is damaged: never vouch for it
    # a bundle the ledger already points at is never sent again or replaced, and
    # a name the vault already holds with these bytes is never uploaded over
    named = tar.name in ledger_bundles(archive)
    rows = prove(vault, tar.name, size, digest)
    if rows is None and named:
        bundle_failed(archive, tar.name, marks)
        return None
    if rows is None:
        code = rclone("copyto", tar, vjoin(vault, "bundles", tar.name), "--ignore-times",
                      timeout=RCLONE_BASE_S + size / RCLONE_RATE)
        if code != 0:
            return None
        rows = prove(vault, tar.name, size, digest)
        if rows is None:
            return None
    # what was proven, so a later `clear` can see the vault still lists it
    if read_bundles(archive).get(tar.name) != (size, digest, sha1):
        append_hashes(archive / "record" / BUNDLES_FILE, {tar.name: (size, digest, sha1)})
    # a path held only `loose` that not-shown.tsv lists gets its bundle row too
    sticky = still_loose(archive) or set()
    # and a path held by an unproven bundle, now in this one
    wheres = ledger_wheres(archive)
    new = {p: (n, s, tar.name) for p, n, s in rows if ledger.get(p) != (n, s) or p in sticky
           or tar.name not in wheres.get(p, ())}
    append_ledger(archive, vault, new)
    for p, n, s in rows:
        ledger[p] = (n, s) if ledger.get(p, (n, s)) == (n, s) else CONFLICT
    tar.unlink()
    return rows


def bundle_groups(archive, pending, hashes, failed, want=None):
    """Yield groups [(path, bytes, sha256)] of at most BUNDLE_CAP bytes; a
    larger file alone. Each file is hashed; one whose bytes differ from
    hashes.tsv, or (a path of a redo bundle, in `want`) from every sha256
    its ledger rows name, is left out and added to `failed`."""
    want = want or {}
    group, size = [], 0
    for rel, n in pending:
        if n > BUNDLE_CAP or (group and size + n > BUNDLE_CAP):
            if group:
                yield group
            group, size = [], 0
        p = archive / rel
        try:
            if is_placeholder(p):
                continue
            digest = sha256_file(p)
        except OSError:
            failed.append(rel)
            continue
        if os.lstat(p).st_size != n:
            failed.append(rel)
            continue
        phone = rel[len(f"view/{DOMAIN}/"):] if rel.startswith(f"view/{DOMAIN}/") else None
        known = hashes.get(phone) if phone else None
        if known is not None and known != (n, digest):
            failed.append(rel)
            continue
        if rel in want and digest not in want[rel]:
            failed.append(rel)  # not the bytes the unproven bundle held: never sent for it
            continue
        if n > BUNDLE_CAP:
            yield [(rel, n, digest)]
            continue
        group.append((rel, n, digest))
        size += n
    if group:
        yield group


def rclone_list(path, sha1=False):
    """{name: (bytes, sha1)} of the files right in one vault folder: {} when the
    folder is not there yet (rclone's exit 3), None on any other failure."""
    import json as _json
    import tempfile
    args = ["--files-only", *(["--hash", "--hash-type", "sha1"] if sha1 else [])]
    with tempfile.TemporaryFile() as out:
        code = rclone("lsjson", *args, path, stdout=out)
        if code == 3:
            return {}
        if code != 0:
            return None
        out.seek(0)
        try:
            return {str(d["Name"]): (d.get("Size"),
                                     str((d.get("Hashes") or {}).get("sha1") or "").lower())
                    for d in _json.load(out) if not d.get("IsDir")}
        except (ValueError, KeyError, TypeError, AttributeError):
            return None


def sha1_file(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


RECORD_GZ = 10**6  # bytes: a larger record file goes to the vault as <name>.gz (B10)


def gz_copy(f, folder):
    """`f` gzipped into `folder` as <name>.gz: mtime 0 and no name in the
    header, so the same bytes always give the same file."""
    import gzip
    out = folder / (f.name + ".gz")
    with open(f, "rb") as src, open(out, "wb") as raw, \
            gzip.GzipFile(filename="", mode="wb", fileobj=raw, compresslevel=6, mtime=0) as z:
        shutil.copyfileobj(src, z, 1 << 20)
    return out


def copy_record(archive, vault):
    """record/ to the vault, add-only like mirror(). The vault's record folder
    is listed once. A file goes up under its own name only when the vault has
    none, or one with at most as many bytes; when the vault's is larger, the
    local one goes beside it under a dated name. Never chats.prev.json or a
    .part file. A file over RECORD_GZ goes as <name>.gz (B10), read back
    whole; the plain copy already there is left as it is. Returns True when
    every file that had to go went.
    A subfolder of record/ is never sent: it is counted and logged
    (`record · skipped-dir N`), never skipped silently."""
    import tempfile
    there = rclone_list(vjoin(vault, "record"), sha1=True)
    if there is None:
        return False
    stamp = dt.datetime.now().strftime("%Y-%m-%dT%H%M%S")
    ok, jobs, dirs = True, [], 0
    LOCAL_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=LOCAL_DIR) as tmp:
        for f in sorted((archive / "record").iterdir()):
            name = f.name
            if name in (Path(PREV_RECORD).name, ".DS_Store") or name.endswith(".part") \
                    or not safe_member(name):
                continue
            try:
                st = os.lstat(f)
                if stat.S_ISDIR(st.st_mode):
                    dirs += 1
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                src, size = f, st.st_size
                if size > RECORD_GZ:
                    src = gz_copy(f, Path(tmp))
                    name, size = name + ".gz", src.stat().st_size
                have = there.get(name)
                if have is not None and have[0] == size and have[1] == sha1_file(src):
                    continue  # the same bytes are there
                if have is not None and (have[0] is None or have[0] > size):
                    sib = newest_dated(there, Path(name))
                    if sib is not None and there[sib][0] == size and there[sib][1] \
                            and there[sib][1] == sha1_file(src):
                        continue  # these bytes are already there, dated
            except OSError:
                ok = False
                continue
            if have is not None and (have[0] is None or have[0] > size):
                name = f"{Path(name).stem}.{stamp}{Path(name).suffix}"
            jobs.append((src, name, size, src != f))
        if dirs:
            log("record", f"skipped-dir {dirs}")

        def send(job):
            src, name, size, gz = job
            path = vjoin(vault, "record", name)
            timeout = RCLONE_BASE_S + size / RCLONE_RATE
            if rclone("copyto", src, path, "--ignore-times", timeout=timeout) != 0:
                return False
            # a .gz is read back whole: the vault gives back the bytes sent
            return not gz or (rclone_cat(path, lambda s: True, timeout) or (None,))[1:] \
                == (size, sha256_file(src))
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(AT_ONCE) as pool:  # each rclone start costs time on a cloud vault
            sent = list(pool.map(send, jobs))
    return ok and all(sent)


def outbox_sound(tar):
    """True when a waiting bundle's name hash matches its bytes and its own
    index parses. Anything else can never be proven."""
    import tarfile
    try:
        if sha256_file(tar)[:12] != tar.name[-16:-4]:
            return False
        with tarfile.open(tar, "r:") as t:
            first = t.next()
            return first is not None and first.name == INDEX_NAME and first.isreg() \
                and parse_index(t.extractfile(first).read()) is not None
    except (OSError, tarfile.TarError):
        return False


BUNDLE_ASCII = re.compile(BUNDLE_NAME.pattern, re.ASCII)


def heal_bundle_rows(archive, vault, disagree=False, marks=None):
    """A bundle the ledger names whose bundles.tsv row lost its size (a torn
    write): read it back from the vault once and add one good row, so the
    word is not `hold` for good. Only a name with no good row and exactly one
    damaged (sha256, sha1), whose name carries that sha256, listed in the
    vault with that sha1, read back whole with that sha256, and whose index
    holds every ledger row that names it. A name with no pair at all (its
    line did not decode, a field is bad, a tab, a newline or a name byte was
    torn, or there is no line) heals from the vault alone: listed with a size
    and a sha1, read back whole once, its sha256 the one its name carries, its
    sha1 the listed one, and its index holding every ledger row that names
    it. Any other doubt adds nothing and holds nothing of its own: the row stays
    absent. A name with no good row that the vault's listing (which worked)
    does not show at all is listed (bundle_failed, into `marks`), so D-23
    ruling 2 puts its files in a new bundle. Returns the rows added.

    With `disagree` (vault_word, after the vault did not show what the record
    says): a name whose good row (not CONFLICT) disagrees with the listed
    size and sha1 (a flipped digit or hex letter still parses) is proven from
    the vault alone the same way, and gets a `proven-again` row that wins
    over the bad one. A row that agrees, or a doubt, adds nothing. A good
    row's name the listing (which worked) does not show at all, a bundle the
    vault lost, is listed (bundle_failed): the next step puts its files in a
    new bundle. A whole
    read back that fails or is not a proof (its sha256 not the name's, its
    sha1 not the listed one, its index lacking a ledger row) is listed
    (bundle_failed, into `marks`)."""
    damaged = {}
    recorded = read_bundles(archive, damaged)
    names = {w for ws in ledger_wheres(archive).values() for w in ws if w != "loose"}
    # a bundle whose read-back failed and whose files a newer bundle holds is never read again
    names -= bundles_superseded(archive, bundles_unproven(archive) or set())
    todo = {}
    for name in sorted(names):
        if disagree:
            r = recorded.get(name)
            if BUNDLE_ASCII.fullmatch(name) and r is not None and r != CONFLICT:
                todo[name] = (None, None)  # kept below only when the listing disagrees
            continue
        pairs = damaged.get(name, set())
        if not BUNDLE_ASCII.fullmatch(name) or name in recorded or len(pairs) > 1:
            continue
        if not pairs:
            todo[name] = (None, None)  # no usable pair (a torn line, or none): the vault alone
            continue
        (digest, sha1), = pairs
        if digest[:12] == name[-16:-4]:
            todo[name] = (digest, sha1)
    if not todo:
        return 0
    listed = rclone_list(vjoin(vault, "bundles"), sha1=True)
    if listed is None:
        return 0
    if disagree:
        todo = {n: v for n, v in todo.items()
                if listed.get(n) != (recorded[n][0], recorded[n][2])}
        if not todo:
            return 0
    named = {}  # bundle: the (path, bytes or None, sha256) of each ledger row naming it
    try:
        for parts in tsv_rows(archive / "record" / VAULT_LEDGER):
            if len(parts) == 4 and parts[3] in todo:
                n = int(parts[1]) if re.fullmatch(r"[0-9]+", parts[1]) else None
                named.setdefault(parts[3], set()).add((parts[0], n, parts[2]))
    except OSError:
        return 0
    healed = 0
    for name, (digest, sha1) in todo.items():
        if name not in listed and named.get(name):
            bundle_failed(archive, name, marks)  # the ledger names it; the vault has no such bundle
            continue
        size, got = listed.get(name, (None, None))
        if type(size) is not int or size <= 0 or not named.get(name):
            continue
        if digest is None:
            if not re.fullmatch(r"[0-9a-f]{40}", got or ""):
                continue
            whole = prove_whole(vault, name, size)
            if whole is None:
                bundle_failed(archive, name, marks)
                continue
            rows, digest, sha1 = whole
            if digest[:12] != name[-16:-4] or sha1 != got:
                bundle_failed(archive, name, marks)  # read whole, not the named bytes
                continue
        else:
            if got != sha1:
                continue
            rows = prove(vault, name, size, digest)
            if rows is None:
                bundle_failed(archive, name, marks)
                continue
        index = {(p, n, s) for p, n, s in rows}
        by_hash = {(p, s) for p, _, s in rows}
        if not all((p, n, s) in index if n is not None else (p, s) in by_hash
                   for p, n, s in named[name]):
            bundle_failed(archive, name, marks)  # read whole, it lacks a file the ledger names
            continue
        row = {PROVEN_AGAIN: (name, size, digest, sha1)} if disagree \
            else {name: (size, digest, sha1)}
        append_hashes(archive / "record" / BUNDLES_FILE, row)
        if name in (bundles_unproven(archive) or ()):
            bundle_proven(archive, name)  # read back whole and proven: its failures are cleared
        healed += 1
    if healed:
        log("vault", f"healed-rows {healed}")
    return healed


def vault_step(archive, vault):
    """The vault step. Heal the outbox, bundle what the vault lacks, send and
    prove each bundle, then copy record/. Returns (bundles, files, failed,
    record copied)."""
    box = outbox_dir()
    for p in box.glob("*.tar.part"):
        p.unlink()  # a bundle cut short while it was built; never sent
    ledger = vault_ledger(archive, vault)
    marks = []  # each failed read-back of a bundle the ledger names: this run holds
    heal_bundle_rows(archive, vault, marks=marks)
    unproven, redo = reprove_bundles(archive, vault, marks)
    sent = nfiles = 0
    failed = []
    blocked = False
    bad = 0
    capped = set()  # (path, sha256) whose redo bundle failed its proof too
    for tar in sorted(box.iterdir()):
        if not BUNDLE_NAME.fullmatch(tar.name) or tar.is_symlink() or not tar.is_file():
            continue
        if not outbox_sound(tar):
            # it can never be proven; moved aside (never deleted) so it cannot block
            (box / "bad").mkdir(exist_ok=True)
            os.replace(tar, box / "bad" / tar.name)
            bad += 1
            continue
        if tar.name in unproven:
            continue  # the ledger names it, not proven again: never sent again (D-23 ruling 2)
        rows = send_bundle(archive, vault, tar, ledger, heal=True, marks=marks)
        if rows is None:
            blocked = True  # never a second bundle of the same files
            failed.append(tar.name)
            continue
        sent, nfiles = sent + 1, nfiles + len(rows)
    if not blocked:
        hashes = read_hashes(archive / "record" / HASHES)
        # only a file of a redo bundle that no proven bundle holds yet goes up
        # again (path, sha256): never one more copy of a held file each step
        keys = {}
        bundles_superseded(archive, unproven, keys)
        # a file two unproven bundles hold, one of them never shown with its
        # proven bytes and sha1 (shown.tsv, by a step listing or a clear word):
        # a redo failed its proof too. It is never sent again; the word holds
        # and a human looks. All holders shown once and lost later: a new loss,
        # one more redo. Not by name order: the names carry the Mac clock
        shown, holders = bundles_shown_once(archive), {}
        for n in unproven:
            for k in keys.get(n, ()):
                holders.setdefault(k, []).append(n)
        capped = {k for k, ns in holders.items() if len(ns) > 1 and not set(ns) <= shown}
        want = {}  # a redo path goes up only with a sha256 its unproven key names
        truth = None
        for n in redo & keys.keys():
            for p, s in keys[n]:
                if (p, s) in capped:
                    continue
                if damaged_sha(s):  # no bytes' sha256: the one the archive recorded, if any
                    truth = view_truth(archive) if truth is None else truth
                    s = truth.get(p)
                    if s is None:
                        continue  # vault_pending alone decides; the word holds
                want.setdefault(p, set()).add(s)
        again = set(want)
        if redo - keys.keys():  # the ledger could not be read: every path, as before
            again |= {p for p, w in ledger_wheres(archive).items() if w & (redo - keys.keys())}
        pending, _, refused = vault_pending(archive, ledger, hashes, again)
        failed += refused
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(time.time()))
        nn = 0
        for group in bundle_groups(archive, pending, hashes, failed, want):
            if free_gb(box) < sum(g[1] for g in group) / 1e9 + SPARE_GB:
                failed.append("disk")
                break
            nn += 1
            tar = None
            while group:
                try:
                    tar = build_bundle(archive, group, box, stamp, nn)
                    break
                except _Changed as c:
                    failed.append(c.path)
                    group = [g for g in group if g[0] != c.path]
            if tar is None:
                continue
            rows = send_bundle(archive, vault, tar, ledger, heal=False, marks=marks)
            if rows is None:
                failed.append(tar.name)
                break  # it waits in the outbox; the next step sends it again
            sent, nfiles = sent + 1, nfiles + len(rows)
    failed += [m for m in marks if m not in failed]  # `bundles/<name>`: the word holds
    try:  # each bundle the vault lists with its proven bytes and sha1 goes on shown.tsv once
        listed, was = rclone_list(vjoin(vault, "bundles"), sha1=True) or {}, bundles_shown_once(archive)
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        append_hashes(archive / "record" / SHOWN_FILE,
                      {b: (stamp,) for b, r in read_bundles(archive).items()
                       if b not in was and r != CONFLICT and listed.get(b) == (r[0], r[2])})
    except OSError:
        pass  # a missing row only caps a later redo: hold, never a loss
    record_ok = copy_record(archive, vault)
    log("vault", f"+{sent} · {nfiles} files" + (f" · failed {len(failed)}" if failed else "")
        + (f" · bad {bad}" if bad else "")
        + (f" · redo-failed {len(capped)}" if capped else "")
        + ("" if record_ok else " · record failed"))
    return sent, nfiles, failed, record_ok


def write_gate(path, backup_time, files, held, places, waived=frozenset()):
    """record/gate.tsv: the backup time, the file count, one row per backup
    file (held path · sha256, or phone path · `waived`). Only an in-order full
    run writes it."""
    when = backup_time if backup_time.tzinfo else backup_time.replace(tzinfo=dt.timezone.utc)
    rows = [(f"view/{DOMAIN}/{rel}", WAIVED_MARK) if rel in waived
            else (f"view/{DOMAIN}/{places[rel]}", held[rel]) for rel, _, _ in files]
    if not all(safe_member(p) for p, _ in rows):
        return  # a path that cannot be a row: no gate.tsv, so `hold`
    part = path.with_name(path.name + ".part")
    with open(part, "w", encoding="utf-8") as f:
        f.write(f"backup\t{when.isoformat()}\nfiles\t{len(rows)}\n")
        for p, digest in rows:
            f.write(f"{p}\t{digest}\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(part, path)


def read_gate(path):
    """(backup time, [(path, sha256)]) from gate.tsv, or None on any doubt."""
    try:
        lines = path.read_bytes().decode("utf-8").split("\n")
        if lines.pop() != "":
            return None
        if len(lines) < 3 or not lines[0].startswith("backup\t") \
                or not lines[1].startswith("files\t"):
            return None
        when = dt.datetime.fromisoformat(lines[0].split("\t", 1)[1])
        n = int(lines[1].split("\t", 1)[1])
        rows = [tuple(line.split("\t")) for line in lines[2:]]
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if when.tzinfo is None or n != len(rows) or len({r[0] for r in rows}) != n \
            or any(len(r) != 2 or not (r[1] == WAIVED_MARK or re.fullmatch(r"[0-9a-f]{64}", r[1]))
                   for r in rows):
        return None
    return when, rows


def vault_word(archive, vault, now=None, say=True):
    """The one word with a vault, for the full run and for `--vault`.

    `clear` only when gate.tsv exists, its backup is at most GATE_AGE_S old
    now, the ledger of this vault holds every row with its sha256, and the
    vault itself still shows them: bundles listed (a heal re-checks bundles
    only) and one loose read-back per word (a sample, and every path
    not-shown.tsv lists while no bundle holds it). Returns (word, backup time,
    rows held, rows, why): `why` is one word for a hold (no-gate · waiver ·
    no-chat-media · not-held · old · not-shown), None for clear.
    """
    g = read_gate(archive / "record" / GATE_FILE)
    if g is None:
        return "hold", None, 0, 0, "no-gate"
    when, rows = g
    try:
        ledger = vault_ledger(archive, vault)
    except Stop:
        ledger = {}
    # a waived row counts only while waived.tsv still lists it, now, it is a .thumb,
    # and calvaire never hashed it (a copied file would be in hashes.tsv) or copied it
    prefix = f"view/{DOMAIN}/"
    waived = [p for p, d in rows if d == WAIVED_MARK]
    if waived:
        listed = read_waived(archive, say)
        # a hashes.tsv line that did not decode might be a waived file's row:
        # a missing row never lets a waiver pass. A line that cannot be one is
        # no doubt about the waiver
        bad, doubt = [], set()  # a row with a damaged size still says calvaire hashed it
        hashed = read_hashes(archive / "record" / HASHES, bad, doubt)
        if not all(p.startswith(prefix) and p[len(prefix):] in listed and p.endswith(THUMB)
                   and p[len(prefix):] not in hashed and p[len(prefix):] not in doubt
                   and not os.path.lexists(archive / p)
                   and not any(torn_row_of(line, p[len(prefix):]) for line in bad)
                   for p in waived):
            return "hold", when, 0, len(rows), "waiver"
    rows_held = [(p, d) for p, d in rows if d != WAIVED_MARK]
    # A1 again: one chat media row with bytes (not the empty file's sha256)
    chat = f"{prefix}{MEDIA_PREFIXES[0]}"
    if not any(p.startswith(chat) and d != EMPTY_SHA256 for p, d in rows_held):
        return "hold", when, 0, len(rows), "no-chat-media"
    n = sum(1 for p, digest in rows_held if holds(ledger, p, digest))
    if not (rows_held and n == len(rows_held)):
        return "hold", when, n, len(rows), "not-held"
    if not young(when, now):
        return "hold", when, n, len(rows), "old"
    # the ledger says held; the vault must still show it, else not-shown
    parts = gate_wheres(archive, rows_held)
    if parts is None:
        return "hold", when, n, len(rows), "not-shown"
    names, loose = parts
    unproven = bundles_unproven(archive)
    if unproven is None:
        return "hold", when, n, len(rows), "not-shown"
    # a bundle whose read-back failed counts no more once a newer bundle holds its files
    names -= bundles_superseded(archive, unproven)
    if not bundles_shown(archive, vault, names):
        try:  # a good row that disagrees with the vault and is proven whole again
            healed = heal_bundle_rows(archive, vault, disagree=True)
        except Exception:
            healed = 0  # any doubt: nothing added, still hold
        # the bundles again, against the proven row; else hold
        if not healed or not bundles_shown(archive, vault, names):
            return "hold", when, n, len(rows), "not-shown"
    # sticky (not-shown.tsv): a bundle whose read-back failed holds every word
    # until the vault step proves it again or a new bundle holds its files
    unproven = bundles_unproven(archive)
    if unproven is None or unproven - bundles_superseded(archive, unproven):
        return "hold", when, n, len(rows), "not-shown"
    # sticky (not-shown.tsv): a path a failed loose read-back listed is read
    # back every word while no bundle holds it; once a bundle row names it, it
    # counts by its bundle, not loose
    listed = not_shown_listed(archive)
    if listed is None:
        return "hold", when, n, len(rows), "not-shown"
    wheres = ledger_wheres(archive)
    sticky = still_loose(archive, listed)
    loose = {p for p in loose
             if not (listed(p) and any(x != "loose" for x in wheres.get(p, ())))}
    # the loose read-back happens once in a word, after any heal: a sampled
    # loose file that fails is hold for this run, whatever a heal does, and
    # it is listed in not-shown.tsv, so the next word reads it again
    if not loose_shown(vault, ledger, loose, sticky, archive):
        return "hold", when, n, len(rows), "not-shown"
    if not young(when, now):
        return "hold", when, n, len(rows), "old"  # the age again, after the vault was read
    try:  # a clear word also shows its bundles (the step's listing can fail)
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        append_hashes(archive / "record" / SHOWN_FILE,
                      {b: (stamp,) for b in names - bundles_shown_once(archive)})
    except OSError:
        pass  # a missing row only caps a later redo: hold, never a loss
    return "clear", when, n, len(rows), None


def vault_finish(archive, vault, status, kept, backup_time, failed, files, held, held2,
                 places, why, waived=frozenset()):
    """The end of a full run with a vault: gate.tsv when the run is in order,
    the vault step, the held line. Returns the word."""
    word, n, vwhy = "hold", 0, None
    try:
        if in_order(status, kept, failed, files, held, held2, waived):
            write_gate(archive / "record" / GATE_FILE, backup_time, files, held, places, waived)
        if status.startswith("done"):
            failed_now = vault_step(archive, vault)[2]
            word, *_, vwhy = vault_word(archive, vault, say=False)
            if word == "clear" and any(str(f).startswith(BUNDLE_ROW) for f in failed_now):
                word, vwhy = "hold", "not-shown"  # a bundle read-back failed in this run
        ledger = vault_ledger(archive, vault)
        n = sum(1 for rel in held
                if rel in places and holds(ledger, f"view/{DOMAIN}/{places[rel]}", held[rel]))
    except Stop as s:
        log("vault", s.status)
        word = "hold"
    except BaseException as e:
        log("vault", f"error-{type(e).__name__}")
        word = "hold"
    m = len(files)
    log("gate age", gate_age(backup_time))
    log("held", f"archive {len(held)}/{m} · second {len(held2)}/{m} · vault {n}/{m}")
    line = unheld_line(files, held2, why, waived)
    if line:
        log("unheld", line)
    if gate(status, kept, backup_time, failed, files, held, held2, waived=waived) != "clear":
        return "hold"
    if word != "clear" and vwhy:
        log("why", vwhy)  # the run is in order; the vault is what holds
    return word


def two_hashes(path):
    """(sha256, sha1) of one file, in one read."""
    a, b = hashlib.sha256(), hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            a.update(chunk)
            b.update(chunk)
    return a.hexdigest(), b.hexdigest()


def pick_sample(items, k):
    """k items picked at random (all of them when there are fewer)."""
    import random
    return random.SystemRandom().sample(list(items), min(k, len(items)))


def read_back(vault, items, failed=None):
    """Read each (archive path, bytes, sha256) back whole from the vault,
    AT_ONCE side by side. True only when every one gives back those bytes.
    `failed`, a list, gets each item that did not."""
    from concurrent.futures import ThreadPoolExecutor

    def one(item):
        rel, size, digest = item
        try:
            got = rclone_cat(vjoin(vault, rel), lambda s: True, RCLONE_BASE_S + size / RCLONE_RATE)
        except Exception:
            return False  # a read that raises (a log that cannot open, no thread) failed
        return got is not None and got[1:] == (size, digest)
    items = list(items)
    with ThreadPoolExecutor(AT_ONCE) as pool:
        oks = list(pool.map(one, items))
    if failed is not None:
        failed.extend(item for item, ok in zip(items, oks) if not ok)
    return all(oks)


def vault_seed(archive, vault):
    """--vault-seed: take the loose files already in the vault into the ledger.

    One input: a listing by `rclone lsjson -R --hash --files-only <vault>/view`,
    the JSON file named in CALVAIRE_SEED_LIST, else made now. A file is seeded
    only when the listing gives it a sha1, and the local file's size and sha1,
    taken now, equal the listing's, and its sha256 from the same read equals
    hashes.tsv where it is listed there. Then SEED_SAMPLE seeded files are
    read back whole; one wrong file stops the seed and nothing is written.
    Returns (listed, seeded, not seeded).
    """
    import json as _json
    ledger = vault_ledger(archive, vault)
    listing = os.environ.get("CALVAIRE_SEED_LIST")
    if listing:
        listing = Path(listing)
        if not listing.is_file():
            raise Stop("no-seed-list")
    else:
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        listing = outbox_dir() / f"seed-{stamp}.json"  # kept, as the record of this seed
        with open(listing, "wb") as out:
            code = rclone("lsjson", "-R", "--hash", "--files-only", vjoin(vault, "view"),
                          timeout=SEED_TIMEOUT_S, stdout=out)
        if code != 0:
            raise Stop("seed-list-failed")
    try:
        listed = {}
        for d in _json.loads(listing.read_text(encoding="utf-8")):
            if d.get("IsDir"):
                continue
            listed[str(d["Path"])] = (d.get("Size"),
                                      str((d.get("Hashes") or {}).get("sha1") or "").lower())
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise Stop("seed-list-failed")
    hashes = read_hashes(archive / "record" / HASHES)
    rows, refused = {}, 0
    for p, (size, vsha1) in sorted(listed.items()):
        rel = f"view/{p}"
        local = archive / rel
        # never a top-level page, a temp name, .DS_Store, or a path that leaves view/
        if not safe_member(rel) or "/" not in p or p.split("/")[-1] == ".DS_Store" \
                or any(c in rel for c in "\t\r\n") or not re.fullmatch(r"[0-9a-f]{40}", vsha1):
            refused += 1
            continue
        try:
            st = os.lstat(local)
            if not stat.S_ISREG(st.st_mode) or is_placeholder(local) \
                    or not inside(local.parent, archive / "view") or st.st_size != size:
                refused += 1
                continue
            digest, sha1 = two_hashes(local)
        except OSError:
            refused += 1
            continue
        phone = p[len(DOMAIN) + 1:] if p.startswith(DOMAIN + "/") else None
        known = hashes.get(phone) if phone else None
        if sha1 != vsha1 or (known is not None and known != (st.st_size, digest)):
            refused += 1
            continue
        rows[rel] = (st.st_size, digest, "loose")
    # the listing is the operator's word; only this sample checks it against the vault
    sample = pick_sample(sorted(rows), SEED_SAMPLE)
    if not read_back(vault, [(rel, *rows[rel][:2]) for rel in sample]):
        log("sample", "wrong")
        raise Stop("seed-sample-wrong")
    log("sample", f"{len(sample)}/{len(sample)}")
    new = {k: v for k, v in rows.items() if k not in ledger}
    append_ledger(archive, vault, new)
    log("seed", f"{len(listed)} · +{len(new)} · not {refused}")
    return len(listed), len(new), refused


def vault_unpack(src, dest):
    """--vault-unpack SRC DEST: every SRC/bundles/*.tar into DEST, add-only.

    A bundle is read in full first: its index, then every member name. A
    member that is absolute, has `..`, is not a regular file, or is not in the
    index refuses the whole bundle. Each file is checked against the index
    while it is written. A file already in DEST is never touched.
    Returns (bundles, added, same, refused, failed).
    """
    import tarfile
    src, dest = Path(src).expanduser(), Path(dest).expanduser()
    if not src.is_absolute() or not dest.is_absolute() or not (src / "bundles").is_dir():
        raise Stop("unpack-bad-place")
    dest.mkdir(parents=True, exist_ok=True)
    bundles = added = same = refused = failed = 0
    for path in sorted((src / "bundles").glob("*.tar")):
        if path.is_symlink() or not path.is_file():
            continue
        bundles += 1
        if BUNDLE_NAME.fullmatch(path.name) and sha256_file(path)[:12] != path.name[-16:-4]:
            refused += 1
            continue
        try:
            tar = tarfile.open(path, "r:")
        except (tarfile.TarError, OSError):
            refused += 1
            continue
        with tar:
            try:
                members = tar.getmembers()
                first = members[0] if members else None
                index = parse_index(tar.extractfile(first).read()) \
                    if first is not None and first.name == INDEX_NAME and first.isreg() else None
            except (tarfile.TarError, OSError):
                index = None
            rest = members[1:] if index else []
            if index is None or [(m.name, m.size) for m in rest] != [(p, n) for p, n, _ in index] \
                    or not all(m.isreg() and safe_member(m.name) for m in rest):
                refused += 1
                continue
            for m, (p, n, digest) in zip(rest, index):
                dst = dest / p
                try:
                    # a file or a link in DEST where a folder goes fails this
                    # member only; the restore goes on with the rest
                    anchor = dst.parent
                    while not anchor.exists():
                        anchor = anchor.parent
                    if not inside(anchor, dest):
                        failed += 1
                        continue
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if not inside(dst.parent, dest):
                        failed += 1
                        continue
                    if os.path.lexists(dst):
                        if held_copy(dst, n, digest, None):
                            same += 1
                        else:
                            failed += 1  # other bytes at that name: kept as they are
                        continue
                except OSError:
                    failed += 1
                    continue
                part = dst.with_name(TMP_NAME)
                fd = None
                try:
                    # never through a link or over a file already at the temp name
                    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                except OSError:
                    failed += 1
                    continue
                try:
                    f, h = tar.extractfile(m), hashlib.sha256()
                    with os.fdopen(fd, "wb") as out:
                        for chunk in iter(lambda: f.read(1 << 20), b""):
                            h.update(chunk)
                            out.write(chunk)
                        out.flush()
                        os.fsync(out.fileno())
                    if part.stat().st_size != n or h.hexdigest() != digest:
                        raise ValueError("bytes")
                    os.link(part, dst)  # fails if the name appeared: never overwrite
                    added += 1  # the bytes are checked and linked
                    try:
                        os.utime(dst, (m.mtime, m.mtime))
                    except (OSError, OverflowError, ValueError):
                        pass  # only the date failed; the file stays
                except (OSError, ValueError, tarfile.TarError):
                    failed += 1
                finally:
                    part.unlink(missing_ok=True)
    log("unpack", f"{bundles} · +{added} · same {same} · refused {refused} · failed {failed}")
    return bundles, added, same, refused, failed


def vault_record(src, dest):
    """--vault-record SRC DEST: plain record files from SRC/record (a copy of
    the vault) into DEST, add-only. Of `<name>` and `<name>.gz`, the newer
    (file time; the .gz on a tie) is the record; a .gz is unpacked. A file
    already in DEST is never touched. Returns (written, kept, failed)."""
    import gzip
    src, dest = Path(src).expanduser(), Path(dest).expanduser()
    if not src.is_absolute() or not dest.is_absolute() or not (src / "record").is_dir():
        raise Stop("record-bad-place")
    dest.mkdir(parents=True, exist_ok=True)
    pick = {}
    for f in sorted((src / "record").iterdir()):
        name = f.name[:-3] if f.name.endswith(".gz") else f.name
        if f.is_symlink() or not f.is_file() or not name or not safe_member(name):
            continue
        key = (f.stat().st_mtime, f.name.endswith(".gz"))
        if name not in pick or key > pick[name][0]:
            pick[name] = (key, f)
    written = kept = failed = 0
    for name, (_, f) in sorted(pick.items()):
        dst, part = dest / name, dest / TMP_NAME
        if os.path.lexists(dst):
            kept += 1
            continue
        try:
            fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as out, \
                    (gzip.open(f, "rb") if f.name.endswith(".gz") else open(f, "rb")) as inp:
                shutil.copyfileobj(inp, out, 1 << 20)
                out.flush()
                os.fsync(out.fileno())
            os.link(part, dst)  # fails if the name appeared: never overwrite
            written += 1
        except (OSError, EOFError, gzip.BadGzipFile):
            failed += 1
        finally:
            part.unlink(missing_ok=True)
    log("record", f"+{written} · kept {kept} · failed {failed}")
    return written, kept, failed


# ---------- one run ----------

def record_missing(record_dir, held_before):
    """True when the record file is gone though a run has made one before."""
    return not (record_dir / "chats.json").exists() and bool(
        held_before or (record_dir / "chats.prev.json").exists()
        or (record_dir / "state.json").exists())


def merge_export(out, archive, held_before=0, links=None, media_paths=None):
    """Merge one export folder (result.json + media) into the archive.

    held_before is the message count the Mac saw in the record last time.
    A record that is gone or smaller than that stops the run.
    links ({message row: archived media path}) are set on the new export
    before the merge. `media_paths`, a set, gets every file the merged
    record links (record_media_paths), for owed.tsv.
    """
    record_dir = archive / "record"
    view_dir = archive / "view"
    record_dir.mkdir(parents=True, exist_ok=True)
    record_file = record_dir / "chats.json"

    if record_file.exists():
        old = load_record(record_file)
    elif record_missing(record_dir, held_before):
        raise Stop("record-missing")
    else:
        old = {}
    if sum(count(old).values()) < held_before:
        raise Stop("record-shrank")
    new = load_record(out / "result.json")
    linked = link_media(new, links or {})

    before = count(old)
    added, upgraded = merge_chats(old, new)
    after = count(old)
    check_no_loss(before, after)

    media_added, media_bytes = merge_media(out / DOMAIN, view_dir / DOMAIN)
    write_record(old, record_dir)
    if media_paths is not None:
        try:
            media_paths.update(record_media_paths(old))
        except Exception:
            media_paths.add(None)  # a doubt: owed.tsv is not written
    build_view(record_file, view_dir)
    return {
        "chats": len(after),
        "messages_before": sum(before.values()),
        "messages_after": sum(after.values()),
        "added": added,
        "upgraded": upgraded,
        "linked": linked,
        "media_added": media_added,
        "media_mb": round(media_bytes / 1e6, 1),
    }


def messages_only_mode(argv=()):
    """CALVAIRE_MESSAGES_ONLY=1 or `--messages-only`: texts from the Mac, no phone."""
    return os.environ.get("CALVAIRE_MESSAGES_ONLY", "").lower() in (
        "1", "true", "yes", "on", "y") or "--messages-only" in argv


def version_stamp():
    """The one line of VERSION beside this file (version · release date), else `owed`."""
    try:
        lines = Path(__file__).with_name("VERSION").read_text(encoding="utf-8").splitlines()
        return lines[0].strip() if lines and lines[0].strip() else "owed"
    except OSError:
        return "owed"


def main(argv=()):
    """One run. `argv` is the command line after the script name; a flag that is
    not known stops the run, so a typo never starts a full run with a passcode.

    `--vault` · `--vault-seed` · `--vault-unpack SRC DEST` · `--vault-record
    SRC DEST` run the vault part alone. All of them hold the one lock, so none runs beside a full run."""
    argv = list(argv)
    log("version", version_stamp())
    WORK_ROOT.mkdir(parents=True, exist_ok=True)
    os.chmod(WORK_ROOT, 0o700)
    lock = open(WORK_ROOT / "lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("status", "already-running")
        print(gate_line("hold", None), flush=True)
        return 1
    try:
        if argv == ["--vault"]:
            return vault_run()
        if argv == ["--vault-seed"]:
            return tool_run(lambda: vault_seed(*vault_places()))
        if len(argv) == 3 and argv[0] == "--vault-unpack":
            return tool_run(lambda: vault_unpack(argv[1], argv[2])[3:] == (0, 0)
                            or Stop("unpack-incomplete"))
        if len(argv) == 3 and argv[0] == "--vault-record":
            return tool_run(lambda: vault_record(argv[1], argv[2])[2] == 0
                            or Stop("record-incomplete"))
        return full_run(argv)
    finally:
        lock.close()


def vault_places():
    """(archive, vault) for a vault run. No vault set, or no record: stop."""
    archive = archive_dir()
    vault = vault_place(archive)
    if vault is None:
        raise Stop("no-vault")
    if not (archive / "record").is_dir():
        raise Stop("record-missing")
    return archive, vault


def tool_run(job):
    """--vault-seed or --vault-unpack: one job, then its status. Not a gate word."""
    try:
        result = job()
        status = result.status if isinstance(result, Stop) else "done"
    except Stop as s:
        status = s.status
    except KeyboardInterrupt:
        status = "interrupted"
    except BaseException as e:
        status = f"error-{type(e).__name__}"
    log("status", status)
    return 0 if status == "done" else 1


def append_run(archive, status, backup, row):
    """One row of record/runs.tsv: time · status · backup · chats · messages
    before · messages after · media added. Raises OSError."""
    line = "\t".join(str(x) for x in (
        dt.datetime.now().isoformat(timespec="seconds"), status,
        backup, row.get("chats", ""), row.get("messages_before", ""),
        row.get("messages_after", ""), row.get("media_added", "")))
    runs = archive / "record" / "runs.tsv"
    new_file = not runs.exists() or runs.stat().st_size == 0
    with open(runs, "a", encoding="utf-8") as f:
        if new_file:
            f.write("run\tstatus\tbackup\tchats\tmessages_before\t"
                    "messages_after\tmedia_added\n")
        f.write(line + "\n")


def vault_run():
    """--vault: the vault step alone. No phone, no backup, no Mac database.
    It ends with the word, from gate.tsv and the ledger (vault_word). It adds
    one runs.tsv row (`vault-<status>`); a row that cannot be written is a
    mark, never a change to the word."""
    status, word, when, n, m, why = "done", "hold", None, 0, 0, None
    archive = None
    try:
        archive, vault = vault_places()
        failed_now = vault_step(archive, vault)[2]
        word, when, n, m, why = vault_word(archive, vault)
        if word == "clear" and any(str(f).startswith(BUNDLE_ROW) for f in failed_now):
            word, why = "hold", "not-shown"  # a bundle read-back failed in this run
    except Stop as s:
        status = s.status
    except KeyboardInterrupt:
        status = "interrupted"
    except BaseException as e:
        status = f"error-{type(e).__name__}"
    if m:
        log("gate age", gate_age(when))
        log("held", f"vault {n}/{m}")
    if status == "done" and word != "clear" and why:
        log("why", why)
    try:
        archive = archive if archive is not None else archive_dir()
        if (archive / "record").is_dir():
            append_run(archive, f"vault-{status}", when.isoformat() if when else "", {})
    except BaseException:
        log("runs", "not-written")
    log("status", status)
    word = word if status == "done" else "hold"
    if word == "clear":
        log("backup local", backup_local(when))
    print(gate_line(word, when), flush=True)
    return 0 if status == "done" else 1


def full_run(argv):
    """The full run, or the messages-only run (D-21)."""
    global BACKUP_ROOT
    status, code, row = "done", 0, {}
    backup_when = ""
    # messages only: new texts from WhatsApp for Mac, no phone, no backup, no
    # passcode. No media is checked, so the last line is always `hold`.
    messages_only = messages_only_mode(argv)
    use_existing = bool(os.environ.get("CALVAIRE_USE_EXISTING"))
    # the gate's inputs; each starts at its doubtful value
    kept = use_existing or messages_only
    backup_time, failed, files, held, held2 = None, {"-"}, [], {}, {}
    links, phone_added, phone_bytes, second = {}, 0, 0, None
    places, why, verified = {}, {}, False
    archive = None
    backup_folder = None
    work = None
    phone = None
    image = None
    mounted = None
    deleted = False  # a backup was deleted this run: only then is the image compacted
    try:
        # a config.json that cannot be read stops here, before any folder is touched
        load_config()
        image = configured_image()
        if BACKUP_ROOT is None:
            raise Stop("config-unreadable")
        if any(a != "--messages-only" for a in argv):
            raise Stop("unknown-flag")
        archive = archive_dir()
        if not messages_only:
            # a full run never leaves an older run's word behind for --vault
            (archive / "record" / GATE_FILE).unlink(missing_ok=True)
        if messages_only:
            # no image, no backup folder: the work folder is a small one
            # beside the Mac guard, wiped only when it carries calvaire's mark
            work = LOCAL_DIR / "work-messages"
        else:
            if image is not None:
                mounted = attach_image(image)
                BACKUP_ROOT = mounted / "backup"
            # the work folder sits beside the backup folder (inside the image or
            # on the drive); it is wiped only when it carries calvaire's mark
            work = BACKUP_ROOT.expanduser().with_name(BACKUP_ROOT.expanduser().name + "-work")
            BACKUP_ROOT = check_backup_root(BACKUP_ROOT, others=(work, LOCAL_DIR, archive))
        archive.mkdir(parents=True, exist_ok=True)
        record_dir = archive / "record"
        record_dir.mkdir(exist_ok=True)

        LOCAL_DIR.mkdir(parents=True, exist_ok=True)
        local_file = LOCAL_DIR / "local.json"
        local = read_json(local_file, {})
        pinned = local.get("device")
        # stop before any copying when the record is gone (a drive not mounted,
        # a folder emptied): nothing is copied into an empty stray folder
        if record_missing(record_dir, local.get("messages", 0)):
            raise Stop("record-missing")

        where = archive if messages_only else BACKUP_ROOT
        while not where.exists():
            where = where.parent
        log("free", f"{free_gb(where):.1f} GB")
        if free_gb(where) < MIN_FREE_GB:
            raise Stop("disk-full")
        if not messages_only:
            # the archive is on the Mac's own disk: a full run never takes it
            # under MIN_FREE_GB, however much room the backup drive has
            log("free mac", f"{free_gb(archive):.1f} GB")
            if free_gb(archive) < MIN_FREE_GB:
                raise Stop("disk-full")

        # chat exports from the phone, when config.json names where (never --vault).
        # Not a gate input, so a failure is only a mark
        try:
            take_exports(archive)
        except Exception:
            log("exports", "?")

        if messages_only:
            log("mode", "messages only")
        elif use_existing:
            log("phone", "skipped · existing backup")
        else:
            udid, network = pick_phone(pinned)
            log("phone", f"{udid} · {'wifi' if network else 'usb'}")
            # a kept, finished backup is the base for a short incremental one;
            # a failed incremental run leaves it in place for the next try
            had_base = backup_finished(BACKUP_ROOT / udid)
            try:
                make_backup(udid, network)
            except Stop:
                # a broken first backup only holds disk; drop it so the disk frees
                if not had_base:
                    deleted = delete_backup(BACKUP_ROOT / udid)
                raise
            pinned = pinned or udid

        if not messages_only:
            backup_folder, when, device, device_id = newest_backup(pinned)
            backup_when = when.isoformat()
            backup_time = when
            log("backup", f"{device} · {when:%Y-%m-%d %H:%M} UTC")

        wipe_work(work)
        if work.exists():
            # calvaire's own folder that a lock kept, or a folder not calvaire's
            raise Stop("work-dir-not-wiped" if (work / WORK_MARKER).is_file()
                       else "work-dir-not-calvaire")
        work.mkdir(mode=0o700)
        (work / WORK_MARKER).touch()

        # the messages: WhatsApp for Mac
        mac_db = snapshot_mac_db(mac_db_path(), work / "mac")
        mac_count, mac_newest = mac_summary(mac_db)
        log("mac", (f"{mac_count} · {mac_newest:%Y-%m-%d}" if mac_newest else f"{mac_count}")
            + f" · lag {mac_lag(backup_time, mac_newest)}")
        out = export_mac(mac_db, work)
        # B1: a Mac behind the phone never gives an in-order run, so no gate.tsv
        mac_why = None if messages_only else \
            mac_out_of_step(backup_time, mac_count, mac_newest, local.get("mac_messages"))
        if mac_why:
            log("why", mac_why)
            status = f"done-{mac_why}"

        second = second_dir(others=(archive, BACKUP_ROOT, work, LOCAL_DIR))
        # B9: with a vault set, media in a second copy on the archive's volume is a clone
        try:
            clone = second is not None and vault_place(archive) is not None \
                and same_disk(second, archive)
        except Exception:
            clone = False
        if not messages_only:
            # the media: the phone backup, linked where chat and size match
            phone = PhoneBackup(backup_folder, scratch=work)
            files = phone.media()
            chat_media = [f for f in files if f[0].startswith(MEDIA_PREFIXES[0]) and f[1] > 0]
            if chat_media:
                log("chat media", f"{len(chat_media)} · "
                                  f"{sum(max(f[1], 0) for f in chat_media) / 1e9:.1f} GB")
            else:
                log("phone media", "no-chat-media")
            links = match_media(mac_media_rows(mac_db), files)
            media_root = archive / "view" / DOMAIN
            # bytes; the floor stays free on the Mac after the new media lands
            need = sum(max(size, 0) for rel, size, _ in files if not (media_root / rel).exists())
            if second is not None and same_disk(second, archive):
                need *= 2  # the second copy lands on the same disk (A2)
            if free_gb(archive) < need / 1e9 + MIN_FREE_GB:
                raise Stop("disk-full")
            phone_added, phone_bytes, failed, copied = archive_phone_media(
                phone, files, media_root, record_dir / HASHES, why)
            # verify: every file of the backup's own list, against its bytes, in
            # the archive and in the second copy (copied there when missing)
            held, held2 = verify_held(
                phone, files, media_root, record_dir / HASHES, work, copied,
                None if second is None else (second, record_dir / SECOND_HASHES), places,
                clone=clone)
            write_held(record_dir / "held.tsv", files, held2)
            write_unheld(record_dir / "unheld.tsv", files, held2, why)
            phone.close()
            phone = None
            # a link needs its file in the archive; a failed file is retried next run
            links = {k: v for k, v in links.items() if (media_root / v).is_file()}
            log("phone media", f"{len(files)} · +{phone_added} · {phone_bytes / 1e9:.1f} GB"
                               + (f" · failed {len(failed)}" if failed else ""))
            verified = True  # the held line comes at the end, after the vault step

        linked = set()
        row = merge_export(out, archive, held_before=local.get("messages", 0), links=links,
                           media_paths=None if messages_only else linked)
        if not messages_only:
            # a report only: what emptying each media folder on the phone would
            # lose (D-25). Any error writes nothing and never stops the run
            try:
                if None in linked:
                    raise ValueError("record")
                n_owed, owed_bytes = write_owed(record_dir / OWED_FILE, files, linked)
                log("owed", f"{n_owed} · {owed_bytes / 1e9:.1f} GB")
            except Exception:
                # never a last week's report beside this week's word
                try:
                    (record_dir / OWED_FILE).unlink(missing_ok=True)
                except OSError:
                    pass
                log("owed", "?")
        row["media_added"] += phone_added
        row["media_mb"] = round(row["media_mb"] + phone_bytes / 1e6, 1)
        if messages_only:
            # the phone's facts stay as the last real backup left them
            write_json_atomic(local_file, {**local, "messages": row["messages_after"]})
        else:
            write_json_atomic(record_dir / "state.json", {"last_backup": backup_when})
            write_json_atomic(local_file, {"device": device_id,
                                           "messages": row["messages_after"],
                                           "last_backup": backup_when,
                                           "mac_messages": mac_count})
        for k, v in row.items():
            log(k, v)
        # the second copy: the rest of view/, then record/, add-only
        if second is not None:
            n2, failed2 = mirror(archive, second, record_dir / SECOND_HASHES, ("view", "record"),
                                 clone=clone)
            log("second", f"+{n2}" + (f" · failed {failed2}" if failed2 else ""))
            if failed2:
                status = "done-second-incomplete"  # the gate holds on any other status
        # the archive holds it now; the phone's real backup is on iCloud.
        # keep_backup leaves it as the base for a short incremental next run
        if messages_only:
            if status == "done":
                status = "done-messages"
        elif os.environ.get("CALVAIRE_KEEP_BACKUP", "").lower() in ("1", "true", "yes") \
                or load_config().get("keep_backup") is True:
            log("backup", "kept for next run")
        elif delete_backup(backup_folder):
            deleted = True
            log("backup", "deleted")
        elif status == "done":
            status = "done-backup-not-deleted"
    except Stop as s:
        status, code = s.status, s.code
    except KeyboardInterrupt:
        status, code = "interrupted", 130
    except BaseException as e:  # SystemExit and the rest: never end as `done`
        status, code = f"error-{type(e).__name__}", 1
    except Exception as e:  # keep the archive as it was; show the type only
        status, code = f"error-{type(e).__name__}", 1
    finally:
        # each clean-up step on its own: one that fails is a mark and a doubt,
        # never a run with no word
        if phone is not None:
            try:
                phone.close()
            except BaseException as e:
                status, code = demote(status, code, "phone", e)
        if work is not None:
            try:
                wipe_work(work)
                if work.exists():
                    log("work", "kept")
                    if status == "done":
                        status = "done-work-kept"
            except BaseException as e:
                status, code = demote(status, code, "work", e)
        try:
            if not messages_only and BACKUP_ROOT is not None and not status.startswith("done") \
                    and (BACKUP_ROOT / MARKER).is_file():
                kept_bytes = sum(tree_bytes(d) for d in BACKUP_ROOT.iterdir() if d.is_dir())
                if kept_bytes:
                    log("backup", f"kept · {kept_bytes / 1e9:.1f} GB")
        except BaseException as e:
            status, code = demote(status, code, "backup", e)
        if mounted is not None:
            try:
                detach_image(mounted, image, compact=deleted)
            except BaseException as e:
                status, code = demote(status, code, "image", e)
        # the runs line last, so it carries the run's final status
        try:
            if archive is not None and (archive / "record").is_dir():
                try:
                    append_run(archive, status, backup_when, row)
                except OSError:
                    status = "done-runs-not-written" if status == "done" else status
        except BaseException as e:
            status, code = demote(status, code, "runs", e)
        # the word is hold until every line before it has returned
        word = "hold"
        try:
            # D-26: the hand-written waiver, read from this archive's record/ only,
            # and never after a step that failed
            waived = waived_paths(archive, files, held, held2, why) \
                if verified and status == "done" else frozenset()
            w = gate(status, kept, backup_time, failed, files, held, held2, waived=waived)
            if verified:
                # after the runs line, so gate.tsv sees the run's last status. A vault
                # set up wrong never stops the messages; it only makes the word `hold`
                try:
                    vault = vault_place(archive)
                    if vault is None:
                        log("vault", "none")  # B3: no vault, no clear
                except BaseException as e:
                    vault = None
                    log("vault", e.status if isinstance(e, Stop) else f"error-{type(e).__name__}")
                if vault is not None:
                    w = vault_finish(archive, vault, status, kept, backup_time, failed, files,
                                     held, held2, places, why, waived)
                else:
                    w = "hold"
                    log("gate age", gate_age(backup_time))
                    log("held", f"archive {len(held)}/{len(files)} · second {len(held2)}/{len(files)}")
                    line = unheld_line(files, held2, why, waived)
                    if line:
                        log("unheld", line)
            log("status", status)
            if w == "clear":
                log("backup local", backup_local(backup_time))
            word = w
        except BaseException as e:
            word = "hold"
            status, code = demote(status, code, "end", e)
        finally:
            print(gate_line(word, backup_time), flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
