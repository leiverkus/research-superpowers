#!/usr/bin/env python3
"""
Does every verbatim quote on a source page actually stand in the source's PDF?

WHY THIS EXISTS
---------------
`ingest-source` asks for verbatim quotes with a page: «…» in prose and in a
relation's `because`, `> "…" (p. N)` under "Direct quotes". Those quotes are what
`drafting-manuscript` later puts into a manuscript — and nothing checked them. A
model that writes a quote from memory, smooths its wording, or drops a qualifier
produces something that LOOKS like grounding: quotation marks, a page number, the
right author. It survives review because nobody re-opens the PDF.

This script re-opens the PDF. The comparison is mechanical — normalised text,
exact token match, then a near-match score — so the same page and the same PDF
always give the same verdict. Nothing is judged by a model.

WHAT IT REPORTS (per quote)
---------------------------
  ok            every fragment of the quote stands in the PDF, in order
  altered       the closest passage matches most, not all, of the quote — each
                difference is printed as quote words vs. PDF words; usually a
                smoothed quote or a changed number, sometimes an OCR defect
  gap           the quote's words all stand in the PDF, but the PDF has words in
                between that the quote leaves out without […] — a silent cut, or
                a footnote / figure caption the PDF places inside the passage
  layout        found only order-free: the PDF text layer scrambles the reading
                order, so the wording cannot be verified mechanically
  translated?   not found, and the quote's language differs from the PDF's — a
                translation presented as a quote; quote the original, or mark it
                as a translation (see `translation`)
  not-found     nothing in the PDF comes close
  no-text       not found, and the cited page has no text layer (an image page,
                a reporting summary): cannot be checked here — check it by eye
  translation   marked by the page as a translation — «…» (p. 12, transl.),
                (S. 12, Übers.), «…» — Übersetzung des Bearbeiters, or a marker
                before it: (Übersetzung: «…»), dt. «…» — and therefore not compared
  page          found, but on a different printed page than the anchor says
                (reported in addition to `ok`/`altered`)

Pages are compared on the PRINTED page. The physical→printed mapping is read
from the page numbers pdftotext finds in each page's header or footer lines; if
they are not legible, from the `.bib` `pages` field when the PDF has exactly as
many pages as that range. If neither works the page check is skipped for that
source — never guessed.

WHAT IT DOES NOT CHECK
----------------------
  * quotes shorter than MIN_WORDS words — «onomastics», «Article» are terms,
    not quotations, and would match anywhere
  * `§`-anchored quotes get the text check but no page check
  * sections about other works (`## Connections` …) — their quotes are from
    those works' PDFs
  * whether the quote SUPPORTS the claim it is attached to — that is a judgement,
    and belongs to `semantic-wiki-review`

USAGE
-----
    python scripts/check-quotes.py                     # every source page
    python scripts/check-quotes.py --key finkelstein-2003-low-chronology
    python scripts/check-quotes.py --problems-only
    python scripts/check-quotes.py --json
    python scripts/check-quotes.py --strict            # exit 1 on altered / not-found

Exit code is 0 by default: this is a worklist, not a broken build. `--strict` is
for the ingest step, where the agent that just wrote the page fixes its own quotes.
"""

import argparse
import difflib
import importlib.util
import json
import re
import subprocess
import sys
import unicodedata
from collections import Counter
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except AttributeError:  # pragma: no cover
        pass

MIN_WORDS = 5            # shorter «…» are terms, not quotations
MIN_FRAGMENT = 3         # a fragment between two ellipses shorter than this is not checked
NEAR = 0.80              # token coverage at or above this = "altered", below = "not found"
PDFTOTEXT_TIMEOUT = 120

HERE = Path(__file__).resolve().parent


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── quotes on a source page ──────────────────────────────────────────────────

FOREIGN_SECTIONS = re.compile(
    r"^##\s+(connections|mentioned entities|related|references|see also|"
    r"verbindungen|erwähnte entitäten)\b", re.I)

# The anchor right after a quote: (p. 12) (pp. 12–14) (S. 12) (§ 3) (p. iv)
ANCHOR = re.compile(r"^\s*[.,;:]?\s*\(\s*(pp?\.|s\.|§)\s*([^)]*)\)", re.I)

