"""calvaire · tests from the refute of 20 nov 2026 (R1 to R8). Each failed on the code before the fixes.

Synthetic data only. Run: .venv/bin/python -m unittest refute_tests -v
"""

import contextlib
import hashlib
import io
import json
import os
import tempfile
import shutil
import unittest
from pathlib import Path
from unittest import mock

import archive as A
import test_archive as T
from test_archive import chat, msg, write_export


class RefuteRun(T.RunTests):
    """main() end to end, on the harness of test_archive.RunTests."""

    # do not re-run the parent's tests here
    test_fresh_run_is_clear = test_old_backup_is_hold = test_empty_backup_is_hold = None
    test_failed_copy_is_hold = test_no_second_copy_is_hold = None
    test_unreadable_sizes_are_hold = test_a_stop_is_hold = None
    test_messages_only_adds_texts_and_is_never_clear = None
    test_messages_only_stops_when_the_record_shrank = None

    def test_R1_second_copy_symlinked_into_archive_is_hold(self):
        # second/view is a symlink to archive/view: the archive file is counted twice
        archive = self.root / "archive"
        (archive / "view").mkdir(parents=True)
        second = self.root / "icloud" / "calvaire"
        second.mkdir()
        (second / "view").symlink_to(archive / "view")
        last, out = self.run_main()
        self.assertEqual(last, "hold", out)

    def test_R2_failed_mirror_of_record_is_hold(self):
        # the second copy cannot take record/ (a file sits where the folder goes)
        second = self.root / "icloud" / "calvaire"
        second.mkdir()
        (second / "record").write_bytes(b"x")
        last, out = self.run_main()
        self.assertIn("· failed", out)  # main itself logs the failed copies
        self.assertEqual(last, "hold", out)

    def test_R3_system_exit_after_verify_is_hold(self):
        # config.json turns unreadable before the keep_backup read: SystemExit
        os.environ.pop("CALVAIRE_KEEP_BACKUP", None)
        real, real_held = A.load_config, A.write_held
        after_verify = []

        def broken():
            if after_verify:
                raise SystemExit("config-unreadable")
            return real()

        def held_then_break(*a, **k):
            after_verify.append(True)
            return real_held(*a, **k)
        A.load_config = broken
        self.addCleanup(setattr, A, "write_held", real_held)
        A.write_held = held_then_break
        try:
            import contextlib
            import io
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                try:
                    A.main()
                except SystemExit:
                    pass
        finally:
            A.load_config = real
        lines = [l for l in buf.getvalue().splitlines() if l.strip()]
        self.assertTrue(A.BACKUP_ROOT.joinpath("PHONE1").is_dir(), "backup was not deleted")
        self.assertEqual(lines[-1], "hold", buf.getvalue())


