"""Tests for scripts/check-quotes.py — do the verbatim quotes on a source page stand in its PDF?

The PDF is replaced by page strings (the script's only shell-out is extract_pages), so
these tests drive extraction and matching directly. Two failure directions matter:

  * a false "ok" lets a smoothed or invented quote through into a manuscript — the
    reason the script exists (dropped negations, changed numbers, silent cuts);
  * a false alarm on a correct quote teaches people to ignore the worklist. Every
    "not an alteration" case below is a PDF artefact met on the live corpus:
    hyphenation, ligatures, JSTOR text layers that run words together, a quote over
    a page break with the footer in between, two-column interleaving, footnote markers.

Stdlib unittest. Run: python -m unittest discover -s tests
"""
import importlib.util
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "templates" / "research-project-template" / "scripts" / "check-quotes.py"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cq = _load("check_quotes", SCRIPT)

FILLER = ("The survey covered the northern ridge in two seasons and recorded "
          "every sherd scatter above a minimal density threshold.\n")


def _pages(*bodies, first_printed=151, head="Tel Aviv 30 (2003)"):
    """Typeset pages: running head + printed page number, then the body."""
    return [f"{head}\n{first_printed + i}\n{FILLER}{b}\n{FILLER}"
            for i, b in enumerate(bodies)]


def _check(quote, pages, anchor=None, lang="en"):
    doc = cq.Doc(pages)
    q = {"line": 1, "text": quote, "anchor_kind": "p" if anchor else None,
         "anchor": anchor, "origin": "blockquote"}
    return cq.check_quote(q, doc, cq.printed_offset(pages), lang)


CLAIM = ("The conventional dating of Megiddo VA-IVB to the tenth century "
         "cannot be sustained on the ceramic evidence alone.")


class ExtractQuotes(unittest.TestCase):
    def test_blockquote_with_anchor_quoted_inside(self):
        # The `"` inside (§ "Work Load 3") is not the end of the quote.
        page = '# T\n\n## Kernthesen\n\n> "This phenomenon should be investigated." (§ "Work Load 3")\n'
        [q] = cq.extract_quotes(page)
        self.assertEqual(q["text"], "This phenomenon should be investigated.")
        self.assertEqual(q["anchor_kind"], "§")

    def test_several_quotes_on_one_line(self):
        page = '> "Vom neubabylonischen zum persischen Reich" · "Die Auswirkungen des Verlustes" (headings)\n'
        self.assertEqual([q["text"] for q in cq.extract_quotes(page)],
                         ["Vom neubabylonischen zum persischen Reich", "Die Auswirkungen des Verlustes"])

    def test_focus_heading_is_not_a_quote(self):
        page = "## Focus: «Archaeology and settlement history of the region» — 2026-06-07\n"
        self.assertEqual(cq.extract_quotes(page), [])

    def test_connections_section_is_skipped(self):
        page = ("## Kernthesen\n\nShe writes «a sentence of this very source here» (p. 3).\n\n"
                "## Connections\n\nOther: «a sentence from some other work entirely» (p. 9).\n")
        self.assertEqual([q["text"] for q in cq.extract_quotes(page)],
                         ["a sentence of this very source here"])

    def test_because_in_frontmatter_and_page_anchor(self):
        page = ('---\ntitle: "S"\nrelations:\n  - target: x\n'
                '    because: "Rejects it: «cannot be sustained on the ceramic evidence» (p. 156)."\n---\n# S\n')
        [q] = cq.extract_quotes(page)
        self.assertEqual((q["origin"], q["anchor_kind"], q["anchor"]), ("because", "p", "156"))


class NotAnAlteration(unittest.TestCase):
    def test_exact(self):
        self.assertEqual(_check(CLAIM, _pages(CLAIM))["verdict"], "ok")

    def test_hyphenation_ligature_and_typography(self):
        pdf = ("The conven-\ntional dating of Megiddo VA–IVB to the tenth century cannot be "
               "sus-\ntained on the ceramic evidence alone.")
        self.assertEqual(_check(CLAIM, _pages(pdf))["verdict"], "ok")
        self.assertEqual(_check("a signiﬁcant ﬂow of ﬁnds from the oﬃce", _pages(
            "there was a significant flow of finds from the office"))["verdict"], "ok")

    def test_words_run_together_in_the_text_layer(self):
        pdf = "Theconventionaldating ofMegiddo VA-IVB tothe tenthcentury cannotbe sustained ontheceramic evidencealone."
        self.assertEqual(_check(CLAIM, _pages(pdf))["verdict"], "ok")

    def test_quote_over_a_page_break(self):
        a = "The conventional dating of Megiddo VA-IVB to the tenth"
        b = "century cannot be sustained on the ceramic evidence alone."
        pages = [f"Tel Aviv 30 (2003)\n151\n{FILLER}{a}", f"Tel Aviv 30 (2003)\n152\n{b}\n{FILLER}"]
        self.assertEqual(_check(CLAIM, pages)["verdict"], "ok")

    def test_footnote_marker_inside(self):
        pdf = CLAIM.replace("century", "century12")
        self.assertEqual(_check(CLAIM, _pages(pdf))["verdict"], "ok")

    def test_two_columns_read_across(self):
        left = ["The conventional dating of Megiddo", "VA-IVB to the tenth century cannot",
                "be sustained on the ceramic evidence alone."]
        right = ["Other column talks of grain silos", "and of storage capacity per house", "in the late Iron Age."]
        pdf = "\n".join(x for pair in zip(left, right) for x in pair)
        self.assertEqual(_check(CLAIM, _pages(pdf))["verdict"], "ok")

    def test_ellipsis_joins_two_passages(self):
        q = "The conventional dating of Megiddo VA-IVB … cannot be sustained on the ceramic evidence"
        self.assertEqual(_check(q, _pages(CLAIM))["verdict"], "ok")


