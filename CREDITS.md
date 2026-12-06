# credits

## who

| who | part |
|---|---|
| Nevil Hitesh | owner · the idea · final word |

## what AI wrote

| what | by |
|---|---|
| archive.py · test_archive.py · test_refute.py · test_vault_refute.py · run.command · install-weekly.sh · upload.sh · .gitignore | Claude (Anthropic) · Claude Fable 5.2 · Claude Sonnet 5.5 · Claude Opus (the vault) |
| CREDITS.md | Claude (Anthropic) · same models |
| README.md · VERSION · the public cut (7 dec 2026) | Claude (Anthropic) · Claude Opus 5.5 |

## code and libraries taken in

| source | where |
|---|---|
| each package's metadata · 18 nov 2026 | the venv |
| Python 3.15.2 and its SQLite · tested-with version read off the owner's Mac, not a requirement · owed · the date it was read | the Mac |
| licence texts · one per row, plus pycryptodome's ML-KEM and ML-DSA native parts | [LICENSES/](LICENSES/) |

| library | version | maker | licence | link |
|---|---|---|---|---|
| whatsapp-chat-exporter | 0.13.1 | KnugiHK | MIT | https://github.com/KnugiHK/Whatsapp-Chat-Exporter |
| iphone_backup_decrypt (KnugiHK fork of https://github.com/jsharkey13/iphone_backup_decrypt) | 0.8.0 · `owed ·` commit: upstream master 190d61c on 21 nov 2026, installed equality not proven · pinned in requirements.txt | James Sharkey, fork by KnugiHK | MIT | https://github.com/KnugiHK/iphone_backup_decrypt |
| pycryptodome | 4.5.0 | Helder Eijs and contributors | BSD-2-Clause AND Unlicense AND MIT | https://www.pycryptodome.org |
| Jinja2 | 3.1.6 | Pallets | BSD-3-Clause | https://github.com/pallets/jinja/ |
| MarkupSafe | 3.0.4 | Pallets | BSD-3-Clause | https://palletsprojects.com/p/markupsafe/ |
| bleach | 6.4.0 | Mozilla | Apache-2.0 | https://github.com/mozilla/bleach |
| html5lib (vendored inside bleach) | 1.1 | James Graham and contributors | MIT | https://github.com/html5lib/html5lib-python |
| bplist.py (bundled inside whatsapp-chat-exporter) | owed · version of the bundled copy | Vladimir Pouzanov · copyright 2009–2011 | MIT · owed · licence text not yet in [LICENSES/](LICENSES/) | https://github.com/farcaller/bplist-python |
| Python | 3.15.2 | Python Software Foundation | PSF-2.0 | https://www.python.org |
| SQLite (the stdlib sqlite3 module) | in Python 3.15.2 | D. Richard Hipp and the SQLite team | public domain | https://www.sqlite.org |
| tqdm | 4.70.1 | tqdm developers | MPL-2.0 AND MIT | https://github.com/tqdm/tqdm |
| webencodings | 0.6.1 | Simon Sapin | BSD-3-Clause | https://github.com/CourtBouillon/webencodings |

## programs it runs · not bundled or linked

| program | maker | licence | link |
|---|---|---|---|
| source · the versions below are tested-with versions read off the owner's Mac, not requirements · owed · the date they were read | · | · | · |
| libimobiledevice 1.4.0 (`idevicebackup2`, `idevice_id`) | the libimobiledevice project | LGPL-2.1-or-later | https://github.com/libimobiledevice/libimobiledevice |
| libusbmuxd 2.1.1 | the libimobiledevice project | GPL-2.0-or-later AND LGPL-2.1-or-later | https://github.com/libimobiledevice/libusbmuxd |
| libplist 2.8.1 | the libimobiledevice project | LGPL-2.1-or-later | https://github.com/libimobiledevice/libplist |
| libimobiledevice-glue 1.3.3 | the libimobiledevice project | LGPL-2.1-or-later | https://github.com/libimobiledevice/libimobiledevice-glue |
| OpenSSL 4.1.0 (linked by the tools) | the OpenSSL project | Apache-2.0 | https://www.openssl.org |
| rclone 1.76.0 (calvaire runs it for the vault step: `copyto` · `copy` · `cat` · `lsjson` · `check`) | Nick Craig-Wood and contributors | MIT · [LICENSES/rclone.txt](LICENSES/rclone.txt) | https://rclone.org |

## in the exporter's HTML pages

| part | version | maker | licence | link |
|---|---|---|---|---|
| Tailwind CSS, loaded from cdn.tailwindcss.com when a page opens | owed · the CDN serves the latest | Tailwind Labs | MIT | https://github.com/tailwindlabs/tailwindcss |
| a lazy-loading video snippet in the page footer | owed · not dated | Google (web.dev) | owed · not read in the page | https://web.dev/articles/lazy-loading-video |

## fonts

| font | licence |
|---|---|
| none · the pages use the exporter's template | n/a |

## assets

| asset | maker | licence |
|---|---|---|
| sample chat names in the tests (may · mj · peter) | fictional, after Spider-Man characters · Marvel | names only · no other material |

## the licence of this code

MIT · [LICENSE](LICENSE) · [LICENSES/MIT.txt](LICENSES/MIT.txt).
