"""Regression tests for Batch 5 stabilisation: Quote Verifier, Coverage,
Search Engine, File Selection, Integrity Merkle Trees, and Std Library.
"""

import shutil
import tempfile
import unittest
from pathlib import Path

from parseltongue.core import System, load_pltg, load_source
from parseltongue.core.atoms import Symbol
from parseltongue.core.coverage import QuoteRangeCoverageProvider
from parseltongue.core.integrity.merkle import (
    build_merkle,
    collect_leaves,
    merkle_combine,
    merkle_leaf,
    proof_path,
    verify_proof,
)
from parseltongue.core.quote_verifier.config import QuoteVerifierConfig
from parseltongue.core.quote_verifier.index import DocumentIndex
from parseltongue.core.quote_verifier.normalizer import normalize_with_mapping
from parseltongue.core.quote_verifier.verifier import QuoteVerifier
from parseltongue.core.search_engine.engine import QueryEngine
from parseltongue.core.search_engine.select import DEFAULT_IGNORE, is_ignored


class TestQuoteVerifierAndCoverage(unittest.TestCase):
    """H-26, H-27."""

    def test_empty_quotes_list_is_not_verified(self):
        """H-26a: (evidence 'doc' :quotes ()) must NOT mark evidence as verified=True."""
        s = System()
        s.register_document("doc", "Revenue was $100M in Q3.")
        load_source(s, '(fact rev 100 :evidence (evidence "doc" :quotes ()))')
        ev = s.facts["rev"].origin
        self.assertFalse(ev.verified, "Empty :quotes () must not verify as True")

    def test_word_boundary_prevents_prefix_false_positives(self):
        """H-26b: 'revenue was 10' must NOT match 'revenue was 1000', and collapsed must respect word boundaries."""
        v = QuoteVerifier()
        r1 = v.verify_quote("revenue was 1000", "revenue was 10")
        self.assertFalse(r1["verified"], "Exact match must enforce trailing word boundary")

        r2 = v.verify_quote("revenue was 1000", "rev enue was 10")
        self.assertFalse(r2["verified"], "Collapsed match must enforce word boundaries")

        r3 = v.verify_quote("concatenate values", "cat")
        self.assertFalse(r3["verified"], "Collapsed match must not match mid-word substring")

        # Valid collapsed match (PDF spurious interior space) must still work
        r4 = v.verify_quote("rev enue was 10", "revenue was 10")
        self.assertTrue(r4["verified"])

    def test_unicode_case_expansion_does_not_crash_normalizer(self):
        """H-27a: Uppercase chars whose .lower() expands length (e.g. 'İ') must not IndexError."""
        text = "İstanbul revenue was 100 in Q3."
        norm, pos_map, _ = normalize_with_mapping(text, QuoteVerifierConfig())
        self.assertEqual(len(norm), len(pos_map))
        v = QuoteVerifier()
        r = v.verify_quote(text, "revenue was 100")
        self.assertTrue(r["verified"])

    def test_refresh_document_and_coverage_use_consistent_original_coordinates(self):
        """H-27b: refresh_document keeps original-text offsets; coverage denominator matches original coords."""
        text = "The   quick,   brown   fox   jumped   over   the   lazy   dog."
        s = System()
        s.register_document("doc", text)
        load_source(s, '(fact f true :evidence (evidence "doc" :quotes ("quick, brown")))')

        # Coverage must use original-text denominator so fraction stays proportional (not inflated)
        covs = {c.document: c for c in QuoteRangeCoverageProvider().measure(s.engine)}
        self.assertEqual(covs["doc"].total_chars, len(text))
        self.assertLess(covs["doc"].fraction, 0.5)

        # Refresh document with a prepended header; quote range must relocate in ORIGINAL coords
        new_text = "HEADER:   " + text
        lost = s.engine._verifier.index.refresh_document("doc", new_text)
        self.assertEqual(lost, 0)
        traces = s.engine._verifier.index.trace("quick brown")
        self.assertTrue(any(t["caller"] == "f" for t in traces), f"Lost trace after refresh: {traces}")


