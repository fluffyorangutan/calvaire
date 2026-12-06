"""refuter's tests for the vault. Each test asserts the SAFE outcome, so a failure is a finding."""

import datetime as dt
import errno
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import archive as A
from test_archive import VaultBase, VaultRunTests, RCLONE, make_zip, sha, stand_in
import unittest


class R1_VaultLostAfterProof(VaultRunTests):
    def test_clear_with_an_empty_vault(self):
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear"), out)
        # the vault loses its bundles (drive swapped, remote repointed, folder emptied)
        shutil.rmtree(self.vault)
        self.vault.mkdir()
        last, out = self.run_main()  # a new full run, same media on the phone
        bundles = list((self.vault / "bundles").glob("*.tar")) if (self.vault / "bundles").exists() else []
        # SAFE: hold, because the vault holds no bundle at all
        self.assertFalse(last.startswith("clear") and not bundles,
                         "clear while the vault holds no bundle:\n" + out)


class R2_SeedListFromAnotherPlace(VaultBase):
    """Changed by ruling 2 (20 nov 2026): CALVAIRE_SEED_LIST is the operator's
    vouch. A listing from another place is caught only by the read-back sample
    (SEED_SAMPLE files, AT_ONCE side by side), so these tests say exactly that."""

    def setup_wrong_listing(self, n=300):
        rels = [self.media(f"Message/Media/g@g.us/a/{i}.jpg", f"file {i}".encode())
                for i in range(n)]
        shutil.copytree(self.archive / "view", Path(self.vault) / "view")
        missing = rels[7]
        (Path(self.vault) / missing).unlink()  # the vault lacks this one file
        # a listing made of the ARCHIVE, not the vault, handed in by CALVAIRE_SEED_LIST
        out = subprocess.run([RCLONE, "lsjson", "-R", "--hash", "--files-only",
                              str(self.archive / "view")], capture_output=True, check=True)
        f = self.root / "listing.json"
        f.write_bytes(out.stdout)
        os.environ["CALVAIRE_SEED_LIST"] = str(f)
        return missing

    def test_a_sampled_wrong_file_stops_the_seed_with_nothing_written(self):
        missing = self.setup_wrong_listing()
        real = A.pick_sample
        with mock.patch.object(A, "pick_sample",
                               lambda items, k: [missing] + real([i for i in items if i != missing],
                                                                 k - 1)):
            with self.assertRaises(A.Stop) as cm:
                with mock.patch("sys.stdout"):
                    A.vault_seed(self.archive, self.vault)
        self.assertEqual(cm.exception.status, "seed-sample-wrong")
        self.assertFalse((self.archive / "record" / A.VAULT_LEDGER).exists())

    def test_a_wrong_listing_the_sample_misses_is_seeded(self):
        """The truth: the seed trusts the listing past its sample."""
        missing = self.setup_wrong_listing()
        real = A.pick_sample
        with mock.patch.object(A, "pick_sample",
                               lambda items, k: real([i for i in items if i != missing], k)):
            with mock.patch("sys.stdout"):
                A.vault_seed(self.archive, self.vault)
        self.assertIn(missing, self.ledger())

    def test_the_sample_is_100_files_8_at_a_time(self):
        self.assertEqual((A.SEED_SAMPLE, A.AT_ONCE), (100, 8))


class R3_IndexSplitlinesDeadEnd(VaultBase):
    def run_case(self, name):
        bad = self.media(f"Message/Media/g@g.us/a/{name}", b"doc")
        good = self.media("Message/Media/g@g.us/a/1.jpg", b"one")
        os.environ["CALVAIRE_RCLONE"] = str(stand_in(self.root))
        self.step()
        self.step()
        later = self.media("Message/Media/g@g.us/b/2.jpg", b"two")
        self.step()
        return bad, good, later

    def test_line_separator_in_a_name(self):
        bad, good, later = self.run_case("x y.pdf")
        print(f"\n[R3 u2028] ledger={len(self.ledger())} outbox={len(self.outbox())} "
              f"copyto={self.verbs().count('copyto')} bundles={len(self.bundles())}")
        self.assertIn(later, self.ledger(), "one odd name blocks every later bundle")

    def test_backslash_in_a_name(self):
        bad, good, later = self.run_case("a\\b.pdf")
        print(f"\n[R3 backslash] ledger={len(self.ledger())} outbox={len(self.outbox())} "
              f"copyto={self.verbs().count('copyto')}")
        self.assertIn(later, self.ledger(), "one odd name blocks every later bundle")


class R4_RecordCopyReplacesVaultFiles(VaultBase):
    def test_vault_record_file_is_replaced_by_a_smaller_one(self):
        rec = self.archive / "record"
        (rec / "chats.json").write_text("{" + '"x": 1, ' * 50 + '"y": 2}')
        self.step()
        vcopy = Path(self.vault) / "record" / "chats.json"
        before = vcopy.read_bytes()
        (rec / "chats.json").write_text("{}")  # a shrunk or emptied record
        self.step()
        after = vcopy.read_bytes()
        print(f"\n[R4] vault record/chats.json: {len(before)} -> {len(after)} bytes")
        self.assertGreaterEqual(len(after), len(before), "a vault file was replaced by a smaller one")

    def test_lost_ledger_same_second_rebundle_replaces_a_proven_bundle(self):
        self.media("Message/Media/g@g.us/a/1.jpg", b"one")
        os.environ["CALVAIRE_RCLONE"] = str(stand_in(self.root))
        fixed = 1_800_000_000.0
        with mock.patch.object(A.time, "time", return_value=fixed):
            self.step()
            (self.archive / "record" / A.VAULT_LEDGER).unlink()
            self.step()
        print(f"\n[R4b] copyto calls={self.verbs().count('copyto')} bundles={self.bundles()}")
        self.assertEqual(self.verbs().count("copyto"), 1, "a proven bundle name was uploaded over")

class R5_UnpackThroughTempLink(VaultBase):
    def test_a_link_at_the_temp_name_is_written_through(self):
        rel = self.media("Message/Media/g@g.us/a/1.jpg", b"one")
        self.step()
        dest = self.root / "restored"
        victim = self.root / "victim.txt"
        victim.write_bytes(b"precious bytes")
        (dest / rel).parent.mkdir(parents=True)
        (dest / rel).parent.joinpath(A.TMP_NAME).symlink_to(victim)
        with mock.patch("sys.stdout"):
            A.vault_unpack(self.vault, dest)
        print(f"\n[R5] victim now: {victim.read_bytes()!r}")
        self.assertEqual(victim.read_bytes(), b"precious bytes", "a file outside DEST overwritten")


if __name__ == "__main__":
    unittest.main()


class R6_SeedCheckFileFromSpec(VaultBase):
    def test_combined_check_file_is_refused(self):
        self.media("Message/Media/g@g.us/a/1.jpg", b"one")
        f = self.root / "check.txt"
        f.write_text(f"= {A.DOMAIN}/Message/Media/g@g.us/a/1.jpg\n")
        os.environ["CALVAIRE_SEED_LIST"] = str(f)
        with self.assertRaises(A.Stop) as cm:
            with mock.patch("sys.stdout"):
                A.vault_seed(self.archive, self.vault)
        print(f"\n[R6] {cm.exception.status}")