class RefuteMerge(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.archive = self.root / "archive"
        self.archive.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_R4_new_message_on_a_held_key_is_kept(self):
        # week 1 holds message A. week 2's export no longer carries A, and a new,
        # different message B has the same (sender side, key_id): the exporter cuts
        # ZSTANZAID to 17 characters (ios_handler.py:212)
        write_export(self.root / "w1", {"a@s.whatsapp.net": chat(
            "may", msg("3A0123456789ABCDE", 1700000000, "first"))}, {})
        A.merge_export(self.root / "w1", self.archive)
        write_export(self.root / "w2", {"a@s.whatsapp.net": chat(
            "may", msg("3A0123456789ABCDE", 1780000000, "second"))}, {})
        A.merge_export(self.root / "w2", self.archive, held_before=1)
        rec = A.load_record(self.archive / "record" / "chats.json")
        texts = sorted(m.data for m in rec["a@s.whatsapp.net"].values())
        self.assertEqual(texts, ["first", "second"])

    def test_R4_same_message_again_is_never_a_second_message(self):
        # the same text at the same time again stays one message, week after
        # week; an edit (other words) or a shifted time is another message,
        # kept once and never added again (at worst a duplicate, D-17)
        jid = "a@s.whatsapp.net"
        first = {jid: chat("may", msg("3A0123456789ABCDE", 1700000000, "first"))}
        write_export(self.root / "w1", first, {})
        A.merge_export(self.root / "w1", self.archive)
        for n in (1, 1, 1):
            A.merge_export(self.root / f"w{n}", self.archive, held_before=1)
        rec = A.load_record(self.archive / "record" / "chats.json")
        self.assertEqual(len(rec[jid]), 1)
        for n, (ts, text) in enumerate([(1700000000, "first, edited"),
                                        (1700003600, "first")], start=2):
            write_export(self.root / f"w{n}", {jid: chat(
                "may", msg("3A0123456789ABCDE", ts, text))}, {})
        for n in (2, 3, 2, 3, 1):
            A.merge_export(self.root / f"w{n}", self.archive, held_before=1)
        rec = A.load_record(self.archive / "record" / "chats.json")
        self.assertEqual(sorted((m.timestamp, m.data) for m in rec[jid].values()),
                         [(1700000000, "first"), (1700000000, "first, edited"),
                          (1700003600, "first")])
        # a collision is stable: the second message is not added again each week
        write_export(self.root / "w9", {jid: chat(
            "may", msg("3A0123456789ABCDE", 1780000000, "second"))}, {})
        for n in (9, 10):
            if n == 10:
                write_export(self.root / "w10", {jid: chat(
                    "may", msg("3A0123456789ABCDE", 1780000000, "second"))}, {})
            A.merge_export(self.root / f"w{n}", self.archive, held_before=1)
        rec = A.load_record(self.archive / "record" / "chats.json")
        self.assertEqual(sorted(m.data for m in rec[jid].values()),
                         ["first", "first", "first, edited", "second"])


class RefutePhone(T.VerifyBase):
    def test_R5_dotdot_in_backup_path_stays_inside_archive(self):
        rel = "Message/Media/../../../../escape.txt"
        phone = self.phone({rel: (b"evil", 1000)})
        A.archive_phone_media(phone, phone.media(), self.media_root, self.hashes)
        outside = (self.media_root / rel).resolve()
        self.assertFalse(outside.exists(), f"wrote outside the archive: {outside}")

    def test_R7_two_names_in_other_case_are_both_archived(self):
        # the phone's disk is case-sensitive, the Mac's is not
        phone = self.phone({"Message/Media/g@g.us/a/A.jpg": (b"one", 1000),
                            "Message/Media/g@g.us/a/a.jpg": (b"other-bytes", 1000)})
        files = phone.media()
        why = {}
        added, _, failed, copied = A.archive_phone_media(phone, files, self.media_root,
                                                         self.hashes, why)
        self.assertEqual((added, failed), (1, set()))
        self.assertEqual(why, {"Message/Media/g@g.us/a/a.jpg": "case-twin"})
        # verify_held holds both, each at a name that is exact on disk with its own bytes
        places = {}
        with contextlib.redirect_stdout(io.StringIO()):
            held, _ = A.verify_held(phone, files, self.media_root, self.hashes, self.scratch,
                                    copied, places=places)
        self.assertEqual(set(held), {f[0] for f in files})
        for rel, digest in held.items():
            at = self.media_root / places[rel]
            self.assertIn(at.name, os.listdir(at.parent))
            self.assertEqual(A.sha256_file(at), digest)

    def test_R7_a_same_bytes_case_twin_is_held_by_its_own_name(self):
        phone = self.phone({"Message/Media/g@g.us/a/A.jpg": (b"same", 1000),
                            "Message/Media/g@g.us/a/a.jpg": (b"same", 1000)})
        files = phone.media()
        _, _, failed, copied = A.archive_phone_media(phone, files, self.media_root, self.hashes)
        places = {}
        with contextlib.redirect_stdout(io.StringIO()):
            held, _ = A.verify_held(phone, files, self.media_root, self.hashes, self.scratch,
                                    copied, places=places)
        self.assertEqual(len(held), 2)
        self.assertNotEqual(places["Message/Media/g@g.us/a/A.jpg"],
                            places["Message/Media/g@g.us/a/a.jpg"])
        for rel in held:
            at = self.media_root / places[rel]
            self.assertIn(at.name, os.listdir(at.parent))

    def folder_twins(self, media):
        """Copy and verify; every place is a name the disk walk gives, with the
        phone's bytes, and the vault walk lists each one."""
        phone = self.phone(media)
        files = phone.media()
        _, _, failed, copied = A.archive_phone_media(phone, files, self.media_root, self.hashes)
        places = {}
        with contextlib.redirect_stdout(io.StringIO()):
            held, _ = A.verify_held(phone, files, self.media_root, self.hashes, self.scratch,
                                    copied, places=places)
        self.assertEqual(set(held), set(media))
        on_disk = {(Path(r) / n).relative_to(self.media_root).as_posix()
                   for r, _, ns in os.walk(self.media_root) for n in ns}
        for rel, digest in held.items():
            self.assertIn(places[rel], on_disk)
            self.assertEqual(A.sha256_file(self.media_root / places[rel]), digest)
        self.assertEqual(len(set(places.values())), len(places))
        archive = self.root
        (archive / "record").mkdir(exist_ok=True)
        pending, _, _ = A.vault_pending(archive, {}, {})
        walk = {p for p, _ in pending}
        for at in places.values():
            self.assertIn(f"view/{A.DOMAIN}/{at}", walk)
        return places

    def test_R7_a_case_twin_folder_with_other_bytes_is_held_on_disk(self):
        self.folder_twins({"Message/Media/g@g.us/a/x/1.jpg": (b"lower", 1000),
                           "Message/Media/g@g.us/a/X/1.jpg": (b"UPPER", 1000)})

    def test_R7_a_case_twin_folder_with_the_same_bytes_is_held_twice(self):
        self.folder_twins({"Message/Media/g@g.us/a/x/1.jpg": (b"same", 1000),
                           "Message/Media/g@g.us/a/X/1.jpg": (b"same", 1000)})

    def test_R7_a_case_twin_folder_with_other_names_is_held_on_disk(self):
        self.folder_twins({"Message/Media/g@g.us/a/x/1.jpg": (b"one", 1000),
                           "Message/Media/g@g.us/a/X/2.jpg": (b"two", 1000)})


class RefuteDelete(unittest.TestCase):
    def test_R6_delete_backup_stays_inside_the_marked_folder(self):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            root = t / "parent" / "backup"
            (root / "PHONE1").mkdir(parents=True)
            (root / A.MARKER).touch()
            keep = t / "parent" / "other" / "keep.txt"
            keep.parent.mkdir()
            keep.write_text("keep")
            # a device id from `idevice_id -n` with a slash and dots in it
            A.delete_backup(root / "PHONE1/../..")
            self.assertTrue(keep.exists(), "deleted outside the marked folder")


class RefuteMatch(unittest.TestCase):
    def test_R8_mac_row_with_no_size_does_not_free_its_bucket(self):
        # chat g: m1 (Mac knows no size) owns the phone file; m2 has the same
        # size as that file, its own file is gone from the phone
        day = 86400
        mac = [(1, "g@g.us", 0, 1000 + day), (2, "g@g.us", 500, 1000)]
        phone = [("Message/Media/g@g.us/a/1.jpg", 500, 1000 + day)]
        self.assertEqual(A.match_media(mac, phone), {})

    def test_R8_a_far_away_unsized_row_does_not_block_a_good_link(self):
        day = 86400
        mac = [(1, "g@g.us", 0, 1000 + 90 * day), (2, "g@g.us", 500, 1000)]
        phone = [("Message/Media/g@g.us/a/1.jpg", 500, 1000 + 60)]
        self.assertEqual(A.match_media(mac, phone), {"2": "Message/Media/g@g.us/a/1.jpg"})

    def test_R8_an_unsized_row_in_another_chat_does_not_block_chat_links(self):
        mac = [(1, "h@g.us", 0, 1000), (2, "g@g.us", 500, 1000)]
        phone = [("Message/Media/g@g.us/a/1.jpg", 500, 1060)]
        self.assertEqual(A.match_media(mac, phone), {"2": "Message/Media/g@g.us/a/1.jpg"})


class RefuteBatch2(T.RunTests):
    """The second batch (5-lens review of 20 nov 2026), on the same harness."""

    test_fresh_run_is_clear = test_old_backup_is_hold = test_empty_backup_is_hold = None
    test_failed_copy_is_hold = test_no_second_copy_is_hold = None
    test_unreadable_sizes_are_hold = test_a_stop_is_hold = None
    test_messages_only_adds_texts_and_is_never_clear = None
    test_messages_only_stops_when_the_record_shrank = None

    def run_with(self, argv):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            A.main(argv)
        lines = [l for l in out.getvalue().splitlines() if l.strip()]
        return lines[-1], out.getvalue()

    def test_an_unknown_flag_stops_before_the_phone(self):
        called = []
        A.pick_phone = lambda pinned=None: called.append(1) or ("PHONE1", False)
        last, out = self.run_with(["--message-only"])
        self.assertIn("unknown-flag", out)
        self.assertEqual((last, called), ("hold", []))

    def test_run_command_passes_its_flags(self):
        text = (Path(A.__file__).parent / "run.command").read_text()
        self.assertIn('archive.py "$@"', text)

    def test_the_mac_guard_stops_before_any_copy(self):
        # a record that is gone (volume not mounted, folder emptied): nothing is
        # copied into the empty folder first
        A.LOCAL_DIR.mkdir(parents=True, exist_ok=True)
        (A.LOCAL_DIR / "local.json").write_text('{"messages": 5}')
        called = []
        A.pick_phone = lambda pinned=None: called.append(1) or ("PHONE1", False)
        last, out = self.run_with([])
        self.assertIn("record-missing", out)
        self.assertEqual((last, called), ("hold", []))
        self.assertFalse(any((self.root / "archive").rglob("*.jpg")))

    def test_a_runs_log_that_cannot_be_written_still_ends_in_a_word(self):
        (self.root / "archive" / "record" / "runs.tsv").mkdir(parents=True)
        last, out = self.run_with([])
        self.assertEqual(last, "hold", out)
        self.assertIn("status", out)

    def test_a_temp_name_never_meets_a_phone_file(self):
        # a phone file called x.part, and one with a 255-byte name
        long = "n" * 250 + ".jpg"
        phone_files = {"Message/Media/g@g.us/a/x.part": (b"p", 1000),
                       "Message/Media/g@g.us/a/x": (b"q", 1000),
                       f"Message/Media/g@g.us/a/{long}": (b"l", 1000)}
        self.media = phone_files
        last, out = self.run_with([])
        view = self.root / "archive" / "view" / A.DOMAIN / "Message/Media/g@g.us/a"
        self.assertEqual((view / "x.part").read_bytes(), b"p")
        self.assertEqual((view / "x").read_bytes(), b"q")
        self.assertEqual((view / long).read_bytes(), b"l")
        self.assertTrue(last.startswith("clear"), out)


class RefuteBatch2Units(unittest.TestCase):
    def test_wipe_cut_short_leaves_the_marker(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as t:
            work = Path(t) / "work"
            (work / "mac").mkdir(parents=True)
            (work / A.WORK_MARKER).touch()
            with mock.patch.object(A.shutil, "rmtree", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    A.wipe_work(work)
            self.assertTrue((work / A.WORK_MARKER).is_file())  # still calvaire's
            A.wipe_work(work)
            self.assertFalse(work.exists())

    def test_an_empty_work_folder_is_nobodys_data(self):
        with tempfile.TemporaryDirectory() as t:
            work = Path(t) / "work"
            work.mkdir()
            A.wipe_work(work)
            self.assertFalse(work.exists())
            other = Path(t) / "other"
            other.mkdir()
            (other / "mine.txt").write_text("keep")
            A.wipe_work(other)  # no marker, not empty: never touched
            self.assertTrue((other / "mine.txt").exists())

    def test_a_torn_hash_row_does_not_swallow_the_next(self):
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "hashes.tsv"
            h = "a" * 64
            f.write_text(f"one\t1\t{h}\ntorn\t2\t" + "b" * 20)  # killed mid-row
            A.append_hashes(f, {"two": (3, h)})
            self.assertEqual(A.read_hashes(f), {"one": (1, h), "two": (3, h)})

    def test_a_torn_letter_hides_only_its_own_line(self):
        """A crash cut inside a two-byte letter: every other row is still read."""
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "hashes.tsv"
            h = "a" * 64
            f.write_text(f"view/before\t1\t{h}\n")
            with open(f, "ab") as g:
                g.write("view/café".encode()[:-1])  # cut inside the é
            A.append_hashes(f, {"view/x/L": (3, h)})
            self.assertEqual(A.read_hashes(f), {"view/before": (1, h), "view/x/L": (3, h)})

    def test_a_torn_letter_never_hides_a_conflict(self):
        """K with hash A, 200 rows, a torn letter, K with hash B: K is CONFLICT."""
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "hashes.tsv"
            ha, hb = "a" * 64, "b" * 64
            body = f"K\t5\t{ha}\n" + "".join(f"pad{i}\t1\t{ha}\n" for i in range(200))
            f.write_bytes(body.encode() + "torné".encode()[:-1] + f"\nK\t5\t{hb}\n".encode())
            rows = A.read_hashes(f)
            self.assertEqual(len(rows), 201)
            self.assertIs(rows["K"], A.CONFLICT)

    def test_the_ledger_and_bundles_read_past_a_torn_letter(self):
        with tempfile.TemporaryDirectory() as t:
            archive = Path(t)
            (archive / "record").mkdir()
            ha, hb, s1 = "a" * 64, "b" * 64, "c" * 40
            bad = "café".encode()[:-1]
            name = "20261120T000000Z-01-abcdefabcdef.tar"
            ledger = archive / "record" / A.VAULT_LEDGER
            ledger.write_bytes(b"#\tremote:v\n" + b"#\t" + bad + b"\n"
                               + f"view/a\t1\t{ha}\tloose\n".encode() + bad + b"\n"
                               + f"view/b\t2\t{ha}\t{name}\n".encode()
                               + f"view/a\t1\t{hb}\tloose\n".encode())
            place, rows = A.read_ledger(ledger)
            self.assertEqual(place, "remote:v")  # the torn `#` line never blanks it
            self.assertEqual(rows, {"view/a": A.CONFLICT, "view/b": (2, ha)})
            (archive / "record" / A.BUNDLES_FILE).write_bytes(
                bad + b"\n" + f"{name}\t9\t{ha}\t{s1}\n".encode())
            self.assertEqual(A.read_bundles(archive), {name: (9, ha, s1)})

    def test_a_damaged_size_is_a_doubt_not_a_crash(self):
        """'²' passes str.isdigit and fails int(): the row proves nothing and is
        skipped, so a good row heals its path; it is named in `doubt`."""
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "hashes.tsv"
            a, b = "a" * 64, "b" * 64
            f.write_text(f"p\t5\t{a}\np\t²\t{b}\nq\t²\t{a}\nr\t7\t{a}\ns\t3x\t{a}\n")
            doubt = set()
            self.assertEqual(A.read_hashes(f, doubt=doubt), {"p": (5, a), "r": (7, a)})
            self.assertEqual(doubt, {"p", "q", "s"})
            self.assertEqual(A.read_hashes(f), {"p": (5, a), "r": (7, a)})

    def test_a_name_with_a_carriage_return_is_never_listed(self):
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "hashes.tsv"
            A.append_hashes(f, {"a\rb": (1, "c" * 64), "ok": (1, "c" * 64)})
            self.assertEqual(list(A.read_hashes(f)), ["ok"])

    def test_a_rebuilt_page_with_the_same_bytes_is_not_copied_again(self):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            archive, second = t / "archive", t / "second"
            (archive / "view").mkdir(parents=True)
            second.mkdir()
            page = archive / "view" / "chat.html"
            page.write_text("<html>same</html>")
            hashes = t / "second.tsv"
            self.assertEqual(A.mirror(archive, second, hashes, ("view",)), (1, 0))
            os.utime(page, (page.stat().st_atime + 99, page.stat().st_mtime + 99))
            self.assertEqual(A.mirror(archive, second, hashes, ("view",)), (0, 0))
            page.write_text("<html>new!!</html>")  # other bytes, same size
            self.assertEqual(A.mirror(archive, second, hashes, ("view",)), (1, 0))
            self.assertEqual((second / "view" / "chat.html").read_text(), "<html>new!!</html>")


class RefuteView(unittest.TestCase):
    def test_two_chats_with_one_name_get_two_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "archive"
            write_export(Path(tmp) / "w1", {
                "111-222@g.us": chat("Family", msg("A1", 1700000000, "from the first")),
                "333-444@g.us": chat("family", msg("B1", 1700000001, "from the second"))}, {})
            A.merge_export(Path(tmp) / "w1", archive)
            pages = sorted(p.name for p in (archive / "view").glob("*.html"))
            self.assertEqual(len(pages), 2, pages)
            text = " ".join((archive / "view" / n).read_text() for n in pages)
            self.assertIn("from the first", text)
            self.assertIn("from the second", text)
            record = json.loads((archive / "record" / "chats.json").read_text())
            self.assertEqual(sorted(c["name"] for c in record.values()), ["Family", "family"])
            self.assertFalse((archive / "record" / "chats.view.json.part").exists())



# ---------- from the refute of the D-26 waiver, 21 nov 2026 ----------

import hashlib
import plistlib
import sqlite3

WJ = "Message/Media/g@g.us/a/1.jpg"
WT = "Message/Media/g@g.us/a/9.thumb"   # no full file in the backup: the only preview


def wfid(rel):
    return hashlib.sha1(f"{A.DOMAIN}-{rel}".encode()).hexdigest()


class WaiverBase(T.RunHarness):
    MEDIA = {WJ: (b"one", 1700000000), WT: (b"REALTHUMBBYTES", 1700000000)}
    BREAK = None  # how to break WT's index row after the backup is made
    T = WT

    def setUp(self):
        super().setUp()
        self.record = self.root / "archive" / "record"
        self.record.mkdir(parents=True)

    def fake_backup(self, udid, network):
        super().fake_backup(udid, network)
        folder = A.BACKUP_ROOT / udid
        con = sqlite3.connect(folder / "Manifest.db")
        if self.BREAK == "zero":     # index says Size 0, the backup stores bytes
            blob = plistlib.dumps({"$objects": ["$null", {"Size": 0, "LastModified": 1700000000}]},
                                  fmt=plistlib.FMT_BINARY)
            con.execute("update Files set file=? where relativePath=?", (blob, self.T))
        elif self.BREAK in ("garbage", "empty"):  # index plist unreadable
            con.execute("update Files set file=? where relativePath=?", (b"not a plist", self.T))
            if self.BREAK == "empty":  # and the backup stores nothing for it
                f = wfid(self.T)
                (folder / f[:2] / f).unlink()
        con.commit()
        con.close()

    def waive(self, *paths):
        (self.record / A.WAIVED_FILE).write_text(
            "path\tnote\n" + "".join(f"{p}\tx\n" for p in paths))

    def stored(self):
        f = wfid(self.T)
        return (A.BACKUP_ROOT / "PHONE1" / f[:2] / f).read_bytes()


class F2_ThumbWithBytesIsWaived(WaiverBase):
    """(2) size -1 but the backup HOLDS the thumb's bytes: never waived, hold."""

    def _run(self):
        self.waive(self.T)
        last, out = self.run_main()
        held = (self.root / "archive" / "view" / A.DOMAIN / self.T).exists()
        self.assertEqual(self.stored(), b"REALTHUMBBYTES")  # the bytes exist in the backup
        self.assertFalse(held)                               # calvaire never copied them
        self.assertEqual(last, "hold", f"CLEAR while thumb bytes are in the backup\n{out}")
        self.assertIn("no-size-stored 1", out)

    def test_index_size_zero_bytes_stored(self):
        self.BREAK = "zero"
        self._run()

    def test_index_plist_unreadable_bytes_stored(self):
        self.BREAK = "garbage"
        self._run()

    def test_nothing_stored_is_waived(self):
        self.BREAK = "empty"
        self.waive(self.T)
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear"), out)
        self.assertIn("unheld          · 0 · waived 1", out)


class F1_BackslashThumbWithRealSize(WaiverBase):
    """(1) a .thumb with a real size gets -1 only for a backslash in its name: never waived."""
    T = "Message/Media/g@g.us/a/x\\y.thumb"
    MEDIA = {WJ: (b"one", 1700000000), T: (b"REALTHUMBBYTES", 1700000000)}

    def test_backslash_thumb(self):
        self.assertTrue(A.safe_member(self.T))
        self.waive(self.T)
        last, out = self.run_main()
        self.assertEqual(self.stored(), b"REALTHUMBBYTES")
        self.assertEqual(last, "hold", f"CLEAR for a thumb whose size the index gives\n{out}")
        self.assertIn("bad-name 1", out)


class F4_Header(WaiverBase):
    def test_no_header_keeps_the_first_row(self):
        """Changed by ruling 3: line 1 is skipped only when it is exactly the header."""
        (self.record / A.WAIVED_FILE).write_text(f"{self.T}\tx\n")
        self.assertEqual(A.read_waived(self.root / "archive"), frozenset({self.T}))


class F5_StaleGate(WaiverBase):
    """Stale gate.tsv is known and left as it is (ruling 4). This keeps the part
    that holds: a full run that ends hold leaves no gate.tsv behind."""
    BREAK = "empty"

    def test_full_run_removes_old_gate(self):
        os.environ["CALVAIRE_VAULT"] = str(self.root / "vault")
        self.waive(self.T)
        self.assertTrue(self.run_main()[0].startswith("clear"))
        self.waive()
        self.assertEqual(self.run_main()[0], "hold")
        self.assertFalse((self.record / A.GATE_FILE).exists())

# ---------- refute of 21 nov 2026: A1, a chat media file with no bytes ----------

A1_T = 1700000000


class A1ByteLessChatMedia(unittest.TestCase):
    """gate(): an empty or waived chat file beside a profile photo is no chat media."""

    def test_gate_zero_byte_chat_file_plus_profile_is_hold(self):
        import datetime as dt
        files = [("Message/Media/g@g.us/a/e.jpg", 0, A1_T), ("Media/Profile/p.jpg", 3, A1_T)]
        held = {f[0]: "x" for f in files}
        now = dt.datetime.now(dt.timezone.utc)
        self.assertEqual(A.gate("done", False, now, {}, files, held, held), "hold")

    def test_gate_waived_thumb_only_plus_profile_is_hold(self):
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc)
        files = [(T.THUMBS[0], A.UNKNOWN_SIZE, 0), ("Media/Profile/p.jpg", 3, A1_T)]
        held = {"Media/Profile/p.jpg": "x"}
        self.assertEqual(A.gate("done", False, now, {}, files, held, held,
                                waived={T.THUMBS[0]}), "hold")


class A1ZeroByteRun(T.RunHarness):
    MEDIA = {"Message/Media/g@g.us/a/e.jpg": (b"", A1_T),
             "Media/Profile/p.jpg": (b"one", A1_T)}

    def test_end_to_end_zero_byte_chat_plus_profile(self):
        last, out = self.run_main()
        self.assertEqual(last, "hold", out)
        self.assertIn("phone media     · no-chat-media", out)


class A1WaivedOnlyRun(T.WaiverCases):
    MEDIA = {"Media/Profile/p.jpg": (b"one", A1_T),
             **{t: (b"thumb" + t[-7:-6].encode(), A1_T) for t in T.THUMBS}}

    def test_end_to_end_profile_plus_waived_thumbs(self):
        self.waive_all()
        last, out = self.run_main()
        self.assertEqual(last, "hold", out)


class A1WaivedOnlyVaultRun(A1WaivedOnlyRun):
    def setUp(self):
        super().setUp()
        os.environ["CALVAIRE_VAULT"] = str(self.root / "vault")

    def test_end_to_end_profile_plus_waived_thumbs(self):
        self.waive_all()
        first = self.run_main()[0]
        again, out = self.run_main(["--vault"])
        self.assertEqual((first, again), ("hold", "hold"), out)


class A1VaultGateWithNoChatRow(T.RunHarness):
    """--vault reads gate.tsv alone: a gate.tsv with no chat row with bytes is hold."""
    MEDIA = {"Message/Media/g@g.us/a/1.jpg": (b"one", A1_T),
             "Media/Profile/p.jpg": (b"face", A1_T)}

    def setUp(self):
        super().setUp()
        os.environ["CALVAIRE_VAULT"] = str(self.root / "vault")
        self.gate_file = self.root / "archive" / "record" / A.GATE_FILE

    def rewrite(self, keep):
        lines = self.gate_file.read_text().splitlines()
        rows = [r for r in lines[2:] if keep(r)]
        self.gate_file.write_text("\n".join([lines[0], f"files\t{len(rows)}", *rows]) + "\n")

    def test_no_chat_row_is_hold(self):
        self.assertTrue(self.run_main()[0].startswith("clear"))
        self.assertTrue(self.run_main(["--vault"])[0].startswith("clear"))
        self.rewrite(lambda r: "/Message/Media/" not in r)
        self.assertEqual(self.run_main(["--vault"])[0], "hold")


# ---------- refute of 21 nov 2026: A2, the Mac floor with iCloud on the same disk ----------

class A2MacFloorSharedDisk(T.RunHarness):
    """The archive and the iCloud folder sit on one Mac disk. Scale: 1 GB = 1000 bytes."""

    def free_model(self, start_gb):
        roots = [self.root / "archive" / "view" / A.DOMAIN,
                 self.root / "icloud" / "calvaire" / "view" / A.DOMAIN]

        def free(p):
            used = sum(f.stat().st_size for r in roots if r.exists()
                       for f in r.rglob("*") if f.is_file())
            return (start_gb * 1000 - used) / 1e9
        return free

    def week(self, start_gb, argv=()):
        free = self.free_model(start_gb)
        # the pages' mirror is left out: its KB-sized pages are GB in this scale
        with mock.patch.object(A, "MIN_FREE_GB", 5e-6), \
                mock.patch.object(A, "SPARE_GB", 2e-6), \
                mock.patch.object(A, "mirror", lambda *a, **k: (0, 0)), \
                mock.patch.object(A, "free_gb", free):
            last, out = self.run_main(argv)
        return last, out, free(self.root) * 1e9 / 1000

    def media_of(self, new_gb, n=40):
        each = int(new_gb * 1000 / n)
        return {f"Message/Media/g@g.us/a/{i}.jpg": (bytes([65 + i % 26]) * each + str(i).encode(),
                                                    A1_T) for i in range(n)}

    def test_a_6gb_week_from_16gb_free_keeps_the_floor(self):
        self.media = self.media_of(6.0)
        last, out, end = self.week(16.1)
        self.assertGreaterEqual(end, A.MIN_FREE_GB, (last, end))

    def test_an_8gb_week_from_16gb_free_keeps_the_floor(self):
        self.media = self.media_of(8.0)
        last, out, end = self.week(16.1)
        self.assertEqual(last, "hold", out)
        self.assertGreaterEqual(end, A.MIN_FREE_GB, (last, end))

    def test_a_second_copy_backlog_keeps_the_floor(self):
        """The archive holds 3 GB the second copy lacks: no new media, so no
        reserve; the copies into iCloud stop at the floor and the run holds."""
        self.media = self.media_of(3.0)
        self.assertTrue(self.week(100)[0].startswith("clear"))
        shutil.rmtree(self.root / "icloud" / "calvaire" / "view")
        (self.root / "archive" / "record" / A.SECOND_HASHES).unlink()
        last, out, end = self.week(10.0)  # 7 GB free with the archive's 3
        self.assertEqual(last, "hold", out)
        self.assertGreaterEqual(end, A.MIN_FREE_GB, (last, end))


# ---------- refute round 2, 21 nov 2026: A2, mirror and the Mac media keep the floor ----------

class A2MirrorFloor(unittest.TestCase):
    """Second-copy copies keep the Mac floor (MIN_FREE_GB)."""

    def setUp(self):
        self.t = Path(tempfile.mkdtemp())
        self.archive = self.t / "archive"
        self.second = self.t / "second"
        (self.archive / "record").mkdir(parents=True)
        self.second.mkdir()
        self.hashes2 = self.archive / "record" / A.SECOND_HASHES

    def tearDown(self):
        shutil.rmtree(self.t, ignore_errors=True)

    def test_mirror_media_copy_keeps_mac_floor(self):
        src = self.archive / "view" / A.DOMAIN / "Message" / "Media" / "c" / "m.jpg"
        src.parent.mkdir(parents=True)
        src.write_bytes(b"x" * 1000)
        with mock.patch.object(A, "free_gb", return_value=3.0):  # under 5, over 2
            copied, failed = A.mirror(self.archive, self.second, self.hashes2, ("view",))
        self.assertFalse((self.second / "view" / A.DOMAIN / "Message" / "Media" / "c" / "m.jpg")
                         .exists(), "mirror copied onto the Mac disk at 3 GB free")
        self.assertEqual((copied, failed), (0, 1))

    def test_mirror_export_zip_keeps_mac_floor(self):
        src = self.archive / "view" / "exports" / "0123456789abcdef.zip"
        src.parent.mkdir(parents=True)
        src.write_bytes(b"z" * 1000)
        with mock.patch.object(A, "free_gb", return_value=3.0):
            A.mirror(self.archive, self.second, self.hashes2, ("view",))
        self.assertFalse((self.second / "view" / "exports" / src.name).exists())

    def test_mirror_copies_over_the_floor(self):
        src = self.archive / "view" / "exports" / "0123456789abcdef.zip"
        src.parent.mkdir(parents=True)
        src.write_bytes(b"z" * 1000)
        with mock.patch.object(A, "free_gb", return_value=A.MIN_FREE_GB + 1):
            self.assertEqual(A.mirror(self.archive, self.second, self.hashes2, ("view",)), (1, 0))
        self.assertEqual((self.second / "view" / "exports" / src.name).read_bytes(), src.read_bytes())

    def test_mac_media_keeps_mac_floor(self):
        src = self.t / "out" / A.DOMAIN
        f = src / "Message" / "Media" / "c" / "m.jpg"
        f.parent.mkdir(parents=True)
        f.write_bytes(b"m" * 1000)
        dst = self.archive / "view" / A.DOMAIN
        with mock.patch.object(A, "free_gb", return_value=3.0):
            self.assertEqual(A.merge_media(src, dst), (0, 0))
        self.assertFalse((dst / "Message" / "Media" / "c" / "m.jpg").exists())
        with mock.patch.object(A, "free_gb", return_value=A.MIN_FREE_GB + 1):
            self.assertEqual(A.merge_media(src, dst), (1, 1000))
        self.assertEqual((dst / "Message" / "Media" / "c" / "m.jpg").read_bytes(), f.read_bytes())


def sha(data):
    return hashlib.sha256(data).hexdigest()


class R9_FolderTwinOldKeys(T.VerifyBase):
    """A case-twin folder held before disk_rel: its hash rows sit under the
    phone's folder names. A stub there (iCloud or File Provider) is proven
    only by its row, so the old row must still hold it, never for good unheld."""

    X = "Message/Media/g@g.us/a/x/1.jpg"
    Y = "Message/Media/g@g.us/a/X/2.jpg"

    def setUp(self):
        super().setUp()
        self.second = self.root / "second"
        self.second.mkdir()
        self.hashes2 = self.root / "second.tsv"
        probe = self.root / "CaseProbe"
        probe.mkdir()
        if not (self.root / "caseprobe").exists():
            self.skipTest("the disk tells letter case apart")

    def verify(self, phone, second=True):
        files = phone.media()
        with contextlib.redirect_stdout(io.StringIO()):
            return A.verify_held(phone, files, self.media_root, self.hashes, self.scratch, {},
                                 (self.second, self.hashes2) if second else None)

    def rows(self, path, rows):
        path.write_text("".join(f"{k}\t{n}\t{h}\n" for k, n, h in rows))

    def key(self, at):
        return f"view/{A.DOMAIN}/{at}"

    def old_week(self, media):
        """The week before: everything held, then the hash lists as the old code wrote them."""
        phone = self.phone(media)
        files = phone.media()
        _, _, _, copied = A.archive_phone_media(phone, files, self.media_root, self.hashes)
        with contextlib.redirect_stdout(io.StringIO()):
            held, held2 = A.verify_held(phone, files, self.media_root, self.hashes, self.scratch,
                                        copied, (self.second, self.hashes2))
        self.assertEqual(set(held2), set(media))
        return phone

    def test_second_copy_stub_held_by_its_old_row(self):
        phone = self.old_week({self.X: (b"one", 1000), self.Y: (b"two", 1000)})
        self.rows(self.hashes2, [(self.key(self.X), 3, sha(b"one")),
                                 (self.key(self.Y), 3, sha(b"two"))])
        A.is_placeholder = lambda p: Path(p).is_relative_to(self.second)
        for week in range(3):
            held, held2 = self.verify(phone)
            self.assertEqual(set(held2), {self.X, self.Y}, f"week {week}")
        disk = self.key("Message/Media/g@g.us/a/x/2.jpg")
        self.assertEqual(A.read_hashes(self.hashes2)[disk], (3, sha(b"two")))

    def test_archive_stub_held_by_its_old_row(self):
        phone = self.old_week({self.X: (b"one", 1000), self.Y: (b"two", 1000)})
        self.rows(self.hashes, [(self.X, 3, sha(b"one")),
                                (self.Y, 3, sha(b"two"))])
        A.is_placeholder = lambda p: Path(p).is_relative_to(self.media_root)
        for week in range(3):
            held, _ = self.verify(phone, second=False)
            self.assertEqual(set(held), {self.X, self.Y}, f"week {week}")
        self.assertEqual(A.read_hashes(self.hashes)["Message/Media/g@g.us/a/x/2.jpg"],
                         (3, sha(b"two")))

    def test_second_copy_side_copy_stub_held_by_its_old_row(self):
        upper = "Message/Media/g@g.us/a/X/1.jpg"
        phone = self.old_week({self.X: (b"lower", 1000), upper: (b"UPPER", 1000)})
        digest = sha(b"UPPER")
        self.rows(self.hashes2, [(self.key(self.X), 5, sha(b"lower")),
                                 (self.key(f"{upper}.calvaire-{digest[:12]}"), 5, digest)])
        A.is_placeholder = lambda p: Path(p).is_relative_to(self.second)
        for week in range(3):
            held, held2 = self.verify(phone)
            self.assertEqual(set(held2), {self.X, upper}, f"week {week}")

    def test_a_doubtful_row_never_holds_a_stub(self):
        good, other = sha(b"two"), sha(b"owt")
        disk = self.key("Message/Media/g@g.us/a/x/2.jpg")
        cases = {
            "old row other bytes": [(self.key(self.Y), 3, other)],
            "old row conflict": [(self.key(self.Y), 3, good), (self.key(self.Y), 3, other)],
            "disk row other bytes": [(disk, 3, other), (self.key(self.Y), 3, good)],
            "disk row conflict": [(disk, 3, good), (disk, 3, other), (self.key(self.Y), 3, good)],
        }
        phone = self.old_week({self.X: (b"one", 1000), self.Y: (b"two", 1000)})
        A.is_placeholder = lambda p: Path(p).is_relative_to(self.second)
        for name, rows in cases.items():
            with self.subTest(name):
                self.rows(self.hashes2, rows)
                held, held2 = self.verify(phone)
                self.assertNotIn(self.Y, held2)


class M3_ThirdFileUnderOneCutKey(unittest.TestCase):
    """A third file under one cut key that collides at the @<time> key too goes
    to a further free key; it is never taken as the message held there."""
    setUp, tearDown, record = T.MergeTests.setUp, T.MergeTests.tearDown, T.MergeTests.record

    def files(self):
        return sorted(m.data for m in self.record()["g@g.us"].values())

    def test_three_weeks_three_files_one_second(self):
        g, t = "g@g.us", 1700000000
        want = [f"Message/Media/g@g.us/a/{i}.jpg" for i in (1, 2, 3)]
        for i, rel in enumerate(want, 1):
            write_export(self.root / f"w{i}", {g: chat("g", msg("K1", t, media=rel))},
                         {rel: f"photo {i}".encode()})
            A.merge_export(self.root / f"w{i}", self.archive)
        self.assertEqual(self.files(), want)
        A.merge_export(self.root / "w3", self.archive)  # the same week again adds nothing
        self.assertEqual(self.files(), want)

    def test_a_third_file_at_a_held_second(self):
        a, b, c = (f"Message/Media/g@g.us/a/{i}.jpg" for i in (1, 2, 3))
        old = {}
        A.merge_chats(old, {"g@g.us": chat("g", msg("K1", 1700000000, media=a))})
        A.merge_chats(old, {"g@g.us": chat("g", msg("K1", 1700000100, media=b))})
        A.merge_chats(old, {"g@g.us": chat("g", msg("K1", 1700000100, media=c))})
        self.assertEqual(sorted(m.data for m in old["g@g.us"].values()), [a, b, c])
        A.merge_chats(old, {"g@g.us": chat("g", msg("K1", 1700000100, media=c))})
        self.assertEqual(len(old["g@g.us"]), 3)


def cap(m, caption):
    m.caption = caption
    return m


class M4_EqualTimeUpgradeKeepsBothCaptions(unittest.TestCase):
    """A held message with no file and a new file under one key at one time:
    one message only when the captions are the same (None and "" equal).
    Else two messages, each with its own. A held text and a media message
    with the same words are one (the kind is not compared)."""
    P = "Message/Media/g@g.us/a/2.jpg"

    def merged(self, held, new, at_key=False):
        old = {}
        if at_key:  # the held one sits at the @<time> key under a first photo
            A.merge_chats(old, {"g@g.us": chat("g", msg("K1", 1699999000,
                                                         media="Message/Media/g@g.us/a/1.jpg"))})
        A.merge_chats(old, {"g@g.us": chat("g", held)})
        A.merge_chats(old, {"g@g.us": chat("g", new)})
        n = len(old["g@g.us"])
        A.merge_chats(old, {"g@g.us": chat("g", new)})  # the same week again adds nothing
        self.assertEqual(len(old["g@g.us"]), n)
        return sorted(((m.data, m.caption) for m in old["g@g.us"].values()
                       if m.data != "Message/Media/g@g.us/a/1.jpg"), key=str)

    def test_other_captions_at_the_same_second_are_two_messages(self):
        t = 1700000000
        for at_key in (False, True):
            with self.subTest(at_key=at_key):
                self.assertEqual(self.merged(cap(msg("K1", t, missing=True), "cake"),
                                             cap(msg("K1", t, media=self.P), "pie"), at_key),
                                 [(self.P, "pie"), (A.MISSING, "cake")])

    def test_a_held_text_and_a_photo_with_another_caption_are_two_messages(self):
        t = 1700000000
        self.assertEqual(self.merged(msg("K1", t, "hello"),
                                     cap(msg("K1", t, media=self.P), "look")),
                         [(self.P, "look"), ("hello", None)])

    def test_a_held_caption_and_a_photo_with_none_are_two_messages(self):
        t = 1700000000
        self.assertEqual(self.merged(cap(msg("K1", t, missing=True), "cake"),
                                     msg("K1", t, media=self.P)),
                         [(self.P, None), (A.MISSING, "cake")])

    def test_the_same_caption_is_one_message(self):
        t = 1700000000
        for held, new, want in (
                (cap(msg("K1", t, missing=True), "cake"), cap(msg("K1", t, media=self.P), "cake"),
                 [(self.P, "cake")]),
                (msg("K1", t, missing=True), msg("K1", t, media=self.P), [(self.P, None)]),
                (cap(msg("K1", t, missing=True), ""), msg("K1", t, media=self.P), [(self.P, "")])):
            with self.subTest(held=held.caption, caption=new.caption):
                self.assertEqual(self.merged(held, new), want)

    def test_a_new_caption_is_two_messages(self):
        t = 1700000000
        self.assertEqual(self.merged(msg("K1", t, missing=True),
                                     cap(msg("K1", t, media=self.P), "cake")),
                         [(self.P, "cake"), (A.MISSING, None)])

    def test_a_held_text_and_a_photo_with_the_same_words_are_one_message(self):
        """The kind is not compared: the held text takes the file fields, its
        words stay as the caption."""
        t = 1700000000
        self.assertEqual(self.merged(msg("K1", t, "menu.pdf"),
                                     cap(msg("K1", t, media=self.P), "menu.pdf")),
                         [(self.P, "menu.pdf")])


class M5_NoFileNewMessageAtTheSameSecond(unittest.TestCase):
    """A new message with no file under one cut key, at the same second: other
    words are another message. The same words stay one, on a media pair and
    on a text and a media pair alike (the kind is not compared)."""
    merged = M4_EqualTimeUpgradeKeepsBothCaptions.merged
    P, t = "Message/Media/g@g.us/a/2.jpg", 1700000000

    def test_a_new_caption_with_no_file_is_another_message(self):
        t, P, M = self.t, self.P, A.MISSING
        for held, new, want in (
                (cap(msg("K1", t, missing=True), "cake"), cap(msg("K1", t, missing=True), "pie"),
                 [(M, "cake"), (M, "pie")]),
                (cap(msg("K1", t, media=P), "cake"), cap(msg("K1", t, missing=True), "pie"),
                 [(P, "cake"), (M, "pie")]),
                (msg("K1", t, missing=True), cap(msg("K1", t, missing=True), "pie"),
                 [(M, None), (M, "pie")]),
                (msg("K1", t, "hello"), cap(msg("K1", t, missing=True), "look"),
                 [(M, "look"), ("hello", None)])):
            with self.subTest(held=(held.data, held.caption), new=new.caption):
                self.assertEqual(self.merged(held, new), sorted(want, key=str))

    def test_a_text_and_a_media_at_the_same_second_are_two_messages(self):
        t, P, M = self.t, self.P, A.MISSING
        for held, new, want in (
                (msg("K1", t, media=P), msg("K1", t, "ok"), [(P, None), ("ok", None)]),
                (msg("K1", t, missing=True), msg("K1", t, "ok"), [(M, None), ("ok", None)]),
                (msg("K1", t, "hello"), msg("K1", t, missing=True),
                 [(M, None), ("hello", None)])):
            with self.subTest(held=held.data, new=new.data):
                self.assertEqual(self.merged(held, new), sorted(want, key=str))

    def test_the_week_after_a_clear_stays_one_message(self):
        t, P = self.t, self.P
        for held, new, want in (
                (cap(msg("K1", t, media=P), "cake"), cap(msg("K1", t, missing=True), "cake"),
                 [(P, "cake")]),
                (msg("K1", t, media=P), msg("K1", t, missing=True), [(P, None)]),
                (msg("K1", t, media=P), msg("K1", t), [(P, None)])):
            with self.subTest(held=(held.data, held.caption), new=(new.data, new.caption)):
                self.assertEqual(self.merged(held, new), want)

    def test_a_document_name_as_text_is_one_message(self):
        """The real-size regression: a linked document held as media with
        caption C comes back from the next export as plain text C. One
        message; the held file stays."""
        t, P = self.t, self.P
        self.assertEqual(self.merged(cap(msg("K1", t, media=P), "menu.pdf"),
                                     msg("K1", t, "menu.pdf")),
                         [(P, "menu.pdf")])

    def test_a_text_and_its_edit_are_two_messages(self):
        """The trade-off on record: a text and its edit are two messages. A
        duplicate, never a loss."""
        t = self.t
        self.assertEqual(self.merged(msg("K1", t, "hello"), msg("K1", t, "hello, edited")),
                         [("hello", None), ("hello, edited", None)])


class IdWeeks(unittest.TestCase):
    """Refute of 21 nov 2026, lens merge-identity: export weeks merged in turn."""
    G, T = "g@g.us", 1700000000
    P1, P2 = "Message/Media/g@g.us/a/1.jpg", "Message/Media/g@g.us/a/2.jpg"
    FILES = {P1: b"one", P2: b"two"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.archive = self.root / "archive"
        self.archive.mkdir()
        self.week = 0

    def tearDown(self):
        self.tmp.cleanup()

    def merge(self, *rows):
        """One export week; rows are (Z_PK, message) in the exporter's order."""
        from Whatsapp_Chat_Exporter.data_model import ChatStore
        self.week += 1
        c = ChatStore("ios", "g")
        c.media_base = A.DOMAIN + "/"
        for pk, m in rows:
            c.add_message(str(pk), m)
        out = self.root / f"w{self.week}"
        write_export(out, {self.G: c},
                     {k: v for k, v in self.FILES.items()
                      if any(m.data == k for _, m in rows)})
        return A.merge_export(out, self.archive)

    def again(self):
        """The last week merged again adds nothing and upgrades nothing."""
        row = A.merge_export(self.root / f"w{self.week}", self.archive)
        self.assertEqual((row["added"], row["upgraded"]), (0, 0))

    def held(self):
        return A.load_record(self.archive / "record" / "chats.json")[self.G]

    @staticmethod
    def who(m, sender):
        m.sender = sender
        return m


class I1_SameIdNewWordsAreKept(IdWeeks):
    """The same full id with words the held message has in neither field is
    another entry: ZTEXT and ZTITLE are two fields of one row, and the exporter
    shows one of them per week. A duplicate, never a loss (D-17)."""

    def test_same_id_media_then_plain_text_keeps_the_text(self):
        self.merge((7, T.sid(T.cap(msg("K1", self.T, missing=True), "Page title"), "S-A")))
        row = self.merge((7, T.sid(msg("K1", self.T, "see https://example.org"), "S-A")))
        self.assertEqual(row["added"], 1)
        self.assertEqual({A.words(m) for m in self.held().values()},
                         {"Page title", "see https://example.org"})
        self.again()

    def test_same_id_plain_text_then_file_with_caption_keeps_the_caption(self):
        self.merge((7, T.sid(msg("K1", self.T, "report.pdf"), "S-A")))
        self.merge((7, T.sid(T.cap(msg("K1", self.T, media=self.P1), "signed copy"), "S-A")))
        got = {(m.data, m.caption) for m in self.held().values()}
        self.assertEqual(got, {("report.pdf", None), (self.P1, "signed copy")})
        self.again()

    def test_the_week_after_flips_back_adds_nothing(self):
        a = lambda: T.sid(T.cap(msg("K1", self.T, missing=True), "Page title"), "S-A")
        b = lambda: T.sid(msg("K1", self.T, "see https://example.org"), "S-A")
        self.merge((7, a()))
        self.merge((7, b()))
        self.assertEqual(self.merge((7, a()))["added"], 0)
        self.assertEqual(self.merge((7, b()))["added"], 0)
        self.assertEqual(len(self.held()), 2)

    def test_a_deleted_message_stays_as_held(self):
        self.merge((7, T.sid(msg("K1", self.T, "hello"), "S-A")))
        gone = T.sid(msg("K1", self.T, "Message deleted"), "S-A")
        gone.meta = True
        self.assertEqual(self.merge((7, gone))["added"], 0)
        self.assertEqual([m.data for m in self.held().values()], ["hello"])

    def test_words_the_held_one_has_in_either_field_are_one(self):
        self.merge((7, T.sid(T.cap(msg("K1", self.T, media=self.P1), "menu.pdf"), "S-A")))
        self.assertEqual(self.merge((7, T.sid(msg("K1", self.T, "menu.pdf"), "S-A")))["added"], 0)

    def test_a_caption_with_the_first_file_is_still_an_upgrade(self):
        self.merge((7, T.sid(msg("K1", self.T, missing=True), "S-A")))
        row = self.merge((7, T.sid(T.cap(msg("K1", self.T, media=self.P1), "cake"), "S-A")))
        self.assertEqual((row["added"], row["upgraded"]), (0, 1))
        self.assertEqual([(m.data, m.caption) for m in self.held().values()],
                         [(self.P1, "cake")])


class I2_AnIdIsTakenOnlyFromItsOwnSender(IdWeeks):
    """Every message held before the full-id change has no full id, so the fallback rule
    decides its first meeting with one. It compares the sender, and an id is
    taken only when one message of the export matches the held one."""

    def test_held_without_id_never_takes_another_senders_id(self):
        self.merge((7, self.who(msg("K1", self.T, missing=True), "peter")))
        mj = T.sid(self.who(msg("K1", self.T, missing=True), "mj"), "S-MJ")
        peter = T.sid(self.who(msg("K1", self.T, missing=True), "peter"), "S-PETER")
        self.merge((8, mj), (7, peter))
        got = {(m.sender, getattr(m, "stanza", None)) for m in self.held().values()}
        self.assertIn(("mj", "S-MJ"), got)
        self.assertNotIn(("peter", "S-MJ"), got)
        self.again()

    def test_then_anus_file_is_linked(self):
        self.merge((7, self.who(msg("K1", self.T, media=self.P1), "peter")))
        mj = lambda **k: T.sid(self.who(msg("K1", self.T, **k), "mj"), "S-MJ")
        peter = T.sid(self.who(msg("K1", self.T, media=self.P1), "peter"), "S-PETER")
        self.merge((8, mj(missing=True)), (7, peter))
        self.merge((8, mj(media=self.P2)), (7, peter))
        self.assertIn(self.P2, [m.data for m in self.held().values()])

    def test_two_that_match_take_no_id(self):
        """Two messages of the export match the held one: the id is not taken,
        each new one is added (a duplicate), and the next week adds nothing."""
        self.merge((7, self.who(msg("K1", self.T, missing=True), "peter")))
        rows = [(8, T.sid(self.who(msg("K1", self.T, missing=True), "peter"), "S-1")),
                (7, T.sid(self.who(msg("K1", self.T, missing=True), "peter"), "S-2"))]
        self.assertEqual(self.merge(*rows)["added"], 2)
        ids = sorted(str(getattr(m, "stanza", None)) for m in self.held().values())
        self.assertEqual(ids, ["None", "S-1", "S-2"])
        self.again()

    def test_a_taken_id_does_not_join_two_files(self):
        """An id taken by the fallback rule is no proof: a later file that
        disagrees with the held one is another message."""
        self.merge((7, self.who(msg("K1", self.T, media=self.P1), "peter")))
        self.merge((7, T.sid(self.who(msg("K1", self.T, missing=True), "peter"), "S-B")))
        self.assertEqual([getattr(m, "stanza", None) for m in self.held().values()], ["S-B"])
        self.merge((7, T.sid(self.who(msg("K1", self.T, media=self.P2), "peter"), "S-B")))
        self.assertEqual(sorted(m.data for m in self.held().values()), [self.P1, self.P2])
        self.again()


if __name__ == "__main__":
    unittest.main()