class TestSearchEngineAndSelect(unittest.TestCase):
    """H-28."""

    def test_line_callers_matches_posix_trailing_newline_files(self):
        """H-28a: _build_line_callers must match verifier doc with trailing newline against snap lines."""
        content = "alpha line\nbeta target\ngamma line\n"
        idx = DocumentIndex()
        idx.add("full/path/file.txt", content)
        # Register a verifier doc under a short alias name with identical trailing-newline content
        v = QuoteVerifier()
        v.index.add("short_alias", content)
        v.verify_indexed_quotes("short_alias", ["beta target"], caller="my-fact")

        eng = QueryEngine(idx)
        eng._search_index.set_quote_ranges(v.index._quote_ranges, v.index.documents)
        res = eng.evaluate_posting("beta target")
        self.assertTrue(res)
        entry = next(iter(res.values()))
        self.assertIn("my-fact", [c["name"] for c in entry["callers"]])

    def test_in_scope_isolated_from_out_of_scope_docs_and_accepts_postings(self):
        """H-28b: Out-of-scope docs must not flip (in scope query); (in posting query) must work."""
        idx1 = DocumentIndex()
        idx1.add("a.py", "def foobarbaz():\n    pass\n")
        eng1 = QueryEngine(idx1)
        r1 = eng1.evaluate_posting('(in "a.py" "bar")')

        idx2 = DocumentIndex()
        idx2.add("a.py", "def foobarbaz():\n    pass\n")
        idx2.add("b.py", "bar = 1\n")
        eng2 = QueryEngine(idx2)
        r2 = eng2.evaluate_posting('(in "a.py" "bar")')

        self.assertEqual(len(r1), len(r2), "Out-of-scope doc b.py flipped (in 'a.py' 'bar')!")

        # Passing a posting set as the source to (in ...) must filter by its documents
        idx3 = DocumentIndex()
        idx3.add("alpha.py", "marker_one\ntarget_word\n")
        idx3.add("beta.py", "other_line\ntarget_word\n")
        eng3 = QueryEngine(idx3)
        r3 = eng3.evaluate_posting('(in (re "marker_one") "target_word")')
        docs = {k[0] for k in r3}
        self.assertEqual(docs, {"alpha.py"})

    def test_is_ignored_nested_default_dirs_and_dir_only_patterns(self):
        """H-28c: DEFAULT_IGNORE matches nested node_modules/.git; trailing '/' does not match regular files."""
        self.assertTrue(is_ignored("packages/app/node_modules/pkg/index.js", DEFAULT_IGNORE))
        self.assertTrue(is_ignored("sub/.git/config", DEFAULT_IGNORE))
        self.assertTrue(is_ignored("sub/.hidden/secret.py", DEFAULT_IGNORE))
        # Trailing slash is directory-only: must match files inside build/, NOT a regular file named build
        self.assertTrue(is_ignored("build/out.o", ["build/"]))
        self.assertTrue(is_ignored("a/build/out.o", ["build/"]))
        self.assertFalse(is_ignored("build", ["build/"]))
        self.assertFalse(is_ignored("a/build", ["build/"]))


class TestMerkleIntegrity(unittest.TestCase):
    """H-29."""

    def test_merkle_domain_separation_prevents_second_preimage(self):
        """H-29a: Leaf hash cannot equal interior node hash for concatenated child hashes."""
        l1 = merkle_leaf([Symbol("fact"), Symbol("a"), 1])
        l2 = merkle_leaf([Symbol("fact"), Symbol("b"), 2])
        root = merkle_combine([l1, l2])
        # A forged single leaf whose serialized text is l1.hash + l2.hash
        forged = merkle_leaf(Symbol(l1.hash + l2.hash))
        self.assertNotEqual(forged.hash, root.hash)

        # Inclusion proofs still verify cleanly
        p0 = proof_path(root, 0)
        p1 = proof_path(root, 1)
        self.assertIsNotNone(p0)
        self.assertIsNotNone(p1)
        self.assertTrue(verify_proof(l1.hash, p0, root.hash))
        self.assertTrue(verify_proof(l2.hash, p1, root.hash))

    def test_build_merkle_handles_empty_falsy_nested_and_atom_first_blocks(self):
        """H-29b: build_merkle handles empty/comment blocks, falsy atoms, single nested expr, and atom-first blocks."""
        empty_tree = build_merkle(";; pltg\n; only comments\n")
        false_tree = build_merkle("false")
        zero_tree = build_merkle("0")
        self.assertNotEqual(empty_tree.hash, false_tree.hash)
        self.assertNotEqual(empty_tree.hash, zero_tree.hash)
        self.assertNotEqual(false_tree.hash, zero_tree.hash)

        # Single nested list expression must be 1 leaf, not split into 2
        nested = build_merkle("((a 1) (b 2))")
        self.assertEqual(len(collect_leaves(nested)), 1)

        # Atom followed by list must be 2 leaves, not wrapped into 1
        atom_first = build_merkle('42\n(fact a 1 :origin "x")')
        self.assertEqual(len(collect_leaves(atom_first)), 2)