class R7_TornBundleRowHeals(VaultRunTests):
    """A bundles.tsv row whose size lost its ASCII digits:
    the vault step reads the bundle back once and adds a good row, so the
    word is not hold for good. Any doubt adds nothing."""

    def bundle_rows(self):
        return [l.split("\t") for l in (self.record / A.BUNDLES_FILE).read_text().splitlines()]

    def write_rows(self, rows):
        (self.record / A.BUNDLES_FILE).write_text("".join("\t".join(r) + "\n" for r in rows))

    def torn(self, row):
        return [row[0], row[1] + "²", *row[2:]]

    def good_then(self, change):
        self.assertTrue(self.run_main()[0].startswith("clear"))
        rows = self.bundle_rows()
        self.assertEqual(len(rows), 1)
        self.write_rows(change(rows[0]))
        return rows[0]

    def test_a_torn_size_heals_then_clear(self):
        good = self.good_then(lambda r: [self.torn(r)])
        last, out = self.run_main(["--vault"])
        self.assertTrue(last.startswith("clear"), out)
        self.assertIn("healed-rows 1", out)
        self.assertEqual(A.read_bundles(self.root / "archive")[good[0]],
                         (int(good[1]), good[2], good[3]))
        for argv in (["--vault"], []):
            last, out = self.run_main(argv)
            self.assertTrue(last.startswith("clear"), out)
            self.assertNotIn("healed-rows", out)

    def no_heal(self, change):
        self.good_then(change)
        before = (self.record / A.BUNDLES_FILE).read_bytes()
        name = self.bundle_rows()[0][0]
        for _ in range(2):
            last, out = self.run_main(["--vault"])
            self.assertEqual(last, "hold", out)
            self.assertNotIn("healed-rows", out)
        self.no_row_added(before, name)

    def test_two_damaged_pairs_never_heal(self):
        self.no_heal(lambda r: [self.torn(r), self.torn([*r[:3], "0" * 40])])

    def test_a_conflict_never_heals(self):
        self.no_heal(lambda r: [r, self.torn([r[0], r[1], "0" * 64, r[3]])])

    def test_a_listed_sha1_that_differs_never_heals(self):
        self.no_heal(lambda r: [self.torn([*r[:3], "0" * 40])])

    def test_a_sha256_the_name_does_not_carry_never_heals(self):
        self.no_heal(lambda r: [self.torn([r[0], r[1], "0" * 64, r[3]])])

    def test_a_bundle_gone_from_the_vault_never_heals(self):
        self.good_then(lambda r: [self.torn(r)])
        for tar in (self.vault / "bundles").glob("*.tar"):
            tar.rename(self.root / tar.name)
        before = (self.record / A.BUNDLES_FILE).read_bytes()
        name = self.bundle_rows()[0][0]
        last, out = self.run_main(["--vault"])
        self.assertEqual(last, "hold", out)
        # no row for the gone bundle; a new bundle of its files, built in a later
        # second (another name), may add its own row (D-23 ruling 2)
        self.no_row_added(before, name)

    def test_bad_bytes_in_the_vault_never_heal(self):
        self.good_then(lambda r: [self.torn(r)])
        os.environ["CALVAIRE_RCLONE"] = str(stand_in(self.root, bad_cat=True))
        before = (self.record / A.BUNDLES_FILE).read_bytes()
        last, out = self.run_main(["--vault"])
        self.assertEqual(last, "hold", out)
        self.assertEqual((self.record / A.BUNDLES_FILE).read_bytes(), before)

    def test_a_listing_with_no_size_never_heals(self):
        good = self.good_then(lambda r: [self.torn(r)])
        archive, vault = self.root / "archive", str(self.vault.resolve())
        for size in (None, 0, True, "9"):
            with self.subTest(size=size), \
                    mock.patch.object(A, "rclone_list", return_value={good[0]: (size, good[3])}), \
                    mock.patch.object(A, "prove") as prove:
                self.assertEqual(A.heal_bundle_rows(archive, vault), 0)
                prove.assert_not_called()

    def no_usable_row(self, good, how):
        """bundles.tsv keeps a row for the bundle that read_bundles cannot use."""
        if how == "not-utf8":  # a size byte torn to a byte that is not UTF-8
            line = f"{good[0]}\t{good[1]}".encode() + b"\xb2\t" + f"{good[2]}\t{good[3]}\n".encode()
        elif how == "bad-sha1":
            line = "\t".join([*good[:3], "z" * 40]).encode() + b"\n"
        else:
            line = "\t".join([*good[:2], "z" * 64, good[3]]).encode() + b"\n"
        (self.record / A.BUNDLES_FILE).write_bytes(line)
        self.assertNotIn(good[0], A.read_bundles(self.root / "archive"))

    def heals_from_the_vault_alone(self, how):
        good = self.good_then(lambda r: [r])
        self.no_usable_row(good, how)
        last, out = self.run_main(["--vault"])
        self.assertTrue(last.startswith("clear"), out)
        self.assertIn("healed-rows 1", out)
        self.assertEqual(A.read_bundles(self.root / "archive")[good[0]],
                         (int(good[1]), good[2], good[3]))
        for argv in (["--vault"], []):
            last, out = self.run_main(argv)
            self.assertTrue(last.startswith("clear"), out)
            self.assertNotIn("healed-rows", out)

    def test_a_size_torn_to_a_byte_that_is_not_utf8_heals_from_the_vault_alone(self):
        self.heals_from_the_vault_alone("not-utf8")

    def test_a_bad_sha1_field_heals_from_the_vault_alone(self):
        self.heals_from_the_vault_alone("bad-sha1")

    def test_a_bad_sha256_field_heals_from_the_vault_alone(self):
        self.heals_from_the_vault_alone("bad-sha256")

    def torn_line_heals(self, tear, bundles=1):
        """bundles.tsv torn so no line starts with a bundle's name: every
        ledger-named bundle heals from the vault alone, then clear."""
        self.assertTrue(self.run_main()[0].startswith("clear"))
        if bundles == 2:
            self.media["Message/Media/g@g.us/a/3.jpg"] = (b"three", 1700000000)
            self.assertTrue(self.run_main()[0].startswith("clear"))
        lines = (self.record / A.BUNDLES_FILE).read_bytes().splitlines()
        self.assertEqual(len(lines), bundles)
        goods = [l.decode().split("\t") for l in lines]
        (self.record / A.BUNDLES_FILE).write_bytes(tear(lines))
        last, out = self.run_main(["--vault"])
        self.assertTrue(last.startswith("clear"), out)
        self.assertIn(f"healed-rows {bundles}", out)
        for good in goods:
            self.assertEqual(A.read_bundles(self.root / "archive")[good[0]],
                             (int(good[1]), good[2], good[3]))
        for argv in (["--vault"], []):
            last, out = self.run_main(argv)
            self.assertTrue(last.startswith("clear"), out)
            self.assertNotIn("healed-rows", out)

    def test_a_torn_tab_heals_from_the_vault_alone(self):
        self.torn_line_heals(lambda ls: ls[0].replace(b"\t", b"\xb2", 1) + b"\n")

    def test_a_torn_newline_heals_both_from_the_vault_alone(self):
        self.torn_line_heals(lambda ls: ls[0] + b"\xb2" + ls[1] + b"\n", bundles=2)

    def test_a_torn_name_byte_heals_from_the_vault_alone(self):
        self.torn_line_heals(lambda ls: ls[0][:5] + b"\xb2" + ls[0][6:] + b"\n")

    def test_a_flipped_name_letter_heals_from_the_vault_alone(self):
        def flip(ls):
            n = ls[0]
            return n[:2] + (b"1" if n[2:3] != b"1" else b"2") + n[3:] + b"\n"
        self.torn_line_heals(flip)

    def test_a_lost_bundles_file_heals_from_the_vault_alone(self):
        self.torn_line_heals(lambda ls: b"")

    def vault_alone_no_heal(self, setup):
        good = self.good_then(lambda r: [r])
        self.no_usable_row(good, "not-utf8")
        setup(good)
        before = (self.record / A.BUNDLES_FILE).read_bytes()
        R10_FailedBundleReadBackSticks.next_second(self)  # a new bundle gets a new name
        last, out = self.run_main(["--vault"])
        self.assertEqual(last, "hold", out)
        self.assertNotIn("healed-rows", out)
        self.no_row_added(before, good[0])

    def no_row_added(self, before, name):
        """bundles.tsv gained no row of bundle `name`; a new bundle of its
        files (D-23 ruling 2, after a whole read that is not a proof) may add
        its own row after `before`."""
        after = (self.record / A.BUNDLES_FILE).read_bytes()
        self.assertTrue(after.startswith(before), (after, before))
        self.assertNotIn(name.encode(), after[len(before):])

    def test_the_vault_alone_never_heals_bad_bytes(self):
        self.vault_alone_no_heal(lambda g: os.environ.__setitem__(
            "CALVAIRE_RCLONE", str(stand_in(self.root, bad_cat=True))))

    def test_the_vault_alone_never_heals_a_bundle_gone(self):
        def gone(good):
            for tar in (self.vault / "bundles").glob("*.tar"):
                tar.rename(self.root / tar.name)
        self.vault_alone_no_heal(gone)

    def test_the_vault_alone_never_heals_an_index_that_lacks_a_ledger_row(self):
        def extra(good):
            vault = A.read_ledger(self.record / A.VAULT_LEDGER)[0]
            A.append_ledger(self.root / "archive", vault,
                            {"view/x/not-in-the-bundle.jpg": (3, "0" * 64, good[0])})
        self.vault_alone_no_heal(extra)

    def test_the_vault_alone_needs_a_listed_size_and_sha1_that_agree(self):
        good = self.good_then(lambda r: [r])
        self.no_usable_row(good, "not-utf8")
        archive, vault = self.root / "archive", str(self.vault.resolve())
        for size, sha1 in ((None, good[3]), (0, good[3]), (True, good[3]), ("9", good[3]),
                           (int(good[1]), ""), (int(good[1]), None)):
            with self.subTest(size=size, sha1=sha1), \
                    mock.patch.object(A, "rclone_list", return_value={good[0]: (size, sha1)}), \
                    mock.patch.object(A, "rclone_cat") as cat:
                self.assertEqual(A.heal_bundle_rows(archive, vault), 0)
                cat.assert_not_called()
        with mock.patch.object(A, "rclone_list",
                               return_value={good[0]: (int(good[1]), "0" * 40)}):
            self.assertEqual(A.heal_bundle_rows(archive, vault), 0)
        with mock.patch.object(A, "rclone_list",
                               return_value={good[0]: (int(good[1]) + 512, good[3])}):
            self.assertEqual(A.heal_bundle_rows(archive, vault), 0)
        self.assertNotIn(good[0], A.read_bundles(archive))

    @staticmethod
    def flip(field):
        """one byte of a good row's field flips to another digit or hex: the row still parses"""
        def change(r):
            r = list(r)
            r[field] = r[field][:-1] + ("1" if r[field][-1] != "1" else "2")
            return [r]
        return change

    def flipped_heals(self, field):
        good = self.good_then(self.flip(field))
        last, out = self.run_main(["--vault"])
        self.assertTrue(last.startswith("clear"), out)  # proven again, then the whole check again
        self.assertIn("healed-rows 1", out)
        self.assertEqual(A.read_bundles(self.root / "archive")[good[0]],
                         (int(good[1]), good[2], good[3]))
        for argv in (["--vault"], ["--vault"], []):
            last, out = self.run_main(argv)
            self.assertTrue(last.startswith("clear"), out)
            self.assertNotIn("healed-rows", out)
        return good

    def test_a_flipped_size_digit_heals_then_clear(self):
        self.flipped_heals(1)

    def test_a_flipped_sha1_hex_heals_then_clear(self):
        self.flipped_heals(3)

    def test_a_flipped_proven_again_row_heals_again(self):
        good = self.flipped_heals(1)
        path = self.record / A.BUNDLES_FILE
        lines = path.read_text().splitlines()
        again = lines[-1].split("\t")
        self.assertEqual(again[0], A.PROVEN_AGAIN)
        again[2] = again[2][:-1] + ("1" if again[2][-1] != "1" else "2")
        path.write_text("\n".join([*lines[:-1], "\t".join(again)]) + "\n")
        last, out = self.run_main(["--vault"])
        self.assertTrue(last.startswith("clear"), out)
        self.assertIn("healed-rows 1", out)
        self.assertEqual(A.read_bundles(self.root / "archive")[good[0]],
                         (int(good[1]), good[2], good[3]))

    def test_a_torn_proven_again_line_is_never_a_plain_row(self):
        good = self.good_then(lambda r: [r])
        line = "\t".join([A.PROVEN_AGAIN, good[0], str(int(good[1]) + 1), good[2], good[3]])
        for cut in range(1, len(line)):
            with self.subTest(cut=cut):
                self.write_rows([good])
                with open(self.record / A.BUNDLES_FILE, "a") as f:
                    f.write(line[:cut])
                self.assertEqual(A.read_bundles(self.root / "archive")[good[0]],
                                 (int(good[1]), good[2], good[3]))

    def flipped_no_heal(self, setup):
        self.good_then(self.flip(1))
        setup()
        before = (self.record / A.BUNDLES_FILE).read_bytes()
        name = self.bundle_rows()[0][0]
        R10_FailedBundleReadBackSticks.next_second(self)  # a new bundle gets a new name
        for _ in range(2):
            last, out = self.run_main(["--vault"])
            self.assertEqual(last, "hold", out)
            self.assertNotIn("healed-rows", out)
        self.no_row_added(before, name)

    def test_a_flipped_row_never_heals_from_bad_bytes(self):
        self.flipped_no_heal(lambda: os.environ.__setitem__(
            "CALVAIRE_RCLONE", str(stand_in(self.root, bad_cat=True))))

    def test_a_flipped_row_never_heals_a_bundle_gone(self):
        def gone():
            for tar in (self.vault / "bundles").glob("*.tar"):
                tar.rename(self.root / tar.name)
        self.flipped_no_heal(gone)

    def test_a_flipped_row_never_heals_an_index_that_lacks_a_ledger_row(self):
        def extra():
            vault = A.read_ledger(self.record / A.VAULT_LEDGER)[0]
            name = self.bundle_rows()[0][0]
            A.append_ledger(self.root / "archive", vault,
                            {"view/x/not-in-the-bundle.jpg": (3, "0" * 64, name)})
        self.flipped_no_heal(extra)

    def test_loose_rows_and_good_rows_call_nothing(self):
        self.assertTrue(self.run_main()[0].startswith("clear"))
        archive, vault = self.root / "archive", str(self.vault.resolve())
        A.append_ledger(archive, vault, {"view/x/loose.jpg": (1, "0" * 64, "loose")})
        with mock.patch.object(A, "rclone_list") as listing:
            self.assertEqual(A.heal_bundle_rows(archive, vault), 0)
            listing.assert_not_called()


