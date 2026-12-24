# Bundled ad-block snapshot

The compressed data files in this directory are a derived snapshot of the
EasyList and EasyPrivacy filter lists:

- EasyList — version 202612240706, commit 6142dc047d5b580654d059fd42825a94c798d97b, 24 Dec 2026 07:06 UTC (https://easylist.to/easylist/easylist.txt)
- EasyPrivacy — version 202612240706, commit 6142dc047d5b580654d059fd42825a94c798d97b, 24 Dec 2026 07:06 UTC (https://easylist.to/easylist/easyprivacy.txt)

- Snapshot generated: 2026-12-24T08:00:00Z
- Attribution: The EasyList authors (https://easylist.to/)
- Data licence: dual-licensed under GPL-3.0-or-later and CC BY-SA 3.0 Unported
  (or later). See https://easylist.to/pages/licence.html.
- Derivation: Extracted pure `||host^` network block rules and a conservative, sanitized subset of cosmetic selectors (class/id/attribute scoped; extended CSS, scriptlets and procedural filters removed).
- Counts: 94572 host rules, 13428 generic cosmetic
  selectors, 0 generic cosmetic exceptions,
  15372 domain cosmetic rules.

The data files (hosts.txt.gz, cosmetic_generic.txt.gz, cosmetic_domain.txt.gz)
are licensed under CC BY-SA 3.0 Unported (or GPL-3.0-or-later at your option).
The rest of the WebLens package is MIT-licensed. The browser reads these files
from the installed package only and never downloads filter lists at runtime.
Refresh the snapshot by running `benchmarks/build_adblock_snapshot.py` against
local copies of the lists and committing the regenerated files.
