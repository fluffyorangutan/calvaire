# calvaire

An add-only archive of your WhatsApp chats and media, on your own Mac.

The phone can then drop old chats and media. The archive only adds. It never deletes a message or a file.

## what it does

One run of [archive.py](archive.py):

| step | what |
|---|---|
| 1 | find the phone on the USB cable |
| 2 | make a short-lived, encrypted local backup of the phone |
| 3 | copy WhatsApp for Mac's own chat database (read-only) and export it |
| 4 | copy the WhatsApp media out of the phone backup |
| 5 | check every file by hash, then make a second copy in iCloud Drive (add-only) |
| 6 | link media to messages · merge into the record (add-only) · write HTML pages per chat |
| 7 | delete the local backup and the work folder |
| 8 | with a vault set: send new media as tar bundles with rclone, read each one back, then copy `record/` |
| 9 | the last line is one word: `clear` (every file held twice, and in the vault) or `hold` (any doubt) |

**Two sources.** WhatsApp keeps its chat database out of every phone backup. So the messages come from WhatsApp for Mac (a linked device). The media comes from the phone backup.

## what it needs

- a Mac, and an iPhone on a USB cable
- WhatsApp for Mac, linked to the phone
- Full Disk Access for Terminal (System Settings › Privacy & Security)
- libimobiledevice: `idevicebackup2` and `idevice_id` on the PATH
- Python 3 and the packages in [requirements.txt](requirements.txt)
- the phone backup password in the Keychain, service `calvaire`, account `iphone-backup`
- rclone, only for the vault step

## how to run it

```sh
git clone https://github.com/fluffyorangutan/calvaire
cd calvaire
python3 -m venv "$HOME/Library/Application Support/calvaire/venv"
"$HOME/Library/Application Support/calvaire/venv/bin/python" -m pip install -r requirements.txt
security add-generic-password -s calvaire -a iphone-backup -w
```

Make `~/Library/Application Support/calvaire/config.json`. `archive_dir` is required. Without it the run stops with `no-archive-dir`.

```json
{"archive_dir": "~/calvaire"}
```

Then double-click [run.command](run.command), or run it in Terminal. The phone asks for its passcode on every backup. Set Auto-Lock to Never during a run.

| file | part |
|---|---|
| [run.command](run.command) | one full run |
| [upload.sh](upload.sh) | the vault step alone (`archive.py --vault`) |
| [install-weekly.sh](install-weekly.sh) | a launchd job, `local.calvaire.weekly`: every Sunday at 21:00 it opens run.command in Terminal |

Other modes of `archive.py`: `--messages-only` (new texts from WhatsApp for Mac, no phone) · `--vault` · `--vault-seed` · `--vault-unpack SRC DEST` · `--vault-record SRC DEST`. A flag that is not known stops the run.

## config

`config.json` keys: `archive_dir` · `vault` (an rclone path such as `remote:calvaire-archive`, or an absolute folder) · `backup_dir` · `backup_image` (a disk image for the backup) · `exports_from` (a glob of chat exports; not set, no export is taken) · `keep_backup`.

Env overrides: `CALVAIRE_ARCHIVE_DIR` · `CALVAIRE_LOCAL_DIR` · `CALVAIRE_BACKUP_DIR` · `CALVAIRE_BACKUP_IMAGE` · `CALVAIRE_MAC_DB` · `CALVAIRE_DEVICE` · `CALVAIRE_SECOND_DIR` · `CALVAIRE_WORK_ROOT` · `CALVAIRE_USE_EXISTING=1` · `CALVAIRE_KEEP_BACKUP=1` · `CALVAIRE_MESSAGES_ONLY=1` · `CALVAIRE_VAULT` · `CALVAIRE_RCLONE` · `CALVAIRE_SEED_LIST`.

## rules it keeps

- **The vault never deletes.** rclone runs only `copyto` · `copy` · `cat` · `lsjson` · `check`.
- **It never touches Finder's backups.** It deletes only inside a folder that carries `.calvaire-backups`.
- **A record that vanishes or shrinks stops the run.** Do not delete `local.json` to clear a stop.
- **Never commit chats.** [.gitignore](.gitignore) blocks json, sqlite, html, tsv and export files.

## tests

Synthetic data only. Fresh temp folders each time. About 4 min.

```sh
PY="$HOME/Library/Application Support/calvaire/venv/bin/python"
T="$(mktemp -d)"
HOME="$T/h" CALVAIRE_LOCAL_DIR="$T/l" CALVAIRE_ARCHIVE_DIR="$T/a" CALVAIRE_SECOND_DIR="$T/s" CALVAIRE_WORK_ROOT="$T/w" \
  "$PY" -B -m unittest test_archive test_refute test_vault_refute
```

## notes

- Comments name decisions and findings as `D-nn`, `B-nn`, `A2` or `r1 F1`. They point to the project's private record, which is not in this repo.
- The version and release date are in [VERSION](VERSION). Every run prints them on its first line.

## licence

All code and text here: MIT · [LICENSE](LICENSE) · [LICENSES/MIT.txt](LICENSES/MIT.txt). The libraries keep their own licences: [CREDITS.md](CREDITS.md) · [LICENSES/](LICENSES/).