GUILLEMETS = re.compile(r"«([^«»]+)»")
# A blockquote or list item that IS a quotation: > "…"  > „…“  - "…"
QUOTE_LINE = re.compile(r'^\s*(?:>|[-*])\s*(?=["“„«])')
CLOSERS = {'"': '"', "“": "”", "„": "“", "«": "»"}
# A closing mark ends the quotation only where the quotation can end: before an
# anchor, a translation in brackets, a separator, or the end of the line. A `"`
# inside the anchor — (§ "Work Load 3") — is not the end of the quote.
QUOTE_END = re.compile(r"\s*([.,;:]?\s*(\(|\[|·|—|–|$))")
# Lines that carry a «…» that is not a quotation: headings (the focus string in
# `## Focus: «…»`) and log-style "focus: «…»" lines.
NOT_A_QUOTE_LINE = re.compile(r"^\s*#|focus\s*:\s*«", re.I)


def _frontmatter_and_body(text: str) -> tuple[str, str]:
    m = re.match(r"\A---\n(.*?)\n---\n", text, re.S)
    return (m.group(1), text[m.end():]) if m else ("", text)


def _own_lines(body: str) -> list[tuple[int, str]]:
    out, skipping = [], False
    for n, line in enumerate(body.splitlines(), 1):
        if line.startswith("## "):
            skipping = bool(FOREIGN_SECTIONS.match(line))
        if not skipping:
            out.append((n, line))
    return out


# A quotation the page itself marks as translated: «…» (p. 12, transl.), (Übers.),
# (trad.). It cannot stand in the PDF, and it is honest — so it is not checked.
TRANSLATION = re.compile(r"^\s*[.,;:]?\s*\([^)]*\b(transl|übers|trans|trad)\b", re.I)
# The same marker in the other places people put it: after a dash — «…» — Übersetzung
# des Bearbeiters — or BEFORE the quote: (Übersetzung: «…»), (Übers.: DeepSeek: «…»),
# dt. «…», dt. wörtlich «…». Found on the live corpus, all honest, all reported as
# `translated?` before the check looked there.
TRANSLATION_AFTER = re.compile(r"^[^«»\n]{0,15}?[(—–]\s*[^)«»\n]{0,30}?\b(transl|übers|trad)", re.I)
TRANSLATION_BEFORE = re.compile(
    r"\b(übers\w*|transl\w*|trad\.|dt\.|deutsch|wörtlich)[^«»\"“„]{0,40}$", re.I)


def _is_translation(before: str, after: str) -> bool:
    return bool(TRANSLATION.match(after) or TRANSLATION_AFTER.match(after)
                or TRANSLATION_BEFORE.search(before[-60:]))


def _anchor(after: str) -> tuple[str | None, str | None]:
    m = ANCHOR.match(after)
    if not m:
        return None, None
    kind = "§" if m.group(1) == "§" else "p"
    return kind, m.group(2).strip()


def _quoted_spans(s: str):
    """Every "…" / „…“ / “…” / «…» span in a blockquote line, with what follows it."""
    i = 0
    while i < len(s):
        opener = s[i]
        if opener not in CLOSERS:
            i += 1
            continue
        closer, j = CLOSERS[opener], i + 1
        while True:
            j = s.find(closer, j)
            if j < 0:
                return
            if QUOTE_END.match(s, j + 1):
                yield s[i + 1:j], s[j + 1:]
                i = j + 1
                break
            j += 1


def extract_quotes(text: str) -> list[dict]:
    """Every quotation on a source page, with its line, anchor and origin."""
    fm, body = _frontmatter_and_body(text)
    offset = text[: len(text) - len(body)].count("\n")
    quotes: list[dict] = []

    lines = _own_lines(body)
    i = 0
    while i < len(lines):
        n, line = lines[i]
        if NOT_A_QUOTE_LINE.search(line):
            i += 1
            continue
        if QUOTE_LINE.match(line):
            # A blockquote may wrap over several `>` lines: join them first.
            buf, j = line.split(">", 1)[-1] if line.lstrip().startswith(">") else line.lstrip()[1:], i
            while j + 1 < len(lines) and lines[j + 1][1].lstrip().startswith(">") \
                    and not QUOTE_LINE.match(lines[j + 1][1]):
                j += 1
                buf += " " + lines[j][1].lstrip()[1:].strip()
            joined = buf.strip()
            for span, after in _quoted_spans(joined):
                kind, where = _anchor(after)
                before = joined[:len(joined) - len(after) - len(span) - 2]
                quotes.append({"line": n + offset, "text": span, "anchor_kind": kind,
                               "anchor": where, "origin": "blockquote",
                               "translation": _is_translation(before, after)})
            i = j + 1
            continue
        for g in GUILLEMETS.finditer(line):
            kind, where = _anchor(line[g.end():])
            quotes.append({"line": n + offset, "text": g.group(1), "anchor_kind": kind,
                           "anchor": where, "origin": "inline",
                           "translation": _is_translation(line[:g.start()], line[g.end():])})
        i += 1

    # `because:` rationales in the frontmatter quote this source too.
    for n, line in enumerate(fm.splitlines(), 2):
        if "because:" not in line:
            continue
        for g in GUILLEMETS.finditer(line):
            kind, where = _anchor(line[g.end():])
            quotes.append({"line": n, "text": g.group(1), "anchor_kind": kind,
                           "anchor": where, "origin": "because",
                           "translation": _is_translation(line[:g.start()], line[g.end():])})
    return quotes