class TestStdLibFixes(unittest.TestCase):
    """H-30."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pg_stab_std_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_joint_superposed_1_arg_and_3_args(self):
        """H-30a: epistemics.joint-superposed handles 1 arg without IndexError and 3+ args without dropping args."""
        from parseltongue.core.loader.loader import Loader

        core_dir = str(Path(__file__).resolve().parent.parent)
        pltg = Path(self.tmpdir) / "ep.pltg"
        pltg.write_text(
            '(import (quote std.epistemics))\n'
            '(fact a 1 :origin "o")\n'
            '(fact b 2 :origin "o")\n'
            '(fact c 3 :origin "o")\n'
            '(fact d 4 :origin "o")\n'
            '(derive j1 (std.epistemics.joint-superposed a) :using (std.epistemics.joint-superposed a))\n'
            '(derive j2 (std.epistemics.joint-superposed a b) :using (std.epistemics.joint-superposed a b))\n'
            '(derive j3 (std.epistemics.joint-superposed a b c) :using (std.epistemics.joint-superposed a b c))\n'
            '(derive j4 (std.epistemics.joint-superposed a b c d) :using (std.epistemics.joint-superposed a b c d))\n'
            '(derive c3 (std.epistemics.collapse (std.epistemics.joint-superposed a b c) std.epistemics.refuted)\n'
            '    :using (std.epistemics.collapse std.epistemics.joint-superposed std.epistemics.refuted a b c))\n'
        )
        s = Loader(lib_paths=[core_dir]).load_main(str(pltg))
        # j1..j4 must evaluate to (superpose ...) preserving all args
        for name, expected in [("j1", [1]), ("j2", [1, 2]), ("j3", [1, 2, 3]), ("j4", [1, 2, 3, 4])]:
            val = s.evaluate(s.theorems[name].wff)
            self.assertEqual(str(val[0]), "std.epistemics.superpose", f"{name} did not rewrite to superpose: {val}")
            self.assertEqual(val[1:], expected)
        # collapse of 3-arg joint-superposed under refuted -> hallucinated
        self.assertEqual(str(s.evaluate(s.theorems["c3"].wff)), "std.epistemics.hallucinated")

    def test_uq_concat_includes_unquote_axiom(self):
        """H-30b: lists.uq-concat must reference unquote.unquote (the axiom), not bare module name unquote."""
        from parseltongue.core.loader.loader import Loader

        core_dir = Path(__file__).resolve().parent.parent
        # Direct load of std/lists.pltg
        s_direct = load_pltg(str(core_dir / "std" / "lists.pltg"))
        direct_items = [str(x) for x in s_direct.terms["uq-concat"].definition[1]]
        self.assertIn("unquote.unquote", direct_items)
        self.assertNotIn("unquote", direct_items)

        # Imported load via std.lists
        pltg = Path(self.tmpdir) / "ls.pltg"
        pltg.write_text('(import (quote std.lists))\n')
        s = Loader(lib_paths=[str(core_dir)]).load_main(str(pltg))
        items = [str(x) for x in s.terms["std.lists.uq-concat"].definition[1]]
        self.assertTrue(
            any(x.endswith("unquote.unquote") for x in items),
            f"Expected unquote.unquote in uq-concat, got: {items}",
        )
        self.assertNotIn("unquote", items)


if __name__ == "__main__":
    unittest.main()