class Alteration(unittest.TestCase):
    def test_dropped_negation(self):
        q = CLAIM.replace("cannot", "can")
        self.assertEqual(_check(q, _pages(CLAIM))["verdict"], "altered")

    def test_changed_number(self):
        pdf = "It must be acknowledged that the evidence attests to only one Sanballat during the fourth century."
        q = pdf.replace("fourth", "sixth")
        r = _check(q, _pages(pdf))
        self.assertEqual(r["verdict"], "altered")
        self.assertIn(("sixth", "fourth"), [(d["quote"], d["pdf"]) for d in r["diffs"]])

    def test_silent_cut(self):
        pdf = ("InterConnect's unique selling point: it does not adapt existing AI tools to "
               "humanistic data, it co-develops them with the research questions.")
        q = ("InterConnect does not adapt existing AI tools to humanistic data, "
             "it co-develops them with the research questions.")
        self.assertEqual(_check(q, _pages(pdf))["verdict"], "gap")

    def test_not_in_the_source(self):
        q = "Settlement density in the highlands doubled within a single generation of farmers."
        self.assertEqual(_check(q, _pages(CLAIM))["verdict"], "not-found")

    def test_marked_translation_is_not_checked(self):
        page = '> "Die konventionelle Datierung von Megiddo ist nicht zu halten." (p. 156, transl.)\n'
        [q] = cq.extract_quotes(page)
        self.assertTrue(q["translation"])
        r = cq.check_quote(q, cq.Doc(_pages(CLAIM)), None, "en")
        self.assertEqual(r["verdict"], "translation")
        self.assertTrue(cq.extract_quotes("Er sagt «das ist auf der Keramik allein nicht zu halten» (S. 3, Übers.).")[0]["translation"])

    def test_translation_presented_as_quote(self):
        q = "Die konventionelle Datierung von Megiddo ist auf der Keramik allein nicht zu halten."
        self.assertEqual(_check(q, _pages(CLAIM))["verdict"], "translated?")


class Pages(unittest.TestCase):
    def test_printed_page_from_page_numbers(self):
        pages = _pages("x", "y", "z", "w", first_printed=135)
        self.assertEqual(cq.printed_offset(pages), 134)

    def test_offset_from_bib_when_no_numbers(self):
        pages = ["a", "b", "c"]
        self.assertEqual(cq.printed_offset(pages, "463--465"), 462)
        self.assertIsNone(cq.printed_offset(pages, "463--470"))

    def test_physical_page_cited_instead_of_printed(self):
        pages = _pages("x", CLAIM, "z", first_printed=135)
        r = _check(CLAIM, pages, anchor="2")
        self.assertEqual(r["verdict"], "ok")
        self.assertTrue(r.get("page_mismatch"))
        self.assertEqual(r["found_pages"], [136])

    def test_right_page_and_approximate_anchor(self):
        pages = _pages("x", CLAIM, "z", first_printed=135)
        self.assertFalse(_check(CLAIM, pages, anchor="136").get("page_mismatch"))
        self.assertFalse(_check(CLAIM, pages, anchor="~2").get("page_mismatch"))


class FalseAlarms(unittest.TestCase):
    """Four classes met when fixing the first live project after 0.50.0."""

    def test_translation_marked_before_or_after_the_quote(self):
        for page in ('Er antwortet (Übersetzung: «Ich halte hier inne, deine Frage sucht kein Wissen.»)\n',
                     '(Übers.: DeepSeek: «Die DOI ist für mich ein heiliger Code der Pause.»)\n',
                     'dt. wörtlich «Der Schatten, der dem Licht folgt und bleibt» — Übersetzung des Bearbeiters\n',
                     'im Text «The Shadow That Walks» und «Der Schatten, der dem Licht folgt und bleibt» — Übersetzung des Bearbeiters\n'):
            self.assertTrue(cq.extract_quotes(page)[-1]["translation"], page)
        self.assertFalse(cq.extract_quotes("Sie schreibt «cannot be sustained on the ceramic evidence» (S. 3).")[0]["translation"])

    def test_quoted_running_head_is_found(self):
        head = "Nature | Vol 623 | 16 November 2023 | 493–498"
        pages = [f"{head}\n{493 + i}\n{FILLER}" for i in range(4)]
        doc = cq.Doc(pages)
        q = {"line": 1, "text": head, "anchor_kind": None, "anchor": None, "origin": "inline"}
        self.assertEqual(cq.check_quote(q, doc, None, "en")["verdict"], "not-found")   # stripped
        plain = cq.Doc(pages, strip_furniture=False)
        self.assertEqual(cq.check_quote(q, plain, None, "en")["verdict"], "ok")

    def test_repeated_sentence_is_found_on_the_cited_page(self):
        s = "Responsibility is shared in process but clearly assigned in outcome."
        pages = _pages(s, "x", "y", s, first_printed=1)
        r = _check(s, pages, anchor="4")
        self.assertEqual(r["found_pages"], [4])
        self.assertFalse(r.get("page_mismatch"))

    def test_cited_page_without_text_is_unverifiable(self):
        pages = _pages(CLAIM, "x", first_printed=1) + [" \n"]
        q = "Not applicable, we are not making a comparison between two groups."
        self.assertEqual(_check(q, pages, anchor="3")["verdict"], "no-text")
        self.assertEqual(_check(q, pages, anchor="2")["verdict"], "not-found")


class Short(unittest.TestCase):
    def test_terms_are_not_checked(self):
        self.assertEqual(_check("onomastics", _pages(CLAIM))["verdict"], "skipped")


if __name__ == "__main__":
    unittest.main()