# ── normalisation ────────────────────────────────────────────────────────────
#
# Matching runs on a stream of letters and digits only — no spaces, no punctuation,
# no diacritics, no case. That is what makes it robust against what PDFs do to text:
# JSTOR scans whose text layer runs words together ("andCultural"), hyphenation at a
# line break ("four-\nroom" vs. "four-room"), ligatures (ﬁ), typographic quotes and
# dashes, š vs. s. None of those is an alteration of the wording; all of them would
# break a word-by-word comparison.

ELLIPSIS = re.compile(r"\[\s*(?:…|\.\.\.)\s*\]|\(\s*(?:…|\.\.\.)\s*\)|…|\.\.\.")
EDITORIAL = re.compile(r"\[[^\]]{0,100}\]")       # [sic], [the king], [Hervorh. d. Verf.]
WORD = re.compile(r"[^\W_]+", re.U)


def normalise(s: str) -> str:
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.replace("­", "")
    s = re.sub(r"(\w)-\s*\n\s*(\w)", r"\1\2", s)    # hyphenation at a line break
    s = re.sub(r"(\w)[-‐‑](\w)", r"\1\2", s)        # four-room = fourroom
    return s.lower()


def tokens(s: str) -> list[str]:
    return WORD.findall(normalise(s))


def fragments(quote: str) -> list[list[str]]:
    """A quote with ellipses is several quotes that must each stand in the PDF."""
    quote = EDITORIAL.sub(" … ", ELLIPSIS.sub(" … ", quote))
    parts = [tokens(p) for p in quote.split("…")]
    return [p for p in parts if len(p) >= MIN_FRAGMENT]


# ── the PDF ──────────────────────────────────────────────────────────────────

def extract_pages(pdf: Path, raw: bool = False) -> list[str]:
    """One string per physical page. The only part that shells out — tests replace it.

    `raw` keeps the PDF's content-stream order. pdftotext's default reading order
    sometimes reads a two-column page straight across, interleaving the columns line
    by line (and gluing a word hyphenated at a column's line end to the other
    column's next line); the content stream of a typeset article is usually column
    by column. Neither order is right for every PDF, so a quote is tried in both."""
    cmd = ["pdftotext", "-q", "-enc", "UTF-8"] + (["-raw"] if raw else []) + [str(pdf), "-"]
    out = subprocess.run(cmd,
                         capture_output=True, timeout=PDFTOTEXT_TIMEOUT)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.decode("utf-8", "replace").strip() or "pdftotext failed")
    pages = out.stdout.decode("utf-8", "replace").split("\f")
    if pages and not pages[-1].strip():
        pages.pop()
    return pages


def _shape(line: str) -> str:
    return re.sub(r"\d+", "#", " ".join(line.split()).lower())


def page_furniture(pages: list[str]) -> set[str]:
    """Lines that recur on many pages once digits are ignored: running heads
    ("Remote Sens. 2023, 15, 4545"), page counters ("4 of 33"), download stamps
    ("This content downloaded from … on …"). pdftotext does not always put them at
    a page's edge, and inside a quote they would read as a silent cut."""
    if len(pages) < 3:
        return set()
    counts = Counter()
    for p in pages:
        counts.update({_shape(l) for l in p.splitlines() if 3 <= len(l.strip()) <= 160})
    need = max(3, len(pages) * 0.3)
    return {shape for shape, n in counts.items() if n >= need}


SEED = 10      # length of the probes used to locate a candidate passage


