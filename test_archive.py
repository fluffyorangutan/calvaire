"""calvaire · tests for the add-only merge. Synthetic chats only; no real backup is read.

Run: .venv/bin/python -m unittest test_archive -v
"""

import datetime as dt
import json
import os
import plistlib
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import archive as A
from Whatsapp_Chat_Exporter.data_model import ChatStore, Message


def msg(key, ts, text=None, media=None, missing=False):
    m = Message(from_me=False, timestamp=ts, time="12:00", key_id=key,
                received_timestamp=None, read_timestamp=None)
    if missing:
        m.media, m.data, m.mime, m.meta = True, A.MISSING, "media", True
    elif media:
        m.media, m.data, m.mime = True, media, "image/jpeg"
    else:
        m.data = text
    return m


def cap(m, caption):
    m.caption = caption
    return m


def sid(m, stanza):
    """Give a message WhatsApp's full id, as add_stanzas does."""
    m.stanza = stanza
    return m


def chat(name, *messages):
    c = ChatStore("ios", name)
    c.media_base = A.DOMAIN + "/"
    for m in messages:
        c.add_message(str(m.key_id), m)
    return c


def write_export(folder, chats, media_files):
    folder.mkdir(parents=True)
    with open(folder / "result.json", "w") as f:
        json.dump({jid: c.to_json() for jid, c in chats.items()}, f)
    for rel, content in media_files.items():
        p = folder / A.DOMAIN / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)


class MergeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.archive = self.root / "archive"
        self.archive.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def record(self):
        return A.load_record(self.archive / "record" / "chats.json")

    def first_week(self):
        write_export(self.root / "w1", {
            "a@s.whatsapp.net": chat("may",
                                     msg(1, 1700000000, "hi"),
                                     msg(2, 1700000100, media="Message/Media/a/1.jpg")),
            "b@s.whatsapp.net": chat("peter", msg(10, 1700000200, "yo")),
        }, {"Message/Media/a/1.jpg": b"photo-one"})
        return A.merge_export(self.root / "w1", self.archive)

    def test_first_run_builds_record_and_view(self):
        row = self.first_week()
        self.assertEqual(row["chats"], 2)
        self.assertEqual(row["messages_after"], 3)
        self.assertEqual(row["media_added"], 1)
        self.assertTrue(any(self.archive.glob("view/*.html")))
        self.assertTrue((self.archive / "view" / A.DOMAIN / "Message/Media/a/1.jpg").is_file())

    def test_phone_loses_media_and_chats_archive_keeps_them(self):
        self.first_week()
        # week 2: media deleted on the phone, chat b deleted, one new message
        write_export(self.root / "w2", {
            "a@s.whatsapp.net": chat("may",
                                     msg(1, 1700000000, "hi"),
                                     msg(2, 1700000100, missing=True),
                                     msg(3, 1700000300, "new")),
        }, {"Message/Media/a/1.jpg": b"CHANGED"})
        row = A.merge_export(self.root / "w2", self.archive)
        self.assertEqual(row["messages_before"], 3)
        self.assertEqual(row["messages_after"], 4)
        rec = self.record()
        self.assertIn("b@s.whatsapp.net", rec)
        self.assertEqual(rec["a@s.whatsapp.net"].get_message("0:2").data, "Message/Media/a/1.jpg")
        media = self.archive / "view" / A.DOMAIN / "Message/Media/a/1.jpg"
        self.assertEqual(media.read_bytes(), b"photo-one")  # never overwritten
        self.assertTrue((self.archive / "record" / "chats.prev.json").is_file())

    def test_missing_media_upgrades_when_found(self):
        write_export(self.root / "w1", {
            "a@s.whatsapp.net": chat("may", msg(5, 1700000000, missing=True)),
        }, {})
        A.merge_export(self.root / "w1", self.archive)
        write_export(self.root / "w2", {
            "a@s.whatsapp.net": chat("may", msg(5, 1700000000, media="Message/Media/a/5.jpg")),
        }, {"Message/Media/a/5.jpg": b"late"})
        row = A.merge_export(self.root / "w2", self.archive)
        self.assertEqual(row["upgraded"], 1)
        self.assertEqual(self.record()["a@s.whatsapp.net"].get_message("0:5").data,
                         "Message/Media/a/5.jpg")

    def test_messages_sorted_by_time(self):
        self.first_week()
        write_export(self.root / "w2", {
            "a@s.whatsapp.net": chat("may", msg(0, 1600000000, "older")),
        }, {})
        A.merge_export(self.root / "w2", self.archive)
        first = next(iter(self.record()["a@s.whatsapp.net"].values()))
        self.assertEqual(first.data, "older")

    def test_broken_record_stops_and_is_untouched(self):
        self.first_week()
        rec = self.archive / "record" / "chats.json"
        rec.write_text("{broken")
        write_export(self.root / "w2", {"c@s.whatsapp.net": chat("c", msg(1, 1, "x"))}, {})
        with self.assertRaises(A.Stop) as cm:
            A.merge_export(self.root / "w2", self.archive)
        self.assertEqual(cm.exception.status, "record-unreadable")
        self.assertEqual(rec.read_text(), "{broken")

    def test_record_gone_but_prev_left_stops(self):
        self.first_week()
        A.merge_export(self.root / "w1", self.archive)  # makes chats.prev.json
        (self.archive / "record" / "chats.json").unlink()
        with self.assertRaises(A.Stop) as cm:
            A.merge_export(self.root / "w1", self.archive)
        self.assertEqual(cm.exception.status, "record-missing")

    def test_check_no_loss(self):
        with self.assertRaises(A.Stop):
            A.check_no_loss({"a": 3}, {"a": 2})

    def test_renumbered_phone_keeps_every_message(self):
        # week 1: rows 1 and 2 on the old phone
        w1 = chat("may", msg("AAA", 1700000000, "old one"), msg("BBB", 1700000100, "old two"))
        w1._messages = {"1": w1.get_message("AAA"), "2": w1.get_message("BBB")}
        write_export(self.root / "w1", {"a@s.whatsapp.net": w1}, {})
        A.merge_export(self.root / "w1", self.archive)
        # new phone: old messages renumbered, a new message takes row 2
        w2 = chat("may", msg("AAA", 1700000000, "old one"), msg("BBB", 1700000100, "old two"),
                  msg("CCC", 1700000900, "new"))
        w2._messages = {"7": w2.get_message("AAA"), "8": w2.get_message("BBB"),
                        "2": w2.get_message("CCC")}
        write_export(self.root / "w2", {"a@s.whatsapp.net": w2}, {})
        row = A.merge_export(self.root / "w2", self.archive)
        self.assertEqual(row["messages_after"], 3)
        texts = sorted(m.data for m in self.record()["a@s.whatsapp.net"].values())
        self.assertEqual(texts, ["new", "old one", "old two"])

    def two_weeks(self, first, second, media=None):
        """Week 1 holds `first`, week 2 brings `second`, both under one cut key."""
        g = "g@g.us"
        files = media or {}
        write_export(self.root / "w1", {g: chat("g", first)},
                     {k: v for k, v in files.items() if k.endswith("1.jpg")})
        A.merge_export(self.root / "w1", self.archive)
        write_export(self.root / "w2", {g: chat("g", second)},
                     {k: v for k, v in files.items() if k.endswith("2.jpg")})
        row = A.merge_export(self.root / "w2", self.archive)
        return row, sorted((m.timestamp, m.data) for m in self.record()[g].values())

    def test_a_cut_key_never_drops_a_media_message(self):
        files = {"Message/Media/g@g.us/a/1.jpg": b"one", "Message/Media/g@g.us/a/2.jpg": b"two"}
        # (a) two photos, one cut key, other times: both kept
        row, msgs = self.two_weeks(msg("K1", 1700000000, media="Message/Media/g@g.us/a/1.jpg"),
                                   msg("K1", 1800000000, media="Message/Media/g@g.us/a/2.jpg"),
                                   files)
        self.assertEqual(row["messages_after"], 2)
        self.assertEqual([d for _, d in msgs],
                         ["Message/Media/g@g.us/a/1.jpg", "Message/Media/g@g.us/a/2.jpg"])
        # the same export again adds nothing
        A.merge_export(self.root / "w2", self.archive)
        self.assertEqual(len(self.record()["g@g.us"]), 2)

    def test_a_cut_key_never_puts_a_photo_on_a_text(self):
        files = {"Message/Media/g@g.us/a/2.jpg": b"two"}
        row, msgs = self.two_weeks(msg("K1", 1700000000, "hello"),
                                   msg("K1", 1800000000, media="Message/Media/g@g.us/a/2.jpg"),
                                   files)
        self.assertEqual(msgs, [(1700000000, "hello"),
                                (1800000000, "Message/Media/g@g.us/a/2.jpg")])

    def test_a_cut_key_never_drops_a_text_under_a_photo(self):
        files = {"Message/Media/g@g.us/a/1.jpg": b"one"}
        row, msgs = self.two_weeks(msg("K1", 1700000000, media="Message/Media/g@g.us/a/1.jpg"),
                                   msg("K1", 1800000000, "hello"), files)
        self.assertEqual(msgs, [(1700000000, "Message/Media/g@g.us/a/1.jpg"),
                                (1800000000, "hello")])

    def test_one_text_a_little_shifted_is_two_messages(self):
        """The same time is part of one message: 0.4 s apart is two (D-17)."""
        row, msgs = self.two_weeks(msg("K1", 1700000000, "hi"), msg("K1", 1700000000.4, "hi"))
        self.assertEqual(msgs, [(1700000000, "hi"), (1700000000.4, "hi")])

    def test_a_missing_file_with_a_shifted_time_is_kept_twice(self):
        """A missing file and a file at another time are two messages: the
        file is kept on its own message, the missing one stays (D-17)."""
        files = {"Message/Media/g@g.us/a/2.jpg": b"two"}
        row, msgs = self.two_weeks(msg("K1", 1700000000, missing=True),
                                   msg("K1", 1700000000.5, media="Message/Media/g@g.us/a/2.jpg"),
                                   files)
        self.assertEqual(row["upgraded"], 0)
        self.assertEqual(msgs, [(1700000000, A.MISSING),
                                (1700000000.5, "Message/Media/g@g.us/a/2.jpg")])

    def fresh(self):
        """A new root and archive inside this test's temp folder."""
        self.root = Path(tempfile.mkdtemp(dir=self.tmp.name))
        self.archive = self.root / "archive"
        self.archive.mkdir()

    def cut_key_media(self, first, second):
        """Week 1 `first`, week 2 `second`, then week 2 again: two messages."""
        files = {"Message/Media/g@g.us/a/1.jpg": b"one", "Message/Media/g@g.us/a/2.jpg": b"two"}
        row, msgs = self.two_weeks(first, second, files)
        self.assertEqual(row["messages_after"], 2, msgs)
        A.merge_export(self.root / "w2", self.archive)  # the same export again adds nothing
        self.assertEqual(len(self.record()["g@g.us"]), 2)
        return msgs

    def test_a_cut_key_never_drops_media_when_one_side_has_no_file(self):
        photo1 = "Message/Media/g@g.us/a/1.jpg"
        photo2 = "Message/Media/g@g.us/a/2.jpg"
        for at in (1800000000, 1700086400):  # years apart, a day apart
            with self.subTest(at=at, case="held file, new has none"):
                self.fresh()
                msgs = self.cut_key_media(msg("K1", 1700000000, media=photo1),
                                          msg("K1", at, missing=True))
                self.assertEqual(msgs, [(1700000000, photo1), (at, A.MISSING)])
            with self.subTest(at=at, case="held none, new has a file"):
                self.fresh()
                msgs = self.cut_key_media(msg("K1", 1700000000, missing=True),
                                          msg("K1", at, media=photo2))
                # the later photo stays on its own message, at its own time
                self.assertEqual(msgs, [(1700000000, A.MISSING), (at, photo2)])
            with self.subTest(at=at, case="both missing"):
                self.fresh()
                msgs = self.cut_key_media(msg("K1", 1700000000, missing=True),
                                          msg("K1", at, missing=True))
                self.assertEqual([t for t, _ in msgs], [1700000000, at])

    def test_a_cut_key_one_second_apart_never_drops_media(self):
        """Two photos of one burst, 1 s apart, share the cut key: the held one
        has its file, the new one has none yet (or both have none). Two messages."""
        photo1 = "Message/Media/g@g.us/a/1.jpg"
        photo2 = "Message/Media/g@g.us/a/2.jpg"
        at = 1700000001
        with self.subTest(case="held file, new has none"):
            self.fresh()
            msgs = self.cut_key_media(msg("K1", 1700000000, media=photo1),
                                      msg("K1", at, missing=True))
            self.assertEqual(msgs, [(1700000000, photo1), (at, A.MISSING)])
        with self.subTest(case="both missing"):
            self.fresh()
            msgs = self.cut_key_media(msg("K1", 1700000000, missing=True),
                                      msg("K1", at, missing=True))
            self.assertEqual([t for t, _ in msgs], [1700000000, at])
        with self.subTest(case="held file, new another file"):
            self.fresh()
            msgs = self.cut_key_media(msg("K1", 1700000000, media=photo1),
                                      msg("K1", at, media=photo2))
            self.assertEqual(msgs, [(1700000000, photo1), (at, photo2)])
        with self.subTest(case="a text and a photo"):
            self.fresh()
            msgs = self.cut_key_media(msg("K1", 1700000000, "hello"),
                                      msg("K1", at, media=photo2))
            self.assertEqual(msgs, [(1700000000, "hello"), (at, photo2)])

    def captions(self):
        return sorted(((m.timestamp, m.data, m.caption)
                       for m in self.record()["g@g.us"].values()), key=str)

    def test_the_same_file_one_second_apart_is_two_messages(self):
        """The same file at another time: two messages, both on the file (D-17)."""
        photo1 = "Message/Media/g@g.us/a/1.jpg"
        msgs = self.cut_key_media(msg("K1", 1700000000, media=photo1),
                                  msg("K1", 1700000001, media=photo1))
        self.assertEqual(msgs, [(1700000000, photo1), (1700000001, photo1)])

    def test_a_rerun_of_the_same_export_adds_nothing(self):
        """Every kind of message, cut-key pairs too: the same export twice adds 0."""
        g, t = "g@g.us", 1700000000
        p1, p2 = "Message/Media/g@g.us/a/1.jpg", "Message/Media/g@g.us/a/2.jpg"
        write_export(self.root / "w1", {g: chat("g", msg("K1", t, "hi"),
                                                cap(msg("K2", t, media=p1), "cake"),
                                                cap(msg("K3", t, missing=True), "pie"),
                                                msg("K4", t))},
                     {p1: b"one"})
        A.merge_export(self.root / "w1", self.archive)
        write_export(self.root / "w2", {g: chat("g", msg("K1", t, media=p2),
                                                cap(msg("K2", t, missing=True), "cake"),
                                                msg("K3", t + 1, "pie"),
                                                msg("K4", t, "late text"))},
                     {p2: b"two"})
        first = A.merge_export(self.root / "w2", self.archive)
        self.assertEqual(first["added"], 3)  # K2 is the same message, its file kept
        for week in ("w1", "w2", "w1", "w2"):
            row = A.merge_export(self.root / week, self.archive)
            self.assertEqual(row["added"], 0, week)
            self.assertEqual(row["upgraded"], 0, week)
            self.assertEqual(row["messages_after"], 7, week)

    def test_held_file_and_new_missing_stay_one_and_keep_the_file(self):
        """The week after a clear: the phone dropped the photo. One message, the
        held file and caption kept (D-03)."""
        photo1 = "Message/Media/g@g.us/a/1.jpg"
        for caption in (None, "cake"):
            with self.subTest(caption=caption):
                self.fresh()
                row, msgs = self.two_weeks(cap(msg("K1", 1700000000, media=photo1), caption),
                                           cap(msg("K1", 1700000000, missing=True), caption),
                                           {photo1: b"one"})
                self.assertEqual(row["added"], 0)
                self.assertEqual(self.captions(), [(1700000000, photo1, caption)])
                self.assertEqual((self.archive / "view" / A.DOMAIN / photo1).read_bytes(),
                                 b"one")

    def test_held_missing_and_new_file_with_the_same_caption_is_one_upgrade(self):
        photo2 = "Message/Media/g@g.us/a/2.jpg"
        for caption in (None, "", "cake"):
            with self.subTest(caption=caption):
                self.fresh()
                row, msgs = self.two_weeks(cap(msg("K1", 1700000000, missing=True), caption),
                                           cap(msg("K1", 1700000000, media=photo2),
                                               None if caption == "" else caption),
                                           {photo2: b"two"})
                self.assertEqual((row["added"], row["upgraded"]), (0, 1))
                self.assertEqual(msgs, [(1700000000, photo2)])
                self.assertEqual(self.captions()[0][2] or None, caption or None)

    def test_a_time_one_second_apart_is_two_messages(self):
        photo2 = "Message/Media/g@g.us/a/2.jpg"
        for held, new in ((msg("K1", 1700000000, missing=True),
                           msg("K1", 1700000001, media=photo2)),
                          (msg("K1", 1700000000, "hi"), msg("K1", 1700000001, "hi"))):
            with self.subTest(held=held.data):
                self.fresh()
                msgs = self.cut_key_media(held, new)
                self.assertEqual([t for t, _ in msgs], [1700000000, 1700000001])

    def test_a_caption_change_is_two_messages(self):
        """Other words at the same time: two, each with its own caption. A held
        missing with no caption and a new file with one is two as well."""
        photo1 = "Message/Media/g@g.us/a/1.jpg"
        photo2 = "Message/Media/g@g.us/a/2.jpg"
        t = 1700000000
        for held, new, want in (
                (cap(msg("K1", t, media=photo1), "cake"), cap(msg("K1", t, missing=True), "pie"),
                 [(t, photo1, "cake"), (t, A.MISSING, "pie")]),
                (cap(msg("K1", t, missing=True), "cake"), cap(msg("K1", t, media=photo2), "pie"),
                 [(t, photo2, "pie"), (t, A.MISSING, "cake")]),
                (msg("K1", t, missing=True), cap(msg("K1", t, media=photo2), "cake"),
                 [(t, photo2, "cake"), (t, A.MISSING, None)]),
                (msg("K1", t, "hello"), msg("K1", t, "hello, edited"),
                 [(t, "hello", None), (t, "hello, edited", None)])):
            with self.subTest(held=(held.data, held.caption), new=(new.data, new.caption)):
                self.fresh()
                self.cut_key_media(held, new)
                self.assertEqual(self.captions(), sorted(want, key=str))

    def test_a_text_against_a_media_with_other_words_is_two_messages(self):
        """Other kinds at the same time with other words: two messages."""
        t = 1700000000
        for held, new in (
                (msg("K1", t, "ok"), msg("K1", t, missing=True)),
                (msg("K1", t, missing=True), msg("K1", t, "ok")),
                (msg("K1", t, "ok"), cap(msg("K1", t, missing=True), "menu.pdf"))):
            with self.subTest(held=held.data, new=new.data):
                self.fresh()
                msgs = self.cut_key_media(held, new)
                self.assertEqual(sorted(d for _, d in msgs), sorted([held.data, new.data]))

    def test_a_text_against_a_media_with_the_same_words_is_one_message(self):
        """The kind is not compared: a linked document held as media with
        caption C comes back as plain text C (a real run gave 107 duplicates
        when the kind was compared). The file stays, or is taken as an upgrade."""
        files = {"Message/Media/g@g.us/a/1.jpg": b"one", "Message/Media/g@g.us/a/2.jpg": b"two"}
        photo1 = "Message/Media/g@g.us/a/1.jpg"
        photo2 = "Message/Media/g@g.us/a/2.jpg"
        t = 1700000000
        for held, new, want in (
                (msg("K1", t, "menu.pdf"), cap(msg("K1", t, media=photo2), "menu.pdf"),
                 [(t, photo2, "menu.pdf")]),
                (cap(msg("K1", t, media=photo1), "menu.pdf"), msg("K1", t, "menu.pdf"),
                 [(t, photo1, "menu.pdf")])):
            with self.subTest(held=held.data, new=new.data):
                self.fresh()
                row, msgs = self.two_weeks(held, new, files)
                self.assertEqual(row["messages_after"], 1)
                self.assertEqual(self.captions(), want)
                self.assertEqual(A.merge_export(self.root / "w2", self.archive)["added"], 0)

    def test_two_different_files_with_the_same_caption_are_two_messages(self):
        photo1 = "Message/Media/g@g.us/a/1.jpg"
        photo2 = "Message/Media/g@g.us/a/2.jpg"
        msgs = self.cut_key_media(cap(msg("K1", 1700000000, media=photo1), "cake"),
                                  cap(msg("K1", 1700000000, media=photo2), "cake"))
        self.assertEqual(msgs, [(1700000000, photo1), (1700000000, photo2)])

    def test_three_messages_under_one_cut_key_at_one_second_are_all_kept(self):
        """A text, a photo and a missing photo with a caption, one per week, all
        under one cut key at one second: three messages, and every week again
        adds nothing."""
        g, t = "g@g.us", 1700000000
        photo1 = "Message/Media/g@g.us/a/1.jpg"
        weeks = [(msg("K1", t, "hi"), {}),
                 (msg("K1", t, media=photo1), {photo1: b"one"}),
                 (cap(msg("K1", t, missing=True), "pie"), {})]
        for i, (m, files) in enumerate(weeks, 1):
            write_export(self.root / f"w{i}", {g: chat("g", m)}, files)
            A.merge_export(self.root / f"w{i}", self.archive)
        want = sorted([(t, "hi", None), (t, photo1, None), (t, A.MISSING, "pie")], key=str)
        self.assertEqual(self.captions(), want)
        for i in (1, 2, 3, 2, 1):
            self.assertEqual(A.merge_export(self.root / f"w{i}", self.archive)["added"], 0)
        self.assertEqual(self.captions(), want)

    def test_two_files_at_the_same_time_under_one_cut_key_are_two_messages(self):
        """Two photos sent in the same second share the cut key: the new one is
        kept. Two different files are never one message, at any time gap."""
        photo1 = "Message/Media/g@g.us/a/1.jpg"
        photo2 = "Message/Media/g@g.us/a/2.jpg"
        msgs = self.cut_key_media(msg("K1", 1700000000, media=photo1),
                                  msg("K1", 1700000000, media=photo2))
        self.assertEqual(msgs, [(1700000000, photo1), (1700000000, photo2)])

    def test_the_rule_table(self):
        """key_collides as one table: False is the same message."""
        f1, f2, t = "Message/Media/g@g.us/a/1.jpg", "Message/Media/g@g.us/a/2.jpg", 1700000000

        def no_time(m):
            m.timestamp = None
            return m

        def deleted(m):
            m.meta = True
            return m

        def by(m, sender=None, me=False):
            m.sender, m.from_me = sender, me
            return m
        for held, new, two in (
                (by(msg("K", t, "a"), "mj"), by(sid(msg("K", t, "a"), "S1"), "peter"), True),
                (by(msg("K", t, "a")), by(sid(msg("K", t, "a"), "S1"), me=True), True),
                (by(msg("K", t, "a"), "mj"), by(sid(msg("K", t, "a"), "S1"), "mj"), False),
                (by(msg("K", t, "a"), "May"), by(msg("K", t, "a"), "98765@lid"), False),
                (sid(msg("K", t, "hi"), "S1"), sid(deleted(msg("K", t, "Message deleted")), "S1"),
                 False),
                (msg("K", t, "hi"), msg("K", t, "hi"), False),
                (no_time(msg("K", t, "hi")), no_time(msg("K", t, "hi")), False),
                (no_time(msg("K", t, "hi")), msg("K", t, "hi"), True),
                (msg("K", t, "hi"), msg("K", t + 1, "hi"), True),
                (msg("K", t, media=f1), msg("K", t, missing=True), False),
                (msg("K", t, missing=True), msg("K", t, media=f1), False),
                (msg("K", t), msg("K", t, media=f1), False),
                (cap(msg("K", t, missing=True), ""), msg("K", t, media=f1), False),
                (msg("K", t, media=f1), msg("K", t, media=f1), False),
                (msg("K", t, media=f1), msg("K", t, media=f2), True),
                (cap(msg("K", t, missing=True), "a"), cap(msg("K", t, media=f1), "b"), True),
                (msg("K", t, "a"), cap(msg("K", t, media=f1), "a"), False),
                (cap(msg("K", t, media=f1), "a"), msg("K", t, "a"), False),
                (msg("K", t, "a"), cap(msg("K", t, media=f1), "b"), True),
                (msg("K", t, "a"), msg("K", t), True),
                (sid(msg("K", t, "a"), "S1"), sid(msg("K", t, "a"), "S2"), True),
                (sid(msg("K", t, "a"), "S1"), sid(msg("K", t + 9, "a"), "S1"), False),
                (sid(msg("K", t, "a"), "S1"), sid(msg("K", t + 9, "b"), "S1"), True),
                (sid(msg("K", t, "a"), "S1"), sid(cap(msg("K", t, media=f1), "a"), "S1"), False),
                (sid(msg("K", t, missing=True), "S1"), sid(cap(msg("K", t, media=f1), "b"), "S1"),
                 False),
                (sid(msg("K", t, media=f1), "S1"), sid(msg("K", t, media=f2), "S1"), False),
                (msg("K", t, "a"), sid(msg("K", t, "a"), "S2"), False),
                (sid(msg("K", t, "a"), "S1"), msg("K", t, "b"), True)):
            with self.subTest(held=(held.timestamp, held.data, held.caption),
                              new=(new.timestamp, new.data, new.caption)):
                self.assertEqual(A.key_collides(held, new), two)

    def test_not_yet_downloaded_media_upgrades(self):
        early = msg(9, 1700000000)  # media row skipped by the exporter: data None
        write_export(self.root / "w1", {"a@s.whatsapp.net": chat("may", early)}, {})
        A.merge_export(self.root / "w1", self.archive)
        write_export(self.root / "w2", {
            "a@s.whatsapp.net": chat("may", msg(9, 1700000000, media="Message/Media/a/9.jpg")),
        }, {"Message/Media/a/9.jpg": b"later"})
        row = A.merge_export(self.root / "w2", self.archive)
        self.assertEqual(row["upgraded"], 1)

    def test_shrunk_or_vanished_record_stops(self):
        self.first_week()
        with self.assertRaises(A.Stop) as cm:
            A.merge_export(self.root / "w1", self.archive, held_before=99)
        self.assertEqual(cm.exception.status, "record-shrank")
        fresh = self.root / "fresh"
        fresh.mkdir()
        with self.assertRaises(A.Stop) as cm:
            A.merge_export(self.root / "w1", fresh, held_before=3)
        self.assertEqual(cm.exception.status, "record-missing")

    def test_media_copy_skips_databases(self):
        write_export(self.root / "w1", {"a@s.whatsapp.net": chat("may", msg(1, 1, "x"))},
                     {"ChatStorage.sqlite": b"db", "Message/Media/a/1.jpg": b"p",
                      "Message/x.sqlite": b"db"})
        A.merge_export(self.root / "w1", self.archive)
        media = self.archive / "view" / A.DOMAIN
        self.assertFalse((media / "ChatStorage.sqlite").exists())
        self.assertFalse((media / "Message/x.sqlite").exists())
        self.assertTrue((media / "Message/Media/a/1.jpg").exists())