class R8_LooseFailureIsNeverForgiven(VaultRunTests):
    """In one vault word the loose read-back happens once. A sampled loose file
    that fails is hold for this run, whatever a bundles.tsv heal does after; a
    heal re-checks bundles only."""

    def loose_vault(self):
        """The gate's files as loose rows of a fresh ledger for a second vault."""
        self.assertTrue(self.run_main()[0].startswith("clear"))
        archive = self.root / "archive"
        rows = self.gate_rows()[1]
        vault2 = self.root / "vault2"
        (self.record / A.VAULT_LEDGER).unlink()
        for p, _ in rows:
            (vault2 / p).parent.mkdir(parents=True, exist_ok=True)
            (vault2 / p).write_bytes((archive / p).read_bytes())
        A.append_ledger(archive, str(vault2.resolve()),
                        {p: ((archive / p).stat().st_size, d, "loose") for p, d in rows})
        os.environ["CALVAIRE_RCLONE"] = str(stand_in(self.root))
        return archive, str(vault2.resolve()), vault2, rows

    def test_a_failed_loose_read_back_is_hold_after_a_heal(self):
        archive, vault, vault2, rows = self.loose_vault()
        bad = rows[0][0]
        (vault2 / bad).unlink()  # the vault lost one loose file
        real = A.pick_sample
        calls = []

        def sample(items, k):  # the first sample finds the bad file; a fresh one would not
            calls.append(1)
            items = list(items) if len(calls) == 1 else [i for i in items if i != bad]
            return real(items, k)
        with mock.patch.object(A, "pick_sample", sample), \
                mock.patch.object(A, "heal_bundle_rows", return_value=1):
            word, *_, why = A.vault_word(archive, vault, say=False)
        self.assertEqual((word, why), ("hold", "not-shown"))
        self.assertEqual(len(calls), 1)

    def test_a_heal_rechecks_bundles_and_reads_loose_files_once(self):
        """A flipped bundles.tsv row heals in the word; the loose files are read
        back once, after it."""
        self.assertTrue(self.run_main()[0].startswith("clear"))
        archive, vault = self.root / "archive", str(self.vault.resolve())
        path = self.record / A.BUNDLES_FILE
        row = path.read_text().splitlines()[0].split("\t")
        row[1] = str(int(row[1]) + 1)
        path.write_text("\t".join(row) + "\n")
        p, _ = self.gate_rows()[1][0]
        (self.vault / p).parent.mkdir(parents=True, exist_ok=True)
        (self.vault / p).write_bytes((archive / p).read_bytes())
        A.append_ledger(archive, vault, {p: ((archive / p).stat().st_size,
                                             A.sha256_file(archive / p), "loose")})
        with mock.patch.object(A, "read_back", wraps=A.read_back) as reads, \
                mock.patch("sys.stdout"):
            word, *_, why = A.vault_word(archive, vault, say=False)
        self.assertEqual((word, why), ("clear", None))
        self.assertEqual(reads.call_count, 1)
        self.assertEqual(A.read_bundles(archive)[row[0]][0], int(row[1]) - 1)


