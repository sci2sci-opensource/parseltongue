"""Regression tests for Batch 6 stabilisation (high-impact Medium fixes):
M-7, M-10, M-22, M-24, M-26, M-30a, M-31.
"""

import shutil
import tempfile
import unittest
from pathlib import Path

from parseltongue.core import System, load_source
from parseltongue.core.atoms import Symbol
from parseltongue.core.inspect.corpus_evidence import CorpusEvidenceVerifier
from parseltongue.core.inspect.probe_core_to_consequence import _compute_depths
from parseltongue.core.integrity.merkle import build_merkle, collect_leaves, diff_trees, proof_path, verify_proof
from parseltongue.core.notebooks.pgmd import parse_pgmd, strip_frontmatter
from parseltongue.core.quote_verifier.index import DocumentIndex
from parseltongue.core.search_engine.index import DocumentSearchIndex
from parseltongue.core.search_engine.ranking import bm25_score


class TestBatch6MediumFixes(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pg_stab_med_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_m7_retract_cleans_dsl_rules(self):
        """M-7: Retracting an axiom removes its rule from dsl._rules so it does not resurrect."""
        s = System()
        load_source(
            s,
            """
            (defterm f :origin "o")
            (axiom f-str (= (f ?x) (+ ?x 1)) :origin "o")
            """,
        )
        self.assertIn("f", s.engine.dsl._rules)
        s.retract("f-str")
        self.assertEqual(s.engine.dsl._rules.get("f", []), [])
        # Redefining f with a bool rule should infer (-> Bool Bool), not merge with retracted Num rule
        load_source(s, '(axiom f-bool (= (f ?x) (not ?x)) :origin "o")')
        self.assertEqual(len(s.engine.dsl._rules.get("f", [])), 1)

    def test_m10_system_interpret_single_eval_and_falsy_atoms(self):
        """M-10: System.interpret() does not double-evaluate last expr and preserves falsy atoms (0, false, '')."""
        calls = []
        s = System(effects={"bump": lambda _sys: (calls.append(1), len(calls))[1]})
        _, val = s.interpret("(bump)")
        self.assertEqual(len(calls), 1, "interpret() evaluated the last expression twice!")
        self.assertEqual(val, 1)

        _, zero = s.interpret("0")
        self.assertEqual(zero, 0)
        _, false_val = s.interpret("false")
        self.assertIs(false_val, False)
        _, empty_str = s.interpret('""')
        self.assertEqual(empty_str, "")

    def test_m22_compute_depths_terminates_on_cycle(self):
        """M-22: _compute_depths must terminate instead of infinite-looping on cyclic graphs."""
        graph = {
            "a": {"inputs": ["b"], "kind": "defterm"},
            "b": {"inputs": ["a"], "kind": "defterm"},
        }
        depths = _compute_depths(graph)
        self.assertIn("a", depths)
        self.assertIn("b", depths)

    def test_m24_corpus_verifier_handles_traversal_and_quotes_in_scope(self):
        """M-24: _closure_gaps must not raise ValueError on '..' scope; _postings escapes quotes in scope."""
        root = Path(self.tmpdir) / "proj"
        root.mkdir()
        (root / "a.py").write_text("x = 1\n")

        class _DummySearch:
            def __init__(self):
                self.seen = []

            def evaluate(self, expr):
                self.seen.append(expr)
                return None

        dummy = _DummySearch()
        verifier = CorpusEvidenceVerifier(dummy, root)
        # Path traversal scope must not crash with ValueError
        gaps = verifier._closure_gaps("..", (), set())
        self.assertEqual(gaps, [])

        # Scope with quote must be escaped inside (in "..." ...)
        verifier._postings('(re "x")', 'a"b', ())
        self.assertTrue(dummy.seen)
        self.assertIn(r'a\"b', dummy.seen[0])

    def test_m26_pgmd_fences_and_frontmatter(self):
        """M-26: _FENCE_RE supports punctuated language tags; strip_frontmatter preserves Markdown HRs."""
        md = "# Title\n\n```c++\nint x = 1;\n```\n\n```pg.md\nhello\n```\n"
        blocks = parse_pgmd(md)
        langs = [b.language for b in blocks if b.kind == "code"]
        self.assertEqual(langs, ["c++", "pg.md"])

        hr_doc = "---\n\n# Section One\n\nSome prose.\n\n---\n\nMore prose.\n"
        meta, body = strip_frontmatter(hr_doc)
        self.assertEqual(meta, {})
        self.assertEqual(body, hr_doc)

    def test_m30a_bm25_name_stem_boost_applies_to_content_candidates(self):
        """M-30a: a file whose name is a synonym of the query outranks the same content under another name.

        The name hit is recorded for a candidate the content already matched (ranking.bm25_score).
        The content index answers for the whole synonym group, so the content loop records the same
        hit as well: this guards the boost, it cannot tell the two loops apart."""
        idx = DocumentIndex()
        idx.add("error.py", "def handle():\n    raise exception\n")
        idx.add("other.py", "def handle():\n    raise exception\n")
        sidx = DocumentSearchIndex(idx)
        scores = bm25_score(sidx, ["exception"])
        self.assertGreater(scores.get("error.py", 0.0), scores.get("other.py", 0.0))

    def test_m31_merkle_duplicate_proof_index_and_empty_diff(self):
        """M-31: proof_path uses leaf_index on duplicate leaves; empty MerkleNode diffs as added, not modified."""
        tree = build_merkle('(fact a 1 :origin "x")\n(fact a 1 :origin "x")\n(fact b 2 :origin "x")\n')
        leaves = collect_leaves(tree)
        self.assertEqual(len(leaves), 3)
        p0 = proof_path(tree, 0)
        p1 = proof_path(tree, 1)
        self.assertIsNotNone(p0)
        self.assertIsNotNone(p1)
        # Leaf 0 has sibling on right, leaf 1 has sibling on left!
        self.assertEqual(p0[0].side, "right")
        self.assertEqual(p1[0].side, "left")
        self.assertTrue(verify_proof(leaves[0].hash, p0, tree.hash))
        self.assertTrue(verify_proof(leaves[1].hash, p1, tree.hash))

        empty = build_merkle("")
        one = build_merkle('(fact a 1 :origin "x")')
        self.assertEqual(empty.leaf_count, 0)
        self.assertEqual(collect_leaves(empty), [])
        diffs = diff_trees(empty, one)
        self.assertEqual(len(diffs), 1)
        self.assertEqual(diffs[0][0], "added")


if __name__ == "__main__":
    unittest.main()