class Doc:
    """The PDF as one letter stream, remembering the page and word of every letter."""

    def __init__(self, pages: list[str], strip_furniture: bool = True):
        self.pages = pages
        self.tok: list[str] = []
        chars, self.page_of, self.tok_of = [], [], []
        self.line_starts: set[int] = set()
        furniture = page_furniture(pages) if strip_furniture else set()
        pos = 0
        for k, p in enumerate(pages, 1):
            body = normalise(p)                  # joins words hyphenated across lines
            for line in body.splitlines():
                if _shape(line) in furniture:
                    continue
                self.line_starts.add(pos)
                for t in WORD.findall(line):
                    chars.append(t)
                    self.page_of += [k] * len(t)
                    self.tok_of += [len(self.tok)] * len(t)
                    self.tok.append(t)
                    pos += len(t)
        self.line_starts.add(pos)
        self.stream = "".join(chars)

    def find_exact(self, frag: str, prefer: set[int] | None = None) -> int | None:
        """First occurrence — or, when `prefer` names physical pages, the first one on
        those pages. A sentence the source repeats (abstract and body) stands where the
        anchor says, and the page check must not fire on the other copy."""
        c = self.stream.find(frag)
        if c < 0 or not prefer:
            return None if c < 0 else c
        first, seen = c, 0
        while c >= 0 and seen < 50:
            if self.page_of[c] in prefer:
                return c
            c, seen = self.stream.find(frag, c + 1), seen + 1
        return first

    def pieces(self, frag: str, min_piece: int = 15, max_pieces: int = 4,
               reach: int = 4000) -> list[tuple[int, int]] | None:
        """`frag` as up to `max_pieces` exact pieces, in order, each within `reach`
        letters of the last — or None.

        This is how a quote that runs over a page break is found: the PDF puts the
        footer, a download stamp, the footnotes and the next running head between its
        two halves. Each piece is the longest prefix of what is left that stands in
        the PDF (binary search: a prefix that stands there means every shorter one
        does too)."""
        out, rest, start = [], frag, 0
        while rest:
            end = len(self.stream) if not out else min(start + reach, len(self.stream))
            lo, hi = 0, len(rest)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if self.stream.find(rest[:mid], start, end + mid) >= 0:
                    lo = mid
                else:
                    hi = mid - 1
            if lo < min(min_piece, len(rest)) or len(out) == max_pieces:
                return None
            at = self.stream.find(rest[:lo], start, end + lo)
            out.append((at, at + lo))
            rest, start = rest[lo:], at + lo
        return out

    def line_interleave(self, a: int, b: int) -> bool:
        """The letters a..b are whole lines: what a two-column PDF puts between two
        lines of one column when its text layer reads straight across the page."""
        return a in self.line_starts and b in self.line_starts

    def crosses_page(self, a: int, b: int) -> bool:
        return self.page_of[max(a - 1, 0)] != self.page_of[min(b, len(self.page_of) - 1)]

    def candidates(self, frag: str, limit: int = 4) -> list[int]:
        """Likely start positions of `frag`, voted for by short probes along it."""
        votes = Counter()
        for off in range(0, max(len(frag) - SEED, 0) + 1, SEED):
            probe = frag[off:off + SEED]
            c, seen = self.stream.find(probe), 0
            while c >= 0 and seen < 30:
                votes[(c - off) // 20] += 1       # bucket nearby starts together
                c, seen = self.stream.find(probe, c + 1), seen + 1
        return [b * 20 for b, _ in votes.most_common(limit)]

    def near(self, frag: str) -> dict:
        """Closest passage to `frag`: in-order coverage, and order-free coverage.

        In-order coverage is what "the same wording" means. Order-free coverage (share
        of the quote's 5-letter grams found in the passage) catches a PDF whose text
        layer scrambles the reading order — two-column JSTOR scans do — so a correct
        quote there is reported as unverifiable, not as invented."""
        best = {"seq": 0.0, "grams": 0.0, "a": 0, "b": 0}
        n = len(frag)
        fgrams = {frag[i:i + 5] for i in range(max(n - 4, 1))}
        for start in self.candidates(frag):
            lo, hi = max(start - n // 4 - 20, 0), min(start + n + n // 4 + 40, len(self.stream))
            window = self.stream[lo:hi]
            sm = difflib.SequenceMatcher(None, window, frag, autojunk=False)
            blocks = [b for b in sm.get_matching_blocks() if b.size]
            seq = sum(b.size for b in blocks) / n
            wide = self.stream[max(start - n, 0):start + 2 * n]
            wgrams = {wide[i:i + 5] for i in range(max(len(wide) - 4, 1))}
            grams = len(fgrams & wgrams) / len(fgrams)
            if (seq, grams) > (best["seq"], best["grams"]):
                a = lo + blocks[0].a if blocks else lo
                b = lo + blocks[-1].a + blocks[-1].size if blocks else lo
                best = {"seq": seq, "grams": grams, "a": a, "b": b}
        return best

    def words(self, a: int, b: int) -> list[str]:
        if b <= a:
            return []
        return self.tok[self.tok_of[a]:self.tok_of[min(b, len(self.tok_of)) - 1] + 1]


NEGATIONS = {"not", "no", "never", "nor", "without", "nicht", "kein", "keine", "keiner",
             "nie", "niemals", "ohne", "weder", "ne", "pas", "non", "sans", "jamais"}
NON_LATIN = re.compile(r"^[^a-z]+$")


def _words_at(toks: list[str], tok_of: list[int], i: int, j: int) -> str:
    if not tok_of:
        return ""
    i, j = min(i, len(tok_of) - 1), min(max(j, i + 1), len(tok_of))
    return " ".join(toks[tok_of[i]:tok_of[j - 1] + 1])


def _noise_insert(pp: str) -> bool:
    """PDF letters between two exact pieces of a quote that a writer did not cut:
    a footnote marker, a slip of one or two letters, a non-Latin word. Never a
    negation: "cannot" → "can" is two exact pieces around a three-letter gap."""
    if pp in NEGATIONS:
        return False
    return ((pp.isdigit() and len(pp) <= 3) or len(pp) <= 2 or bool(NON_LATIN.match(pp))
            or bool(re.fullmatch(r"(fig|figs|figure|abb|tab|table|pl|taf)\d{1,3}[a-z]?", pp)))


def differences(frag: list[str], doc: "Doc", a: int, b: int) -> list[dict]:
    """Where the quote and the PDF passage differ, letter by letter, each difference
    shown as the words it touches and classed as `noise` or `real`.

    Noise is what a PDF's text layer does, not what a writer does: a footnote marker
    (a bare number ≤ 3 digits) or a footnote / running head the PDF puts between two
    pages; a word in a non-Latin script (Hebrew, Greek) the extraction mangles; a
    one- or two-letter slip (a lost ligature, "l-men" → "men"). Never noise: a
    changed number, a dropped or added negation, anything longer."""
    q_stream = "".join(frag)
    q_tok_of = [i for i, t in enumerate(frag) for _ in t]
    window = doc.stream[a:b]
    sm = difflib.SequenceMatcher(None, q_stream, window, autojunk=False)
    out = []
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal":
            continue
        qp, pp = q_stream[i1:i2], window[j1:j2]
        qw = _words_at(frag, q_tok_of, i1, i2) if qp else ""
        pw = _words_at(doc.tok, doc.tok_of, a + j1, a + j2) if pp else ""
        lo, hi = max(a + j1 - 1, 0), min(a + j2 + 1, len(doc.page_of))
        crosses_page = len(set(doc.page_of[lo:hi])) > 1
        words = set(qw.split()) | set(pw.split())
        meaning = bool(words & NEGATIONS or {qp, pp} & NEGATIONS
                       or (re.search(r"\d", qp + pp) and qp != pp))
        if meaning:
            noise = False
        elif not qp and (pp.isdigit() and len(pp) <= 3 or crosses_page or NON_LATIN.match(pp)):
            noise = True
        elif NON_LATIN.match(qp):
            noise = True                     # Hebrew/Greek: the PDF text layer mangles it
        else:
            noise = len(qp) <= 2 and len(pp) <= 2 and not re.search(r"\d", qp + pp)
        out.append({"quote": qw, "pdf": pw, "noise": noise, "meaning": meaning})
    return out


# ── printed pages ────────────────────────────────────────────────────────────

def _edge_numbers(page: str) -> set[int]:
    """Numbers standing at the start or end of a page's first or last lines —
    where a printed page number sits, alone or beside a running head."""
    lines = [l.strip() for l in page.splitlines() if l.strip()]
    nums = set()
    for l in lines[:2] + lines[-2:]:
        for m in (re.match(r"^(\d{1,4})\b", l), re.search(r"\b(\d{1,4})$", l)):
            if m:
                nums.add(int(m.group(1)))
    return nums


def printed_offset(pages: list[str], pages_field: str = "") -> int | None:
    """printed = physical + offset, or None when it cannot be read off the PDF.

    Every edge number votes for the offset it implies; a page number votes for the
    same offset on every page, a year or a footnote number does not. The winner
    needs at least 40 % of the pages behind it."""
    votes = Counter()
    for k, p in enumerate(pages, 1):
        for n in _edge_numbers(p):
            votes[n - k] += 1
    if votes:
        off, count = votes.most_common(1)[0]
        if count >= max(3, len(pages) * 0.4):
            return off
    m = re.search(r"(\d+)\s*-{1,3}\s*(\d+)", pages_field or "")
    if m and int(m.group(2)) - int(m.group(1)) + 1 == len(pages):
        return int(m.group(1)) - 1
    return None


def _cited_range(anchor: str) -> tuple[int, int] | None:
    if not anchor or "~" in anchor or "ca" in anchor.lower():
        return None                          # an approximate anchor is not checked
    nums = [int(x) for x in re.findall(r"\d+", anchor)]
    return (min(nums), max(nums)) if nums else None


# ── language (only to tell a translation from a miss) ───────────────────────

STOP = {
    "en": {"the", "and", "of", "to", "is", "in", "that", "which", "not", "with", "as", "be"},
    "de": {"der", "die", "das", "und", "ist", "nicht", "mit", "von", "zu", "den", "sich", "ein"},
    "fr": {"le", "la", "les", "et", "des", "est", "une", "dans", "que", "pas", "du", "qui"},
}


def language(toks: list[str]) -> str | None:
    scores = {lang: sum(t in sw for t in toks) for lang, sw in STOP.items()}
    lang, score = max(scores.items(), key=lambda x: x[1])
    return lang if score >= 2 else None


# ── checking ─────────────────────────────────────────────────────────────────

def _cited_page_has_no_text(q: dict, doc: "Doc", offset: int | None) -> bool:
    """The anchor points at a page with no text layer — a scanned figure, a reporting
    summary printed as an image. Without an offset the anchor is read as a physical
    page, which is what such pages usually carry."""
    cited = _cited_range(q["anchor"]) if q["anchor_kind"] == "p" else None
    if not cited:
        return False
    off = offset or 0
    phys = [n - off for n in range(cited[0], cited[1] + 1)]
    if not all(1 <= k <= len(doc.pages) for k in phys):
        return False
    return all(len(doc.pages[k - 1].strip()) < 20 for k in phys)


def check_quote(q: dict, doc: Doc, offset: int | None, doc_lang: str | None) -> dict:
    frags = fragments(q["text"])
    r = {**q, "verdict": None, "found_pages": None, "pdf_text": None,
         "diffs": []}
    if sum(len(f) for f in frags) < MIN_WORDS:
        r["verdict"] = "skipped"
        return r
    if q.get("translation"):
        r["verdict"] = "translation"
        return r

    cited = _cited_range(q["anchor"]) if q["anchor_kind"] == "p" else None
    prefer = None
    if cited and offset is not None:
        prefer = set(range(cited[0] - offset - 1, cited[1] - offset + 2))
    verdicts, spans = [], []
    for f in frags:
        s = "".join(f)
        at = doc.find_exact(s, prefer)
        if at is not None:
            verdicts.append("ok")
            spans.append((at, at + len(s)))
            continue
        parts = doc.pieces(s, min_piece=10, max_pieces=max(4, len(s) // 25), reach=1500)
        if parts:
            gaps = [(a1, b0) for (_, a1), (b0, _) in zip(parts, parts[1:])]
            silent = [(a, b) for a, b in gaps if not doc.crosses_page(a, b)
                      and not doc.line_interleave(a, b)
                      and not _noise_insert(doc.stream[a:b])]
            if not silent:
                verdicts.append("ok")        # only a page break in between
                spans.append((parts[0][0], parts[-1][1]))
                continue
            pieces_ok = all(b - a >= 25 for a, b in parts)
            gap_words = {w for a, b in silent for w in doc.words(a, b)}
            if gap_words & NEGATIONS or any(doc.stream[a:b] in NEGATIONS for a, b in silent):
                pass                             # fall through: an alteration, not a cut
            elif len(silent) == 1 and pieces_ok and silent[0][1] - silent[0][0] <= min(400, len(s)):
                verdicts.append("gap")
                spans.append((parts[0][0], parts[-1][1]))
                r["diffs"] += [{"quote": "", "pdf": " ".join(doc.words(a, b)), "noise": False}
                               for a, b in silent]
                continue
        nb = doc.near(s)
        if nb["grams"] >= 0.9 and nb["grams"] - nb["seq"] >= 0.05:
            verdicts.append("layout")        # all there, reading order scrambled
            spans.append((nb["a"], nb["b"]))
        elif nb["seq"] >= NEAR and nb["b"] - nb["a"] <= 1.3 * len(s) + 20:
            # (A passage much longer than the quote is the quote's common words
            # picked up across a column — not the quote, however high the coverage.)
            diffs = differences(f, doc, nb["a"], nb["b"])
            real = [d for d in diffs if not d["noise"]]
            # Only PDF text the quote leaves out, its own words all there: a silent
            # omission — a skipped clause without […], or a footnote / caption the
            # PDF puts inside the passage. Lesser than a changed wording; still shown.
            # A dropped negation or a changed number is an alteration even when the
            # quote's own words are all there ("can" + "be sustained" around "not").
            verdicts.append("ok" if not real else
                            "gap" if all(not d["quote"] and not d["meaning"] for d in real)
                            else "altered")
            spans.append((nb["a"], nb["b"]))
            r["diffs"] += real
            if real:
                r["pdf_text"] = " ".join(doc.words(nb["a"], nb["b"]))
        else:
            verdicts.append("not-found")

    for v in ("not-found", "altered", "gap", "layout"):
        if v in verdicts:
            r["verdict"] = v
            break
    else:
        r["verdict"] = "ok"
    if r["verdict"] == "not-found" and _cited_page_has_no_text(q, doc, offset):
        r["verdict"] = "no-text"             # an image page: cannot be checked, not wrong
    if r["verdict"] == "not-found":
        qlang = language(tokens(q["text"]))
        if qlang and doc_lang and qlang != doc_lang:
            r["verdict"] = "translated?"

    if spans and offset is not None:
        phys = sorted({doc.page_of[spans[0][0]], doc.page_of[max(spans[-1][1] - 1, 0)]})
        r["found_pages"] = [p + offset for p in phys]
        cited = _cited_range(q["anchor"]) if q["anchor_kind"] == "p" else None
        if cited:
            lo, hi = r["found_pages"][0], r["found_pages"][-1]
            if hi < cited[0] - 1 or lo > cited[1] + 1:
                r["page_mismatch"] = True
    return r


RANK = {"ok": 0, "skipped": 0, "translation": 0, "gap": 1, "layout": 2, "no-text": 2, "altered": 3, "translated?": 4, "not-found": 4}


def check_page(page: Path, lib_mod, bib_pages: dict) -> dict:
    text = page.read_text(encoding="utf-8")
    fm, _ = _frontmatter_and_body(text)
    km = re.search(r"^bibkey:\s*['\"]?([^'\"\s]+)", fm, re.M)
    key = km.group(1) if km else None
    out = {"page": str(page), "bibkey": key, "status": None, "quotes": []}
    quotes = extract_quotes(text)
    if not quotes:
        out["status"] = "no-quotes"
        return out
    pdf = lib_mod.pdf_for(key, page.parents[2]) if key else None
    if not pdf:
        out["status"] = "no-pdf"
        return out
    pages = extract_pages(pdf)
    if not any(p.strip() for p in pages):
        out["status"] = "no-text"            # a scan without a text layer: OCR it first
        return out
    doc = Doc(pages)
    offset = printed_offset(pages, bib_pages.get(key, ""))
    out["status"] = "checked"
    out["page_check"] = offset is not None
    lang = language(doc.tok[:3000])
    raw_doc = plain_doc = None
    out["quotes"] = []
    for q in quotes:
        r = check_quote(q, doc, offset, lang)
        if r["verdict"] not in ("ok", "skipped", "translation"):
            # Second reading order, then the text with running heads kept: a quote of
            # a running head ("Nature | Vol 623 | …") is stripped away by the first two.
            if raw_doc is None:
                raw_doc = Doc(extract_pages(pdf, raw=True))
                plain_doc = Doc(pages, strip_furniture=False)
            for other in (raw_doc, plain_doc):
                r2 = check_quote(q, other, offset, lang)
                if RANK[r2["verdict"]] < RANK[r["verdict"]]:
                    r = r2
        out["quotes"].append(r)
    # A text layer that runs words together (old JSTOR scans: "andCultural") makes
    # every comparison on it shaky. Say so once, at the source, instead of letting
    # its quotes read as altered.
    long_words = sum(len(t) > 18 for t in doc.tok)
    out["degraded"] = bool(doc.tok) and long_words / len(doc.tok) > 0.01
    return out


def _bib_pages(lib_mod, root: Path) -> dict:
    bib = lib_mod.master_bib(root, required=False)
    if not bib or not bib.is_file():
        return {}
    text = bib.read_text(encoding="utf-8", errors="replace")
    out = {}
    for m in re.finditer(r"@\w+\s*\{\s*([^,\s]+)\s*,(.*?)\n\}", text, re.S):
        p = re.search(r"\bpages\s*=\s*[{\"]([^}\"]*)", m.group(2))
        if p:
            out[m.group(1)] = p.group(1)
    return out


# ── reporting ────────────────────────────────────────────────────────────────

PROBLEMS = {"altered", "gap", "not-found", "translated?"}


def _short(s: str, n: int = 90) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def report(results: list[dict], problems_only: bool) -> str:
    out, tally = [], Counter()
    for r in results:
        qs = r["quotes"]
        for q in qs:
            tally[q["verdict"]] += 1
            tally["page"] += bool(q.get("page_mismatch"))
        if r["status"] != "checked":
            tally[r["status"]] += 1
            if not problems_only and r["status"] in {"no-pdf", "no-text"}:
                out.append(f"· {r['bibkey']}: {r['status']}")
            continue
        bad = [q for q in qs if q["verdict"] in PROBLEMS or q.get("page_mismatch")
               or (q["verdict"] in ("layout", "no-text") and not problems_only)]
        if problems_only and not bad:
            continue
        ok = sum(q["verdict"] == "ok" for q in qs)
        note = "" if r["page_check"] else "  (printed pages not legible — no page check)"
        if r.get("degraded"):
            note += "  ⚠ PDF text layer runs words together — verdicts unreliable, check by eye"
        out.append(f"\n{r['bibkey']} — {ok}/{len(qs)} ok{note}")
        for q in bad:
            tag = q["verdict"]
            if q.get("page_mismatch"):
                tag += f"; cited p. {q['anchor']}, stands on p. {'–'.join(map(str, q['found_pages']))}"
            out.append(f"  ✗ line {q['line']} [{tag}] «{_short(q['text'])}»")
            if q["verdict"] in ("altered", "gap"):
                for d in q["diffs"][:4]:
                    out.append(f"      quote: {_short(d['quote'], 45) or '—':<45}  PDF: {_short(d['pdf'], 45) or '—'}")
                if len(q["diffs"]) > 4:
                    out.append(f"      … {len(q['diffs']) - 4} more")
    head = (f"Quotes: {tally['ok']} ok · {tally['altered']} altered · {tally['gap']} silent gap · "
            f"{tally['not-found']} not found · {tally['translated?']} translated? · "
            f"{tally['page']} on another page · {tally['layout']} unverifiable (PDF reading order) · "
            f"{tally['no-text']} unverifiable (cited page has no text) · "
            f"{tally['translation']} marked as translation · {tally['skipped']} too short to check")
    tail = f"Source pages without PDF: {tally['no-pdf']} · scans without text: {tally['no-text']}"
    return "\n".join([head, tail] + out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[1])
    ap.add_argument("--root", default=".", help="project root (default: cwd)")
    ap.add_argument("--key", help="check only the source page with this bibkey")
    ap.add_argument("--problems-only", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--strict", action="store_true",
                    help="exit 1 if any quote is altered, not found or a likely translation")
    a = ap.parse_args()

    root = Path(a.root).resolve()
    lib = _load("library", HERE / "library.py")
    bib_pages = _bib_pages(lib, root)
    pages = sorted((root / "knowledge" / "sources").glob("*.md"))
    results = []
    for p in pages:
        if a.key:
            fm, _ = _frontmatter_and_body(p.read_text(encoding="utf-8"))
            if not re.search(rf"^bibkey:\s*['\"]?{re.escape(a.key)}['\"]?\s*$", fm, re.M):
                continue
        results.append(check_page(p, lib, bib_pages))

    if a.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        print(report(results, a.problems_only))
    bad = any(q["verdict"] in PROBLEMS for r in results for q in r["quotes"])
    return 1 if (a.strict and bad) else 0


if __name__ == "__main__":
    sys.exit(main())