class R9_FailedLooseReadBackSticks(R8_LooseFailureIsNeverForgiven):
    """A failed loose read-back is listed in not-shown.tsv. Every later word
    reads every listed path back while its ledger rows are all `loose`, and
    holds while one fails, whatever its new sample draws. The vault step
    bundles a listed path, proves the bundle and writes its bundle row; from
    then on the path counts by its bundle."""

    def sample(self, bad, with_bad):
        real = A.pick_sample

        def pick(items, k):
            items = sorted(items)
            rest = [i for i in items if i != bad]
            if with_bad and bad in items:
                return [bad] + real(rest, k - 1)
            return real(rest, k)
        return mock.patch.object(A, "pick_sample", pick)

    def word(self, archive, vault, bad, with_bad):
        with self.sample(bad, with_bad), mock.patch("sys.stdout"):
            return A.vault_word(archive, vault, say=False)

    def listed(self):
        p = self.record / A.NOT_SHOWN
        return [line.split("\t") for line in p.read_text().splitlines()] if p.exists() else []

    def test_a_failed_loose_path_holds_until_a_bundle_holds_it(self):
        archive, vault, vault2, rows = self.loose_vault()
        bad, digest = rows[0]
        (vault2 / bad).unlink()  # the vault lost one loose file
        self.assertEqual(self.listed(), [])
        # word 1: the sample draws it, and it fails
        word, *_, why = self.word(archive, vault, bad, with_bad=True)
        self.assertEqual((word, why), ("hold", "not-shown"))
        (row,) = self.listed()
        self.assertEqual(row[:2], [bad, digest])
        self.assertRegex(row[2], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        # word 2: a new sample misses it; the list still reads it back, so hold
        word, *_, why = self.word(archive, vault, bad, with_bad=False)
        self.assertEqual((word, why), ("hold", "not-shown"))
        # every failed read-back adds a row; the file only grows
        self.assertEqual([r[:2] for r in self.listed()], [[bad, digest]] * 2)
        # without the list (both copies) this word says clear while the vault lacks the file
        (self.record / A.NOT_SHOWN).rename(self.root / "aside.tsv")
        (A.LOCAL_DIR / A.NOT_SHOWN).rename(self.root / "aside2.tsv")
        self.assertEqual(self.word(archive, vault, bad, with_bad=False)[0], "clear")
        (self.root / "aside.tsv").rename(self.record / A.NOT_SHOWN)
        (self.root / "aside2.tsv").rename(A.LOCAL_DIR / A.NOT_SHOWN)
        self.assertEqual(A.still_loose(archive), {bad})
        # the vault step: the listed loose path is pending, bundled and proven
        with mock.patch("sys.stdout"):
            sent, nfiles, failed, _ = A.vault_step(archive, vault)
        self.assertEqual((sent, nfiles, failed), (1, 1, []))
        wheres = A.ledger_wheres(archive)[bad]
        self.assertEqual(len(wheres), 2)
        self.assertIn("loose", wheres)
        self.assertEqual(A.still_loose(archive), set())
        self.assertEqual(A.vault_pending(archive, A.vault_ledger(archive, vault),
                                         A.read_hashes(self.record / A.HASHES))[0], [])
        # the word after: it counts by its bundle, even when a sample draws it
        for with_bad in (True, False):
            word, *_, why = self.word(archive, vault, bad, with_bad)
            self.assertEqual((word, why), ("clear", None))
        self.assertFalse((vault2 / bad).exists())  # still lost as a loose file
        self.assertEqual(len(self.listed()), 2)  # nothing failed again

    def test_a_torn_list_line_still_holds_its_path(self):
        archive, vault, vault2, rows = self.loose_vault()
        bad = rows[0][0]
        (vault2 / bad).unlink()
        (self.record / A.NOT_SHOWN).write_text(bad[:-3])  # a write cut short, no tab
        self.assertEqual(A.still_loose(archive), {bad})
        word, *_, why = self.word(archive, vault, bad, with_bad=False)
        self.assertEqual((word, why), ("hold", "not-shown"))

    def test_the_list_holds_a_word_with_no_loose_gate_row(self):
        """A listed path outside the gate's loose rows is still read back."""
        archive, vault, vault2, rows = self.loose_vault()
        extra = "view/exports/0123456789abcdef.zip"
        (archive / extra).parent.mkdir(parents=True, exist_ok=True)
        (archive / extra).write_bytes(b"an export")
        A.append_ledger(archive, vault, {extra: (9, sha(b"an export"), "loose")})
        A.add_not_shown(archive, [(extra, 9, sha(b"an export"))])
        word, *_, why = self.word(archive, vault, extra, with_bad=False)
        self.assertEqual((word, why), ("hold", "not-shown"))
        (vault2 / extra).parent.mkdir(parents=True, exist_ok=True)
        (vault2 / extra).write_bytes(b"an export")  # the vault shows it again
        self.assertEqual(self.word(archive, vault, extra, with_bad=False)[0], "clear")


class W_Base(R8_LooseFailureIsNeverForgiven):
    """Refute of 21 nov 2026, lens vault-word: `--vault` words on loose_vault()."""

    def pick(self, bad, with_bad):
        real = A.pick_sample

        def pick(items, k):
            items = sorted(items)
            rest = [i for i in items if i != bad]
            if with_bad and bad in items:
                return [bad] + real(rest, k - 1)
            return real(rest, k)
        return mock.patch.object(A, "pick_sample", pick)

    def safe(self, archive, bad, last, out):
        """The word after: the vault step bundled the listed path, so the word
        may be clear; it is never clear while only the lost loose copy holds it."""
        bundled = any(w != "loose" for w in A.ledger_wheres(archive).get(bad, ()))
        self.assertTrue(bundled, "the vault step bundles a listed path:\n" + out)
        self.assertTrue(last == "hold" or bundled, out)

    def vault_run(self, vault, bad, with_bad, *patches):
        os.environ["CALVAIRE_VAULT"] = vault
        with self.pick(bad, with_bad):
            for p in patches:
                p.start()
            try:
                return self.run_main(["--vault"])
            finally:
                for p in patches:
                    p.stop()


class W1_UnwrittenListKeepsTheFailure(W_Base):
    """A failed loose read-back whose not-shown.tsv row cannot be written (disk
    full, a read-only file) is not forgotten: the paths a read-back reads are
    written to LOCAL_DIR first, and the next word lists them."""

    def test_disk_full_on_the_list_then_hold(self):
        archive, vault, vault2, rows = self.loose_vault()
        bad = rows[0][0]
        (vault2 / bad).unlink()
        real = A.append_hashes

        def full(path, rows_):
            if path.name == A.NOT_SHOWN:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real(path, rows_)
        last, out = self.vault_run(vault, bad, True, mock.patch.object(A, "append_hashes", full))
        self.assertEqual(last, "hold", out)
        self.assertFalse((self.record / A.NOT_SHOWN).exists())
        self.assertIn(bad, A.still_loose(archive))
        last, out = self.vault_run(vault, bad, False)  # disk freed, a sample that misses it
        self.safe(archive, bad, last, out)
        self.assertTrue(A.listed_in((self.record / A.NOT_SHOWN,))(bad))  # settled into the list
        self.assertFalse((A.LOCAL_DIR / A.READING).exists())

    def test_read_only_list_then_hold(self):
        archive, vault, vault2, rows = self.loose_vault()
        bad = rows[0][0]
        (vault2 / bad).unlink()
        lst = self.record / A.NOT_SHOWN
        lst.write_text("")
        lst.chmod(0o444)
        try:
            last, out = self.vault_run(vault, bad, True)
            self.assertEqual(last, "hold", out)
            lst.chmod(0o644)
            last, out = self.vault_run(vault, bad, False)
        finally:
            lst.chmod(0o644)
        self.safe(archive, bad, last, out)

    def test_an_unsettled_list_is_hold_even_when_all_read_back(self):
        archive, vault, vault2, rows = self.loose_vault()
        bad = rows[0][0]
        A.LOCAL_DIR.mkdir(parents=True, exist_ok=True)
        A.append_hashes(A.LOCAL_DIR / A.READING, {bad: (rows[0][1], "2026-11-21T00:00:00Z")})
        real = A.append_hashes

        def full(path, rows_):
            if path.name == A.NOT_SHOWN:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real(path, rows_)
        with self.pick(bad, False), mock.patch.object(A, "append_hashes", full), \
                mock.patch("sys.stdout"), self.assertRaises(OSError):
            A.vault_word(archive, vault, say=False)  # the vault shows it; the list lacks it
        self.assertIn(bad, A.still_loose(archive))  # with every path that word read
        with self.pick(bad, False), mock.patch("sys.stdout"):
            word, *_, why = A.vault_word(archive, vault, say=False)
        self.assertEqual((word, why), ("clear", None))
        self.assertTrue(A.listed_in((self.record / A.NOT_SHOWN,))(bad))
        self.assertFalse((A.LOCAL_DIR / A.READING).exists())

    def test_a_word_with_nothing_failed_leaves_no_trace(self):
        archive, vault, vault2, rows = self.loose_vault()
        last, out = self.vault_run(vault, rows[0][0], True)
        self.assertTrue(last.startswith("clear"), out)
        self.assertFalse((A.LOCAL_DIR / A.READING).exists())
        self.assertFalse((self.record / A.NOT_SHOWN).exists())


class W2_ReadBackErrorKeepsTheFailure(W_Base):
    """One read that raises counts as a failed read; a ^C in the read-back
    leaves every path it was reading listed."""

    def test_one_read_raises_then_hold(self):
        archive, vault, vault2, rows = self.loose_vault()
        bad, other = rows[0][0], rows[1][0]
        (vault2 / bad).unlink()
        real = A.rclone_cat

        def cat(path, consume, timeout):
            if path.endswith(other):
                raise OSError(errno.EMFILE, "Too many open files")
            return real(path, consume, timeout)
        last, out = self.vault_run(vault, bad, True, mock.patch.object(A, "rclone_cat", cat))
        self.assertEqual(last, "hold", out)
        self.assertEqual(A.still_loose(archive), {bad, other})
        last, out = self.vault_run(vault, bad, False)
        self.safe(archive, bad, last, out)

    def test_ctrl_c_in_the_read_back_then_hold(self):
        archive, vault, vault2, rows = self.loose_vault()
        bad = rows[0][0]
        (vault2 / bad).unlink()

        def stop(*a, **k):
            raise KeyboardInterrupt
        with self.pick(bad, True), mock.patch.object(A, "rclone_cat", stop), \
                mock.patch("sys.stdout"), self.assertRaises(KeyboardInterrupt):
            A.vault_word(archive, vault, say=False)
        self.assertIn(bad, A.still_loose(archive))
        last, out = self.vault_run(vault, bad, False)
        self.safe(archive, bad, last, out)


class W3_TornInsideALetter(W_Base):
    """not-shown.tsv is read as bytes: a line torn inside a letter of more than
    one byte still lists the paths it starts."""

    MEDIA = {"Message/Media/g@g.us/a/\u00e9t\u00e9.jpg": (b"one", 1700000000),
             "Message/Media/g@g.us/a/2.thumb": (b"t", 1700000000)}

    def test_a_tear_inside_a_letter_holds(self):
        archive, vault, vault2, rows = self.loose_vault()
        bad = [p for p, _ in rows if p.endswith(".jpg")][0]
        (vault2 / bad).unlink()
        raw = bad.encode("utf-8")
        (self.record / A.NOT_SHOWN).write_bytes(raw[:raw.index("\u00e9".encode()) + 1])
        self.assertEqual(A.still_loose(archive), {bad})
        with self.pick(bad, False), mock.patch("sys.stdout"):
            word, *_, why = A.vault_word(archive, vault, say=False)
        self.assertEqual((word, why), ("hold", "not-shown"))

    def test_a_row_whose_path_does_not_decode_lists_by_its_prefix(self):
        archive, vault, vault2, rows = self.loose_vault()
        bad = [p for p, _ in rows if p.endswith(".jpg")][0]
        raw = bad.encode("utf-8")
        at = raw.index("\u00e9".encode()) + 1
        (self.record / A.NOT_SHOWN).write_bytes(raw[:at] + b"\xff" + raw[at + 1:] + b"\tx\ty\n")
        self.assertIn(bad, A.still_loose(archive))  # every path of its folder, at worst


for _n in [n for n in dir(VaultRunTests) if n.startswith("test_")]:
    for _c in (W_Base, W1_UnwrittenListKeepsTheFailure, W2_ReadBackErrorKeepsTheFailure,
               W3_TornInsideALetter):
        setattr(_c, _n, None)
for _n in [n for n in dir(R8_LooseFailureIsNeverForgiven)
           if n.startswith("test_") and n in vars(R8_LooseFailureIsNeverForgiven)]:
    for _c in (W_Base, W1_UnwrittenListKeepsTheFailure, W2_ReadBackErrorKeepsTheFailure,
               W3_TornInsideALetter):
        setattr(_c, _n, None)
for _n in [n for n in dir(VaultRunTests) if n.startswith("test_")]:
    setattr(R7_TornBundleRowHeals, _n, None)
    setattr(R8_LooseFailureIsNeverForgiven, _n, None)
    setattr(R9_FailedLooseReadBackSticks, _n, None)
for _n in [n for n in dir(R8_LooseFailureIsNeverForgiven)
           if n.startswith("test_") and n in vars(R8_LooseFailureIsNeverForgiven)]:
    setattr(R9_FailedLooseReadBackSticks, _n, None)


class R10_FailedBundleReadBackSticks(VaultRunTests):
    """Refute of 22 nov 2026: a whole read-back of a bundle the ledger names
    that fails holds the word in its run, and sticks: not-shown.tsv lists the
    bundle (`bundles/<name>`), and no word says clear until the vault step
    proves it again, or puts its files in a new bundle under a new name and
    proves that. The named bundle is never sent again (D-23 ruling 2)."""

    def failing_cat(self, name):
        """rclone with every `cat` of bundle `name` failing; each call logged."""
        script = self.root / "rclone-cat-fails"
        script.write_text("\n".join([
            "#!/bin/sh",
            f'echo "$*" >> "{self.root}/calls.log"',
            f'if [ "$1" = cat ]; then case "$*" in *{name}*) exit 1 ;; esac; fi',
            f'exec "{RCLONE}" "$@"']) + "\n")
        script.chmod(0o755)
        os.environ["CALVAIRE_RCLONE"] = str(script)

    def crash_after_ledger(self):
        """A clear run, then the state a crash leaves between the ledger rows and
        the outbox unlink: the proven bundle is back in the outbox. Its next
        read-back fails."""
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear"), out)
        (name,) = [p.name for p in (self.vault / "bundles").glob("*.tar")]
        box = A.LOCAL_DIR / "outbox"
        box.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.vault / "bundles" / name, box / name)
        self.failing_cat(name)
        self.vault_bytes = (self.vault / "bundles" / name).read_bytes()
        return name

    def listed(self):
        p = self.record / A.NOT_SHOWN
        return [l.split("\t") for l in p.read_text().splitlines()] if p.exists() else []

    def next_second(self):
        """A bundle built in the second of the first one is the same bytes and
        name; a real re-bundle comes a week later."""
        import time
        now = int(time.time())
        while int(time.time()) == now:
            time.sleep(0.05)

    def never_sent_again(self, name):
        log = self.root / "calls.log"
        calls = log.read_text().splitlines() if log.exists() else []
        self.assertFalse([c for c in calls if c.startswith("copyto") and name in c], calls)
        self.assertEqual((self.vault / "bundles" / name).read_bytes(), self.vault_bytes)

    def refuters_case(self, argv):
        name = self.crash_after_ledger()
        last, out = self.run_main(argv)
        self.assertEqual(last, "hold", out)
        self.assertIn(f"{'why':<16}· not-shown", out)
        rows = [r for r in self.listed() if r[0] == "bundles/" + name]
        self.assertEqual(len(rows), 1, self.listed())
        self.assertRegex(rows[0][1], r"^[0-9]+$")
        self.assertRegex(rows[0][2], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.never_sent_again(name)
        return name

    def test_the_refuters_case_holds_in_vault(self):
        self.refuters_case(["--vault"])

    def test_the_refuters_case_holds_in_the_full_run(self):
        self.refuters_case([])

    def test_a_later_word_with_a_fresh_sample_still_holds(self):
        name = self.refuters_case(["--vault"])
        os.environ["CALVAIRE_RCLONE"] = RCLONE  # the vault reads well again
        archive, vault = self.root / "archive", str(self.vault.resolve())
        for _ in range(2):
            with mock.patch("sys.stdout"):
                word, *_, why = A.vault_word(archive, vault, say=False)
            self.assertEqual((word, why), ("hold", "not-shown"))
        # the vault step proves it again, and only then the word is clear
        self.failing_cat("no-such-bundle")
        for argv in (["--vault"], []):
            last, out = self.run_main(argv)
            self.assertTrue(last.startswith("clear"), out)
        self.assertEqual(A.bundles_unproven(archive), set())
        self.never_sent_again(name)
        self.assertEqual(A.LOCAL_DIR.joinpath("outbox").exists()
                         and sorted(p.name for p in (A.LOCAL_DIR / "outbox").glob("*.tar")), [])

    def test_a_new_bundle_of_the_same_files_clears_the_hold(self):
        name = self.refuters_case(["--vault"])
        archive, vault = self.root / "archive", str(self.vault.resolve())
        # the next step cannot prove it again: its files go into a new bundle,
        # proven; that run holds, since a read-back failed in it
        self.next_second()
        last, out = self.run_main(["--vault"])
        self.assertEqual(last, "hold", out)
        names = sorted(p.name for p in (self.vault / "bundles").glob("*.tar"))
        self.assertEqual(len(names), 2, names)
        (new,) = [n for n in names if n != name]
        gate = [p for p, d in self.gate_rows()[1] if d != A.WAIVED_MARK]
        wheres = A.ledger_wheres(archive)
        for p in gate:
            self.assertEqual(wheres[p], {name, new})
        # the word after: the new bundle holds every file, so clear, in both runs
        with mock.patch("sys.stdout"):
            self.assertEqual(A.vault_word(archive, vault, say=False)[0], "clear")
        for argv in (["--vault"], [], ["--vault"]):
            last, out = self.run_main(argv)
            self.assertTrue(last.startswith("clear"), out)
        self.never_sent_again(name)
        self.assertEqual(len(list((self.vault / "bundles").glob("*.tar"))), 2)

    def test_a_failed_heal_read_back_sticks(self):
        """A torn bundles.tsv row whose heal read fails: listed; the bundle has
        no row to be proven against, so its files go into a new bundle. That
        run holds; the next is clear, and the named bundle is never sent again."""
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear"), out)
        (name,) = [p.name for p in (self.vault / "bundles").glob("*.tar")]
        path = self.record / A.BUNDLES_FILE
        row = path.read_text().rstrip("\n").split("\t")
        path.write_text("\t".join([row[0], row[1] + "²", *row[2:]]) + "\n")
        self.failing_cat(name)
        self.vault_bytes = (self.vault / "bundles" / name).read_bytes()
        self.next_second()
        last, out = self.run_main(["--vault"])
        self.assertEqual(last, "hold", out)
        self.assertIn(f"{'why':<16}· not-shown", out)
        self.assertIn("bundles/" + name, [r[0] for r in self.listed()])
        self.assertEqual(len(list((self.vault / "bundles").glob("*.tar"))), 2)
        for argv in (["--vault"], []):
            last, out = self.run_main(argv)
            self.assertTrue(last.startswith("clear"), out)
        self.never_sent_again(name)

    def test_a_torn_bundle_row_in_the_list_still_holds(self):
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear"), out)
        (name,) = [p.name for p in (self.vault / "bundles").glob("*.tar")]
        (self.record / A.NOT_SHOWN).write_text("bundles/" + name[:9])  # cut short, no tab
        archive, vault = self.root / "archive", str(self.vault.resolve())
        self.assertEqual(A.bundles_unproven(archive), {name})
        with mock.patch("sys.stdout"):
            self.assertEqual(A.vault_word(archive, vault, say=False)[0], "hold")
        # the step lists it again whole and proves it again, so clear
        last, out = self.run_main(["--vault"])
        self.assertTrue(last.startswith("clear"), out)


for _n in [n for n in dir(VaultRunTests) if n.startswith("test_")]:
    setattr(R10_FailedBundleReadBackSticks, _n, None)


class R11_FailureOrderIsLineOrder(R10_FailedBundleReadBackSticks):
    """Refute r1 of 22 nov 2026: a failed bundle read-back in not-shown.tsv is
    cleared only by a later `bundles/<name>` · `proven` row in the same list
    (line order), never by a byte count. One flipped digit or letter in the
    failure row never lets the word say clear."""

    def fail_twice(self):
        """Fail once, prove again, then fail again: (name, list lines, index of
        the second failure row)."""
        name = self.refuters_case(["--vault"])
        os.environ["CALVAIRE_RCLONE"] = RCLONE
        last, out = self.run_main(["--vault"])
        self.assertTrue(last.startswith("clear"), out)
        box = A.LOCAL_DIR / "outbox"
        shutil.copy2(self.vault / "bundles" / name, box / name)
        self.failing_cat(name)
        last, out = self.run_main(["--vault"])
        self.assertEqual(last, "hold", out)
        (box / name).unlink()  # the outbox copy is gone (sent long ago)
        lines = (self.record / A.NOT_SHOWN).read_bytes().split(b"\n")
        i = max(k for k, l in enumerate(lines) if l.startswith(b"bundles/" + name.encode()))
        return name, lines, i

    def test_a_digit_flipped_lower_still_holds(self):
        name, lines, i = self.fail_twice()
        f = lines[i].split(b"\t")
        lines[i] = b"\t".join([f[0], b"0" + f[1][1:], f[2]])
        (self.record / A.NOT_SHOWN).write_bytes(b"\n".join(lines))
        last, out = self.run_main(["--vault"])  # the vault still cannot give it back
        self.assertEqual(last.split()[0], "hold", out)

    def test_a_flipped_letter_in_the_name_still_holds(self):
        name, lines, i = self.fail_twice()
        f = lines[i].split(b"\t")
        k = len(b"bundles/") + 3  # a digit of the name's time
        flipped = f[0][:k] + (b"1" if f[0][k:k + 1] != b"1" else b"2") + f[0][k + 1:]
        lines[i] = b"\t".join([flipped, f[1], f[2]])
        (self.record / A.NOT_SHOWN).write_bytes(b"\n".join(lines))
        archive = self.root / "archive"
        self.assertIn(name, A.bundles_unproven(archive))
        last, out = self.run_main(["--vault"])
        self.assertEqual(last.split()[0], "hold", out)

    def test_a_digit_flipped_higher_is_no_dead_end(self):
        name, lines, i = self.fail_twice()
        f = lines[i].split(b"\t")
        lines[i] = b"\t".join([f[0], b"9" + f[1], f[2]])
        (self.record / A.NOT_SHOWN).write_bytes(b"\n".join(lines))
        os.environ["CALVAIRE_RCLONE"] = RCLONE  # the vault reads well again
        last, out = self.run_main(["--vault"])
        self.assertTrue(last.startswith("clear"), out)
        self.assertEqual(A.bundles_unproven(self.root / "archive"), set())

    def test_a_bundles_row_alone_never_clears_a_failure(self):
        name = self.refuters_case(["--vault"])
        archive = self.root / "archive"
        r = A.read_bundles(archive)[name]
        A.append_hashes(self.record / A.BUNDLES_FILE, {A.PROVEN_AGAIN: (name, *r)})
        self.assertEqual(A.bundles_unproven(archive), {name})


for _n in [n for n in dir(R10_FailedBundleReadBackSticks) if n.startswith("test_")]:
    setattr(R11_FailureOrderIsLineOrder, _n, None)


class R12_WholeReadBackWrongBytesIsListed(R10_FailedBundleReadBackSticks):
    """Refute r1 of 22 nov 2026: a heal that reads a ledger-named bundle back
    whole, but gets bytes that are not that bundle (a flip in the tar's end
    padding: every member still matches its index), lists it like a failed
    cat. Then D-23 ruling 2 puts its files in one new bundle, and a later word
    clears; never hold for good with a whole read every step."""

    def test_padding_flip_is_listed_and_rebundled(self):
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear"), out)
        (name,) = [p.name for p in (self.vault / "bundles").glob("*.tar")]
        path = self.record / A.BUNDLES_FILE
        row = path.read_text().rstrip("\n").split("\t")
        path.write_bytes(f"{row[0]}\t{row[1]}".encode() + b"\xb2\t"
                         + f"{row[2]}\t{row[3]}\n".encode())
        tar = self.vault / "bundles" / name
        data = bytearray(tar.read_bytes())
        self.assertEqual(data[-1], 0)
        data[-1] = 1
        tar.write_bytes(bytes(data))
        self.next_second()
        last, out = self.run_main(["--vault"])
        self.assertEqual(last, "hold", out)
        self.assertIn("bundles/" + name, [r[0] for r in self.listed()])
        for argv in (["--vault"], []):
            last, out = self.run_main(argv)
            self.assertTrue(last.startswith("clear"), out)
        self.assertEqual(len(list((self.vault / "bundles").glob("*.tar"))), 2)


for _n in [n for n in dir(R10_FailedBundleReadBackSticks) if n.startswith("test_")]:
    setattr(R12_WholeReadBackWrongBytesIsListed, _n, None)


class R13_RedoThatCannotFinishSendsNoCopyAgain(R10_FailedBundleReadBackSticks):
    """Refute r1 of 22 nov 2026: a bundle that cannot be proven again, one of
    whose files cannot be bundled again (its local bytes rotted, same size).
    The word holds, honestly. Its other files, once a proven new bundle holds
    them with the same sha256, are never sent again: one new bundle, not one
    more every step. When the file is good again it goes up alone, and a
    word clears."""

    def test_a_redo_that_cannot_finish_sends_one_new_bundle(self):
        self.crash_after_ledger()
        p = self.root / "archive" / "view" / A.DOMAIN / "Message/Media/g@g.us/a/2.thumb"
        good = p.read_bytes()
        p.write_bytes(b"X" * len(good))
        counts = []
        for _ in range(4):
            self.next_second()
            last, out = self.run_main(["--vault"])
            self.assertEqual(last, "hold", out)
            counts.append(len(list((self.vault / "bundles").glob("*.tar"))))
        self.assertEqual(counts, [1, 2, 2, 2])
        p.write_bytes(good)  # the old bundle still cannot be read back
        self.next_second()
        last, out = self.run_main(["--vault"])
        self.assertEqual(last, "hold", out)  # this step read the old bundle again, and failed
        self.assertIn("· +1 · 1 files", out)  # the good file alone
        for argv in (["--vault"], []):
            last, out = self.run_main(argv)
            self.assertTrue(last.startswith("clear"), out)
        self.assertEqual(len(list((self.vault / "bundles").glob("*.tar"))), 3)


for _n in [n for n in dir(R10_FailedBundleReadBackSticks) if n.startswith("test_")]:
    setattr(R13_RedoThatCannotFinishSendsNoCopyAgain, _n, None)


class R14_AnyFlipInAFailureRowHolds(R11_FailureOrderIsLineOrder):
    """Refute r2 of 22 nov 2026: one flipped bit anywhere in a failure row
    (a tab, the `b` or `/` of `bundles/`, or the newline before it, which
    joins it to the line before) never forgets the failure. The line is not
    a whole row, but it still carries `bundles/<name>`, whole or one byte
    off, so it is a torn failure of that name until the step lists it again."""

    def word_after(self, lines):
        (self.record / A.NOT_SHOWN).write_bytes(b"\n".join(lines))
        archive = self.root / "archive"
        unproven = A.bundles_unproven(archive)
        last, out = self.run_main(["--vault"])  # the vault still cannot give it back
        return unproven, last, out

    def check(self, mutate):
        name, lines, i = self.fail_twice()
        lines = mutate(lines, i)
        unproven, last, out = self.word_after(lines)
        self.assertIn(name, unproven)
        self.assertEqual(last.split()[0], "hold", out)

    def test_first_tab_to_paren(self):
        self.check(lambda ls, i: ls[:i] + [ls[i].replace(b"\t", b")", 1)] + ls[i + 1:])

    def test_first_tab_to_capital_i(self):
        self.check(lambda ls, i: ls[:i] + [ls[i].replace(b"\t", b"I", 1)] + ls[i + 1:])

    def test_head_letter(self):
        self.check(lambda ls, i: ls[:i] + [b"B" + ls[i][1:]] + ls[i + 1:])

    def test_head_slash(self):
        self.check(lambda ls, i: ls[:i] + [ls[i][:7] + b"o" + ls[i][8:]] + ls[i + 1:])

    def test_newline_after_the_line_before(self):
        self.check(lambda ls, i: ls[:i - 1] + [ls[i - 1] + b"J" + ls[i]] + ls[i + 1:])

    def test_newline_after_a_loose_row(self):
        def mutate(ls, i):
            stamp = ls[i].split(b"\t")[2]
            row = b"view/zz\t" + b"0" * 64 + b"\t" + stamp
            return ls[:i] + [row + b"*" + ls[i]] + ls[i + 1:]
        self.check(mutate)

    def test_the_torn_line_is_closed_once_the_vault_reads_well(self):
        name, lines, i = self.fail_twice()
        lines[i] = lines[i].replace(b"\t", b")", 1)
        (self.record / A.NOT_SHOWN).write_bytes(b"\n".join(lines))
        os.environ["CALVAIRE_RCLONE"] = RCLONE  # the vault reads well again
        for _ in range(2):
            last, out = self.run_main(["--vault"])
            self.assertTrue(last.startswith("clear"), out)
        self.assertEqual(A.bundles_unproven(self.root / "archive"), set())


for _n in [n for n in dir(R11_FailureOrderIsLineOrder) if n.startswith("test_")]:
    setattr(R14_AnyFlipInAFailureRowHolds, _n, None)


class R15_ReproofTestsTheListedSha1(R10_FailedBundleReadBackSticks):
    """Refute r2 of 22 nov 2026: the vault lists bundle A with a sha1 that is
    not its bytes' sha1 (its bytes are good). The step's proof tests what the
    word tests: the listed bytes and sha1 too, not only the read's sha256. So
    A stays unproven, its files go into one new bundle, and a later word
    clears; never hold for good with whole reads every step."""

    def test_a_wrong_listed_sha1_is_no_dead_end(self):
        import hashlib
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear"), out)
        (name,) = [p.name for p in (self.vault / "bundles").glob("*.tar")]
        real = hashlib.sha1((self.vault / "bundles" / name).read_bytes()).hexdigest()
        wrong = ("0" if real[0] != "0" else "1") + real[1:]
        script = self.root / "rclone-wrong-sha1"
        script.write_text("\n".join([
            "#!/bin/sh",
            f'echo "$*" >> "{self.root}/calls.log"',
            f'if [ "$1" = lsjson ]; then "{RCLONE}" "$@" | sed "s/{real}/{wrong}/g"; exit $?; fi',
            f'exec "{RCLONE}" "$@"']) + "\n")
        script.chmod(0o755)
        os.environ["CALVAIRE_RCLONE"] = str(script)
        self.vault_bytes = (self.vault / "bundles" / name).read_bytes()
        words, counts = [], []
        for _ in range(5):
            self.next_second()
            last, out = self.run_main(["--vault"])
            words.append(last.split()[0])
            counts.append(len(list((self.vault / "bundles").glob("*.tar"))))
        self.assertEqual(words[-3:], ["clear"] * 3, (words, counts))
        self.assertEqual(counts[-1], 2, counts)
        self.never_sent_again(name)


for _n in [n for n in dir(R10_FailedBundleReadBackSticks) if n.startswith("test_")]:
    setattr(R15_ReproofTestsTheListedSha1, _n, None)


class R16_RedoOfARottedExport(R10_FailedBundleReadBackSticks):
    """Refute r2 of 22 nov 2026: a redo that cannot finish sends no new bundle
    every step, for a file outside the phone domain too. A chat export
    (view/exports, no hashes.tsv row) whose local bytes rotted (same size),
    in a bundle that cannot be proven again: a redo path goes up only with
    the sha256 its ledger row names, so the rotted bytes are refused, every
    step, and nothing more goes up."""

    def test_a_rotted_export_is_not_sent_again_every_step(self):
        dl = self.root / "dl"
        A.LOCAL_DIR.mkdir(parents=True, exist_ok=True)
        (A.LOCAL_DIR / "config.json").write_text(json.dumps({"exports_from": str(dl / "*.zip")}))
        make_zip(dl / "a.zip", ["_chat.txt"])
        name = self.crash_after_ledger()
        archive = self.root / "archive"
        (zp,) = list((archive / A.EXPORTS_DIR).iterdir())
        rel = zp.relative_to(archive).as_posix()
        self.assertIn(name, A.ledger_wheres(archive)[rel])  # the failing bundle holds the export
        good = zp.read_bytes()
        zp.write_bytes(b"X" * len(good))  # rotted, same size
        counts = []
        for _ in range(4):
            self.next_second()
            last, out = self.run_main(["--vault"])
            self.assertEqual(last, "hold", out)
            counts.append(len(list((self.vault / "bundles").glob("*.tar"))))
        self.assertEqual(counts, [1, 2, 2, 2], counts)
        new = [p.name for p in (self.vault / "bundles").glob("*.tar") if p.name != name]
        self.assertNotIn(rel, {p for p, w in A.ledger_wheres(archive).items() if set(new) & w})
        zp.write_bytes(good)  # good again: it goes up alone, and a word clears
        self.next_second()
        last, out = self.run_main(["--vault"])
        self.assertIn("· +1 · 1 files", out)
        for argv in (["--vault"], []):
            last, out = self.run_main(argv)
            self.assertTrue(last.startswith("clear"), out)
        self.never_sent_again(name)


for _n in [n for n in dir(R10_FailedBundleReadBackSticks) if n.startswith("test_")]:
    setattr(R16_RedoOfARottedExport, _n, None)


class R17_RedoWithADamagedLedgerSha(R10_FailedBundleReadBackSticks):
    """Refute r2 of 22 nov 2026: the unproven bundle's ledger row for one
    media file has one flipped bit in its sha256. A damaged sha256 (not 64 hex
    letters) is no bytes' sha256: the file goes up once with its hashes.tsv
    sha256, and that key counts as held by the bundle that holds the path
    with those bytes, so a later word clears. A flip to another hex letter
    names other bytes: the file is refused, nothing goes up again, and the
    word holds. Never one more bundle every step."""

    def damage(self, name, to_hex):
        led = self.record / A.VAULT_LEDGER
        lines = led.read_bytes().split(b"\n")
        k = next(j for j, l in enumerate(lines)
                 if l.endswith(b"\t" + name.encode()) and b"/Media/" in l)
        f = lines[k].split(b"\t")
        c = f[2][-1]
        if to_hex:  # one bit, another hex letter: 0 <-> 1, a <-> c, ...
            bad = bytes([c ^ 0x01]) if chr(c) in "0123456789" else bytes([c ^ 0x02])
            self.assertIn(bad, b"0123456789abcdef")
        else:  # one bit, not hex: '0'..'9' -> 'p'..'y', 'a'..'f' -> 'A'..'F'
            bad = bytes([c ^ 0x40]) if chr(c).isdigit() else bytes([c ^ 0x20])
        f[2] = f[2][:-1] + bad
        lines[k] = b"\t".join(f)
        led.write_bytes(b"\n".join(lines))

    def steps(self, k):
        counts, words = [], []
        for _ in range(k):
            self.next_second()
            last, out = self.run_main(["--vault"])
            words.append(last.split()[0])
            counts.append(len(list((self.vault / "bundles").glob("*.tar"))))
        return counts, words

    def test_a_damaged_sha_goes_up_once_then_clears(self):
        name = self.crash_after_ledger()
        self.damage(name, to_hex=False)
        counts, words = self.steps(4)
        self.assertEqual(counts, [1, 2, 2, 2], (counts, words))
        self.assertEqual(words[2:], ["clear", "clear"], (counts, words))
        last, out = self.run_main([])
        self.assertTrue(last.startswith("clear"), out)
        self.never_sent_again(name)

    def test_a_hex_flip_sends_nothing_again(self):
        name = self.crash_after_ledger()
        self.damage(name, to_hex=True)
        counts, words = self.steps(4)
        self.assertEqual(counts, [1, 2, 2, 2], (counts, words))
        self.assertEqual(set(words), {"hold"}, (counts, words))
        self.never_sent_again(name)


for _n in [n for n in dir(R10_FailedBundleReadBackSticks) if n.startswith("test_")]:
    setattr(R17_RedoWithADamagedLedgerSha, _n, None)


class R18_LedgerNameTheVaultNeverLists(VaultRunTests):
    """Refute r2 of 22 nov 2026: one hex letter of a ledger row's bundle name
    flipped to another hex letter: a whole name the vault never lists, with no
    bundles.tsv row. The step lists it as failed (the listing itself worked),
    so its file goes into a new bundle under a new name and a later word
    clears; never hold for good with nothing sent."""

    def test_ghost_name_is_no_dead_end(self):
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear"), out)
        led = self.record / A.VAULT_LEDGER
        lines = led.read_bytes().split(b"\n")
        k = next(j for j, l in enumerate(lines) if b"/Media/" in l and l.endswith(b".tar"))
        f = lines[k].split(b"\t")
        c = f[3][-5:-4]
        f[3] = f[3][:-5] + (b"0" if c != b"0" else b"1") + f[3][-4:]
        ghost = f[3].decode()
        lines[k] = b"\t".join(f)
        led.write_bytes(b"\n".join(lines))
        words = []
        for _ in range(3):
            last, out = self.run_main(["--vault"])
            words.append(last.split()[0])
        self.assertEqual(words, ["hold", "clear", "clear"], out[-500:])
        self.assertIn("bundles/" + ghost,
                      [l.split("\t")[0] for l in (self.record / A.NOT_SHOWN).read_text().splitlines()])
        self.assertEqual(len(list((self.vault / "bundles").glob("*.tar"))), 2)
        last, out = self.run_main([])
        self.assertTrue(last.startswith("clear"), out)

    def test_a_failed_listing_fails_nothing(self):
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear"), out)
        led = self.record / A.VAULT_LEDGER
        lines = led.read_bytes().split(b"\n")
        k = next(j for j, l in enumerate(lines) if b"/Media/" in l and l.endswith(b".tar"))
        f = lines[k].split(b"\t")
        f[3] = f[3][:-5] + (b"0" if f[3][-5:-4] != b"0" else b"1") + f[3][-4:]
        lines[k] = b"\t".join(f)
        led.write_bytes(b"\n".join(lines))
        archive, vault = self.root / "archive", str(self.vault.resolve())
        with mock.patch.object(A, "rclone_list", return_value=None):
            self.assertEqual(A.heal_bundle_rows(archive, vault, marks=[]), 0)
        self.assertFalse((self.record / A.NOT_SHOWN).exists())


for _n in [n for n in dir(VaultRunTests) if n.startswith("test_")]:
    setattr(R18_LedgerNameTheVaultNeverLists, _n, None)


class R19_DenyListInTwoPlaces(R9_FailedLooseReadBackSticks):
    """Item 1 of 22 nov 2026: every not-shown.tsv row is written twice, to
    record/ and to LOCAL_DIR, and every reader takes the union. One damaged
    copy never forgets a failure."""

    def copies(self):
        return self.record / A.NOT_SHOWN, A.LOCAL_DIR / A.NOT_SHOWN

    def test_a_loose_failure_is_written_to_both_copies(self):
        archive, vault, vault2, rows = self.loose_vault()
        bad = rows[0][0]
        (vault2 / bad).unlink()
        self.assertEqual(self.word(archive, vault, bad, with_bad=True)[0], "hold")
        rec, loc = self.copies()
        self.assertEqual(rec.read_bytes(), loc.read_bytes())

    def flip_path(self, path, bad):
        data = path.read_bytes()
        b = bad.encode()
        self.assertIn(b, data)
        path.write_bytes(data.replace(b, b[:-1] + (b"x" if b[-1:] != b"x" else b"y")))

    def test_one_damaged_copy_of_a_loose_failure_still_holds(self):
        archive, vault, vault2, rows = self.loose_vault()
        bad = rows[0][0]
        (vault2 / bad).unlink()
        self.assertEqual(self.word(archive, vault, bad, with_bad=True)[0], "hold")
        rec, loc = self.copies()
        good = rec.read_bytes()
        for damaged in (rec, loc):
            rec.write_bytes(good)
            loc.write_bytes(good)
            self.flip_path(damaged, bad)  # one byte of the failed path, one copy only
            word, *_, why = self.word(archive, vault, bad, with_bad=False)
            self.assertEqual((word, why), ("hold", "not-shown"), damaged)

    def test_one_blanked_copy_of_a_bundle_failure_still_holds(self):
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear"), out)
        (name,) = [p.name for p in (self.vault / "bundles").glob("*.tar")]
        archive, vault = self.root / "archive", str(self.vault.resolve())
        A.bundle_failed(archive, name)
        rec, loc = self.copies()
        self.assertEqual(rec.read_bytes(), loc.read_bytes())
        good = rec.read_bytes()
        for damaged in (rec, loc):
            rec.write_bytes(good)
            loc.write_bytes(good)
            damaged.write_bytes(b"")  # the failure row gone from one copy
            self.assertEqual(A.bundles_unproven(archive), {name}, damaged)
            with mock.patch("sys.stdout"):
                self.assertEqual(A.vault_word(archive, vault, say=False)[0], "hold")


for _n in [n for n in dir(R9_FailedLooseReadBackSticks)
           if n.startswith("test_") and n not in vars(R19_DenyListInTwoPlaces)]:
    setattr(R19_DenyListInTwoPlaces, _n, None)


class R20_BundleTheVaultLost(VaultRunTests):
    """Item 2 of 22 nov 2026: a ledger-named bundle with a good bundles.tsv row
    that a working vault listing no longer shows is listed failed, like a
    failed read-back; its files go into a new bundle under a new name, proven,
    and then a word clears. Never hold for good with nothing sent."""

    def next_second(self):
        import time
        now = int(time.time())
        while int(time.time()) == now:
            time.sleep(0.05)

    def test_a_lost_bundle_is_rebundled_then_clear(self):
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear"), out)
        (name,) = [p.name for p in (self.vault / "bundles").glob("*.tar")]
        archive = self.root / "archive"
        self.assertIn(name, A.read_bundles(archive))  # a good row
        (self.vault / "bundles" / name).rename(self.root / name)  # the vault lost it
        words = []
        for _ in range(4):
            self.next_second()
            last, out = self.run_main(["--vault"])
            words.append(last.split()[0])
        self.assertEqual(words[-2:], ["clear", "clear"], words)
        self.assertIn("bundles/" + name, [l.split("\t")[0] for l in
                                          (self.record / A.NOT_SHOWN).read_text().splitlines()])
        self.assertEqual(len(list((self.vault / "bundles").glob("*.tar"))), 1)  # the new one
        last, out = self.run_main([])
        self.assertTrue(last.startswith("clear"), out)

    def test_a_failed_listing_lists_nothing(self):
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear"), out)
        (name,) = [p.name for p in (self.vault / "bundles").glob("*.tar")]
        archive, vault = self.root / "archive", str(self.vault.resolve())
        with mock.patch.object(A, "rclone_list", return_value=None):
            self.assertEqual(A.heal_bundle_rows(archive, vault, disagree=True), 0)
        self.assertEqual(A.bundles_unproven(archive), set())


for _n in [n for n in dir(VaultRunTests) if n.startswith("test_")]:
    setattr(R20_BundleTheVaultLost, _n, None)


class R21_RedoLoopCap(R20_BundleTheVaultLost):
    """Item 3 of 22 nov 2026: the vault lists a wrong sha1 for every bundle.
    A file whose redo bundle also fails its proof is not sent again by later
    steps: the word holds, the step logs `redo-failed N`, a human looks.
    Never one more bundle of the same files every step."""

    def wrong_sha1_everywhere(self):
        import sys
        py = self.root / "rclone-wrong-sha1.py"
        py.write_text("\n".join([
            "import json, subprocess, sys",
            f"real = {RCLONE!r}",
            "args = sys.argv[1:]",
            "if args[:1] != ['lsjson']:",
            "    sys.exit(subprocess.call([real, *args]))",
            "p = subprocess.run([real, *args], stdout=subprocess.PIPE)",
            "if p.returncode != 0:",
            "    sys.exit(p.returncode)",
            "items = json.loads(p.stdout)",
            "for d in items:",
            "    h = (d.get('Hashes') or {}).get('sha1')",
            "    if h:",
            "        d['Hashes']['sha1'] = ('0' if h[0] != '0' else '1') + h[1:]",
            "sys.stdout.write(json.dumps(items))"]) + "\n")
        sh = self.root / "rclone-wrong-sha1"
        sh.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{py}" "$@"\n')
        sh.chmod(0o755)
        os.environ["CALVAIRE_RCLONE"] = str(sh)

    def test_a_redo_that_fails_its_proof_is_not_sent_again(self):
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear"), out)
        self.wrong_sha1_everywhere()
        words, counts = [], []
        for _ in range(5):
            self.next_second()
            last, out = self.run_main(["--vault"])
            words.append(last.split()[0])
            counts.append(len(list((self.vault / "bundles").glob("*.tar"))))
        self.assertEqual(set(words), {"hold"}, (words, counts))
        self.assertEqual(counts[-3:], [2, 2, 2], counts)
        self.assertRegex(out, r"redo-failed \d+")


for _n in [n for n in dir(R20_BundleTheVaultLost)
           if n.startswith("test_") and n not in vars(R21_RedoLoopCap)]:
    setattr(R21_RedoLoopCap, _n, None)


class R22_ASecondLossAfterAClearRebundles(R20_BundleTheVaultLost):
    """r1 F1 of 22 nov 2026: the vault loses bundle A, the redo B is proven and
    words clear; later the vault loses B too, an event of its own. A and B are
    then two unproven holders of each file, but B was shown at a clear, so
    this is a new loss, not a redo that failed its proof: a new bundle goes
    up and a later word clears. The R21 loop still caps (its redo is never
    shown at a clear)."""

    def lose_the_one_bundle(self):
        (name,) = [p.name for p in (self.vault / "bundles").glob("*.tar")]
        (self.vault / "bundles" / name).rename(self.root / name)

    def test_a_second_loss_after_a_clear_still_rebundles(self):
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear"), out)
        self.lose_the_one_bundle()  # the vault lost A
        words = []
        for _ in range(4):
            self.next_second()
            last, out = self.run_main(["--vault"])
            words.append(last.split()[0])
        self.assertEqual(words[-2:], ["clear", "clear"], words)  # B holds the files
        self.lose_the_one_bundle()  # later, the vault lost B
        words, counts = [], []
        for _ in range(5):
            self.next_second()
            last, out = self.run_main(["--vault"])
            words.append(last.split()[0])
            counts.append(len(list((self.vault / "bundles").glob("*.tar"))))
        self.assertEqual(words[-2:], ["clear", "clear"], (words, counts))
        self.assertEqual(counts[-1], 1, counts)  # C, the one new bundle
        self.assertNotIn("redo-failed", out)


for _n in [n for n in dir(R20_BundleTheVaultLost)
           if n.startswith("test_") and n not in vars(R22_ASecondLossAfterAClearRebundles)]:
    setattr(R22_ASecondLossAfterAClearRebundles, _n, None)


class R23_AProvenRedoLostBeforeAnyClearRebundles(R20_BundleTheVaultLost):
    """r2 F1 of 22 nov 2026: the vault loses bundle A; the step proves the redo
    B, but the word holds for another reason (the gate is past 2 h: upload.sh
    ran late), so no clear word ever showed B. Later the vault loses B too. B
    was proven and listed with its bytes and sha1, so this is a new loss: a
    new bundle goes up and a later full run clears. Never capped for good."""

    def lose_the_one_bundle(self):
        (name,) = [p.name for p in (self.vault / "bundles").glob("*.tar")]
        (self.vault / "bundles" / name).rename(self.root / name)

    def age_gate(self):
        g = self.record / A.GATE_FILE
        lines = g.read_text().splitlines()
        old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=A.GATE_AGE_S + 60)
        g.write_text("\n".join([f"backup\t{old.isoformat()}"] + lines[1:]) + "\n")

    def test_a_proven_redo_lost_before_a_clear_still_rebundles(self):
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear"), out)
        self.lose_the_one_bundle()  # the vault lost A
        self.next_second()
        last, out = self.run_main(["--vault"])  # the word lists A failed
        self.assertEqual(last, "hold", out)
        self.age_gate()  # upload.sh later than 2 h after the backup
        self.next_second()
        last, out = self.run_main(["--vault"])  # the step proves B; the word: old
        self.assertEqual(last, "hold", out)
        self.assertIn("· old", out)
        self.lose_the_one_bundle()  # later, the vault lost B
        words, counts = [], []
        for _ in range(5):  # fresh full runs, the same phone
            self.next_second()
            last, out = self.run_main()
            words.append(last.split()[0])
            counts.append(len(list((self.vault / "bundles").glob("*.tar"))))
        self.assertEqual(words[-2:], ["clear", "clear"], (words, counts))
        self.assertEqual(counts[-1], 1, counts)  # C, the one new bundle
        self.assertNotIn("redo-failed", out)


