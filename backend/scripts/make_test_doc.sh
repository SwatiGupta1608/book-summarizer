#!/usr/bin/env bash
# Build the genuine Word 97-2003 .doc fixture used by tests and the Day 2 run.
#   scripts/make_test_doc.sh [out_dir]      (needs LibreOffice: `soffice --version`)
# Writes <out_dir>/harbor-almanac.doc (LibreOffice "MS Word 97" filter), 3 pages,
# with distinct facts on each page so page-cited answers can be checked.
set -euo pipefail
OUT="${1:-tests/fixtures}"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
cat > "$TMP/harbor-almanac.html" <<'HTML'
<html><body>
<h1>The Harbor Almanac</h1>
<p>Page one. The harbor town of Saltmere was founded in 1742 by a cooper named Elias Thorne. Its first lighthouse was a tower of grey granite, lit with whale oil, and the harbor master kept a ledger of every ship that entered the bay.</p>
<p style="page-break-before: always">Page two. In the great flood of 1811 the river Vell burst its banks and carried away the old wooden bridge. The townspeople rebuilt it in stone over three summers, and the mason Hester Quill carved an otter above the central arch.</p>
<p style="page-break-before: always">Page three. By 1890 Saltmere exported smoked herring to eleven countries. The almanac ends with the opening of the railway station, when the first train arrived painted green and gold and the whole town gathered to watch.</p>
</body></html>
HTML
soffice -env:UserInstallation="file://$TMP/profile" --headless --convert-to 'doc:MS Word 97' --outdir "$TMP" "$TMP/harbor-almanac.html" >/dev/null 2>&1
mkdir -p "$OUT" && cp "$TMP/harbor-almanac.doc" "$OUT/"
file "$OUT/harbor-almanac.doc"