class BackupPickTests(unittest.TestCase):
    def test_picks_newest_finished(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            for name, when in (("old", dt.datetime(2026, 11, 1)), ("new", dt.datetime(2026, 11, 15))):
                d = root / name
                d.mkdir()
                (d / "Manifest.db").write_bytes(b"")
                with open(d / "Info.plist", "wb") as f:
                    plistlib.dump({"Last Backup Date": when, "Device Name": name,
                                  "Unique Identifier": "PHONE1"}, f)
                with open(d / "Status.plist", "wb") as f:
                    plistlib.dump({"SnapshotState": "finished"}, f)
            A.BACKUP_ROOT = root
            folder, when, device, device_id = A.newest_backup()
            self.assertEqual(device, "new")
            self.assertEqual(device_id, "phone1")
            # a second device with no pin stops; with the pin, it is ignored
            ipad = root / "ipad"
            ipad.mkdir()
            (ipad / "Manifest.db").write_bytes(b"")
            with open(ipad / "Info.plist", "wb") as f:
                plistlib.dump({"Last Backup Date": dt.datetime(2026, 11, 20),
                               "Unique Identifier": "IPAD9"}, f)
            with self.assertRaises(A.Stop) as cm:
                A.newest_backup()
            self.assertEqual(cm.exception.status, "many-devices")
            self.assertEqual(A.newest_backup("PHONE1")[2], "new")
            with self.assertRaises(A.Stop) as cm:
                A.newest_backup("other")
            self.assertEqual(cm.exception.status, "device-missing")
            (ipad / "Info.plist").unlink()
            with open(root / "new" / "Status.plist", "wb") as f:
                plistlib.dump({"SnapshotState": "uploading"}, f)
            with self.assertRaises(A.Stop) as cm:
                A.newest_backup()
            self.assertEqual(cm.exception.status, "backup-unfinished")


class PhoneTests(unittest.TestCase):
    def setUp(self):
        self.real = A.connected_phones

    def tearDown(self):
        A.connected_phones = self.real

    def fake(self, usb, wifi):
        A.connected_phones = lambda network=False: wifi if network else usb

    def test_usb_first_then_wifi(self):
        self.fake(["U1"], ["U1"])
        self.assertEqual(A.pick_phone(), ("U1", False))
        self.fake([], ["U1"])
        self.assertEqual(A.pick_phone(), ("U1", True))

    def test_pin_and_strangers(self):
        self.fake(["IPAD", "U1"], [])
        with self.assertRaises(A.Stop) as cm:
            A.pick_phone()
        self.assertEqual(cm.exception.status, "many-devices")
        self.assertEqual(A.pick_phone("u1"), ("U1", False))
        self.fake(["IPAD"], [])
        with self.assertRaises(A.Stop) as cm:
            A.pick_phone("U1")
        self.assertEqual(cm.exception.status, "no-phone")

    def test_never_uses_finder_backup_folder(self):
        for bad in (A.FINDER_BACKUPS, A.FINDER_BACKUPS / "Backup", A.FINDER_BACKUPS.parent):
            with self.assertRaises(A.Stop) as cm:
                A.check_backup_root(bad)
            self.assertEqual(cm.exception.status, "backup-dir-is-finder")

    def test_backup_dir_guards(self):
        real_finder = A.FINDER_BACKUPS
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            # Finder's Backup is a symlink to an external drive
            external = t / "drive" / "Backup"
            (external / "PHONE1").mkdir(parents=True)
            fake_finder = t / "MobileSync"
            fake_finder.mkdir()
            (fake_finder / "Backup").symlink_to(external)
            A.FINDER_BACKUPS = fake_finder
            try:
                for bad in (external, external / "PHONE1"):
                    with self.assertRaises(A.Stop) as cm:
                        A.check_backup_root(bad)
                    self.assertEqual(cm.exception.status, "backup-dir-is-finder")
                # a folder with someone else's files is refused
                other = t / "copied"
                (other / "PHONE1").mkdir(parents=True)
                with self.assertRaises(A.Stop) as cm:
                    A.check_backup_root(other)
                self.assertEqual(cm.exception.status, "backup-dir-not-calvaire")
                self.assertFalse(A.delete_backup(other / "PHONE1"))
                self.assertTrue((other / "PHONE1").exists())
                # relative paths and overlaps are refused
                with self.assertRaises(A.Stop) as cm:
                    A.check_backup_root(Path("rel/dir"))
                self.assertEqual(cm.exception.status, "backup-dir-not-absolute")
                with self.assertRaises(A.Stop) as cm:
                    A.check_backup_root(t / "work" / "b", others=(t / "work",))
                self.assertEqual(cm.exception.status, "backup-dir-overlaps")
                # a new folder gets the marker; its backups can be deleted
                mine = A.check_backup_root(t / "mine")
                self.assertTrue((mine / A.MARKER).is_file())
                (mine / "PHONE1").mkdir()
                self.assertTrue(A.delete_backup(mine / "PHONE1"))
                self.assertEqual(A.check_backup_root(t / "mine"), mine)
            finally:
                A.FINDER_BACKUPS = real_finder

    def test_work_wipe_needs_mark_and_drive_needs_mount(self):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            stranger = t / "Documents-work"
            stranger.mkdir()
            (stranger / "keep.txt").write_text("x")
            A.wipe_work(stranger)
            self.assertTrue((stranger / "keep.txt").exists())
            mine = t / "b-work"
            mine.mkdir()
            (mine / A.WORK_MARKER).touch()
            A.wipe_work(mine)
            self.assertFalse(mine.exists())
        with self.assertRaises(A.Stop) as cm:
            A.check_backup_root(Path("/Volumes/no-such-drive-calvaire/backup"))
        self.assertEqual(cm.exception.status, "no-backup-drive")

    def test_wipe_work_keeps_the_marker_while_a_child_stays(self):
        """A locked child keeps the marker, so a later wipe still knows the folder."""
        with tempfile.TemporaryDirectory() as t:
            mine = Path(t) / "b-work"
            locked = mine / "lock"
            locked.mkdir(parents=True)
            (mine / A.WORK_MARKER).touch()
            (locked / "f").write_text("x")
            locked.chmod(0o500)
            try:
                A.wipe_work(mine)
                self.assertTrue((mine / A.WORK_MARKER).is_file())
            finally:
                locked.chmod(0o700)
            A.wipe_work(mine)
            self.assertFalse(mine.exists())

    def test_backup_finished(self):
        import plistlib
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            self.assertFalse(A.backup_finished(d))
            (d / "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "new"}))
            self.assertFalse(A.backup_finished(d))
            (d / "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "finished"}))
            self.assertTrue(A.backup_finished(d))


def make_phone_backup(folder, files):
    """An unencrypted phone backup holding WhatsApp files {path: (bytes, unix time)}."""
    import hashlib
    import sqlite3
    folder.mkdir(parents=True)
    (folder / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": False}))
    con = sqlite3.connect(folder / "Manifest.db")
    con.execute("create table Files (fileID, domain, relativePath, flags, file)")
    for rel, (content, when) in files.items():
        fid = hashlib.sha1(f"{A.DOMAIN}-{rel}".encode()).hexdigest()
        blob = plistlib.dumps({"$objects": ["$null", {"Size": len(content), "LastModified": when}]},
                              fmt=plistlib.FMT_BINARY)
        con.execute("insert into Files values (?, ?, ?, 1, ?)", (fid, A.DOMAIN, rel, blob))
        (folder / fid[:2]).mkdir(exist_ok=True)
        (folder / fid[:2] / fid).write_bytes(content)
    con.execute("insert into Files values ('zz', ?, 'Message/Media', 2, null)", (A.DOMAIN,))
    con.commit()
    con.close()


class TwoSourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_match_by_chat_and_size_then_size_and_time(self):
        day = 86400
        mac = [(1, "g@g.us", 100, 1000), (2, "g@g.us", 200, 1000),
               (3, "x@lid", 300, 1000),            # phone folder differs: size and time
               (4, "y@lid", 400, 1000),            # too far apart in time
               (5, "z@g.us", 500, 1000), (6, "z@g.us", 500, 1000)]  # two share chat and size
        phone = [("Message/Media/g@g.us/a/1.jpg", 100, 1000),
                 ("Message/Media/g@g.us/a/2.jpg", 200, 1000),
                 ("Message/Media/9@s.whatsapp.net/a/3.jpg", 300, 1000 + day),
                 ("Message/Media/9@s.whatsapp.net/a/4.jpg", 400, 1000 + 10 * day),
                 ("Message/Media/z@g.us/a/5.jpg", 500, 1000),
                 ("Message/Media/z@g.us/a/6.jpg", 500, 1000)]
        links = A.match_media(mac, phone)
        self.assertEqual(links, {"1": phone[0][0], "2": phone[1][0], "3": phone[2][0]})

    def test_match_refuses_unsure_pairs(self):
        y2026, y2019 = 1780000000, 1550000000
        mac = [(42, "g@g.us", 100, y2026),           # only a 2019 file shares chat and size
               (43, "a@g.us", 200, y2026),           # group: never matched across chats
               (44, "p@lid", 300, y2026)]            # the file is older than the message
        phone = [("Message/Media/g@g.us/a/old.jpg", 100, y2019),
                 ("Message/Media/b@g.us/a/x.opus", 200, y2026 + 3600),
                 ("Message/Media/9@s.whatsapp.net/a/y.jpg", 300, y2026 - 2 * 86400)]
        self.assertEqual(A.match_media(mac, phone), {})

    def test_upgrade_takes_only_the_file(self):
        archive = self.root / "archive"
        archive.mkdir()
        held = msg("K1", 1700000000, missing=True)
        held.sender, held.quoted_data = "May", "the quoted line"
        write_export(self.root / "w1", {"g@g.us": chat("group", held)}, {})
        A.merge_export(self.root / "w1", archive)
        later = msg("K1", 1700000000, media="Message/Media/g@g.us/a/1.jpg")
        later.sender = "98765@lid"
        write_export(self.root / "w2", {"g@g.us": chat("group", later)}, {})
        row = A.merge_export(self.root / "w2", archive)
        self.assertEqual(row["upgraded"], 1)
        m = A.load_record(archive / "record/chats.json")["g@g.us"].get_message("0:K1")
        self.assertEqual((m.data, m.sender, m.quoted_data),
                         ("Message/Media/g@g.us/a/1.jpg", "May", "the quoted line"))

    def test_failed_or_empty_files_never_stop_the_run(self):
        b = self.root / "backup"
        make_phone_backup(b, {"Message/Media/g@g.us/a/0.jpg": (b"", 1000),
                              "Message/Media/g@g.us/a/1.jpg": (b"one", 1000),
                              "Message/Media/g@g.us/a/2.jpg": (b"two", 1000)})
        phone = A.PhoneBackup(b)
        real = phone.extract

        def flaky(rel, dest):
            if rel.endswith("1.jpg"):
                raise TypeError("no key")
            real(rel, dest)
        phone.extract = flaky
        media_root = self.root / "view" / A.DOMAIN
        added, nbytes, failed, _ = A.archive_phone_media(phone, phone.media(), media_root)
        self.assertEqual((added, nbytes, failed), (2, 3, {"Message/Media/g@g.us/a/1.jpg"}))
        self.assertTrue((media_root / "Message/Media/g@g.us/a/0.jpg").is_file())
        self.assertFalse(any(media_root.rglob("*.part")))
        phone.close()

    def test_phone_backup_lists_and_extracts_media(self):
        b = self.root / "backup"
        make_phone_backup(b, {"Message/Media/g@g.us/a/1.jpg": (b"one", 1000),
                              "Message/Media/g@g.us/a/1.thumb": (b"t", 1000),
                              "ChatStorage.sqlite.enc": (b"x", 1000)})
        phone = A.PhoneBackup(b)
        files = phone.media()
        self.assertEqual(files, [("Message/Media/g@g.us/a/1.jpg", 3, 1000)])  # its .thumb drops
        out = self.root / "x.jpg"
        phone.extract(files[0][0], out)
        self.assertEqual(out.read_bytes(), b"one")

    def test_phone_media_is_add_only(self):
        b = self.root / "backup"
        make_phone_backup(b, {"Message/Media/g@g.us/a/1.jpg": (b"new", 1000),
                              "Message/Media/g@g.us/a/2.jpg": (b"two", 1000)})
        phone = A.PhoneBackup(b)
        media_root = self.root / "view" / A.DOMAIN
        held = media_root / "Message/Media/g@g.us/a/1.jpg"
        held.parent.mkdir(parents=True)
        held.write_bytes(b"old")
        added, nbytes, failed, _ = A.archive_phone_media(phone, phone.media(), media_root)
        self.assertEqual((added, nbytes, failed), (1, 3, set()))
        self.assertEqual(held.read_bytes(), b"old")  # never overwritten
        self.assertFalse(any(media_root.rglob("*.part")))

    def test_links_set_media_on_messages(self):
        archive = self.root / "archive"
        archive.mkdir()
        # the Mac export: message row 7 has media the Mac never downloaded
        write_export(self.root / "w1", {
            "g@g.us": chat("group", msg("K7", 1700000000, "menu.pdf"),
                           msg("K8", 1700000001, "text")),
        }, {})
        data = json.loads((self.root / "w1/result.json").read_text())
        data["g@g.us"]["messages"] = {"7": data["g@g.us"]["messages"]["K7"],
                                      "8": data["g@g.us"]["messages"]["K8"]}
        (self.root / "w1/result.json").write_text(json.dumps(data))
        row = A.merge_export(self.root / "w1", archive,
                             links={"7": "Message/Media/g@g.us/a/1.jpg"})
        self.assertEqual(row["linked"], 1)
        m = A.load_record(archive / "record/chats.json")["g@g.us"].get_message("0:K7")
        self.assertEqual((m.media, m.data, m.mime, m.caption),
                         (True, "Message/Media/g@g.us/a/1.jpg", "image/jpeg", "menu.pdf"))

    def test_mac_snapshot(self):
        import sqlite3
        src = self.root / "mac" / "ChatStorage.sqlite"
        src.parent.mkdir()
        con = sqlite3.connect(src)
        con.execute("pragma journal_mode=wal")
        con.execute("create table ZWAMESSAGE (Z_PK integer primary key, ZMESSAGEDATE)")
        con.execute("insert into ZWAMESSAGE values (1, 800000000)")
        con.commit()  # left open: the row sits in the -wal file
        copy = A.snapshot_mac_db(src, self.root / "work")
        con.close()
        n, newest = A.mac_summary(copy)
        self.assertEqual(n, 1)
        self.assertEqual(newest.year, 2026)
        with self.assertRaises(A.Stop) as cm:
            A.snapshot_mac_db(self.root / "none" / "ChatStorage.sqlite", self.root / "w2")
        self.assertEqual(cm.exception.status, "no-mac-db")


class FakeEB:
    """A stand-in for iphone_backup_decrypt.EncryptedBackup: its temp folder
    comes from tempfile.mkdtemp() in __init__, as the library's does."""

    fail = False      # test_decryption raises
    boom = False      # __init__ raises after mkdtemp
    files = {}        # extract_file_as_bytes / extract_file: {rel: bytes}

    def __init__(self, *, backup_directory, passphrase, cleanup=True, check_same_thread=True):
        import sqlite3
        self._temporary_folder = tempfile.mkdtemp()
        (Path(self._temporary_folder) / "Manifest.db").write_bytes(b"plain index")
        if FakeEB.boom:
            raise ValueError("boom")
        self._cleanup_option = cleanup
        self._temp_manifest_db_conn = sqlite3.connect(":memory:")
        self.calls = []

    def test_decryption(self):
        if FakeEB.fail:
            raise ValueError("wrong key")
        return True

    def _cleanup(self):
        import shutil
        self._temp_manifest_db_conn.close()
        shutil.rmtree(self._temporary_folder)

    def extract_file_as_bytes(self, relative_path, *, domain_like=None):
        self.calls.append(("bytes", relative_path))
        return FakeEB.files[relative_path]

    def extract_file(self, *, relative_path, domain_like=None, output_filename):
        self.calls.append(("file", relative_path))
        Path(output_filename).write_bytes(FakeEB.files[relative_path])


class EncryptedTests(unittest.TestCase):
    """the decrypted index goes into the work folder, never the Mac's $TMPDIR."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.backup = self.root / "backup"
        self.backup.mkdir()
        (self.backup / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": True}))
        self.work = self.root / "backup-work"
        self.work.mkdir()
        (self.work / A.WORK_MARKER).touch()
        FakeEB.fail = FakeEB.boom = False
        FakeEB.files = {}
        for p in (mock.patch("iphone_backup_decrypt.EncryptedBackup", FakeEB),
                  mock.patch.object(A, "keychain_password", lambda: "pw")):
            p.start()
            self.addCleanup(p.stop)
        self.tempdir = tempfile.tempdir

    def tearDown(self):
        FakeEB.fail = FakeEB.boom = False
        self.tmp.cleanup()

    def test_the_index_lands_in_the_work_folder(self):
        phone = A.PhoneBackup(self.backup, scratch=self.work)
        folder = Path(phone.eb._temporary_folder)
        self.assertEqual(folder.parent, self.work)
        self.assertTrue((folder / "Manifest.db").is_file())
        self.assertEqual(tempfile.tempdir, self.tempdir)
        phone.close()
        self.assertFalse(folder.exists())

    def test_tempdir_is_restored_after_a_raise(self):
        FakeEB.boom = True
        with self.assertRaises(ValueError):
            A.PhoneBackup(self.backup, scratch=self.work)
        self.assertEqual(tempfile.tempdir, self.tempdir)

    def test_a_wrong_password_drops_the_index(self):
        FakeEB.fail = True
        with self.assertRaises(A.Stop) as cm:
            A.PhoneBackup(self.backup, scratch=self.work)
        self.assertEqual(cm.exception.status, "wrong-password")
        self.assertEqual(tempfile.tempdir, self.tempdir)
        self.assertEqual([p.name for p in self.work.iterdir()], [A.WORK_MARKER])

    REL = "Message/Media/g@g.us/a/1.jpg"

    def test_a_small_file_is_hashed_in_memory(self):
        import hashlib
        FakeEB.files = {self.REL: b"four"}
        phone = A.PhoneBackup(self.backup, scratch=self.work)
        self.addCleanup(phone.close)
        scratch = self.root / "scratch"
        scratch.mkdir()
        with mock.patch.object(A, "sha256_file", side_effect=AssertionError("a file was read")):
            self.assertEqual(phone.sha256(self.REL, 4, scratch), hashlib.sha256(b"four").hexdigest())
        self.assertEqual(phone.eb.calls, [("bytes", self.REL)])
        self.assertEqual(list(scratch.iterdir()), [])

    def test_a_short_return_is_not_held(self):
        import hashlib
        FakeEB.files = {self.REL: b"fou"}
        phone = A.PhoneBackup(self.backup, scratch=self.work)
        self.addCleanup(phone.close)
        with self.assertRaises(ValueError):
            phone.sha256(self.REL, 4, self.work)
        # the archive holds the right bytes, and the hash list says so: still not held
        media_root = self.root / "view" / A.DOMAIN
        (media_root / self.REL).parent.mkdir(parents=True)
        (media_root / self.REL).write_bytes(b"four")
        hashes = self.root / "hashes.tsv"
        A.append_hashes(hashes, {self.REL: (4, hashlib.sha256(b"four").hexdigest())})
        held, _ = A.verify_held(phone, [(self.REL, 4, 0)], media_root, hashes, self.work)
        self.assertEqual(held, {})

    def test_a_file_over_the_cap_goes_through_hash_part(self):
        import hashlib
        FakeEB.files = {self.REL: b"four"}
        phone = A.PhoneBackup(self.backup, scratch=self.work)
        self.addCleanup(phone.close)
        scratch = self.root / "scratch"
        scratch.mkdir()
        seen = []
        real = A.sha256_file
        with mock.patch.object(A, "HASH_IN_MEMORY", 3), \
                mock.patch.object(A, "sha256_file", lambda p: (seen.append(Path(p).name), real(p))[1]):
            self.assertEqual(phone.sha256(self.REL, 4, scratch), hashlib.sha256(b"four").hexdigest())
        self.assertEqual(phone.eb.calls, [("file", self.REL)])
        self.assertEqual(seen, ["hash.part"])
        self.assertEqual(list(scratch.iterdir()), [])

    def test_wipe_work_removes_an_index_left_by_a_crash(self):
        phone = A.PhoneBackup(self.backup, scratch=self.work)
        folder = Path(phone.eb._temporary_folder)
        phone.eb._cleanup_option = False  # a crash: close() never runs
        A.wipe_work(self.work)
        self.assertFalse(folder.exists())
        self.assertFalse(self.work.exists())


class VerifyBase(unittest.TestCase):
    """A synthetic backup, an archive and a hash list in a temp folder."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.media_root = self.root / "view" / A.DOMAIN
        self.hashes = self.root / "hashes.tsv"
        self.scratch = self.root / "scratch"
        self.scratch.mkdir()
        self.real_placeholder = A.is_placeholder

    def tearDown(self):
        A.is_placeholder = self.real_placeholder
        self.tmp.cleanup()

    def phone(self, files):
        make_phone_backup(self.root / "backup", files)
        self.p = A.PhoneBackup(self.root / "backup")
        self.addCleanup(self.p.close)
        return self.p

    def copy_and_verify(self, phone):
        files = phone.media()
        _, _, failed, copied = A.archive_phone_media(phone, files, self.media_root, self.hashes)
        held, _ = A.verify_held(phone, files, self.media_root, self.hashes, self.scratch, copied)
        return files, failed, held


class VerifyTests(VerifyBase):
    """verify walks the backup's own list and proves each file by its bytes."""

    def test_fresh_copy_is_held_and_hashed(self):
        phone = self.phone({"Message/Media/g@g.us/a/1.jpg": (b"one", 1000),
                            "Message/Media/g@g.us/a/0.jpg": (b"", 1000)})
        files, failed, held = self.copy_and_verify(phone)
        self.assertEqual(set(held), {f[0] for f in files})
        rec = A.read_hashes(self.hashes)
        self.assertEqual(rec["Message/Media/g@g.us/a/1.jpg"][0], 3)

    def test_missing_file_is_not_held(self):
        phone = self.phone({"Message/Media/g@g.us/a/1.jpg": (b"one", 1000)})
        files, _, _ = self.copy_and_verify(phone)
        (self.media_root / files[0][0]).unlink()
        self.assertEqual(A.verify_held(phone, files, self.media_root, self.hashes,
                                       self.scratch)[0], {})

    def test_wrong_bytes_same_size_are_kept_and_the_phone_bytes_go_beside(self):
        """D-17: the wrong file is never touched; the phone's own bytes are
        added beside it, proven by hash, so nothing the phone drops is lost."""
        import hashlib
        phone = self.phone({"Message/Media/g@g.us/a/1.jpg": (b"one", 1000)})
        torn = self.media_root / "Message/Media/g@g.us/a/1.jpg"
        torn.parent.mkdir(parents=True)
        torn.write_bytes(b"onx")  # an old torn copy at the same size
        files, failed, held = self.copy_and_verify(phone)
        want = hashlib.sha256(b"one").hexdigest()
        self.assertEqual((failed, held), (set(), {files[0][0]: want}))
        self.assertEqual(torn.read_bytes(), b"onx")  # add-only: never overwritten
        beside = torn.with_name(f"1.jpg.calvaire-{want[:12]}")
        self.assertEqual(beside.read_bytes(), b"one")
        self.assertEqual(A.read_hashes(self.hashes),
                         {f"{files[0][0]}.calvaire-{want[:12]}": (3, want)})

    def test_a_side_copy_keeps_the_mac_floor(self):
        """No room on the Mac: no side copy is written, the file is not held."""
        phone = self.phone({"Message/Media/g@g.us/a/big.mp4": (b"phone bytes", 1000)})
        old = self.media_root / "Message/Media/g@g.us/a/big.mp4"
        old.parent.mkdir(parents=True)
        old.write_bytes(b"other bytes")
        files = phone.media()
        with mock.patch.object(A, "free_gb", lambda p: 0.0), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            held, _ = A.verify_held(phone, files, self.media_root, self.hashes, self.scratch)
        self.assertEqual(held, {})
        self.assertEqual(sorted(p.name for p in old.parent.iterdir()), ["big.mp4"])
        self.assertIn("side copy       · disk-full", out.getvalue())
        # room again: the side copy lands and the file is held
        with contextlib.redirect_stdout(io.StringIO()):
            held, _ = A.verify_held(phone, files, self.media_root, self.hashes, self.scratch)
        self.assertEqual(len(held), 1)
        # a proven side copy already on disk stays held when the disk is low
        with mock.patch.object(A, "free_gb", lambda p: 0.0), \
                contextlib.redirect_stdout(io.StringIO()):
            held, _ = A.verify_held(phone, files, self.media_root, self.hashes, self.scratch)
        self.assertEqual(len(held), 1)

    def test_wrong_bytes_that_the_phone_cannot_give_stay_not_held(self):
        phone = self.phone({"Message/Media/g@g.us/a/1.jpg": (b"one", 1000)})
        torn = self.media_root / "Message/Media/g@g.us/a/1.jpg"
        torn.parent.mkdir(parents=True)
        torn.write_bytes(b"onx")
        files = phone.media()
        phone.extract = lambda rel, dest: (_ for _ in ()).throw(TypeError("no key"))
        held, _ = A.verify_held(phone, files, self.media_root, self.hashes, self.scratch,
                                {}, None)
        self.assertEqual(held, {})
        self.assertEqual(torn.read_bytes(), b"onx")

    def test_failed_copy_is_not_held(self):
        phone = self.phone({"Message/Media/g@g.us/a/1.jpg": (b"one", 1000),
                            "Message/Media/g@g.us/a/2.jpg": (b"two", 1000)})
        real = phone.extract

        def flaky(rel, dest):
            if rel.endswith("1.jpg"):
                raise TypeError("no key")
            real(rel, dest)
        phone.extract = flaky
        files, failed, held = self.copy_and_verify(phone)
        self.assertEqual(failed, {"Message/Media/g@g.us/a/1.jpg"})
        self.assertEqual(set(held), {"Message/Media/g@g.us/a/2.jpg"})

    def test_file_held_from_before_gets_its_hash(self):
        phone = self.phone({"Message/Media/g@g.us/a/1.jpg": (b"one", 1000)})
        old = self.media_root / "Message/Media/g@g.us/a/1.jpg"
        old.parent.mkdir(parents=True)
        old.write_bytes(b"one")
        files, _, held = self.copy_and_verify(phone)
        self.assertEqual(set(held), {old.relative_to(self.media_root).as_posix()})
        self.assertIn("Message/Media/g@g.us/a/1.jpg", A.read_hashes(self.hashes))

    def test_stub_is_never_read_and_counts_only_by_its_hash(self):
        phone = self.phone({"Message/Media/g@g.us/a/1.jpg": (b"one", 1000),
                            "Message/Media/g@g.us/a/2.jpg": (b"two", 1000)})
        files, _, _ = self.copy_and_verify(phone)
        stub = self.media_root / "Message/Media/g@g.us/a/1.jpg"
        A.is_placeholder = lambda path: Path(path).name in ("1.jpg", "2.jpg")
        real_sha = A.sha256_file

        def guarded(path):
            if Path(path).is_relative_to(self.media_root):
                raise AssertionError("a stub was read")
            return real_sha(path)
        A.sha256_file = guarded
        try:
            held, _ = A.verify_held(phone, files, self.media_root, self.hashes, self.scratch)
            self.assertEqual(len(held), 2)
            # the hash list lost the line of 1.jpg: that stub is not held
            lines = [l for l in self.hashes.read_text().splitlines() if "1.jpg" not in l]
            self.hashes.write_text("\n".join(lines) + "\n")
            held, _ = A.verify_held(phone, files, self.media_root, self.hashes, self.scratch)
            self.assertEqual(set(held), {"Message/Media/g@g.us/a/2.jpg"})
            # a second, different hash for one path: never held
            with open(self.hashes, "a") as f:
                f.write(f"Message/Media/g@g.us/a/2.jpg\t3\t{'0' * 64}\n")
            self.assertEqual(A.verify_held(phone, files, self.media_root, self.hashes,
                                           self.scratch)[0], {})
        finally:
            A.sha256_file = real_sha
        self.assertTrue(stub.is_file())

    def test_thumb_kept_only_without_its_full_file(self):
        phone = self.phone({"Message/Media/g@g.us/a/1.jpg": (b"one", 1000),
                            "Message/Media/g@g.us/a/1.thumb": (b"t1", 1000),
                            "Message/Media/g@g.us/a/2.mp4.thumb": (b"t2", 1000),
                            "Message/Media/g@g.us/a/3.thumb": (b"t3", 1000),
                            "Message/Media/g@g.us/a/4.pdf": (b"four", 1000),
                            "Message/Media/g@g.us/a/4.pdf.thumb": (b"t4", 1000)})
        files, failed, held = self.copy_and_verify(phone)
        self.assertEqual(sorted(f[0] for f in files), [
            "Message/Media/g@g.us/a/1.jpg", "Message/Media/g@g.us/a/2.mp4.thumb",
            "Message/Media/g@g.us/a/3.thumb", "Message/Media/g@g.us/a/4.pdf"])
        self.assertEqual(len(held), 4)
        self.assertEqual((self.media_root / "Message/Media/g@g.us/a/3.thumb").read_bytes(), b"t3")
        self.assertFalse((self.media_root / "Message/Media/g@g.us/a/1.thumb").exists())

    def test_a_file_where_a_folder_goes_fails_that_path_only(self):
        """The archive holds g@g.us/a as a file: a/b.jpg and a/x/y.jpg fail, c.jpg copies."""
        clash = self.media_root / "Message/Media/g@g.us/a"
        clash.parent.mkdir(parents=True)
        clash.write_bytes(b"old file")
        phone = self.phone({"Message/Media/g@g.us/a/b.jpg": (b"bee", 1000),
                            "Message/Media/g@g.us/a/x/y.jpg": (b"why", 1000),
                            "Message/Media/g@g.us/c.jpg": (b"sea", 1000)})
        why = {}
        files = phone.media()
        added, _, failed, copied = A.archive_phone_media(phone, files, self.media_root,
                                                         self.hashes, why)
        self.assertEqual(added, 1)
        self.assertEqual(failed, {"Message/Media/g@g.us/a/b.jpg", "Message/Media/g@g.us/a/x/y.jpg"})
        self.assertEqual(why["Message/Media/g@g.us/a/b.jpg"], "path-clash")
        self.assertEqual(why["Message/Media/g@g.us/a/x/y.jpg"], "path-clash")
        self.assertEqual(clash.read_bytes(), b"old file")
        self.assertEqual((self.media_root / "Message/Media/g@g.us/c.jpg").read_bytes(), b"sea")
        held, _ = A.verify_held(phone, files, self.media_root, self.hashes, self.scratch, copied)
        now = dt.datetime.now(dt.timezone.utc)
        self.assertEqual(A.gate("done", False, now, failed, files, held, held, now=now), "hold")

    def test_an_empty_full_file_never_covers_a_thumb(self):
        """0-byte 5.jpg and 6.pdf: their thumbs with bytes stay listed and reach the archive."""
        phone = self.phone({"Message/Media/g@g.us/a/5.jpg": (b"", 1000),
                            "Message/Media/g@g.us/a/5.thumb": (b"t5-bytes", 1000),
                            "Message/Media/g@g.us/a/6.pdf": (b"", 1000),
                            "Message/Media/g@g.us/a/6.pdf.thumb": (b"t6-bytes", 1000),
                            "Message/Media/g@g.us/a/7.jpg": (b"seven", 1000),
                            "Message/Media/g@g.us/a/7.thumb": (b"t7", 1000)})
        files, failed, held = self.copy_and_verify(phone)
        names = {f[0] for f in files}
        self.assertIn("Message/Media/g@g.us/a/5.thumb", names)
        self.assertIn("Message/Media/g@g.us/a/6.pdf.thumb", names)
        self.assertNotIn("Message/Media/g@g.us/a/7.thumb", names)  # covered by bytes
        self.assertEqual((self.media_root / "Message/Media/g@g.us/a/5.thumb").read_bytes(),
                         b"t5-bytes")
        self.assertEqual((self.media_root / "Message/Media/g@g.us/a/6.pdf.thumb").read_bytes(),
                         b"t6-bytes")
        self.assertEqual(len(held), 5)
        # a full file whose size the index does not give never covers one either
        rows = [("a/x.jpg", A.UNKNOWN_SIZE, 0), ("a/x.thumb", 9, 0),
                ("a/y.jpg", 0, 0), ("a/y.mp4", 4, 0), ("a/y.thumb", 2, 0)]
        self.assertEqual([r[0] for r in A.drop_covered_thumbs(rows)],
                         ["a/x.jpg", "a/x.thumb", "a/y.jpg", "a/y.mp4"])

    def test_unknown_size_is_never_held(self):
        phone = self.phone({"Message/Media/g@g.us/a/1.jpg": (b"one", 1000),
                            "Message/Media/g@g.us/a/2.jpg": (b"two", 1000)})
        # the index loses the size of 1.jpg, and says 0 bytes for 2.jpg
        import sqlite3
        con = sqlite3.connect(self.root / "backup" / "Manifest.db")
        con.execute("update Files set file = ? where relativePath like '%1.jpg'",
                    (plistlib.dumps({"$objects": ["$null", {"LastModified": 1000}]},
                                    fmt=plistlib.FMT_BINARY),))
        con.execute("update Files set file = ? where relativePath like '%2.jpg'",
                    (plistlib.dumps({"$objects": ["$null", {"Size": 0}]},
                                    fmt=plistlib.FMT_BINARY),))
        con.commit()
        con.close()
        phone = A.PhoneBackup(self.root / "backup")
        self.addCleanup(phone.close)
        self.assertEqual({f[1] for f in phone.media()}, {A.UNKNOWN_SIZE})
        files, failed, held = self.copy_and_verify(phone)
        self.assertEqual((len(failed), held), (2, {}))
        self.assertFalse(any(self.media_root.rglob("*.jpg")))

    def test_held_tsv(self):
        phone = self.phone({"Message/Media/g@g.us/a/1.jpg": (b"one", 1700000000),
                            "Message/Media/g@g.us/a/2.jpg": (b"two!", 1700090000),
                            "Media/Profile/p.jpg": (b"p", 1700000000)})
        files, _, held = self.copy_and_verify(phone)
        A.write_held(self.root / "held.tsv", files, held)
        self.assertEqual((self.root / "held.tsv").read_text().splitlines(), [
            "chat\tfiles\tbytes\tnewest", "Media\t1\t1\t2023-11-14",
            "g@g.us\t2\t7\t2023-11-15"])


    def test_unheld_tsv_names_each_missing_file_and_why(self):
        phone = self.phone({"Message/Media/g@g.us/a/1.jpg": (b"one", 1700000000),
                            "Message/Media/g@g.us/a/2.jpg": (b"two!", 1700090000)})
        files = phone.media()
        why = {}
        with mock.patch.object(phone, "extract", side_effect=OSError("boom")):
            _, _, failed, _ = A.archive_phone_media(
                phone, files, self.media_root, self.hashes, why)
        self.assertEqual(len(failed), 2)
        A.write_unheld(self.root / "unheld.tsv", files, {}, why)
        rows = (self.root / "unheld.tsv").read_text().splitlines()
        self.assertEqual(rows[0], "path\tsize\treason")
        self.assertEqual(sorted(r.split("\t")[2] for r in rows[1:]),
                         ["copy-OSError", "copy-OSError"])

    def test_unheld_tsv_is_header_only_when_all_held(self):
        phone = self.phone({"Message/Media/g@g.us/a/1.jpg": (b"one", 1700000000)})
        files, _, held = self.copy_and_verify(phone)
        A.write_unheld(self.root / "unheld.tsv", files, held, {})
        self.assertEqual((self.root / "unheld.tsv").read_text(), "path\tsize\treason\n")


class SecondCopyTests(VerifyBase):
    """the second copy: add-only, proven by hashes taken on the Mac."""

    def setUp(self):
        super().setUp()
        self.second = self.root / "second"
        self.second.mkdir()
        self.hashes2 = self.root / "second.tsv"

    def run_verify(self, phone, copied=None):
        files = phone.media()
        if copied is None:
            _, _, _, copied = A.archive_phone_media(phone, files, self.media_root, self.hashes)
        return files, A.verify_held(phone, files, self.media_root, self.hashes, self.scratch,
                                    copied, (self.second, self.hashes2))

    def two(self):
        return self.phone({"Message/Media/g@g.us/a/1.jpg": (b"one", 1000),
                           "Message/Media/g@g.us/a/2.jpg": (b"two", 1000)})

    def in_second(self, name):
        return self.second / "view" / A.DOMAIN / "Message/Media/g@g.us/a" / name

    def test_copied_and_held_in_both(self):
        files, (held, held2) = self.run_verify(self.two())
        self.assertEqual(set(held2), {f[0] for f in files})
        self.assertEqual(self.in_second("1.jpg").read_bytes(), b"one")
        self.assertEqual(len(A.read_hashes(self.hashes2)), 2)

    def test_a_damaged_size_in_second_tsv_heals_the_next_week(self):
        """One appended second.tsv row with a size that is not digits: the next
        week hashes the file again and appends a good row; never unheld for good."""
        phone = self.phone({"Message/Media/g@g.us/a/1.jpg": (b"one", 1000)})
        files, (held, held2) = self.run_verify(phone)
        self.assertEqual(len(held2), 1)
        key = f"view/{A.DOMAIN}/Message/Media/g@g.us/a/1.jpg"
        with open(self.hashes2, "a") as f:
            f.write(f"{key}\t3x\t{'0' * 64}\n")
        for _ in range(3):
            files, (held, held2) = self.run_verify(phone, copied={})
            self.assertEqual(set(held2), {"Message/Media/g@g.us/a/1.jpg"})
        self.assertIn(key, A.read_hashes(self.hashes2))
        # a stub with only the damaged row proves nothing
        A.is_placeholder = lambda path: Path(path) == self.in_second("1.jpg")
        self.hashes2.write_text(f"{key}\t3x\t{'0' * 64}\n")
        files, (held, held2) = self.run_verify(phone, copied={})
        self.assertEqual(held2, {})

    def test_second_lost_a_file(self):
        phone = self.two()
        self.run_verify(phone)
        self.in_second("1.jpg").unlink()
        # it is copied again from the archive
        files, (held, held2) = self.run_verify(phone, copied={})
        self.assertEqual(len(held2), 2)
        self.assertEqual(self.in_second("1.jpg").read_bytes(), b"one")
        # lost again, and the archive keeps only a stub: it cannot be copied
        self.in_second("1.jpg").unlink()
        A.is_placeholder = lambda path: Path(path) == self.media_root / files[0][0]
        files, (held, held2) = self.run_verify(phone, copied={})
        self.assertEqual(len(held), 2)
        self.assertEqual(set(held2), {"Message/Media/g@g.us/a/2.jpg"})
        self.assertFalse(self.in_second("1.jpg").exists())

    def test_second_holds_more_than_the_archive(self):
        phone = self.two()
        extra = self.in_second("old.jpg")
        extra.parent.mkdir(parents=True)
        extra.write_bytes(b"from an older phone")
        (self.second / "record").mkdir()
        (self.second / "record" / "old.tsv").write_text("x")
        files, (held, held2) = self.run_verify(phone)
        self.assertEqual(len(held2), 2)
        A.mirror(self.root, self.second, self.hashes2, ("view", "record"))
        self.assertEqual(extra.read_bytes(), b"from an older phone")
        self.assertTrue((self.second / "record" / "old.tsv").exists())

    def test_second_wrong_bytes_is_not_held_and_kept(self):
        phone = self.two()
        bad = self.in_second("1.jpg")
        bad.parent.mkdir(parents=True)
        bad.write_bytes(b"onx")
        files, (held, held2) = self.run_verify(phone)
        self.assertEqual(set(held2), {"Message/Media/g@g.us/a/2.jpg"})
        self.assertEqual(bad.read_bytes(), b"onx")
        A.mirror(self.root, self.second, self.hashes2, ("view",))
        self.assertEqual(bad.read_bytes(), b"onx")

    def test_second_stub_counts_by_its_hash_only(self):
        phone = self.two()
        self.run_verify(phone)
        A.is_placeholder = lambda path: Path(path).is_relative_to(self.second)
        files, (held, held2) = self.run_verify(phone, copied={})
        self.assertEqual(len(held2), 2)
        self.hashes2.write_text("")
        files, (held, held2) = self.run_verify(phone, copied={})
        self.assertEqual(held2, {})

    def test_no_room_no_copy(self):
        real = A.free_gb
        A.free_gb = lambda path: 0.5
        try:
            files, (held, held2) = self.run_verify(self.two())
        finally:
            A.free_gb = real
        self.assertEqual((len(held), held2), (2, {}))
        self.assertFalse(any(self.second.rglob("*.jpg")))
        self.assertFalse(any(self.second.rglob("*.part")))

    def test_mirror_leaves_the_prev_record_on_the_mac(self):
        (self.root / "record").mkdir(exist_ok=True)
        (self.root / "record" / "chats.json").write_text("{}")
        (self.root / "record" / "chats.prev.json").write_text("{}")
        A.mirror(self.root, self.second, self.hashes2, ("view", "record"))
        self.assertTrue((self.second / "record" / "chats.json").is_file())
        self.assertFalse((self.second / "record" / "chats.prev.json").exists())

    def clock(self):
        """dt.datetime.now() one second later on each call, so each run has its own stamp."""
        tick = [0]

        class Clock(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                tick[0] += 1
                return dt.datetime(2026, 11, 21, 10, 0, 0, tzinfo=tz) + dt.timedelta(seconds=tick[0])
        return mock.patch.object(A.dt, "datetime", Clock)

    def test_a_shrunk_record_gets_one_dated_copy_however_often_it_runs(self):
        rec = self.root / "record"
        rec.mkdir()
        (rec / "held.tsv").write_text("a big held list")
        A.mirror(self.root, self.second, self.hashes2, ("record",))
        (rec / "held.tsv").write_text("small")
        with self.clock():
            for _ in range(3):
                A.mirror(self.root, self.second, self.hashes2, ("record",))
        names = sorted(p.name for p in (self.second / "record").iterdir())
        self.assertEqual(len(names), 2, names)
        self.assertRegex(names[0], r"^held\.2026-11-21T\d{6}\.tsv$")
        self.assertEqual((self.second / "record" / names[0]).read_text(), "small")

    def test_a_dated_sibling_with_other_bytes_or_a_stub_still_gets_a_copy(self):
        rec = self.root / "record"
        rec.mkdir()
        (rec / "held.tsv").write_text("a big held list")
        A.mirror(self.root, self.second, self.hashes2, ("record",))
        (rec / "held.tsv").write_text("small")
        sib = self.second / "record" / "held.2026-11-20T090000.tsv"
        sib.write_text("SMALL")  # same size, other bytes
        with self.clock():
            self.assertEqual(A.mirror(self.root, self.second, self.hashes2, ("record",)), (1, 0))
            dated = sorted((self.second / "record").glob("held.*.tsv"))
            self.assertEqual([p.read_text() for p in dated], ["SMALL", "small"])
            # the newest dated copy is a stub: never read, the copy is written, never failed
            A.is_placeholder = lambda p: Path(p).name == dated[-1].name
            self.assertEqual(A.mirror(self.root, self.second, self.hashes2, ("record",)), (1, 0))
        self.assertEqual(len(list((self.second / "record").glob("held.*.tsv"))), 3)

    def test_mirror_is_add_only(self):
        rec = self.root / "record"
        rec.mkdir()
        (rec / "chats.json").write_text("{big record}")
        page = self.root / "view" / "chat.html"
        page.parent.mkdir(parents=True)
        page.write_text("<p>one</p>")
        media = self.media_root / "Message/Media/g@g.us/a/9.jpg"
        media.parent.mkdir(parents=True)
        media.write_bytes(b"nine")
        self.assertEqual(A.mirror(self.root, self.second, self.hashes2, ("view", "record")),
                         (3, 0))
        self.assertIn(f"view/{A.DOMAIN}/Message/Media/g@g.us/a/9.jpg", A.read_hashes(self.hashes2))
        # a bigger page replaces; a smaller record goes beside, the bigger one stays
        page.write_text("<p>one</p><p>two</p>")
        (rec / "chats.json").write_text("{small}")
        os.utime(rec / "chats.json", (2e9, 2e9))
        media.unlink()  # gone from the archive: never deleted in the second copy
        self.assertEqual(A.mirror(self.root, self.second, self.hashes2, ("view", "record")),
                         (2, 0))
        self.assertEqual((self.second / "view/chat.html").read_text(), "<p>one</p><p>two</p>")
        self.assertEqual((self.second / "record/chats.json").read_text(), "{big record}")
        dated = [p for p in (self.second / "record").iterdir() if p.name != "chats.json"]
        self.assertEqual([p.read_text() for p in dated], ["{small}"])
        self.assertEqual((self.second / "view" / A.DOMAIN / "Message/Media/g@g.us/a/9.jpg")
                         .read_bytes(), b"nine")
        # nothing changed: nothing copied
        self.assertEqual(A.mirror(self.root, self.second, self.hashes2, ("view",)), (0, 0))

    def test_second_dir_guards(self):
        os.environ["CALVAIRE_SECOND_DIR"] = str(self.root / "no-such-parent" / "calvaire")
        try:
            self.assertIsNone(A.second_dir())
            os.environ["CALVAIRE_SECOND_DIR"] = str(self.root / "archive" / "inside")
            (self.root / "archive").mkdir()
            self.assertIsNone(A.second_dir(others=(self.root / "archive",)))
            os.environ["CALVAIRE_SECOND_DIR"] = "relative/calvaire"
            self.assertIsNone(A.second_dir())
            # the archive's own folder in another letter case (APFS ignores case)
            os.environ["CALVAIRE_SECOND_DIR"] = str(self.root / "ARCHIVE")
            if (self.root / "ARCHIVE").exists():
                self.assertIsNone(A.second_dir(others=(self.root / "archive",)))
            # inside a File Provider cloud folder
            real_home = A.HOME
            A.HOME = self.root / "home"
            cloud = A.HOME / "Library/CloudStorage/SomeCloud-x-folder"
            cloud.mkdir(parents=True)
            os.environ["CALVAIRE_SECOND_DIR"] = str(cloud / "second")
            try:
                self.assertIsNone(A.second_dir())
            finally:
                A.HOME = real_home
            os.environ["CALVAIRE_SECOND_DIR"] = str(self.second)
            self.assertEqual(A.second_dir(others=(self.root / "archive",)), self.second.resolve())
        finally:
            del os.environ["CALVAIRE_SECOND_DIR"]


class GateTests(unittest.TestCase):
    """the last line of a run: clear, or hold on every doubt."""

    NOW = dt.datetime(2026, 11, 19, 12, 0, tzinfo=dt.timezone.utc)
    A_, B_ = "Message/Media/g@g.us/a/1.jpg", "Message/Media/g@g.us/a/2.jpg"
    FILES = [(A_, 1, 0), (B_, 2, 0)]
    BOTH = {A_: "h", B_: "h"}

    def word(self, **kw):
        args = dict(status="done", kept=False, backup_time=dt.datetime(2026, 11, 19, 11, 0),
                    failed=set(), files=self.FILES, held=self.BOTH, held2=self.BOTH, now=self.NOW)
        args.update(kw)
        return A.gate(**args)

    def test_clear_and_every_hold(self):
        self.assertEqual(self.word(), "clear")
        for kw in ({"status": "done-backup-not-deleted"}, {"status": "disk-full"},
                   {"kept": True}, {"backup_time": None},
                   {"backup_time": dt.datetime(2026, 11, 19, 9, 59)},   # older than 2 hours
                   {"backup_time": dt.datetime(2026, 11, 19, 13, 0)},   # from the future
                   {"failed": {self.A_}}, {"files": []}, {"held": {self.A_: "h"}},
                   {"held2": {self.A_: "h"}}, {"held2": {}},
                   {"files": self.FILES + [(self.A_, 1, 0)]}):
            self.assertEqual(self.word(**kw), "hold", kw)

    def test_no_chat_media_is_hold(self):
        """Profile photos alone: a backup with no chats in it is never clear."""
        p = "Media/Profile/p.jpg"
        self.assertEqual(self.word(files=[(p, 1, 0)], held={p: "h"}, held2={p: "h"}), "hold")
        self.assertFalse(A.in_order("done", False, set(), [(p, 1, 0)], {p: "h"}, {p: "h"}))
        # one chat file beside the profile photo is enough
        files = [(p, 1, 0), (self.A_, 1, 0)]
        both = {p: "h", self.A_: "h"}
        self.assertEqual(self.word(files=files, held=both, held2=both), "clear")

    def test_timed_lines(self):
        """The clock lines: gate age, Mac lag, the backup on the Mac's own clock."""
        import time
        when = dt.datetime(2026, 11, 19, 11, 0)  # naive, as Info.plist gives it: UTC
        self.assertEqual(A.gate_age(when, self.NOW), "60/120 min")
        self.assertEqual(A.gate_age(when.replace(tzinfo=dt.timezone.utc), self.NOW), "60/120 min")
        self.assertEqual(A.gate_age(None, self.NOW), "?")
        mac = dt.datetime(2026, 11, 19, 5, 30, tzinfo=dt.timezone.utc)
        self.assertEqual(A.mac_lag(when, mac), "+5.5 h")
        self.assertEqual(A.mac_lag(when, mac + dt.timedelta(hours=6)), "-0.5 h")
        self.assertEqual((A.mac_lag(None, mac), A.mac_lag(when, None)), ("?", "?"))
        old = os.environ.get("TZ")
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        try:
            self.assertEqual(A.backup_local(when), "2026-11-19 06:00")
            self.assertEqual(A.backup_local(dt.datetime(2026, 11, 20, 2, 0)), "2026-11-19 21:00")
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()
        self.assertRegex(A.backup_local(None), r"^\?$")

    def test_line(self):
        self.assertEqual(A.gate_line("clear", dt.datetime(2026, 11, 19, 9, 33)),
                         "clear · 2026-11-19 09:33 UTC")
        self.assertEqual(A.gate_line("hold", None), "hold")


class RunHarness(unittest.TestCase):
    """main() end to end on a synthetic phone, Mac export, archive and second copy."""

    MEDIA = {"Message/Media/g@g.us/a/1.jpg": (b"one", 1700000000),
             "Message/Media/g@g.us/a/2.thumb": (b"t", 1700000000)}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.root = Path(self.tmp.name)
        self.saved = {k: getattr(A, k) for k in (
            "LOCAL_DIR", "WORK_ROOT", "BACKUP_ROOT", "configured_image", "pick_phone",
            "make_backup", "snapshot_mac_db", "mac_summary", "export_mac", "mac_media_rows")}
        self.env = {k: os.environ.get(k) for k in (
            "CALVAIRE_ARCHIVE_DIR", "CALVAIRE_SECOND_DIR", "CALVAIRE_USE_EXISTING",
            "CALVAIRE_KEEP_BACKUP", "CALVAIRE_VAULT", "CALVAIRE_RCLONE", "CALVAIRE_SEED_LIST")}
        os.environ["CALVAIRE_ARCHIVE_DIR"] = str(t / "archive")
        os.environ["CALVAIRE_SECOND_DIR"] = str(t / "icloud" / "calvaire")
        os.environ["CALVAIRE_KEEP_BACKUP"] = "1"
        for k in ("CALVAIRE_USE_EXISTING", "CALVAIRE_VAULT", "CALVAIRE_RCLONE",
                  "CALVAIRE_SEED_LIST"):
            os.environ.pop(k, None)
        # B3: no vault is always hold, so a run that may clear has a plain folder as its vault
        os.environ["CALVAIRE_VAULT"] = str(t / "vault")
        (t / "icloud").mkdir()
        A.LOCAL_DIR, A.WORK_ROOT, A.BACKUP_ROOT = t / "local", t / "cache", t / "backup"
        A.configured_image = lambda: None
        A.pick_phone = lambda pinned=None: ("PHONE1", False)
        self.media, self.age = dict(self.MEDIA), 0
        A.make_backup = self.fake_backup
        A.snapshot_mac_db = lambda src, dest: dest
        A.mac_summary = lambda db: (1, self.NOW_UTC)
        A.mac_media_rows = lambda db: []
        A.export_mac = self.fake_export

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(A, k, v)
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    NOW_UTC = dt.datetime.now(dt.timezone.utc)

    def fake_backup(self, udid, network):
        import shutil
        folder = A.BACKUP_ROOT / udid
        if folder.exists():
            shutil.rmtree(folder)
        make_phone_backup(folder, self.media)
        when = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - \
            dt.timedelta(seconds=self.age)
        (folder / "Info.plist").write_bytes(plistlib.dumps(
            {"Last Backup Date": when, "Device Name": "phone", "Unique Identifier": udid}))
        (folder / "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "finished"}))

    def fake_export(self, db, work):
        write_export(work / "out", {"g@g.us": chat("group", msg("K1", 1700000000, "hi"))}, {})
        return work / "out"

    def run_main(self, argv=()):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            A.main(list(argv))
        lines = [l for l in out.getvalue().splitlines() if l.strip()]
        return lines[-1], out.getvalue()


class NoVaultTests(RunHarness):
    """B3 (D-29): with no vault set, the full run's word is always hold."""

    def test_no_vault_is_hold(self):
        os.environ.pop("CALVAIRE_VAULT")
        last, out = self.run_main()
        self.assertEqual(last, "hold", out)
        self.assertIn(f"{'vault':<15} · none", out)
        self.assertIn("status          · done", out)
        self.assertIn("held            · archive 2/2 · second 2/2", out)


class RunTests(RunHarness):
    """the full run, with a plain folder as the vault (B3: no vault is hold)."""

    def test_fresh_run_is_clear(self):
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear · 20"), out)
        self.assertTrue(last.endswith(" UTC"))
        second = self.root / "icloud" / "calvaire"
        self.assertEqual((second / "view" / A.DOMAIN / "Message/Media/g@g.us/a/2.thumb")
                         .read_bytes(), b"t")
        self.assertTrue((second / "record" / "chats.json").is_file())
        self.assertTrue((second / "record" / "held.tsv").is_file())
        held = (self.root / "archive/record/held.tsv").read_text().splitlines()
        self.assertEqual(held[1], "g@g.us\t2\t4\t2023-11-14")
        # the kept backup, run again with no phone: hold
        os.environ["CALVAIRE_USE_EXISTING"] = "1"
        last, out = self.run_main()
        self.assertIn("status          · done", out)
        self.assertEqual(last, "hold")

    def test_the_word_stays_the_last_line_after_the_timed_lines(self):
        import re
        last, out = self.run_main()
        lines = [l for l in out.splitlines() if l.strip()]
        self.assertRegex(last, r"^clear · \d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC$")
        self.assertRegex(lines[-2], r"^\d{2}:\d{2}:\d{2} backup local    · \d{4}-\d{2}-\d{2} \d{2}:\d{2}$")
        self.assertTrue(all(re.match(r"^\d{2}:\d{2}:\d{2} ", l) for l in lines[:-1]), out)
        self.assertRegex(out, r"gate age        · -?\d+/120 min")
        self.assertRegex(out, r"mac             · 1 · \d{4}-\d{2}-\d{2} · lag [+-]\d+\.\d h")
        self.assertRegex(out, r"backup          · phone · \d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC\n")
        # hold: no local time line, the word alone at the end
        self.age = 3 * 3600
        last, out = self.run_main()
        self.assertEqual(last, "hold")
        self.assertNotIn("backup local", out)

    def test_old_backup_is_hold(self):
        self.age = 3 * 3600
        self.assertEqual(self.run_main()[0], "hold")

    def test_empty_backup_is_hold(self):
        self.media = {}
        self.assertEqual(self.run_main()[0], "hold")

    def test_failed_copy_is_hold(self):
        real = A.PhoneBackup.extract

        def flaky(phone, rel, dest):
            if rel.endswith("1.jpg"):
                raise TypeError("no key")
            return real(phone, rel, dest)
        A.PhoneBackup.extract = flaky
        try:
            last, out = self.run_main()
        finally:
            A.PhoneBackup.extract = real
        self.assertIn("failed 1", out)
        self.assertEqual(last, "hold")

    def test_no_second_copy_is_hold(self):
        os.environ["CALVAIRE_SECOND_DIR"] = str(self.root / "no-icloud" / "calvaire")
        last, out = self.run_main()
        self.assertIn("status          · done", out)
        self.assertEqual(last, "hold")

    def test_unreadable_sizes_are_hold(self):
        real = A.PhoneBackup.media

        def no_sizes(phone):
            return [(rel, A.UNKNOWN_SIZE, when) for rel, _, when in real(phone)]
        A.PhoneBackup.media = no_sizes
        try:
            last, out = self.run_main()
        finally:
            A.PhoneBackup.media = real
        self.assertEqual(last, "hold")
        self.assertFalse(any((self.root / "archive").rglob("*.jpg")))

    def fake_free(self, archive_gb):
        archive = self.root / "archive"
        return lambda p: archive_gb if Path(p) == archive or archive in Path(p).parents else 400.0

    def test_a_full_mac_is_hold_before_any_backup(self):
        """The image has room, the Mac has 3 GB: disk-full before any backup or copy."""
        called = []
        A.make_backup = lambda udid, network: called.append(udid)
        with mock.patch.object(A, "free_gb", self.fake_free(3.0)):
            last, out = self.run_main()
        self.assertEqual(last, "hold")
        self.assertIn("free mac        · 3.0 GB", out)
        self.assertIn("status          · disk-full", out)
        self.assertEqual(called, [])
        self.assertFalse(any((self.root / "archive").rglob("*.jpg")))

    def test_the_new_media_must_leave_the_floor_free(self):
        """5 GB free passes the floor, but not the floor plus the new media."""
        with mock.patch.object(A, "free_gb", self.fake_free(float(A.MIN_FREE_GB))):
            last, out = self.run_main()
        self.assertEqual(last, "hold")
        self.assertIn("status          · disk-full", out)
        self.assertFalse(any((self.root / "archive").rglob("*.jpg")))

    def test_owed_tsv_counts_each_media_folder(self):
        new, sep25 = 1780000000, A.OWED_BEFORE
        files = [("Message/Media/a@g.us/x/1.jpg", 10, new),           # unlinked, new date
                 ("Message/Media/a@g.us/x/2.jpg", 20, new),           # linked, new
                 ("Message/Media/b@g.us/x/1.jpg", 5, 0),              # linked, date 0: old
                 ("Message/Media/b@g.us/x/2.thumb", 1, sep25 - 1),    # linked thumb, old
                 ("Message/Media/c@g.us/x/1.jpg", 7, new),            # linked, new
                 ("Message/Media/c@g.us/x/2.jpg", A.UNKNOWN_SIZE, sep25),  # linked, new
                 ("Media/Profile/p.jpg", 99, 0)]                       # not a media folder
        linked = {f[0] for f in files} - {"Message/Media/a@g.us/x/1.jpg"}
        path = self.root / "owed.tsv"
        self.assertEqual(A.write_owed(path, files, linked), (2, 36))
        rows = path.read_text().splitlines()
        self.assertEqual(rows, [
            "folder\tfiles\tbytes\tunlinked\tbefore_sep25\toldest",
            "a@g.us\t2\t30\t1\t0\t2026-05-28",
            "c@g.us\t2\t7\t0\t0\t2025-09-01",
            "b@g.us\t2\t6\t0\t2\t2025-08-31"])
        self.assertFalse(path.with_name("owed.tsv.part").exists())

    def test_owed_in_the_run_and_the_word_is_unchanged(self):
        last, out = self.run_main()
        self.assertRegex(last, r"^clear · \d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC$")
        self.assertIn("owed            · 1 · 0.0 GB", out)
        owed = self.root / "archive/record/owed.tsv"
        self.assertEqual(owed.read_text().splitlines()[1], "g@g.us\t2\t4\t2\t2\t2023-11-14")
        # any error: no owed.tsv, `owed · ?`, the word as it was
        with mock.patch.object(A, "write_owed", side_effect=OSError("x")):
            last, out = self.run_main()
        self.assertIn("owed            · ?", out)
        self.assertFalse(owed.exists())
        self.assertRegex(last, r"^clear · \d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC$")

    def test_compact_only_when_the_backup_was_deleted(self):
        calls = []

        def run(args, **kw):
            calls.append(args[1])
            return mock.Mock(returncode=0)
        with mock.patch.object(A.subprocess, "run", run):
            A.detach_image(self.root / "mnt", self.root / "img.sparsebundle", compact=False)
            self.assertEqual(calls, ["detach"])
            A.detach_image(self.root / "mnt", self.root / "img.sparsebundle")
            self.assertEqual(calls, ["detach", "detach", "compact"])
        # the run: a kept backup is never compacted, a deleted one is
        mount = self.root / "mnt"
        mount.mkdir()
        seen = []
        A.configured_image = lambda: self.root / "img.sparsebundle"
        with mock.patch.object(A, "attach_image", lambda image: mount), \
                mock.patch.object(A, "detach_image",
                                  lambda m, i, compact=True: seen.append(compact)):
            last, out = self.run_main()
            self.assertTrue(last.startswith("clear"), out)
            os.environ.pop("CALVAIRE_KEEP_BACKUP")
            last, out = self.run_main()
            self.assertIn("backup          · deleted", out)
        self.assertEqual(seen, [False, True])

    def test_a_locked_work_folder_holds_then_the_next_run_goes_on(self):
        """A lock in the work folder: hold, the marker kept, and a run after the lock clears."""
        work = self.root / "backup-work"
        locked = work / "lock"
        locked.mkdir(parents=True)
        (work / A.WORK_MARKER).touch()
        (locked / "f").write_text("x")
        locked.chmod(0o500)
        try:
            last, out = self.run_main()
            self.assertEqual(last, "hold")
            self.assertIn("status          · work-dir-not-wiped", out)
            self.assertTrue((work / A.WORK_MARKER).is_file())
        finally:
            locked.chmod(0o700)
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear"), out)

    def test_an_unremovable_work_file_still_detaches_and_prints_the_word(self):
        """An immutable file in the work folder: hold, a status, detach, a runs row, the marker."""
        import stat
        mount = self.root / "mnt"
        work = mount / "backup-work"
        work.mkdir(parents=True)
        (work / A.WORK_MARKER).touch()
        stuck = work / "stuck"
        stuck.write_text("x")
        os.chflags(stuck, stat.UF_IMMUTABLE)
        seen = []
        A.configured_image = lambda: self.root / "img.sparsebundle"
        try:
            with mock.patch.object(A, "attach_image", lambda image: mount), \
                    mock.patch.object(A, "detach_image",
                                      lambda m, i, compact=True: seen.append("detach")):
                last, out = self.run_main()
        finally:
            os.chflags(stuck, 0)
        self.assertEqual(last, "hold")
        self.assertIn("status          · work-dir-not-wiped", out)
        self.assertEqual(seen, ["detach"])
        rows = (self.root / "archive/record/runs.tsv").read_text().splitlines()
        self.assertEqual(rows[-1].split("\t")[1], "work-dir-not-wiped")
        self.assertTrue((work / A.WORK_MARKER).is_file())

    def test_a_work_folder_kept_after_a_good_run_is_hold(self):
        """The end-of-run wipe leaves the folder: a mark, and the word is hold."""
        real = A.wipe_work
        calls = []

        def second_wipe_fails(work):
            calls.append(work)
            if len(calls) == 1:
                real(work)
        with mock.patch.object(A, "wipe_work", second_wipe_fails):
            last, out = self.run_main()
        self.assertEqual(last, "hold")
        self.assertIn("work            · kept", out)
        self.assertIn("status          · done-work-kept", out)

    def run_main_code(self):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = A.main([])
        lines = [l for l in out.getvalue().splitlines() if l.strip()]
        return code, lines[-1], out.getvalue()

    def test_ctrl_c_in_the_detach_still_prints_hold(self):
        """Ctrl-C during the compact: hold as the last line, status interrupted, code 130."""
        os.environ.pop("CALVAIRE_KEEP_BACKUP")
        mount = self.root / "mnt"
        mount.mkdir()

        def detach(m, i, compact=True):
            raise KeyboardInterrupt
        A.configured_image = lambda: self.root / "img.sparsebundle"
        with mock.patch.object(A, "attach_image", lambda image: mount), \
                mock.patch.object(A, "detach_image", detach):
            code, last, out = self.run_main_code()
        self.assertEqual(last, "hold")
        self.assertEqual(code, 130)
        self.assertIn("status          · interrupted", out)
        rows = (self.root / "archive/record/runs.tsv").read_text().splitlines()
        self.assertEqual(rows[-1].split("\t")[1], "interrupted")

    def test_an_error_in_the_end_wipe_still_prints_hold(self):
        real = A.wipe_work
        calls = []

        def second_wipe_raises(work):
            calls.append(work)
            if len(calls) > 1:
                raise PermissionError(13, "x")
            real(work)
        with mock.patch.object(A, "wipe_work", second_wipe_raises):
            code, last, out = self.run_main_code()
        self.assertEqual(last, "hold")
        self.assertEqual(code, 1)
        self.assertIn("work            · error-PermissionError", out)

    def test_an_error_after_the_gate_still_prints_hold(self):
        """A line between the gate and the word fails: the word is hold, never a stale clear."""
        with mock.patch.object(A, "unheld_line", side_effect=RuntimeError("x")):
            code, last, out = self.run_main_code()
        self.assertEqual(last, "hold")
        self.assertEqual(code, 1)
        self.assertIn("end             · error-RuntimeError", out)

    def test_an_unreadable_config_is_hold_in_both_modes(self):
        """config.json torn: the last line is hold, and nothing is made under the backup path."""
        (self.root / "local").mkdir()
        (self.root / "local" / "config.json").write_text("{not json")
        last, out = self.run_main()
        self.assertEqual(last, "hold")
        self.assertIn("status          · error-SystemExit", out)
        last, out = self.run_main(["--messages-only"])
        self.assertEqual(last, "hold")
        self.assertFalse((self.root / "backup").exists())
        self.assertFalse((self.root / "archive").exists())
        # unreadable at import: BACKUP_ROOT is None, the run stops on it
        (self.root / "local" / "config.json").unlink()
        A.BACKUP_ROOT = None
        last, out = self.run_main()
        self.assertEqual(last, "hold")
        self.assertIn("status          · config-unreadable", out)

    def test_an_unreadable_config_never_stops_the_import(self):
        import subprocess
        import sys
        local = self.root / "l2"
        local.mkdir()
        (local / "config.json").write_text("{not json")
        env = {k: v for k, v in os.environ.items() if k != "CALVAIRE_BACKUP_DIR"}
        env["CALVAIRE_LOCAL_DIR"] = str(local)
        r = subprocess.run([sys.executable, "-c", "import archive; print(archive.BACKUP_ROOT)"],
                           cwd=Path(A.__file__).parent, env=env, capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "None"), r.stderr)

    def test_a_stop_is_hold(self):
        A.pick_phone = lambda pinned=None: (_ for _ in ()).throw(A.Stop("no-phone"))
        last, out = self.run_main()
        self.assertIn("no-phone", out)
        self.assertEqual(last, "hold")

    def test_messages_only_adds_texts_and_is_never_clear(self):
        """No phone, no backup, no image: new texts from the Mac, one word at the end."""
        self.assertTrue(self.run_main()[0].startswith("clear"))
        local = (self.root / "local" / "local.json").read_text()
        state = (self.root / "archive/record/state.json").read_text()
        media = sorted(p.name for p in (self.root / "archive/view").rglob("*.jpg"))

        from unittest import mock

        def boom(*a, **k):
            raise AssertionError("the phone was touched")
        A.export_mac = lambda db, work: (write_export(work / "out", {
            "g@g.us": chat("group", msg("K1", 1700000000, "hi"),
                           msg("K2", 1700000100, "new text"))}, {}), work / "out")[1]
        os.environ["CALVAIRE_MESSAGES_ONLY"] = "1"
        try:
            with mock.patch.object(A, "pick_phone", boom), \
                    mock.patch.object(A, "make_backup", boom), \
                    mock.patch.object(A, "attach_image", boom), \
                    mock.patch.object(A, "newest_backup", boom), \
                    mock.patch.object(A, "PhoneBackup", boom):
                last, out = self.run_main()
        finally:
            os.environ.pop("CALVAIRE_MESSAGES_ONLY", None)
        self.assertEqual(last, "hold")
        self.assertIn("status          · done-messages", out)
        record = json.loads((self.root / "archive/record/chats.json").read_text())
        self.assertEqual(len(record["g@g.us"]["messages"]), 2)
        # the phone's facts stay as the last real backup left them
        self.assertEqual((self.root / "archive/record/state.json").read_text(), state)
        was, now = json.loads(local), json.loads(
            (self.root / "local" / "local.json").read_text())
        self.assertEqual(now["device"], was["device"])
        self.assertEqual(now["last_backup"], was["last_backup"])
        self.assertEqual(now["messages"], 2)
        self.assertEqual(sorted(p.name for p in (self.root / "archive/view").rglob("*.jpg")),
                         media)
        rows = (self.root / "archive/record/runs.tsv").read_text().splitlines()
        self.assertTrue(rows[-1].split("\t")[1] == "done-messages")

    def test_messages_only_stops_when_the_record_shrank(self):
        """The Mac guard still holds in this mode."""
        self.run_main()
        (self.root / "archive/record/chats.json").unlink()
        os.environ["CALVAIRE_MESSAGES_ONLY"] = "1"
        try:
            last, out = self.run_main()
        finally:
            os.environ.pop("CALVAIRE_MESSAGES_ONLY", None)
        self.assertIn("record-missing", out)
        self.assertEqual(last, "hold")


class PlacesTests(unittest.TestCase):
    def test_archive_dir_env_then_config(self):
        from unittest import mock
        with mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.object(A, "load_config", return_value={"archive_dir": "~/calvaire"}):
            os.environ.pop("CALVAIRE_ARCHIVE_DIR", None)
            self.assertEqual(A.archive_dir(), Path.home() / "calvaire")
            os.environ["CALVAIRE_ARCHIVE_DIR"] = "/tmp/elsewhere"
            self.assertEqual(A.archive_dir(), Path("/tmp/elsewhere"))

    def test_a_long_log_key_never_runs_into_the_dot(self):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            A.log("messages_before", 3)
            A.log("status", "done")
        lines = out.getvalue().splitlines()
        self.assertRegex(lines[0], r"^\d{2}:\d{2}:\d{2} messages_before +· 3$")
        self.assertEqual(lines[1][9:], f"{'status':<16}· done")

    def test_the_work_root_and_its_lock_follow_their_env(self):
        """CALVAIRE_WORK_ROOT moves the work root (and the lock); without it the
        place is the one it always was. Read in a fresh python, at import."""
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as t:
            env = {**os.environ, "HOME": t, "CALVAIRE_WORK_ROOT": f"{t}/w"}
            ask = [sys.executable, "-c", "import archive; print(archive.WORK_ROOT)"]
            here = Path(__file__).resolve().parent
            got = subprocess.run(ask, cwd=here, env=env, capture_output=True, text=True)
            self.assertEqual(got.stdout.strip(), f"{t}/w", got.stderr)
            env.pop("CALVAIRE_WORK_ROOT")
            got = subprocess.run(ask, cwd=here, env=env, capture_output=True, text=True)
            self.assertEqual(got.stdout.strip(), f"{t}/Library/Caches/calvaire", got.stderr)


# ---------- the vault (brief 2026-11-20) ----------

import contextlib
import hashlib
import io
import shutil
import tarfile

RCLONE = shutil.which("rclone") or "/opt/homebrew/bin/rclone"


def sha(b):
    return hashlib.sha256(b).hexdigest()


def stand_in(folder, fail_copyto=False, bad_cat=False, fail=()):
    """A stand-in rclone named by CALVAIRE_RCLONE: it logs each verb, can fail
    every upload, or give back other bytes of the same size."""
    script = folder / "rclone-stand-in"
    # a record file goes up with copyto too (fix 4): it logs as copyto-record, so a
    # count of copyto is a count of bundle uploads
    lines = ["#!/bin/sh", 'v="$1"',
             'case "$1 $*" in "copyto "*/record/*) v=copyto-record ;; esac',
             f'echo "$v" >> "{folder}/verbs.log"']
    if fail_copyto:
        lines.append('[ "$1" = copyto ] && exit 1')
    for verb in fail:
        lines.append(f'[ "$1" = {verb} ] && exit 1')
    if bad_cat:
        lines.append(f'if [ "$1" = cat ]; then "{RCLONE}" "$@" | LC_ALL=C tr "a-z" "b-za"; exit 0; fi')
    lines.append(f'exec "{RCLONE}" "$@"')
    script.write_text("\n".join(lines) + "\n")
    script.chmod(0o755)
    return script


class VaultBase(unittest.TestCase):
    """an archive, a plain folder as the vault, the outbox in a temp LOCAL_DIR."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.root = Path(self.tmp.name)
        self.archive = t / "archive"
        (self.archive / "record").mkdir(parents=True)
        self.vault = str(t / "vault")
        self.saved = {k: getattr(A, k) for k in ("LOCAL_DIR", "BUNDLE_CAP", "is_placeholder",
                                                 "WORK_ROOT")}
        A.LOCAL_DIR, A.WORK_ROOT = t / "local", t / "cache"
        self.env = {k: os.environ.get(k) for k in ("CALVAIRE_RCLONE", "CALVAIRE_SEED_LIST")}
        for k in self.env:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(A, k, v)
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def media(self, rel, content, listed=True):
        """A media file at its phone path, with its hashes.tsv row."""
        p = self.archive / "view" / A.DOMAIN / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
        if listed:
            A.append_hashes(self.archive / "record" / A.HASHES, {rel: (len(content), sha(content))})
        return f"view/{A.DOMAIN}/{rel}"

    def step(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return A.vault_step(self.archive, self.vault)

    def ledger(self):
        return A.read_ledger(self.archive / "record" / A.VAULT_LEDGER)[1]

    def bundles(self):
        b = Path(self.vault) / "bundles"
        return sorted(p.name for p in b.iterdir()) if b.is_dir() else []

    def outbox(self):
        box = A.LOCAL_DIR / "outbox"
        return sorted(p.name for p in box.iterdir()) if box.is_dir() else []

    def index_of(self, name):
        with tarfile.open(Path(self.vault) / "bundles" / name) as tar:
            names = tar.getnames()
            index = A.parse_index(tar.extractfile(names[0]).read())
        return names, index

    def verbs(self):
        log = self.root / "verbs.log"
        return log.read_text().split() if log.exists() else []


class VaultStepTests(VaultBase):
    def test_pending_files_become_one_bundle_and_ledger_rows(self):
        a = self.media("Message/Media/g@g.us/a/1.jpg", b"one")
        b = self.media("Message/Media/g@g.us/a/2.jpg", b"two!")
        sent, n, failed, record_ok = self.step()
        self.assertEqual((sent, n, failed, record_ok), (1, 2, [], True))
        [name] = self.bundles()
        self.assertRegex(name, A.BUNDLE_NAME)
        names, index = self.index_of(name)
        self.assertEqual(names, [A.INDEX_NAME, a, b])  # the index first, then sorted
        self.assertEqual(index, [(a, 3, sha(b"one")), (b, 4, sha(b"two!"))])
        self.assertEqual(self.ledger(), {a: (3, sha(b"one")), b: (4, sha(b"two!"))})
        rows = (self.archive / "record" / A.VAULT_LEDGER).read_text().splitlines()
        self.assertEqual(rows[0], f"#\t{self.vault}")
        self.assertTrue(all(r.endswith("\t" + name) for r in rows[1:]))
        self.assertEqual(self.outbox(), [])
        self.assertEqual(oct((A.LOCAL_DIR / "outbox").stat().st_mode & 0o777), "0o700")
        # the record went to the vault too, without chats.prev.json
        self.assertTrue((Path(self.vault) / "record" / A.VAULT_LEDGER).is_file())
        # a second step: nothing pending, no bundle
        self.assertEqual(self.step()[:3], (0, 0, []))
        self.assertEqual(self.bundles(), [name])

    def test_a_ledger_line_that_does_not_decode_hides_no_later_row(self):
        """Good row, a row cut inside a letter, good row: both read, no bundle sent again."""
        a = self.media("Message/Media/g@g.us/a/1.jpg", b"one")
        self.step()
        with open(self.archive / "record" / A.VAULT_LEDGER, "ab") as f:
            f.write("view/x/café".encode()[:-1] + b"\n")
        b = self.media("Message/Media/g@g.us/a/2.jpg", b"two!")
        self.step()
        self.assertEqual(set(self.ledger()), {a, b})
        before = self.bundles()
        self.assertEqual(self.step()[:3], (0, 0, []))
        self.assertEqual(self.bundles(), before)

    def test_a_size_of_unicode_digits_never_raises_and_heals(self):
        """'1²' and '١' pass str.isdigit. A damaged ledger row proves nothing: its
        path is sent again and held; an unrelated one blocks nothing."""
        a = self.media("Message/Media/g@g.us/a/1.jpg", b"one")
        self.step()
        ledger = self.archive / "record" / A.VAULT_LEDGER
        rows = ledger.read_text().split("\n")
        name = rows[1].split("\t")[3]
        # the only row of `a` is damaged; an unrelated damaged row too
        rows[1] = rows[1].replace("\t3\t", "\t3²\t")
        ledger.write_text("\n".join(rows) + f"view/x/other\t١\t{sha(b'x')}\t{name}\n")
        self.assertEqual(self.ledger(), {})
        sent, n, failed, _ = self.step()
        self.assertEqual((sent, n, failed), (1, 1, []))
        self.assertEqual(self.ledger(), {a: (3, sha(b"one"))})
        self.assertEqual(self.step()[:3], (0, 0, []))

    def test_a_damaged_ledger_or_bundle_row_with_other_hashes_is_conflict(self):
        ledger = self.archive / "record" / A.VAULT_LEDGER
        name = "20261120T000000Z-01-abcdefabcdef.tar"
        ha, hb, s1, s2 = sha(b"a"), sha(b"b"), "c" * 40, "d" * 40
        ledger.write_text(f"#\t{self.vault}\nview/p\t1\t{ha}\tloose\nview/p\t1²\t{ha}\tloose\n"
                          f"view/q\t1\t{ha}\tloose\nview/q\t١\t{hb}\tloose\n"
                          f"view/r\t1²\t{ha}\tloose\n")
        self.assertEqual(self.ledger(), {"view/p": (1, ha), "view/q": A.CONFLICT})
        (self.archive / "record" / A.BUNDLES_FILE).write_text(
            f"{name}\t9\t{ha}\t{s1}\n{name}\t9²\t{ha}\t{s1}\n"
            f"x{name}\t9\t{ha}\t{s1}\nx{name}\t١\t{ha}\t{s2}\ny{name}\t1²\t{ha}\t{s1}\n")
        self.assertEqual(A.read_bundles(self.archive), {name: (9, ha, s1), f"x{name}": A.CONFLICT})

    def test_an_outbox_bundle_with_a_unicode_digit_size_goes_to_bad(self):
        for size in ("1²", "١"):
            self.assertIsNone(A.parse_index(f"view/a\t{size}\t{sha(b'a')}\n".encode()))
        data = f"view/a\t1²\t{sha(b'a')}\n".encode()
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as t:
            info = tarfile.TarInfo(A.INDEX_NAME)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
        raw = buf.getvalue()
        box = A.outbox_dir()
        tar = box / f"20261120T000000Z-01-{sha(raw)[:12]}.tar"
        tar.write_bytes(raw)
        a = self.media("Message/Media/g@g.us/a/1.jpg", b"one")
        sent, n, failed, _ = self.step()
        self.assertEqual((sent, n, failed), (1, 1, []))
        self.assertTrue((box / "bad" / tar.name).is_file())
        self.assertIn(a, self.ledger())

    def test_a_ledger_row_cut_in_its_where_is_pending_again_and_heals(self):
        """A crash cut the last row 10 letters into its bundle name: never held."""
        a = self.media("Message/Media/g@g.us/a/1.jpg", b"one")
        self.step()
        ledger = self.archive / "record" / A.VAULT_LEDGER
        text = ledger.read_text()
        cut = text.rstrip("\n")
        cut = cut[:cut.rindex("\t") + 11]
        ledger.write_text(cut)
        self.assertNotIn(a, self.ledger())
        self.assertNotIn(a, A.ledger_wheres(self.archive))
        self.step()  # pending again: bundled and proven again
        self.assertIn(a, self.ledger())
        self.assertTrue(all(A.BUNDLE_NAME.fullmatch(w) for w in A.ledger_wheres(self.archive)[a]))
        rows = [(a, sha(b"one"))]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(A.vault_still_holds(self.archive, self.vault, rows))

    def test_the_record_copy_leaves_the_prev_record_out(self):
        (self.archive / "record" / "chats.json").write_text("{}")
        (self.archive / "record" / "chats.prev.json").write_text("{}")
        (self.archive / "record" / "x.part").write_text("{}")
        self.step()
        rec = Path(self.vault) / "record"
        self.assertTrue((rec / "chats.json").is_file())
        self.assertFalse((rec / "chats.prev.json").exists())
        self.assertFalse((rec / "x.part").exists())

    def test_the_record_copy_is_add_only(self):
        rec = self.archive / "record"
        (rec / "chats.json").write_text("{big record}")
        os.environ["CALVAIRE_RCLONE"] = str(stand_in(self.root))
        self.step()
        sent = self.verbs().count("copyto-record")
        self.step()  # nothing changed: nothing goes up again
        self.assertEqual(self.verbs().count("copyto-record"), sent)
        (rec / "chats.json").write_text("{small}")
        self.step()
        vrec = Path(self.vault) / "record"
        self.assertEqual((vrec / "chats.json").read_text(), "{big record}")
        dated = [p.read_text() for p in vrec.glob("chats.*.json")]
        self.assertEqual(dated, ["{small}"])
        (rec / "chats.json").write_text("{a bigger record}")
        self.step()
        self.assertEqual((vrec / "chats.json").read_text(), "{a bigger record}")

    def clock(self):
        return SecondCopyTests.clock(self)

    def test_a_shrunk_record_gets_one_dated_copy_in_the_vault(self):
        rec = self.archive / "record"
        (rec / "held.tsv").write_text("a big held list")
        self.step()
        (rec / "held.tsv").write_text("small")
        with self.clock():
            for _ in range(3):
                self.step()
        vrec = Path(self.vault) / "record"
        dated = sorted(vrec.glob("held.*.tsv"))
        self.assertEqual([p.read_text() for p in dated], ["small"])
        self.assertEqual((vrec / "held.tsv").read_text(), "a big held list")

    def test_a_dated_vault_sibling_with_other_bytes_still_gets_a_copy(self):
        rec = self.archive / "record"
        (rec / "held.tsv").write_text("a big held list")
        self.step()
        (rec / "held.tsv").write_text("small")
        vrec = Path(self.vault) / "record"
        (vrec / "held.2026-11-20T090000.tsv").write_text("SMALL")  # same size, other bytes
        os.environ["CALVAIRE_RCLONE"] = str(stand_in(self.root))
        with self.clock():
            self.step()
            self.assertEqual(sorted(p.read_text() for p in vrec.glob("held.*.tsv")),
                             ["SMALL", "small"])
            # no sha1 from the vault: never taken as the same bytes
            sent = self.verbs().count("copyto-record")
            with mock.patch.object(A, "rclone_list", lambda path, sha1=False: {
                    p.name: (p.stat().st_size, "") for p in vrec.iterdir()}):
                self.assertTrue(A.copy_record(self.archive, self.vault))
        self.assertEqual(self.verbs().count("copyto-record"), sent + 1)
        self.assertEqual(len(list(vrec.glob("held.*.tsv"))), 3)

    def test_the_cap_splits_and_a_big_file_gets_its_own_bundle(self):
        A.BUNDLE_CAP = 10
        small = [self.media(f"Message/Media/g@g.us/a/{i}.jpg", b"abcd") for i in range(3)]
        big = self.media("Message/Media/g@g.us/a/9.mp4", b"x" * 25)
        sent, n, failed, _ = self.step()
        self.assertEqual((sent, n, failed), (3, 4, []))
        members = sorted(self.index_of(name)[0][1:] for name in self.bundles())
        self.assertEqual(members, sorted([small[:2], small[2:], [big]]))

    def test_never_a_page_a_temp_file_a_link_or_a_stub(self):
        keep = self.media("Message/Media/g@g.us/a/1.jpg", b"one")
        view = self.archive / "view"
        (view / "chat.html").write_text("<p>page</p>")
        (view / "sub").mkdir()
        (view / "sub" / "inner.html").write_text("<p>kept</p>")  # not a top-level page
        (view / A.DOMAIN / A.TMP_NAME).write_bytes(b"temp")
        (view / ".DS_Store").write_bytes(b"ds")
        secret = self.root / "outside.txt"
        secret.write_text("not the archive's")
        (view / "link.jpg").symlink_to(secret)
        outside = self.root / "outdir"
        outside.mkdir()
        (outside / "x.jpg").write_bytes(b"x")
        (view / "linkdir").symlink_to(outside)
        stub = self.media("Message/Media/g@g.us/a/stub.jpg", b"stub")
        A.is_placeholder = lambda path: Path(path).name == "stub.jpg"
        real_sha = A.sha256_file

        def guarded(path):
            if Path(path).name == "stub.jpg":
                raise AssertionError("a stub was read")
            return real_sha(path)
        with mock.patch.object(A, "sha256_file", guarded):
            self.step()
        self.assertEqual(set(self.ledger()), {keep, "view/sub/inner.html"})
        self.assertNotIn(stub, self.ledger())

    def test_a_file_that_differs_from_hashes_tsv_is_left_out(self):
        good = self.media("Message/Media/g@g.us/a/1.jpg", b"one")
        bad = self.media("Message/Media/g@g.us/a/2.jpg", b"two")
        (self.archive / bad).write_bytes(b"twx")  # other bytes than hashes.tsv says
        sent, n, failed, _ = self.step()
        self.assertEqual((sent, n, failed), (1, 1, [bad]))
        self.assertEqual(set(self.ledger()), {good})

    def test_a_failed_upload_writes_no_row_and_heals_with_no_second_bundle(self):
        a = self.media("Message/Media/g@g.us/a/1.jpg", b"one")
        os.environ["CALVAIRE_RCLONE"] = str(stand_in(self.root, fail_copyto=True))
        sent, n, failed, _ = self.step()
        self.assertEqual((sent, n, self.ledger(), self.bundles()), (0, 0, {}, []))
        [waiting] = self.outbox()
        # more files arrive; the waiting bundle goes first, and no other is made
        # while it is not proven
        self.media("Message/Media/g@g.us/a/2.jpg", b"two")
        self.step()
        self.assertEqual(self.outbox(), [waiting])
        self.assertEqual(self.verbs().count("copyto"), 2)  # the waiting one, twice
        os.environ["CALVAIRE_RCLONE"] = RCLONE
        sent, n, failed, _ = self.step()
        self.assertEqual(self.outbox(), [])
        self.assertEqual(len(self.bundles()), 2)
        self.assertIn(waiting, self.bundles())
        self.assertEqual(self.index_of(waiting)[0], [A.INDEX_NAME, a])  # 1.jpg once only
        self.assertEqual(len(self.ledger()), 2)

    def test_the_vault_gives_back_other_bytes_no_row(self):
        self.media("Message/Media/g@g.us/a/1.jpg", b"one")
        os.environ["CALVAIRE_RCLONE"] = str(stand_in(self.root, bad_cat=True))
        sent, n, failed, _ = self.step()
        self.assertEqual((sent, self.ledger()), (0, {}))
        self.assertEqual(len(self.outbox()), 1)
        self.assertEqual(len(self.bundles()), 1)  # it is there, but not proven

    def test_a_crash_after_the_upload_heals_without_a_second_upload(self):
        a = self.media("Message/Media/g@g.us/a/1.jpg", b"one")
        with mock.patch.object(A, "append_ledger", side_effect=RuntimeError("killed")):
            with self.assertRaises(RuntimeError):
                self.step()
        [waiting] = self.outbox()
        self.assertEqual(self.bundles(), [waiting])
        self.assertEqual(self.ledger(), {})
        os.environ["CALVAIRE_RCLONE"] = str(stand_in(self.root))
        self.step()
        self.assertNotIn("copyto", self.verbs())  # proven as it is in the vault
        self.assertEqual(self.ledger(), {a: (3, sha(b"one"))})
        self.assertEqual((self.outbox(), self.bundles()), ([], [waiting]))

    def test_a_cut_build_leaves_nothing_and_is_built_again(self):
        self.media("Message/Media/g@g.us/a/1.jpg", b"one")
        box = A.outbox_dir()
        (box / "20261120T000000Z-01.tar.part").write_bytes(b"half")
        self.step()
        self.assertEqual(self.outbox(), [])
        self.assertEqual(len(self.bundles()), 1)

    def test_a_bundle_with_ledger_rows_is_never_sent_again(self):
        """Ruling 2: once a row points at a bundle, it is never sent or replaced."""
        self.media("Message/Media/g@g.us/a/1.jpg", b"one")
        self.step()
        [name] = self.bundles()
        in_vault = Path(self.vault) / "bundles" / name
        good = in_vault.read_bytes()
        # a crash after the rows and before the outbox file went: it is back
        box = A.LOCAL_DIR / "outbox"
        (box / name).write_bytes(good)
        # and the vault's copy went bad
        in_vault.write_bytes(good[:-1] + b"!")
        os.environ["CALVAIRE_RCLONE"] = str(stand_in(self.root))
        self.step()
        self.assertNotIn("copyto", self.verbs())
        self.assertEqual(in_vault.read_bytes()[-1:], b"!")  # never replaced
        self.assertEqual(self.outbox(), [name])  # waits for a hand
        # the vault's copy is good again: proven, the outbox file goes, still no upload
        in_vault.write_bytes(good)
        self.step()
        self.assertNotIn("copyto", self.verbs())
        self.assertEqual(self.outbox(), [])

    def test_a_damaged_outbox_file_is_never_sent(self):
        self.media("Message/Media/g@g.us/a/1.jpg", b"one")
        os.environ["CALVAIRE_RCLONE"] = str(stand_in(self.root, fail_copyto=True))
        self.step()
        [name] = self.outbox()
        p = A.LOCAL_DIR / "outbox" / name
        damaged = p.read_bytes()[:-1] + b"!"
        p.write_bytes(damaged)
        os.environ["CALVAIRE_RCLONE"] = RCLONE
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            A.vault_step(self.archive, self.vault)
        # moved aside, never deleted and never sent; it no longer blocks a new bundle
        self.assertIn("· bad 1", out.getvalue())
        self.assertEqual(self.outbox(), ["bad"])
        self.assertEqual((A.LOCAL_DIR / "outbox" / "bad" / name).read_bytes(), damaged)
        self.assertEqual(len(self.bundles()), 1)
        self.assertNotEqual((Path(self.vault) / "bundles" / self.bundles()[0]).read_bytes(),
                            damaged)
        self.assertEqual(len(self.ledger()), 1)

    def test_a_name_the_check_refuses_is_never_bundled_and_counts_as_failed(self):
        good = self.media("Message/Media/g@g.us/a/1.jpg", b"one")
        odd = self.media("Message/Media/g@g.us/a/x\ry.jpg", b"odd")
        back = self.media("Message/Media/g@g.us/a/a\\b.jpg", b"back")  # a backslash is fine
        sent, n, failed, _ = self.step()
        self.assertEqual(failed, [odd])
        self.assertEqual(set(self.ledger()), {good, back})

    def test_rclone_runs_only_copy_verbs(self):
        for verb in ("sync", "move", "moveto", "delete", "deletefile", "purge", "rmdir",
                     "rmdirs", "dedupe", "cleanup", "bisync", "touch", "mkdir"):
            with self.assertRaises(A.Stop) as cm:
                A.rclone_args(verb, ())
            self.assertEqual(cm.exception.status, "rclone-verb")
        args = A.rclone_args("copy", ("a", "b"))
        self.assertEqual(args[1], "copy")
        for flag in ("--retries", "--low-level-retries",
                     "--protondrive-replace-existing-draft=true"):
            self.assertIn(flag, args)
        # every call in the code goes through rclone_args
        text = Path(A.__file__).read_text()
        self.assertEqual(text.count("subprocess.run(cmd") + text.count("Popen(cmd"), 2)
        self.assertEqual(text.count("cmd = rclone_args("), 2)


class LedgerTests(VaultBase):
    def test_two_hashes_for_one_path_is_never_held(self):
        p = self.media("Message/Media/g@g.us/a/1.jpg", b"one")
        A.append_ledger(self.archive, self.vault, {p: (3, sha(b"one"), "loose")})
        self.assertTrue(A.holds(self.ledger(), p, sha(b"one")))
        A.append_ledger(self.archive, self.vault, {p: (3, "0" * 64, "loose")})
        self.assertEqual(self.ledger()[p], A.CONFLICT)
        self.assertFalse(A.holds(self.ledger(), p, sha(b"one")))

    def test_the_first_line_names_the_vault_and_another_vault_stops(self):
        p = self.media("Message/Media/g@g.us/a/1.jpg", b"one")
        self.step()
        first = (self.archive / "record" / A.VAULT_LEDGER).read_text().splitlines()[0]
        self.assertEqual(first, f"#\t{self.vault}")
        other = str(self.root / "other-vault")
        with self.assertRaises(A.Stop) as cm:
            with contextlib.redirect_stdout(io.StringIO()):
                A.vault_step(self.archive, other)
        self.assertEqual(cm.exception.status, "vault-changed")
        self.assertFalse(Path(other).exists())  # nothing was sent
        with self.assertRaises(A.Stop):
            A.append_ledger(self.archive, other, {p: (3, sha(b"one"), "loose")})
        # two places in one ledger: no vault matches it
        with open(self.archive / "record" / A.VAULT_LEDGER, "a") as f:
            f.write(f"#\t{other}\n")
        with self.assertRaises(A.Stop):
            A.vault_ledger(self.archive, self.vault)

    def test_vault_place_env_config_and_guards(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CALVAIRE_VAULT", None)
            with mock.patch.object(A, "load_config", return_value={}):
                self.assertIsNone(A.vault_place())
            with mock.patch.object(A, "load_config",
                                   return_value={"vault": "remote:calvaire-archive/"}):
                self.assertEqual(A.vault_place(), "remote:calvaire-archive")
            os.environ["CALVAIRE_VAULT"] = self.vault
            self.assertEqual(A.vault_place(), str(Path(self.vault).resolve()))
            os.environ["CALVAIRE_VAULT"] = "relative/vault"
            with self.assertRaises(A.Stop):
                A.vault_place()
            os.environ["CALVAIRE_VAULT"] = str(self.root / "no-drive" / "vault")
            with self.assertRaises(A.Stop):
                A.vault_place()
            os.environ["CALVAIRE_VAULT"] = str(self.archive / "view" / "vault")
            with self.assertRaises(A.Stop) as cm:
                (self.archive / "view").mkdir(exist_ok=True)
                A.vault_place(self.archive)
            self.assertEqual(cm.exception.status, "vault-overlaps")
        self.assertEqual(A.vjoin("remote:", "bundles", "x.tar"), "remote:bundles/x.tar")
        self.assertEqual(A.vjoin("remote:a", "bundles"), "remote:a/bundles")


class SeedTests(VaultBase):
    """the seed: one rclone lsjson listing, the local bytes, and 25 read back."""

    def loose(self, n=3):
        """Files in the archive and the same files loose in the vault's view/."""
        rels = [self.media(f"Message/Media/g@g.us/a/{i}.jpg", f"file {i}".encode())
                for i in range(n)]
        (self.archive / "view" / "chat.html").write_text("<p>page</p>")
        shutil.copytree(self.archive / "view", Path(self.vault) / "view")
        return rels

    def seed(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return A.vault_seed(self.archive, self.vault)

    def listing(self, edit):
        """A listing made by rclone lsjson, changed by `edit`, named by CALVAIRE_SEED_LIST."""
        import json as _json
        import subprocess
        out = subprocess.run([RCLONE, "lsjson", "-R", "--hash", "--files-only",
                              str(Path(self.vault) / "view")], capture_output=True, check=True)
        rows = _json.loads(out.stdout)
        edit({r["Path"]: r for r in rows})
        f = self.root / "listing.json"
        f.write_text(_json.dumps(rows))
        os.environ["CALVAIRE_SEED_LIST"] = str(f)

    def test_seed_makes_its_listing_and_takes_every_proven_file(self):
        rels = self.loose()
        listed, seeded, refused = self.seed()
        self.assertEqual((listed, seeded, refused), (4, 3, 1))  # the page is never seeded
        rows = (self.archive / "record" / A.VAULT_LEDGER).read_text().splitlines()
        self.assertEqual(rows[0], f"#\t{self.vault}")
        self.assertEqual(set(self.ledger()), set(rels))
        self.assertTrue(all(r.endswith("\tloose") for r in rows[1:]))
        # the step then has nothing to bundle
        self.assertEqual(self.step()[0], 0)
        self.assertEqual(self.bundles(), [])

    def test_a_row_with_no_sha1_or_another_sha1_is_not_seeded(self):
        rels = self.loose()
        no, other = (r[len("view/"):] for r in rels[:2])

        def edit(rows):
            rows[no]["Hashes"] = {}
            rows[other]["Hashes"] = {"sha1": "0" * 40}
        self.listing(edit)
        listed, seeded, refused = self.seed()
        self.assertEqual(set(self.ledger()), {rels[2]})

    def test_a_local_file_that_differs_from_hashes_tsv_is_not_seeded(self):
        rels = self.loose()
        A.append_hashes(self.archive / "record" / A.HASHES,
                        {rels[0][len(f"view/{A.DOMAIN}/"):]: (6, "1" * 64)})  # now two hashes
        self.seed()
        self.assertEqual(set(self.ledger()), set(rels[1:]))

    def test_one_wrong_sample_stops_the_seed_and_writes_nothing(self):
        rels = self.loose()
        # the listing says the right sha1, but the vault holds other bytes
        self.listing(lambda rows: None)
        (Path(self.vault) / rels[1]).write_bytes(b"file X")
        with self.assertRaises(A.Stop) as cm:
            self.seed()
        self.assertEqual(cm.exception.status, "seed-sample-wrong")
        self.assertFalse((self.archive / "record" / A.VAULT_LEDGER).exists())

    def test_seed_run_from_main(self):
        self.loose()
        saved = A.WORK_ROOT
        A.WORK_ROOT = self.root / "cache"
        try:
            with mock.patch.dict(os.environ, {"CALVAIRE_ARCHIVE_DIR": str(self.archive),
                                              "CALVAIRE_VAULT": self.vault}):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = A.main(["--vault-seed"])
        finally:
            A.WORK_ROOT = saved
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("status          · done", out.getvalue())
        self.assertEqual(len(self.ledger()), 3)


def make_zip(path, names):
    import zipfile
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for n in names:
            z.writestr(n, f"{n} text")
    return path


class ExportsTests(VaultBase):
    """take_exports: chat export zips into view/exports, add-only, dormant by default."""

    def setUp(self):
        super().setUp()
        self.dl = self.root / "dl"
        self.dl.mkdir()
        self.config = {"exports_from": str(self.dl / "*.zip")}
        p = mock.patch.object(A, "load_config", lambda: self.config)
        p.start()
        self.addCleanup(p.stop)

    def take(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            got = A.take_exports(self.archive)
        return got, out.getvalue()

    def taken(self):
        d = self.archive / A.EXPORTS_DIR
        return sorted(p.name for p in d.iterdir()) if d.is_dir() else []

    def test_only_a_whole_zip_with_chat_text_is_taken(self):
        good = make_zip(self.dl / "chat.zip", ["_chat.txt", "1.jpg"])
        make_zip(self.dl / "nochat.zip", ["notes.txt"])
        (self.dl / "not.zip").write_bytes(b"plain bytes")
        stub = make_zip(self.dl / "stub.zip", ["_chat.txt", "2.jpg"])
        os.symlink(good, self.dl / "link.zip")
        real = A.is_placeholder
        with mock.patch.object(A, "is_placeholder", lambda p: Path(p) == stub or real(p)):
            got, out = self.take()
        self.assertEqual(got, (1, 0, 4))
        self.assertIn("exports         · taken 1 · held 0 · skipped 4", out)
        digest = sha(good.read_bytes())
        self.assertEqual(self.taken(), [f"{digest[:16]}.zip"])
        row = (self.archive / "record" / A.EXPORTS_FILE).read_text().splitlines()
        self.assertEqual(len(row), 1)
        self.assertEqual(row[0].split("\t")[:3], [digest, str(good.stat().st_size), "chat.zip"])

    def test_a_second_copy_of_one_zip_changes_nothing(self):
        good = make_zip(self.dl / "chat.zip", ["_chat.txt"])
        self.take()
        rows = (self.archive / "record" / A.EXPORTS_FILE).read_bytes()
        (self.dl / "chat (1).zip").write_bytes(good.read_bytes())
        got, out = self.take()
        self.assertEqual(got, (0, 2, 0))
        self.assertEqual(len(self.taken()), 1)
        self.assertEqual((self.archive / "record" / A.EXPORTS_FILE).read_bytes(), rows)

    def test_the_source_keeps_its_bytes_and_time(self):
        good = make_zip(self.dl / "chat.zip", ["_chat.txt"])
        os.utime(good, (1600000000, 1600000000))
        before = (good.read_bytes(), good.stat().st_mtime)
        self.take()
        self.assertEqual((good.read_bytes(), good.stat().st_mtime), before)
        self.assertEqual(sorted(p.name for p in self.dl.iterdir()), ["chat.zip"])

    def test_with_no_config_key_nothing_is_read(self):
        make_zip(self.dl / "chat.zip", ["_chat.txt"])
        self.config = {}
        with mock.patch("glob.glob", side_effect=AssertionError("a folder was read")):
            got, out = self.take()
        self.assertIsNone(got)
        self.assertEqual(out, "")
        self.assertEqual(self.taken(), [])

    def test_an_export_goes_up_in_a_proven_bundle_and_to_the_second_copy(self):
        good = make_zip(self.dl / "chat.zip", ["_chat.txt"])
        self.take()
        rel = f"{A.EXPORTS_DIR}/{sha(good.read_bytes())[:16]}.zip"
        sent, n, failed, ok = self.step()
        self.assertEqual((sent, n, failed, ok), (1, 1, [], True))
        self.assertEqual(self.ledger()[rel], (good.stat().st_size, sha(good.read_bytes())))
        self.assertIn(rel, self.index_of(self.bundles()[0])[0])
        self.assertTrue((Path(self.vault) / "record" / A.EXPORTS_FILE).is_file())
        second = self.root / "second"
        second.mkdir()
        A.mirror(self.archive, second, self.archive / "record" / A.SECOND_HASHES, ("view", "record"))
        self.assertEqual((second / rel).read_bytes(), good.read_bytes())
        self.assertTrue((second / "record" / A.EXPORTS_FILE).is_file())
        self.assertEqual(self.step()[:3], (0, 0, []))  # never sent again

    def test_a_subfolder_of_record_is_marked_never_silent(self):
        (self.archive / "record" / "exports").mkdir()
        (self.archive / "record" / "exports" / "x.zip").write_bytes(b"x")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            A.copy_record(self.archive, self.vault)
        self.assertIn("record          · skipped-dir 1", out.getvalue())
        self.assertFalse((Path(self.vault) / "record" / "exports").exists())


class UnpackTests(VaultBase):
    def unpack(self, src, dest):
        with contextlib.redirect_stdout(io.StringIO()):
            return A.vault_unpack(src, dest)

    def tree(self, root, skip_pages=True):
        out = {}
        for p in Path(root).rglob("*"):
            rel = p.relative_to(root).as_posix()
            if p.is_file() and not (skip_pages and "/" not in rel[len("view/"):]
                                    and rel.endswith(".html")):
                out[rel] = sha(p.read_bytes())
        return out

    def test_the_tree_comes_back_file_by_file(self):
        A.BUNDLE_CAP = 10
        for i in range(4):
            self.media(f"Message/Media/g@g.us/a/{i}.jpg", f"bytes {i}".encode())
        self.media("Message/Media/h@g.us/b/big.mp4", b"y" * 30)
        self.step()
        self.assertGreater(len(self.bundles()), 2)
        dest = self.root / "restored"
        bundles, added, same, refused, failed = self.unpack(self.vault, dest)
        self.assertEqual((refused, failed), (0, 0))
        want = {k: v for k, v in self.tree(self.archive).items() if k.startswith("view/")}
        self.assertEqual(self.tree(dest), want)
        self.assertEqual(added, len(want))
        # again: add-only, nothing changes
        self.assertEqual(self.unpack(self.vault, dest)[1:], (0, added, 0, 0))

    def test_a_file_already_there_is_never_overwritten(self):
        rel = self.media("Message/Media/g@g.us/a/1.jpg", b"one")
        self.step()
        dest = self.root / "restored"
        (dest / rel).parent.mkdir(parents=True)
        (dest / rel).write_bytes(b"mine")
        self.assertEqual(self.unpack(self.vault, dest)[1:], (0, 0, 0, 1))
        self.assertEqual((dest / rel).read_bytes(), b"mine")

    def test_a_file_in_the_way_fails_its_member_and_the_rest_is_restored(self):
        """A plain file where bundle 1 needs a folder: that member fails, bundle 2 restores."""
        a = self.media("Message/Media/g@g.us/a/1.jpg", b"one")
        self.step()
        b = self.media("Message/Media/h@g.us/b/2.jpg", b"two")
        self.step()
        self.assertEqual(len(self.bundles()), 2)
        dest = self.root / "restored"
        blocker = dest / Path(a).parent
        blocker.parent.mkdir(parents=True)
        blocker.write_bytes(b"in the way")
        self.assertEqual(self.unpack(self.vault, dest)[1:], (1, 0, 0, 1))
        self.assertEqual((dest / b).read_bytes(), b"two")
        self.assertEqual(blocker.read_bytes(), b"in the way")
        # a dangling link in the way: failed, and nothing made outside DEST
        dest2 = self.root / "restored2"
        outside = self.root / "outside"
        (dest2 / Path(a).parent).parent.mkdir(parents=True)
        os.symlink(outside, dest2 / Path(a).parent)
        self.assertEqual(self.unpack(self.vault, dest2)[1:], (1, 0, 0, 1))
        self.assertFalse(outside.exists())
        self.assertEqual((dest2 / b).read_bytes(), b"two")

    def test_a_date_that_cannot_be_set_still_counts_the_file(self):
        rel = self.media("Message/Media/g@g.us/a/1.jpg", b"one")
        self.step()
        dest = self.root / "restored"
        with mock.patch.object(A.os, "utime", side_effect=OverflowError("date")):
            self.assertEqual(self.unpack(self.vault, dest)[1:], (1, 0, 0, 0))
        self.assertEqual((dest / rel).read_bytes(), b"one")

    def evil_bundle(self, name, member):
        """A bundle with a sound index whose second member is `member`."""
        src = self.root / "evil"
        (src / "bundles").mkdir(parents=True, exist_ok=True)
        good = "view/a/ok.jpg"
        index = (f"{good}\t2\t{sha(b'ok')}\n" + f"{member.name}\t{member.size}\t{sha(b'zz')}\n")
        with tarfile.open(src / "bundles" / name, "w", format=tarfile.PAX_FORMAT) as tar:
            ti = tarfile.TarInfo(A.INDEX_NAME)
            ti.size = len(index.encode())
            tar.addfile(ti, io.BytesIO(index.encode()))
            ti = tarfile.TarInfo(good)
            ti.size = 2
            tar.addfile(ti, io.BytesIO(b"ok"))
            tar.addfile(member, io.BytesIO(b"zz") if member.isreg() else None)
        return src

    def test_an_unsafe_member_refuses_the_whole_bundle(self):
        cases = []
        for name in ("/etc/evil", "view/../../evil", "view/a/../../evil"):
            ti = tarfile.TarInfo(name)
            ti.size = 2
            cases.append(ti)
        link = tarfile.TarInfo("view/a/link")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        cases.append(link)
        for n, member in enumerate(cases):
            src = self.evil_bundle(f"evil-{n}.tar", member)
            dest = self.root / f"dest-{n}"
            bundles, added, same, refused, failed = self.unpack(src, dest)
            self.assertEqual((added, refused), (0, 1), member.name)
            self.assertFalse(any(dest.rglob("*")), member.name)
            self.assertFalse((self.root / "evil-out").exists())
            shutil.rmtree(src)

    def test_unpack_from_main(self):
        self.media("Message/Media/g@g.us/a/1.jpg", b"one")
        self.step()
        saved = A.WORK_ROOT
        A.WORK_ROOT = self.root / "cache"
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = A.main(["--vault-unpack", self.vault, str(self.root / "back")])
        finally:
            A.WORK_ROOT = saved
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual((self.root / "back" / "view" / A.DOMAIN / "Message/Media/g@g.us/a/1.jpg")
                         .read_bytes(), b"one")


class VaultRunTests(RunHarness):
    """the full run and --vault with a plain folder as the vault."""

    def setUp(self):
        super().setUp()
        self.vault = self.root / "vault"
        os.environ["CALVAIRE_VAULT"] = str(self.vault)
        self.saved["BUNDLE_CAP"] = A.BUNDLE_CAP
        self.record = self.root / "archive" / "record"

    def gate_rows(self):
        return A.read_gate(self.record / A.GATE_FILE)

    def test_a_good_run_with_a_vault_is_clear(self):
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear · 20"), out)
        self.assertIn("held            · archive 2/2 · second 2/2 · vault 2/2", out)
        when, rows = self.gate_rows()
        self.assertEqual({p for p, _ in rows}, {f"view/{A.DOMAIN}/{r}" for r in self.MEDIA})
        self.assertNotIn("unheld", out)
        self.assertNotIn("why", out)

    def test_a_vault_that_no_longer_shows_the_files_says_why(self):
        """Ledger 2/2, status done, the bundle gone from the vault: hold, why not-shown."""
        self.assertTrue(self.run_main()[0].startswith("clear"))
        last, out = self.run_main(["--vault"])
        self.assertTrue(last.startswith("clear"), out)
        self.assertNotIn("why", out)
        for tar in (self.vault / "bundles").glob("*.tar"):
            tar.rename(self.root / tar.name)
        last, out = self.run_main(["--vault"])
        self.assertEqual(last, "hold")
        self.assertIn("held            · vault 2/2", out)
        self.assertIn(f"{'why':<16}· not-shown", out)
        self.assertIn("status          · done", out)

    def test_exports_are_taken_by_full_and_messages_runs_never_by_vault(self):
        dl = self.root / "dl"
        A.LOCAL_DIR.mkdir(parents=True, exist_ok=True)
        (A.LOCAL_DIR / "config.json").write_text(json.dumps({"exports_from": str(dl / "*.zip")}))
        exports = self.root / "archive" / A.EXPORTS_DIR
        make_zip(dl / "a.zip", ["_chat.txt"])
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear"), out)
        self.assertIn("exports         · taken 1 · held 0 · skipped 0", out)
        self.assertEqual(len(list(exports.iterdir())), 1)
        make_zip(dl / "b.zip", ["_chat.txt", "b.jpg"])
        last, out = self.run_main(["--vault"])
        self.assertNotIn("exports", out)
        self.assertEqual(len(list(exports.iterdir())), 1)
        last, out = self.run_main(["--messages-only"])
        self.assertIn("exports         · taken 1 · held 1 · skipped 0", out)
        self.assertEqual(len(list(exports.iterdir())), 2)

    def test_a_backup_with_no_chat_media_is_hold(self):
        """Run 3 (D-13): a backup with WhatsApp's E2E backup on lists no Message/.
        Profile photos alone write no gate.tsv and end hold, in the run and in --vault."""
        self.media = {"Message/Media/g@g.us/a/1.jpg": (b"one", 1700000000),
                      "Media/Profile/p.jpg": (b"face", 1700000000)}
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear"), out)
        self.assertIn("chat media      · 1 · 0.0 GB", out)
        self.media = {"Media/Profile/p.jpg": (b"face", 1700000000)}
        last, out = self.run_main()
        self.assertEqual(last, "hold", out)
        self.assertIn("phone media     · no-chat-media", out)
        self.assertIn("status          · done", out)
        self.assertFalse((self.record / A.GATE_FILE).exists())
        last, out = self.run_main(["--vault"])
        self.assertEqual(last, "hold", out)

    def test_one_file_not_in_the_ledger_is_hold_then_vault_says_clear(self):
        os.environ["CALVAIRE_RCLONE"] = str(stand_in(self.root, fail_copyto=True))
        last, out = self.run_main()
        self.assertEqual(last, "hold", out)
        self.assertIn("vault 0/2", out)
        self.assertIn(f"{'why':<16}· not-held", out)
        self.assertTrue((self.record / A.GATE_FILE).is_file())  # the run was in order
        # the word after the fact: no phone, no backup, no Mac database
        os.environ["CALVAIRE_RCLONE"] = RCLONE

        def boom(*a, **k):
            raise AssertionError("the phone or the Mac was touched")
        with mock.patch.object(A, "pick_phone", boom), \
                mock.patch.object(A, "make_backup", boom), \
                mock.patch.object(A, "snapshot_mac_db", boom), \
                mock.patch.object(A, "PhoneBackup", boom):
            last, out = self.run_main(["--vault"])
        self.assertTrue(last.startswith("clear · 20"), out)
        self.assertIn("held            · vault 2/2", out)

    def test_vault_after_gate_age_is_hold(self):
        self.run_main()
        g = self.record / A.GATE_FILE
        lines = g.read_text().splitlines()
        old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=A.GATE_AGE_S + 60)
        g.write_text("\n".join([f"backup\t{old.isoformat()}"] + lines[1:]) + "\n")
        last, out = self.run_main(["--vault"])
        self.assertEqual(last, "hold", out)
        self.assertIn("vault 2/2", out)
        self.assertIn(f"{'why':<16}· old", out)

    def test_vault_with_no_gate_file_or_no_vault_is_hold(self):
        self.run_main()
        (self.record / A.GATE_FILE).unlink()
        last, out = self.run_main(["--vault"])
        self.assertEqual(last, "hold")
        self.assertIn(f"{'why':<16}· no-gate", out)
        os.environ.pop("CALVAIRE_VAULT")
        last, out = self.run_main(["--vault"])
        self.assertIn("no-vault", out)
        self.assertEqual(last, "hold")

    def test_a_full_run_removes_gate_tsv_at_its_start(self):
        self.run_main()
        self.assertTrue((self.record / A.GATE_FILE).is_file())
        A.pick_phone = lambda pinned=None: (_ for _ in ()).throw(A.Stop("no-phone"))
        self.assertEqual(self.run_main()[0], "hold")
        self.assertFalse((self.record / A.GATE_FILE).exists())
        self.assertEqual(self.run_main(["--vault"])[0], "hold")

    def test_a_run_with_a_failed_copy_writes_no_gate_tsv(self):
        real = A.PhoneBackup.extract

        def flaky(phone, rel, dest):
            if rel.endswith("1.jpg"):
                raise TypeError("no key")
            return real(phone, rel, dest)
        with mock.patch.object(A.PhoneBackup, "extract", flaky):
            last, out = self.run_main()
        self.assertEqual(last, "hold")
        self.assertIn("unheld          · 1 · copy-TypeError 1", out)
        self.assertFalse((self.record / A.GATE_FILE).exists())
        self.assertEqual(self.run_main(["--vault"])[0], "hold")

    def test_a_kept_backup_writes_no_gate_tsv(self):
        self.run_main()
        os.environ["CALVAIRE_USE_EXISTING"] = "1"
        self.assertEqual(self.run_main()[0], "hold")
        self.assertFalse((self.record / A.GATE_FILE).exists())

    def test_a_side_copy_counts_under_its_own_name(self):
        torn = self.root / "archive" / "view" / A.DOMAIN / "Message/Media/g@g.us/a/1.jpg"
        torn.parent.mkdir(parents=True)
        torn.write_bytes(b"onx")  # other bytes at the phone's path
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear"), out)
        side = f"view/{A.DOMAIN}/Message/Media/g@g.us/a/1.jpg.calvaire-{sha(b'one')[:12]}"
        self.assertIn((side, sha(b"one")), self.gate_rows()[1])
        ledger = A.read_ledger(self.record / A.VAULT_LEDGER)[1]
        self.assertEqual(ledger[side], (3, sha(b"one")))

    def test_a_gate_path_with_two_hashes_in_the_ledger_is_hold(self):
        self.run_main()
        p, digest = self.gate_rows()[1][0]
        A.append_ledger(self.root / "archive", str(self.vault.resolve()),
                        {p: (1, "0" * 64, "loose")})
        self.assertEqual(self.run_main(["--vault"])[0], "hold")

    def test_another_vault_is_hold(self):
        self.run_main()
        os.environ["CALVAIRE_VAULT"] = str(self.root / "vault2")
        last, out = self.run_main(["--vault"])
        self.assertIn("vault-changed", out)
        self.assertEqual(last, "hold")
        self.assertFalse((self.root / "vault2").exists())

    def test_a_vault_set_up_wrong_is_hold_and_the_messages_still_merge(self):
        os.environ["CALVAIRE_VAULT"] = "relative/vault"
        last, out = self.run_main()
        self.assertEqual(last, "hold")
        self.assertIn("vault-not-absolute", out)
        self.assertIn("status          · done", out)
        self.assertTrue((self.record / "chats.json").is_file())

    def test_vault_flags_and_unknown_flags(self):
        for argv in (["--vault", "--messages-only"], ["--vault", "x"], ["--vault-unpack", "a"],
                     ["--vaults"]):
            last, out = self.run_main(argv)
            self.assertIn("unknown-flag", out, argv)
            self.assertEqual(last, "hold")

    def test_vault_never_runs_beside_a_full_run(self):
        import fcntl
        A.WORK_ROOT.mkdir(parents=True, exist_ok=True)
        with open(A.WORK_ROOT / "lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            last, out = self.run_main(["--vault"])
        self.assertIn("already-running", out)
        self.assertEqual(last, "hold")
        self.assertFalse(self.vault.exists())

    def test_a_bundle_replaced_by_other_bytes_of_the_same_size_is_hold(self):
        self.assertTrue(self.run_main()[0].startswith("clear"))
        [tar] = (self.vault / "bundles").iterdir()
        data = bytearray(tar.read_bytes())
        data[-600] ^= 1  # same size, other bytes
        tar.write_bytes(bytes(data))
        last, out = self.run_main(["--vault"])
        self.assertEqual(last, "hold", out)

    def test_an_rclone_that_fails_the_listing_or_the_read_back_is_hold(self):
        self.assertTrue(self.run_main()[0].startswith("clear"))
        self.assertTrue(self.run_main(["--vault"])[0].startswith("clear"))
        # bundles only here, so the check is the listing; a failing cat is in the loose test
        os.environ["CALVAIRE_RCLONE"] = str(stand_in(self.root, fail=("lsjson",)))
        self.assertEqual(self.run_main(["--vault"])[0], "hold")

    def test_a_vault_run_leaves_a_runs_row(self):
        """--vault adds one runs.tsv row: time · vault-<status> · the gate's backup
        time · empty counts, as many columns as the full run's rows."""
        self.assertTrue(self.run_main()[0].startswith("clear"))
        runs = self.record / "runs.tsv"
        before = runs.read_text().splitlines()
        last, out = self.run_main(["--vault"])
        self.assertTrue(last.startswith("clear"), out)
        rows = runs.read_text().splitlines()
        self.assertEqual(len(rows), len(before) + 1)
        row = rows[-1].split("\t")
        self.assertEqual(len(row), len(rows[0].split("\t")))
        self.assertEqual(row[1], "vault-done")
        self.assertEqual(row[2], self.gate_rows()[0].isoformat())
        self.assertEqual(row[3:], ["", "", "", ""])
        # with no vault set, the row carries the stop
        os.environ.pop("CALVAIRE_VAULT")
        self.assertEqual(self.run_main(["--vault"])[0], "hold")
        self.assertEqual(runs.read_text().splitlines()[-1].split("\t")[1:3], ["vault-no-vault", ""])

    def test_a_vault_runs_row_that_cannot_be_written_never_changes_the_word(self):
        self.assertTrue(self.run_main()[0].startswith("clear"))
        runs = self.record / "runs.tsv"
        runs.unlink()
        runs.mkdir()
        last, out = self.run_main(["--vault"])
        self.assertTrue(last.startswith("clear"), out)
        self.assertIn(f"{'runs':<16}· not-written", out)
        self.assertIn("status          · done", out)

    def test_a_bundle_with_no_recorded_sha1_is_hold(self):
        """No bundles.tsv row: hold unless the bundle is read back whole from
        the vault and proven again (then a row is added)."""
        self.assertTrue(self.run_main()[0].startswith("clear"))
        (self.record / A.BUNDLES_FILE).write_text("")  # proven before sha1 was kept
        saved = os.environ.get("CALVAIRE_RCLONE")
        os.environ["CALVAIRE_RCLONE"] = str(stand_in(self.root, bad_cat=True))
        self.assertEqual(self.run_main(["--vault"])[0], "hold")
        self.assertEqual((self.record / A.BUNDLES_FILE).read_text(), "")
        if saved is None:
            os.environ.pop("CALVAIRE_RCLONE")
        else:
            os.environ["CALVAIRE_RCLONE"] = saved
        last, out = self.run_main(["--vault"])
        self.assertTrue(last.startswith("clear"), out)
        self.assertIn("healed-rows 1", out)

    def test_loose_rows_are_read_back_before_clear(self):
        """Seeded rows: a sample is read back; one missing file is hold. The
        missing file is listed in not-shown.tsv, so the next vault step bundles
        it and proves the bundle; the word after counts it by its bundle."""
        self.assertTrue(self.run_main()[0].startswith("clear"))
        rows = self.gate_rows()[1]
        # the same files, as loose rows of a fresh ledger for a vault holding them loose
        vault2 = self.root / "vault2"
        ledger = self.record / A.VAULT_LEDGER
        ledger.unlink()
        for p, digest in rows:
            src = self.root / "archive" / p
            (vault2 / p).parent.mkdir(parents=True, exist_ok=True)
            (vault2 / p).write_bytes(src.read_bytes())
        A.append_ledger(self.root / "archive", str(vault2.resolve()),
                        {p: ((self.root / "archive" / p).stat().st_size, d, "loose")
                         for p, d in rows})
        os.environ["CALVAIRE_VAULT"] = str(vault2)
        os.environ["CALVAIRE_RCLONE"] = str(stand_in(self.root))
        self.assertTrue(self.run_main(["--vault"])[0].startswith("clear"))
        self.assertGreaterEqual(self.verbs().count("cat"), len(rows))
        (vault2 / rows[0][0]).unlink()
        self.assertEqual(self.run_main(["--vault"])[0], "hold")
        self.assertEqual(A.still_loose(self.root / "archive"), {rows[0][0]})
        self.assertFalse((vault2 / "bundles").exists())
        # the next vault step bundles the listed file; the vault holds it again
        self.assertTrue(self.run_main(["--vault"])[0].startswith("clear"))
        self.assertEqual(len(list((vault2 / "bundles").glob("*.tar"))), 1)
        self.assertEqual(A.still_loose(self.root / "archive"), set())
        os.environ["CALVAIRE_RCLONE"] = str(stand_in(self.root, fail=("cat",)))
        self.assertEqual(self.run_main(["--vault"])[0], "hold")

    def verbs(self):
        log = self.root / "verbs.log"
        return log.read_text().split() if log.exists() else []

    def test_upload_sh_runs_the_vault_step(self):
        text = (Path(A.__file__).parent / "upload.sh").read_text()
        self.assertIn("archive.py --vault", text)
        self.assertNotIn("rclone copy", text)


# ---------- the waiver (D-26): five thumbnails with no size ----------

class NoSizeReasonTests(VerifyBase):
    """PhoneBackup.media() says why a file has no size."""

    def broken(self, edit):
        import hashlib as _h
        import sqlite3
        rel = "Message/Media/g@g.us/a/9.thumb"
        files = {rel: (b"REALTHUMBBYTES", 1000), "Message/Media/g@g.us/a/1.jpg": (b"one", 1000)}
        self.n = getattr(self, "n", 0) + 1
        folder = self.backup = self.root / f"backup{self.n}"
        make_phone_backup(folder, files)
        fid = _h.sha1(f"{A.DOMAIN}-{rel}".encode()).hexdigest()
        blob = folder / fid[:2] / fid
        con = sqlite3.connect(folder / "Manifest.db")
        edit(con, rel, blob)
        con.commit()
        con.close()
        phone = self.phone_now = A.PhoneBackup(folder)
        self.addCleanup(phone.close)
        files = dict((r, s) for r, s, _ in phone.media())
        return files.get(rel), phone.why.get(rel)

    def zero(self, con, rel):
        con.execute("update Files set file = ? where relativePath = ?", (plistlib.dumps(
            {"$objects": ["$null", {"Size": 0}]}, fmt=plistlib.FMT_BINARY), rel))

    def garbage(self, con, rel):
        con.execute("update Files set file = ? where relativePath = ?", (b"not a plist", rel))

    def test_size_zero_with_stored_bytes(self):
        self.assertEqual(self.broken(lambda c, r, b: self.zero(c, r)),
                         (A.UNKNOWN_SIZE, "no-size-stored"))

    def test_unreadable_index_with_stored_bytes(self):
        self.assertEqual(self.broken(lambda c, r, b: self.garbage(c, r)),
                         (A.UNKNOWN_SIZE, "no-size-stored"))

    def test_unreadable_index_with_nothing_stored(self):
        self.assertEqual(self.broken(lambda c, r, b: (self.garbage(c, r), b.unlink())),
                         (A.UNKNOWN_SIZE, "no-size-empty"))
        self.assertEqual(self.broken(lambda c, r, b: (self.garbage(c, r), b.write_bytes(b""))),
                         (A.UNKNOWN_SIZE, "no-size-empty"))

    def test_a_failed_look_is_stored(self):
        real = os.lstat

        def refused(path, *a, **k):
            if Path(path).parent.parent.name.startswith("backup"):
                raise PermissionError(path)
            return real(path, *a, **k)
        with mock.patch.object(A.os, "lstat", refused):
            self.assertEqual(self.broken(lambda c, r, b: self.garbage(c, r)),
                             (A.UNKNOWN_SIZE, "no-size-stored"))

    def test_size_zero_and_nothing_stored_is_a_real_empty_file(self):
        self.assertEqual(self.broken(lambda c, r, b: (self.zero(c, r), b.unlink())), (0, None))
        self.assertEqual(self.broken(lambda c, r, b: (self.zero(c, r), b.write_bytes(b""))),
                         (0, None))

    def test_size_zero_and_a_failed_look_is_never_empty(self):
        """Index Size 0, the blob has bytes, the look fails (EACCES, EIO): a doubt, never held."""
        shard = []

        def locked(c, r, b):
            self.zero(c, r)
            shard.append(b.parent)
            b.parent.chmod(0)
        try:
            self.assertEqual(self.broken(locked), (A.UNKNOWN_SIZE, "no-size-stored"))
            phone = self.phone_now
            files = phone.media()
            rel = "Message/Media/g@g.us/a/9.thumb"
            why = {}
            _, _, failed, copied = A.archive_phone_media(phone, files, self.media_root,
                                                         self.hashes, why)
            held, _ = A.verify_held(phone, files, self.media_root, self.hashes, self.scratch,
                                    copied)
        finally:
            for d in shard:
                d.chmod(0o700)
        self.assertIn(rel, failed)
        self.assertNotIn(rel, held)
        self.assertEqual(phone.why[rel], "no-size-stored")

    def test_size_zero_and_a_strange_id_is_a_doubt(self):
        def odd_id(c, r, b):
            self.zero(c, r)
            c.execute("update Files set fileID = ? where relativePath = ?", ("not-hex", r))
        self.assertEqual(self.broken(odd_id), (A.UNKNOWN_SIZE, "no-size-stored"))

    def test_a_bad_name(self):
        make_phone_backup(self.root / "backup", {"Message/Media/g@g.us/a/x\\y.thumb": (b"t", 1)})
        phone = A.PhoneBackup(self.root / "backup")
        self.addCleanup(phone.close)
        self.assertEqual(phone.media(), [("Message/Media/g@g.us/a/x\\y.thumb", A.UNKNOWN_SIZE, 0)])
        self.assertEqual(phone.why, {"Message/Media/g@g.us/a/x\\y.thumb": "bad-name"})

    def test_the_reason_reaches_unheld_tsv(self):
        why = {}
        self.broken(lambda c, r, b: self.garbage(c, r))
        phone = self.phone_now
        files = phone.media()
        A.archive_phone_media(phone, files, self.media_root, self.hashes, why)
        A.write_unheld(self.root / "unheld.tsv", files, {}, why)
        self.assertIn("Message/Media/g@g.us/a/9.thumb\t-1\tno-size-stored",
                      (self.root / "unheld.tsv").read_text())

THUMBS = [f"Message/Media/g@g.us/a/t{i}.thumb" for i in range(1, 6)]


class WaiverCases(RunHarness):
    """Five .thumb files whose size the backup index does not give, waived by hand."""

    MEDIA = {"Message/Media/g@g.us/a/1.jpg": (b"one", 1700000000),
             **{t: (b"thumb" + t[-7:-6].encode(), 1700000000) for t in THUMBS}}

    def setUp(self):
        super().setUp()
        self.record = self.root / "archive" / "record"
        self.record.mkdir(parents=True)
        self.no_size = set(THUMBS)
        self.reason = "no-size-empty"  # what media() found: the backup stores nothing
        real = A.PhoneBackup.media

        def media(phone):
            out = real(phone)
            phone.why.update({rel: self.reason for rel, _, _ in out if rel in self.no_size})
            return [(rel, A.UNKNOWN_SIZE if rel in self.no_size else size, when)
                    for rel, size, when in out]
        patcher = mock.patch.object(A.PhoneBackup, "media", media)
        patcher.start()
        self.addCleanup(patcher.stop)

    def waive(self, rows, header=True, end="\n"):
        text = ("path\tnote\n" if header else "") + "\n".join(rows)
        (self.record / A.WAIVED_FILE).write_text(text + (end if rows else ""))

    def waive_all(self):
        self.waive([f"{t}\tD-26 no size" for t in THUMBS])


class WaiverTests(WaiverCases):
    def test_the_five_thumbs_waived_is_clear(self):
        self.waive_all()
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear · 20"), out)
        self.assertIn("held            · archive 1/6 · second 1/6 · vault 1/6\n", out)
        self.assertIn("unheld          · 0 · waived 5", out)
        # calvaire never writes the waiver
        self.assertTrue((self.record / A.WAIVED_FILE).read_text().startswith("path\tnote\n"))

    def test_without_the_waiver_it_is_hold(self):
        last, out = self.run_main()
        self.assertEqual(last, "hold")
        self.assertIn("unheld          · 5 · no-size-empty 5", out)

    def test_a_thumb_not_on_the_list_is_hold(self):
        self.waive([f"{t}\tx" for t in THUMBS[:4]])
        last, out = self.run_main()
        self.assertEqual(last, "hold")
        self.assertIn("unheld          · 1 · waived 4 · no-size-empty 1", out)

    def test_a_waived_path_that_is_not_a_thumb_is_hold(self):
        self.no_size.add("Message/Media/g@g.us/a/1.jpg")
        self.waive([f"{t}\tx" for t in THUMBS] + ["Message/Media/g@g.us/a/1.jpg\tx"])
        self.assertEqual(self.run_main()[0], "hold")

    def test_a_listed_path_with_a_real_size_is_not_waived(self):
        self.waive_all()
        self.no_size.discard(THUMBS[0])
        # it is copied and held: the waiver is simply not used for it
        self.assertTrue(self.run_main()[0].startswith("clear"))

    def test_a_listed_path_that_failed_for_another_reason_is_hold(self):
        self.waive_all()
        self.no_size.discard(THUMBS[0])
        real = A.PhoneBackup.extract

        def flaky(phone, rel, dest):
            if rel == THUMBS[0]:
                raise OSError("copy")
            return real(phone, rel, dest)
        with mock.patch.object(A.PhoneBackup, "extract", flaky):
            last, out = self.run_main()
        self.assertEqual(last, "hold")
        self.assertIn("copy-OSError 1", out)

    def test_another_failed_path_is_still_hold(self):
        self.waive_all()
        real = A.PhoneBackup.extract

        def flaky(phone, rel, dest):
            if rel.endswith("1.jpg"):
                raise TypeError("no key")
            return real(phone, rel, dest)
        with mock.patch.object(A.PhoneBackup, "extract", flaky):
            self.assertEqual(self.run_main()[0], "hold")

    def test_a_torn_line_never_widens_the_waiver(self):
        self.waive([f"{t}\tx" for t in THUMBS[:4]] + [THUMBS[4][:-3]], end="")  # cut short
        self.assertEqual(self.run_main()[0], "hold")
        self.waive([f"{t}\tx" for t in THUMBS[:4]] + [f"{THUMBS[4]}\tx\textra"])
        self.assertEqual(self.run_main()[0], "hold")

    def test_a_whole_last_line_with_no_newline_still_counts(self):
        self.waive([f"{t}\tx" for t in THUMBS], end="")
        self.assertTrue(self.run_main()[0].startswith("clear"))

    def test_stored_bytes_or_a_bad_name_are_never_waived(self):
        self.waive_all()
        for reason in ("no-size-stored", "bad-name", "no-size"):
            self.reason = reason
            last, out = self.run_main()
            self.assertEqual(last, "hold", reason)
            self.assertIn(f"unheld          · 5 · {reason} 5", out)

    def test_line_1_is_data_unless_it_is_the_header(self):
        (self.record / A.WAIVED_FILE).write_text("".join(f"{t}\tx\n" for t in THUMBS))
        self.assertTrue(self.run_main()[0].startswith("clear"))
        self.assertEqual(A.read_waived(self.root / "archive"), frozenset(THUMBS))
        (self.record / A.WAIVED_FILE).write_text(
            "path\tnotes\n" + "".join(f"{t}\tx\n" for t in THUMBS[:4]))  # not the header
        self.assertEqual(A.read_waived(self.root / "archive"), frozenset(THUMBS[:4]) | {"path"})

    def test_no_file_is_an_empty_waiver(self):
        self.assertFalse((self.record / A.WAIVED_FILE).exists())
        self.assertEqual(self.run_main()[0], "hold")

    def test_more_than_50_rows_ignores_the_whole_waiver(self):
        extra = [f"Message/Media/g@g.us/z/{i}.thumb\tx" for i in range(46)]
        self.waive([f"{t}\tx" for t in THUMBS] + extra)  # 51 rows
        last, out = self.run_main()
        self.assertEqual(last, "hold")
        self.assertIn("waived          · too many", out)
        self.waive([f"{t}\tx" for t in THUMBS] + extra[:45])  # 50 rows
        self.assertTrue(self.run_main()[0].startswith("clear"))

    def test_the_waiver_is_read_from_the_archive_record_only(self):
        A.LOCAL_DIR.mkdir(parents=True, exist_ok=True)
        (A.LOCAL_DIR / A.WAIVED_FILE).write_text(
            "path\tnote\n" + "".join(f"{t}\tx\n" for t in THUMBS))
        self.assertEqual(self.run_main()[0], "hold")


class WaiverVaultTests(WaiverCases):
    def setUp(self):
        super().setUp()
        self.vault = self.root / "vault"
        os.environ["CALVAIRE_VAULT"] = str(self.vault)

    def test_the_five_thumbs_waived_with_a_vault_is_clear(self):
        self.waive_all()
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear · 20"), out)
        self.assertIn("held            · archive 1/6 · second 1/6 · vault 1/6", out)
        self.assertIn("unheld          · 0 · waived 5", out)
        when, rows = A.read_gate(self.record / A.GATE_FILE)
        self.assertEqual(len(rows), 6)  # one row per backup file
        self.assertEqual(sorted(p for p, d in rows if d == A.WAIVED_MARK),
                         sorted(f"view/{A.DOMAIN}/{t}" for t in THUMBS))
        text = (self.record / A.GATE_FILE).read_text()
        self.assertIn("files\t6\n", text)

    def test_vault_clear_with_waived_rows_then_hold_when_one_leaves_the_list(self):
        self.waive_all()
        self.assertTrue(self.run_main()[0].startswith("clear"))
        last, out = self.run_main(["--vault"])
        self.assertTrue(last.startswith("clear"), out)
        self.assertIn("held            · vault 1/6", out)
        self.waive([f"{t}\tx" for t in THUMBS[1:]])
        self.assertEqual(self.run_main(["--vault"])[0], "hold")

    def test_a_waived_row_for_a_non_thumb_is_hold(self):
        self.waive_all()
        self.run_main()
        g = self.record / A.GATE_FILE
        jpg = f"view/{A.DOMAIN}/Message/Media/g@g.us/a/1.jpg"
        text = "\n".join(f"{jpg}\t{A.WAIVED_MARK}" if line.startswith(jpg + "\t") else line
                         for line in g.read_text().split("\n"))
        g.write_text(text)
        self.waive([f"{t}\tx" for t in THUMBS] + ["Message/Media/g@g.us/a/1.jpg\tx"])
        self.assertEqual(self.run_main(["--vault"])[0], "hold")

    def test_a_hashed_file_marked_waived_by_hand_is_hold(self):
        """A hand edit of a hash row to waived-empty cannot be proven wrong by code
        in general; the cheap check: a file calvaire hashed is never waived."""
        self.waive_all()
        self.no_size.discard(THUMBS[0])  # copied and hashed this time
        self.assertTrue(self.run_main()[0].startswith("clear"))
        g = self.record / A.GATE_FILE
        row = f"view/{A.DOMAIN}/{THUMBS[0]}"
        g.write_text("\n".join(f"{row}\t{A.WAIVED_MARK}" if line.startswith(row + "\t") else line
                               for line in g.read_text().split("\n")))
        self.assertEqual(self.run_main(["--vault"])[0], "hold")

    def test_an_old_waived_mark_is_refused(self):
        self.waive_all()
        self.run_main()
        g = self.record / A.GATE_FILE
        g.write_text(g.read_text().replace(f"\t{A.WAIVED_MARK}\n", "\twaived\n"))
        self.assertIsNone(A.read_gate(g))
        self.assertEqual(self.run_main(["--vault"])[0], "hold")

    def test_a_hashes_line_that_does_not_decode_holds_a_waiver(self):
        """The bad line might be a waived thumb's own row: hold."""
        self.waive_all()
        self.assertTrue(self.run_main()[0].startswith("clear"))
        self.assertTrue(self.run_main(["--vault"])[0].startswith("clear"))
        with open(self.record / A.HASHES, "ab") as f:
            f.write(THUMBS[2].encode().replace(b"thumb", b"th\xffmb") + b"\t5\t" + b"a" * 64 + b"\n")
        last, out = self.run_main(["--vault"])
        self.assertEqual(last, "hold")
        self.assertIn("why             · waiver", out)

    def torn_hashes(self, damage):
        """A clear waiver run, then `damage(bytes of hashes.tsv)` written back."""
        self.waive_all()
        self.assertTrue(self.run_main()[0].startswith("clear"))
        h = self.record / A.HASHES
        h.write_bytes(damage(h.read_bytes()))
        return self.run_main(["--vault"])

    def test_an_unrelated_torn_hashes_line_keeps_the_waiver(self):
        """hashes.tsv is add-only: one torn line about another file must not hold
        every waived week for good."""
        line = b"Message/Media/g@g.us/a/other\xc3.jpg\t3\t" + b"0" * 64 + b"\n"
        last, out = self.torn_hashes(lambda b: b + line)
        self.assertTrue(last.startswith("clear"), out)
        self.assertTrue(self.run_main()[0].startswith("clear"))
        self.assertTrue(self.run_main(["--vault"])[0].startswith("clear"))

    ROW = THUMBS[0].encode() + b"\t5\t" + b"a" * 64 + b"\n"  # a waived path's own row

    def assert_torn_row_holds(self, damage):
        last, out = self.torn_hashes(damage)
        self.assertEqual(last, "hold")
        self.assertIn("why             · waiver", out)

    def test_a_torn_byte_in_a_waived_row_holds(self):
        self.assert_torn_row_holds(lambda b: b + self.ROW.replace(b"t1.", b"t1\x9a"))

    def test_a_waived_row_with_a_torn_tab_holds(self):
        self.assert_torn_row_holds(lambda b: b + self.ROW.replace(b"\t", b"\x89", 1))

    def test_a_waived_row_joined_by_a_torn_newline_holds(self):
        self.assert_torn_row_holds(lambda b: b[:-1] + b"\x8a" + self.ROW)

    def test_a_waived_row_cut_inside_the_path_holds(self):
        self.assert_torn_row_holds(lambda b: b + THUMBS[0].encode()[:24] + b"\xe2\n")

    def test_a_waived_row_with_a_torn_byte_in_its_hash_holds(self):
        self.assert_torn_row_holds(lambda b: b + self.ROW.replace(b"aaaa", b"a\xa0aa", 1))

    def test_a_non_ascii_waived_row_with_a_flipped_letter_byte_holds(self):
        """A path letter's second byte flipped to ASCII: one byte other, one torn."""
        self.assertTrue(A.torn_row_of(
            ("Message/Media/g@g.us/a/té.thumb".encode().replace(b"\xa9", b")")
             + b"\t5\t" + b"a" * 64 + b"\n").decode("utf-8", "surrogateescape"),
            "Message/Media/g@g.us/a/té.thumb"))
        self.assertFalse(A.torn_row_of(
            (b"Message/Media/g@g.us/a/other\xc3.jpg\t3\t" + b"0" * 64 + b"\n")
            .decode("utf-8", "surrogateescape"), THUMBS[0]))

    def test_a_damaged_size_row_of_a_waived_path_holds(self):
        """The row cannot prove bytes, but it says calvaire hashed the thumb."""
        self.assert_torn_row_holds(lambda b: b + self.ROW.replace(b"\t5\t", b"\t5x\t"))

    def test_a_damaged_size_row_of_another_path_keeps_the_waiver(self):
        line = b"Message/Media/g@g.us/a/other.jpg\t3x\t" + b"0" * 64 + b"\n"
        last, out = self.torn_hashes(lambda b: b + line)
        self.assertTrue(last.startswith("clear"), out)

    def test_a_waived_path_the_archive_holds_is_hold(self):
        self.waive_all()
        self.assertTrue(self.run_main()[0].startswith("clear"))
        p = self.root / "archive" / "view" / A.DOMAIN / THUMBS[3]
        p.write_bytes(b"x")
        last, out = self.run_main(["--vault"])
        self.assertEqual(last, "hold")
        self.assertIn("why             · waiver", out)

    def test_gate_tsv_keeps_its_file_count(self):
        self.waive_all()
        self.run_main()
        g = self.record / A.GATE_FILE
        lines = g.read_text().split("\n")
        g.write_text("\n".join([l for l in lines if not l.endswith("\t" + A.WAIVED_MARK)]))
        self.assertIsNone(A.read_gate(g))
        self.assertEqual(self.run_main(["--vault"])[0], "hold")


class StanzaMergeTests(unittest.TestCase):
    """Merge by the full id: two messages that both carry "stanza" are one
    exactly when the ids are equal."""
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
        """One export week: rows are (Z_PK row, message), merged; returns the row."""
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
        chat = A.load_record(self.archive / "record" / "chats.json")[self.G]
        return sorted(((m.sender, m.data, m.caption, getattr(m, "stanza", None))
                       for m in chat.values()), key=str)

    def sender(self, m, who):
        m.sender = who
        return m

    def test_two_senders_same_second_same_words_with_other_ids_stay_two(self):
        a = self.sender(sid(msg("K1", self.T, "ok"), "S-A"), "mj")
        b = self.sender(sid(msg("K1", self.T, "ok"), "S-B"), "peter")
        self.assertFalse(A.key_collides(msg("K1", self.T, "ok"), msg("K1", self.T, "ok")))
        self.merge((7, a))
        row = self.merge((8, b))  # rekeyed to the same cut key as the held one
        self.assertEqual(row["added"], 1)
        self.assertEqual(self.held(), [("mj", "ok", None, "S-A"), ("peter", "ok", None, "S-B")])
        self.again()

    def test_another_senders_photo_with_another_id_is_never_an_upgrade(self):
        a = self.sender(sid(msg("K1", self.T, missing=True), "S-A"), "mj")
        b = self.sender(sid(msg("K1", self.T, media=self.P2), "S-B"), "peter")
        self.assertFalse(A.key_collides(msg("K1", self.T, missing=True),
                                        msg("K1", self.T, media=self.P2)))
        self.merge((7, a))
        row = self.merge((8, b))
        self.assertEqual((row["added"], row["upgraded"]), (1, 0))
        self.assertEqual(self.held(), [("mj", A.MISSING, None, "S-A"),
                                       ("peter", self.P2, None, "S-B")])
        self.again()

    def test_the_same_id_held_file_and_new_missing_keeps_the_file(self):
        self.merge((7, sid(cap(msg("K1", self.T, media=self.P1), "cake"), "S-A")))
        row = self.merge((7, sid(cap(msg("K1", self.T + 1, missing=True), "cake"), "S-A")))
        self.assertEqual((row["added"], row["upgraded"]), (0, 0))
        self.assertEqual(self.held(), [(None, self.P1, "cake", "S-A")])
        self.again()

    def test_the_same_id_held_none_and_new_file_is_an_upgrade(self):
        self.merge((7, sid(msg("K1", self.T, missing=True), "S-A")))
        row = self.merge((7, sid(msg("K1", self.T, media=self.P2), "S-A")))
        self.assertEqual((row["added"], row["upgraded"]), (0, 1))
        self.assertEqual(self.held(), [(None, self.P2, None, "S-A")])
        self.again()

    def test_a_held_message_without_an_id_takes_it_and_nothing_else(self):
        T, P1, P2 = self.T, self.P1, self.P2
        for held, new, file_fields in (
                (msg("K1", T, "hi"), msg("K1", T, "hi, other fields"), False),
                (cap(msg("K1", T, media=P1), "menu.pdf"), msg("K1", T, "menu.pdf"), False),
                (msg("K1", T, missing=True), msg("K1", T, media=P2), True)):
            with self.subTest(held=held.data, new=new.data):
                self.tearDown()
                self.setUp()
                held.read_timestamp, new.read_timestamp = "held", "new"
                if new.data == "hi, other fields":
                    new.data = "hi"
                    new.time = "13:00"
                self.merge((7, held))
                before = A.load_record(self.archive / "record" / "chats.json")[self.G]
                (bkey, bmsg), = before.items()
                before_json = bmsg.to_json()
                row = self.merge((7, sid(new, "S-A")))
                self.assertEqual((row["added"], row["upgraded"]), (0, int(file_fields)))
                after = A.load_record(self.archive / "record" / "chats.json")[self.G]
                self.assertEqual(list(after.keys()), [bkey])
                got = after.get_message(bkey).to_json()
                self.assertEqual(got.pop("stanza"), "S-A")
                self.assertIs(got.pop("stanza_guess"), True)
                if file_fields:  # the existing upgrade: file fields only
                    for f in ("media", "data", "mime", "meta"):
                        before_json[f] = got[f]
                self.assertEqual(got, before_json)
                self.again()

    def test_two_mac_rows_with_one_full_id_give_it_to_both_held_copies(self):
        """WhatsApp for Mac can hold two rows with the same full id, time, side
        and words. Held before the id, both copies take it; nothing is added."""
        self.merge((7, msg("K1", self.T, "ok")), (8, msg("K1", self.T, "ok")))
        self.assertEqual(len(self.held()), 2)
        row = self.merge((7, sid(msg("K1", self.T, "ok"), "S-A")),
                         (8, sid(msg("K1", self.T, "ok"), "S-A")))
        self.assertEqual((row["added"], row["upgraded"]), (0, 0))
        self.assertEqual(self.held(), [(None, "ok", None, "S-A")] * 2)
        self.again()

    def test_a_rerun_adds_nothing_with_ids(self):
        rows = [(7, self.sender(sid(msg("K1", self.T, "ok"), "S-A"), "mj")),
                (8, self.sender(sid(msg("K1", self.T, "ok"), "S-B"), "peter")),
                (9, sid(msg("K2", self.T + 5, media=self.P1), "S-C"))]
        self.assertEqual(self.merge(*rows)["added"], 3)
        self.again()
        self.assertEqual(self.merge(*rows)["added"], 0)
        self.assertEqual(len(self.held()), 3)


class StanzaTests(unittest.TestCase):
    """The full id: add_stanzas reads ZWAMESSAGE (Z_PK, ZSTANZAID) of the work
    copy and puts the full id on each exported message keyed by its Z_PK."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def mac_db(self, rows):
        import sqlite3
        db = self.root / "ChatStorage.sqlite"
        con = sqlite3.connect(db)
        con.execute("create table ZWAMESSAGE (Z_PK integer primary key, ZSTANZAID)")
        con.executemany("insert into ZWAMESSAGE values (?, ?)", rows)
        con.commit()
        con.close()
        return db

    def test_full_id_by_row_and_back_through_the_record(self):
        full7, full8 = "AAAAAAAAAAAAAAAAA" + "1" * 15, "AAAAAAAAAAAAAAAAA" + "2" * 15
        db = self.mac_db([(7, full7), (8, full8), (9, "B" * 32), (10, None)])
        c = chat("g")
        for k, m in zip(["7", "8", "9", "10"], [
                msg("AAAAAAAAAAAAAAAAA", 1700000000, "same"),
                msg("AAAAAAAAAAAAAAAAA", 1700000000, "same"),
                msg("CCCCCCCCCCCCCCCCC", 1700000001, "not its row"),
                msg("DDDDDDDDDDDDDDDDD", 1700000002, "no id")]):
            c.add_message(k, m)
        calls = ChatStore("ios", "calls")
        calls.add_message("CALL-1", msg("CALL-1", 1700000003, "call"))
        write_export(self.root / "out", {"g@g.us": c, "000000000000000": calls}, {})
        n = A.add_stanzas(db, self.root / "out" / "result.json")
        self.assertEqual(n, 2)
        data = json.loads((self.root / "out" / "result.json").read_text())
        got = {k: m.get("stanza") for k, m in data["g@g.us"]["messages"].items()}
        self.assertEqual(got, {"7": full7, "8": full8, "9": None, "10": None})
        self.assertNotIn("stanza", data["000000000000000"]["messages"]["CALL-1"])
        # the exporter's from_json drops "stanza"; load_record sets it again
        new = A.load_record(self.root / "out" / "result.json")
        self.assertEqual(new["g@g.us"].get_message("7").stanza, full7)
        self.assertFalse(hasattr(new["g@g.us"].get_message("9"), "stanza"))
        # and it survives a merge into the record and a read back
        archive = self.root / "archive"
        archive.mkdir()
        A.merge_export(self.root / "out", archive)
        rec = A.load_record(archive / "record" / "chats.json")["g@g.us"]
        self.assertEqual(sorted(getattr(m, "stanza", None) or "" for m in rec.values()),
                         ["", "", full7, full8])

    def test_an_unreadable_database_stops(self):
        (self.root / "out").mkdir()
        (self.root / "out" / "result.json").write_text("{}")
        bad = self.root / "bad.sqlite"
        bad.write_bytes(b"not a database at all, not at all")
        with self.assertRaises(A.Stop) as cm:
            A.add_stanzas(bad, self.root / "out" / "result.json")
        self.assertEqual(cm.exception.status, "stanza-unreadable")


class MacSyncTests(RunHarness):
    """B1 (D-29): the word is hold when WhatsApp for Mac's newest message is
    more than 6 h older than the backup, or its message count is below the
    count the last full run saw (local.json "mac_messages"). With a vault, so
    the word could be clear otherwise; --vault holds too (no gate.tsv)."""

    def setUp(self):
        super().setUp()
        self.vault = self.root / "vault"
        os.environ["CALVAIRE_VAULT"] = str(self.vault)
        self.record = self.root / "archive" / "record"

    def mac(self, count, behind_h):
        newest = None if behind_h is None else \
            dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=behind_h)
        A.mac_summary = lambda db: (count, newest)

    def local(self):
        return json.loads((self.root / "local" / "local.json").read_text())

    def test_a_mac_6_h_behind_the_backup_is_hold(self):
        self.mac(1, 7)
        last, out = self.run_main()
        self.assertEqual(last, "hold", out)
        self.assertIn("mac-behind", out)
        self.assertFalse((self.record / A.GATE_FILE).exists())
        last, out = self.run_main(["--vault"])
        self.assertEqual(last, "hold", out)

    def test_a_mac_5_h_behind_is_clear(self):
        self.mac(1, 5)
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear"), out)
        self.assertNotIn("mac-behind", out)

    def test_no_newest_message_is_hold(self):
        self.mac(1, None)
        last, out = self.run_main()
        self.assertEqual(last, "hold", out)
        self.assertIn("mac-behind", out)

    def test_an_unreadable_count_is_hold(self):
        self.mac(None, 0)
        last, out = self.run_main()
        self.assertEqual(last, "hold", out)

    def test_a_count_below_the_last_full_run_is_hold(self):
        self.mac(10, 0)
        self.assertTrue(self.run_main()[0].startswith("clear"))
        self.assertEqual(self.local()["mac_messages"], 10)
        self.mac(9, 0)
        last, out = self.run_main()
        self.assertEqual(last, "hold", out)
        self.assertIn("mac-shrank", out)
        self.assertFalse((self.record / A.GATE_FILE).exists())
        # the count this run saw is stored: the next run compares with it
        self.assertEqual(self.local()["mac_messages"], 9)
        self.assertTrue(self.run_main()[0].startswith("clear"))

    def test_no_stored_count_needs_only_the_time_rule(self):
        self.mac(0, 0)
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear"), out)

    def test_a_stored_count_that_is_not_a_number_is_hold(self):
        (self.root / "local").mkdir(parents=True, exist_ok=True)
        (self.root / "local" / "local.json").write_text('{"mac_messages": "9"}')
        self.mac(10, 0)
        self.assertEqual(self.run_main()[0], "hold")


class CloneTests(unittest.TestCase):
    """B9 (D-29): with a vault set and the second copy on the archive's APFS
    volume, media goes into the second copy as a clone (clonefile). A link is
    never followed, a stale part file goes first, and any error falls back to
    the plain copy. The sha256 check after the copy is the same."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.src = self.root / "a.jpg"
        self.src.write_bytes(b"photo bytes")
        self.second = self.root / "second"
        self.second.mkdir()
        self.dst = self.second / "view" / "a.jpg"

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_clone_holds_the_same_bytes(self):
        with mock.patch.object(A, "clone_file", wraps=A.clone_file) as cl:
            got = A.copy_checked(self.src, self.dst, self.second, clone=True, spare=0)
        self.assertEqual(got, sha(b"photo bytes"))
        self.assertEqual(self.dst.read_bytes(), b"photo bytes")
        self.assertEqual(cl.call_count, 1)
        self.assertFalse((self.dst.parent / A.TMP_NAME).exists())

    def test_clone_file_clones_and_never_follows_a_link(self):
        part = self.root / A.TMP_NAME
        self.assertTrue(A.clone_file(self.src, part))
        self.assertEqual(part.read_bytes(), b"photo bytes")
        part.write_bytes(b"stale")  # a stale part file is removed first
        self.assertTrue(A.clone_file(self.src, part))
        self.assertEqual(part.read_bytes(), b"photo bytes")
        part.unlink()
        link = self.root / "link.jpg"
        link.symlink_to(self.src)
        self.assertFalse(A.clone_file(link, part))
        self.assertFalse(os.path.lexists(part))

    def test_any_clone_error_falls_back_to_the_copy(self):
        with mock.patch.object(A, "clone_file", return_value=False) as cl:
            got = A.copy_checked(self.src, self.dst, self.second, clone=True, spare=0)
        self.assertEqual(got, sha(b"photo bytes"))
        self.assertEqual(self.dst.read_bytes(), b"photo bytes")
        self.assertEqual(cl.call_count, 1)

    def test_no_clone_unless_asked(self):
        with mock.patch.object(A, "clone_file") as cl:
            A.copy_checked(self.src, self.dst, self.second, spare=0)
        cl.assert_not_called()


class CloneRunTests(RunHarness):
    """The full run clones media into the second copy only with a vault set."""

    def test_with_a_vault_media_is_cloned(self):
        with mock.patch.object(A, "clone_file", wraps=A.clone_file) as cl:
            last, out = self.run_main()
        self.assertTrue(last.startswith("clear"), out)
        self.assertEqual(cl.call_count, len(self.MEDIA))
        second = self.root / "icloud" / "calvaire" / "view" / A.DOMAIN
        for rel, (data, _) in self.MEDIA.items():
            self.assertEqual((second / rel).read_bytes(), data)

    def test_with_no_vault_media_is_copied(self):
        os.environ.pop("CALVAIRE_VAULT")
        with mock.patch.object(A, "clone_file", wraps=A.clone_file) as cl:
            self.assertEqual(self.run_main()[0], "hold")
        cl.assert_not_called()


class RecordGzTests(VaultBase):
    """B10 (D-29): a record file over 1 MB goes to the vault as <name>.gz
    (mtime 0 in the header, so the same bytes give the same file), proven by
    read-back. The plain copy already there is left as it is. --vault-record
    gives back plain files: the newest of <name> and <name>.gz."""

    def big(self, n=1_200_000, tail=b""):
        data = b"{" + b"".join(b'"m%07d": "x", ' % i for i in range(n // 15)) + tail + b'"z": 0}'
        self.assertGreater(len(data), A.RECORD_GZ)
        (self.archive / "record" / "chats.json").write_bytes(data)
        return data

    def test_a_big_record_file_goes_up_as_gz_and_round_trips(self):
        import gzip
        os.environ["CALVAIRE_RCLONE"] = str(stand_in(self.root))
        (self.archive / "record" / "small.tsv").write_text("a\tb\n")
        data = self.big()
        self.assertTrue(self.step()[3])
        vrec = Path(self.vault) / "record"
        gz = (vrec / "chats.json.gz").read_bytes()
        self.assertEqual(gz[4:8], b"\0\0\0\0")  # mtime 0
        self.assertEqual(gzip.decompress(gz), data)
        self.assertFalse((vrec / "chats.json").exists())
        self.assertEqual((vrec / "small.tsv").read_text(), "a\tb\n")  # small stays plain
        self.assertIn("cat", self.verbs())  # read back
        sent = self.verbs().count("copyto-record")
        self.assertTrue(self.step()[3])  # the same bytes: nothing goes up again
        self.assertEqual(self.verbs().count("copyto-record"), sent)
        # the way back: plain files
        dest = self.root / "restored"
        with contextlib.redirect_stdout(io.StringIO()):
            A.vault_record(self.vault, dest)
        self.assertEqual((dest / "chats.json").read_bytes(), data)
        self.assertEqual((dest / "small.tsv").read_text(), "a\tb\n")

    def test_the_plain_copy_on_the_vault_is_left_as_it_is(self):
        vrec = Path(self.vault) / "record"
        vrec.mkdir(parents=True)
        (vrec / "chats.json").write_bytes(b"{}")  # an old plain copy
        os.utime(vrec / "chats.json", (1_700_000_000, 1_700_000_000))
        data = self.big()
        self.assertTrue(self.step()[3])
        self.assertEqual((vrec / "chats.json").read_bytes(), b"{}")
        dest = self.root / "restored"
        with contextlib.redirect_stdout(io.StringIO()):
            A.vault_record(self.vault, dest)
        self.assertEqual((dest / "chats.json").read_bytes(), data)  # the newer, the .gz

    def test_a_failed_read_back_is_a_failed_record_copy(self):
        self.big()
        os.environ["CALVAIRE_RCLONE"] = str(stand_in(self.root, fail=("cat",)))
        self.assertFalse(self.step()[3])


class LauncherTests(unittest.TestCase):
    """B13 (D-29): run.command and upload.sh call the venv in Application
    Support through one quoted PY, and the repo's .venv only when that file
    is missing. Stand-in pythons only: nothing real runs."""

    def setUp(self):
        import shutil
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo with space"
        self.repo.mkdir()
        here = Path(A.__file__).parent
        for name in ("run.command", "upload.sh"):
            shutil.copy2(here / name, self.repo / name)
        self.home = self.root / "home"
        self.log = self.root / "calls.log"

    def tearDown(self):
        self.tmp.cleanup()

    def stand_in(self, path, tag):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'#!/bin/sh\necho "{tag} $*" >> "{self.log}"\n')
        path.chmod(0o755)

    def run_script(self, name, *args):
        import subprocess
        env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin"}
        subprocess.run(["/bin/zsh", str(self.repo / name), *args], env=env, check=False,
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_the_application_support_venv_first(self):
        self.stand_in(self.home / "Library/Application Support/calvaire/venv/bin/python", "new")
        self.stand_in(self.repo / ".venv/bin/python", "old")
        self.assertEqual(self.run_script("run.command", "--messages-only"),
                         ["new archive.py --messages-only"])
        self.assertEqual(self.run_script("upload.sh"),
                         ["new archive.py --messages-only", "new archive.py --vault"])

    def test_the_repo_venv_only_when_the_new_one_is_missing(self):
        self.stand_in(self.repo / ".venv/bin/python", "old")
        self.assertEqual(self.run_script("run.command"), ["old archive.py"])
        self.assertEqual(self.run_script("upload.sh"), ["old archive.py", "old archive.py --vault"])


if __name__ == "__main__":
    unittest.main()