for _n in [n for n in dir(R20_BundleTheVaultLost)
           if n.startswith("test_") and n not in vars(R23_AProvenRedoLostBeforeAnyClearRebundles)]:
    setattr(R23_AProvenRedoLostBeforeAnyClearRebundles, _n, None)


# r3 refuter, 22 nov 2026: a clear word shows its bundles too; the cap is not by name order

def failing_step_listing():
    """rclone_list that fails (None, a transient lsjson error) only when the
    vault step itself calls it: the shown.tsv listing after the sends."""
    real = A.rclone_list

    def wrapped(path, sha1=False):
        if sys._getframe(1).f_code.co_name == "vault_step":
            return None
        return real(path, sha1)
    return mock.patch.object(A, "rclone_list", wrapped)


class R24_AClearShowsItsRedoWhenTheStepListingFails(R20_BundleTheVaultLost):
    """Claim: a redo proven, shown at a clear and lost later gets one
    more redo. A later change moved the shown write from the clear word to one step
    listing. One lsjson failure at that step: the word in the same run lists
    B with its proven bytes and sha1 and says clear, yet shown.tsv never
    gets B. the vault loses B before the next step: capped for good."""

    def lose_the_one_bundle(self):
        (name,) = [p.name for p in (self.vault / "bundles").glob("*.tar")]
        (self.vault / "bundles" / name).rename(self.root / name)

    def test_redo_shown_at_clear_lost_later_rebundles(self):
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear"), out)
        self.lose_the_one_bundle()  # the vault lost A
        self.next_second()
        last, out = self.run_main(["--vault"])  # the word lists A failed
        self.assertEqual(last, "hold", out)
        pre = []
        with failing_step_listing():  # each step's shown listing fails; the words list well
            for _ in range(2):
                self.next_second()
                last, out = self.run_main(["--vault"])  # step sends B, then a word clears
                pre.append(last.split()[0])
        self.assertEqual(pre, ["hold", "clear"], out)  # the word showed B: clear
        self.lose_the_one_bundle()  # later, the vault lost B
        words, counts = [], []
        for _ in range(5):
            self.next_second()
            last, out = self.run_main()
            words.append(last.split()[0])
            counts.append(len(list((self.vault / "bundles").glob("*.tar"))))
        self.assertEqual(words[-2:], ["clear", "clear"], (words, counts, out[-600:]))
        self.assertNotIn("redo-failed", out)


