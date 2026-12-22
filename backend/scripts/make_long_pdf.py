"""Generate a long, text-based test PDF (no dependencies; deterministic).

    python scripts/make_long_pdf.py --pages 520 --out /tmp/varnholt-chronicle.pdf

The book is a fictional chronicle with varied prose on every page and three
planted facts whose page numbers are known, so page-cited answers can be checked:

  page   4  (beginning): Queen Ilsabet Marrow founded Varnholt at the Glass Spring.
  page 260  (middle):    engineer Doran Pell built the Ninefold Lock, nine chambers, forty metres.
  page 515  (end):       Treaty of Lanternfall on the island of Osk; duke Benedikt Vane gave up the keys.

The words "telescope", "invented" and "astronomer" never appear, so a question about
who invented the telescope has no answer in the book.
"""

import argparse
import random
import textwrap
import zlib

FACTS = {
    4: ("Varnholt was founded by Queen Ilsabet Marrow, who chose the site because of a spring "
        "that never froze, even in the hardest winters. She named it the Glass Spring, and the "
        "first houses of the city were built in a ring around its basin."),
    260: ("In the middle years of the chronicle the engineer Doran Pell built the Ninefold Lock, "
          "a stair of nine stone chambers that lifted barges forty metres up the Crane Hills. "
          "It took eleven summers to finish and it carried grain to the upper valley for a century."),
    515: ("The chronicle closes with the Treaty of Lanternfall, signed on the island of Osk. There "
          "the last duke, Benedikt Vane, surrendered the keys of the city to the people's council, "
          "and the bells of every tower rang from noon until dusk."),
}

NAMES = "Aldric Brenna Corwin Dagny Edda Fenwick Greta Halvard Ingrid Jory Kestrel Lio Maren Nils Orla Pieter".split()
PLACES = "the river quarter|the salt market|the northern gate|the mill district|the old harbor|the copper hills|the cathedral square|the vineyards of Brask".split("|")
ROLES = "a ropemaker|a tax collector|a ferry captain|a glassblower|a scribe of the council|a horse trader|a widowed brewer|a young archivist".split("|")
EVENTS = [
    "a dispute over grazing rights that dragged on through three councils",
    "a fire that destroyed half a street of timber houses before the rain came",
    "the arrival of foreign merchants carrying spices, dyes and rumours of war",
    "a harsh winter in which the canals froze and bread prices doubled",
    "the election of a new guild master after weeks of bargaining",
    "a fever that closed the schools and emptied the taverns for a season",
    "the repair of the sea wall after an autumn storm broke through it",
    "a festival of lanterns that drew visitors from every valley",
]
OUTCOMES = [
    "In the end the council chose compromise over pride, and the matter was recorded in the ledgers.",
    "Many families left for the countryside, and some never returned to the city.",
    "The guilds grew richer, though the poorer streets saw little of that wealth.",
    "Chroniclers of the time disagreed about who deserved the credit.",
    "The episode was remembered in songs that children still sang generations later.",
    "Afterwards new laws were written, most of which were quietly ignored.",
]


def page_text(n: int, rng: random.Random, target_words: int = 400) -> str:
    parts = [f"Chapter {1 + (n - 1) // 20}, page {n}."]
    if n in FACTS:
        parts.append(FACTS[n])
    while sum(len(p.split()) for p in parts) < target_words:
        a, b = rng.sample(NAMES, 2)
        parts.append(
            f"In {rng.choice(PLACES)}, {a}, {rng.choice(ROLES)}, became caught up in "
            f"{rng.choice(EVENTS)}. {b} argued that the city should act quickly, while others "
            f"urged patience and prayer. {rng.choice(OUTCOMES)}"
        )
    return " ".join(parts)


def esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def build_pdf(pages: list[str]) -> bytes:
    # Objects: 1 catalog, 2 page tree, 3 font, then (page, content) pairs.
    objs: list[bytes] = []
    kids = []
    for i, text in enumerate(pages):
        page_id, content_id = 4 + 2 * i, 5 + 2 * i
        kids.append(f"{page_id} 0 R")
        lines = textwrap.wrap(text, 92)
        stream = "BT /F1 10 Tf 13 TL 54 740 Td " + " ".join(f"({esc(l)}) '" for l in lines) + " ET"
        data = zlib.compress(stream.encode("latin-1"))
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                    f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>".encode())
        objs.append(f"<< /Length {len(data)} /Filter /FlateDecode >>\nstream\n".encode() + data + b"\nendstream")
    head = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(pages)} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for num, body in enumerate(head + objs, start=1):
        offsets.append(len(out))
        out += f"{num} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(offsets) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(offsets) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", type=int, default=520)
    ap.add_argument("--out", default="varnholt-chronicle.pdf")
    args = ap.parse_args()
    rng = random.Random(1742)
    pdf = build_pdf([page_text(n, rng) for n in range(1, args.pages + 1)])
    with open(args.out, "wb") as f:
        f.write(pdf)
    print(f"wrote {args.out}: {args.pages} pages, {len(pdf):,} bytes")