for _n in [n for n in dir(R20_BundleTheVaultLost)
           if n.startswith("test_") and n not in vars(R24_AClearShowsItsRedoWhenTheStepListingFails)]:
    setattr(R24_AClearShowsItsRedoWhenTheStepListingFails, _n, None)


class R25_TheCapHoldsWithAClockBehind(R21_RedoLoopCap):
    """The cap's 'newest holder' is max() of bundle names, which carry the
    Mac clock. A clock behind the first bundle's stamp: the redo sorts
    before the shown original, the cap never applies, one more bundle of
    the same files every step (the R21 loop back)."""

    def test_a_redo_that_fails_its_proof_is_not_sent_again(self):
        last, out = self.run_main()
        self.assertTrue(last.startswith("clear"), out)
        self.wrong_sha1_everywhere()
        real_gmtime = time.gmtime
        behind = mock.patch.object(
            A.time, "gmtime",
            lambda t=None: real_gmtime((time.time() if t is None else t) - 30 * 86400))
        words, counts = [], []
        with behind:
            for _ in range(6):
                self.next_second()
                last, out = self.run_main(["--vault"])
                words.append(last.split()[0])
                counts.append(len(list((self.vault / "bundles").glob("*.tar"))))
        self.assertEqual(set(words), {"hold"}, (words, counts))
        self.assertEqual(counts[-3:], [2, 2, 2], counts)


for _n in [n for n in dir(R21_RedoLoopCap)
           if n.startswith("test_") and n != "test_a_redo_that_fails_its_proof_is_not_sent_again"]:
    setattr(R25_TheCapHoldsWithAClockBehind, _n, None)
