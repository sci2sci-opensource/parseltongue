"""TDD regression tests for Batch B (Medium + Low sweep):
M-13, M-14, M-15, M-28, M-29, M-30 (remainder), M-31 (chain.py), L-5.
"""

import shutil
import tempfile
import unittest
from pathlib import Path

from parseltongue.core import System, load_pltg, load_source
from parseltongue.core.atoms import CorpusSource, Evidence, QueryClaim, Symbol
from parseltongue.core.integrity.chain import build_chain, check_chain
from parseltongue.core.loader.lazy_loader import LazyLoader
from parseltongue.core.loader.loader import Loader
from parseltongue.core.quote_verifier.config import QuoteVerifierConfig
from parseltongue.core.quote_verifier.evidence_verifiers import DocumentCorpusVerifier
from parseltongue.core.quote_verifier.index import DocumentIndex
from parseltongue.core.quote_verifier.normalizer import normalize_with_mapping
from parseltongue.core.search_engine.document import SearchDocument
from parseltongue.core.search_engine.meta import MetaIndex
from parseltongue.core.search_engine.synonyms import ExpansionScope, SynonymIndex


class TestBatchB(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pg_stab_b_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_m13_lazy_loader_hot_patch_reregisters_docs_and_keeps_aliases(self):
        """M-13: LazyLoader.hot_patch re-registers changed doc-only files and preserves aliases."""
        doc = Path(self.tmpdir) / "note.txt"
        doc.write_text("version one\n")
        pltg = Path(self.tmpdir) / "main.pltg"
        pltg.write_text(
            '(load-document "note.txt" "note.txt")\n'
            '(fact f 1 :evidence (evidence "note.txt" :quotes ("version one")))\n'
        )
        loader = LazyLoader()
        loader.load_main(str(pltg))
        node_index = {"f": {"source_file": str(pltg)}}

        # Edit ONLY the document file (no .pltg changed)
        doc.write_text("version two\n")
        loader.hot_patch({str(doc)}, node_index)
        self.assertEqual(loader.last_result.system.documents["note.txt"], "version two\n")

    def test_m14_lazy_loader_allows_duplicate_definitions_when_overridable(self):
        """M-14: LazyLoader with overridable=True must execute second definition of same name."""
        pltg = Path(self.tmpdir) / "dup.pltg"
        pltg.write_text('(fact x 1 :origin "o")\n(fact x 2 :origin "o")\n')
        loader = LazyLoader()
        s = loader.load_main(str(pltg), overridable=True)
        self.assertEqual(s.facts["x"].wff, 2)

    def test_m15_nested_tuple_patching_inside_run_on_entry(self):
        """M-15: Nested tuples (e.g. inside run-on-entry / quotes) are patchable by _patch_in_parent."""
        from parseltongue.core.ast import _to_nav, attach_parents

        nested = (Symbol("run-on-entry"), (Symbol("quote"), (Symbol("fact"), Symbol("a"), 1)))
        nav = _to_nav(nested)
        attach_parents(nav)
        # Every nested sequence must be a mutable NavList with parent attached
        self.assertIsInstance(nav[1], list)
        self.assertIsInstance(nav[1][1], list)
        self.assertIs(nav[1][1].parent, nav[1])

    def test_l5_patch_expr_entity_aliases_and_load_documents_dir_wildcards(self):
        """L-5: LoaderEngine.patch_expr uses entity_aliases; load-documents supports src/*/*.py."""
        sub1 = Path(self.tmpdir) / "src" / "pkg1"
        sub2 = Path(self.tmpdir) / "src" / "pkg2"
        sub1.mkdir(parents=True)
        sub2.mkdir(parents=True)
        (sub1 / "a.py").write_text("A = 1\n")
        (sub2 / "b.py").write_text("B = 2\n")

        pltg = Path(self.tmpdir) / "main.pltg"
        pltg.write_text('(load-documents "code" "src/*/*.py")\n')
        s = load_pltg(str(pltg))
        self.assertIn("code/pkg1/a.py", s.documents)
        self.assertIn("code/pkg2/b.py", s.documents)

        # LoaderEngine.patch_expr includes entity_aliases
        from parseltongue.core.loader.loader_engine import LoaderEngine

        eng = LoaderEngine(inner=s.engine)
        eng.entity_aliases["Sev"] = "mod.Sev"
        expr = [Symbol("f"), Symbol("Sev")]
        eng.patch_expr(expr)
        self.assertEqual(expr[1], Symbol("mod.Sev"))

    def test_m28_stopword_normalizer_monotonic_map_and_all_stopwords_dangerous_penalty(self):
        """M-28: _normalize_stopwords keeps position_map monotonic and records dangerous penalty in all_stopwords."""
        cfg = QuoteVerifierConfig(remove_stopwords=True)
        # Multiple words separated by spaces/stopwords -> position_map must be non-decreasing
        _, pmap, _ = normalize_with_mapping("alpha the beta and gamma", cfg)
        self.assertEqual(pmap, sorted(pmap), f"Non-monotonic position_map: {pmap}")

        # All stopwords including a dangerous stopword ("not") must record dangerous_stopword_removal
        cfg2 = QuoteVerifierConfig(
            remove_stopwords=True,
            custom_stopwords=cfg.default_stopwords | {"not"},
            dangerous_stopwords={"not"},
        )
        _, _, trans = normalize_with_mapping("the not", cfg2)
        types = [t.type for t in trans]
        self.assertIn("dangerous_stopword_removal", types)

    def test_m29_index_search_collapsed_from_record_deleted_and_multi_claim_corpus_verifier(self):
        """M-29: search() returns COLLAPSED hits; from_record() skips deleted docs; DocumentCorpusVerifier checks all claims."""
        # 1. search() must return COLLAPSED matches
        idx = DocumentIndex()
        idx.add("pdf.txt", "rev enue was 100")
        hits = idx.search("revenue was 100")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["document"], "pdf.txt")

        # 2. from_record() must NOT inject phantom empty docs for deleted files
        idx.add("deleted.txt", "gone soon")
        meta, blobs = idx.to_record()
        restored = DocumentIndex.from_record(meta, blobs, {"pdf.txt": "rev enue was 100"})
        self.assertIn("pdf.txt", restored.documents)
        self.assertNotIn("deleted.txt", restored.documents)

        # 3. DocumentCorpusVerifier must verify ALL claims (claims[1:] cannot be ignored)
        cidx = DocumentIndex()
        cidx.add("src/a.py", "import hashlib\nuse_md5()\n")
        ver = DocumentCorpusVerifier(cidx)
        ev = Evidence(
            source=CorpusSource(pattern="src/*.py"),
            claims=(
                QueryClaim(query='(re "sha1")', polarity="absent"),  # passes
                QueryClaim(query='(re "use_md5")', polarity="absent"),  # FAILS!
            ),
            type="corpus_query",
        )
        checked = ver.verify(ev)
        self.assertFalse(checked.verified, "Second failing claim in evidence.claims was ignored!")
        self.assertEqual(len(checked.verification), 2)

    def test_m30_search_document_line_starts_meta_dedup_and_synonym_scope(self):
        """M-30: SearchDocument aligns lines on \\r/\\x0c; MetaIndex deduplicates; SynonymIndex UNIVERSAL excludes META."""
        # 1. SearchDocument line alignment with \x0c (form feed)
        idx = DocumentIndex()
        doc = idx.add("ff.txt", "alpha\x0cbeta\ngamma")
        sdoc = SearchDocument(doc)
        self.assertEqual(len(sdoc._line_starts), len(sdoc.lines))
        self.assertEqual(sdoc.lines, ["alpha", "beta", "gamma"])

        # 2. MetaIndex.collect deduplicates word mark (doesn't square boost)
        mi = MetaIndex()
        mi.add_word("alpha", "tag", "important", weight=2.0)
        marks = mi.collect(word="alpha")
        self.assertEqual(len(marks), 1)
        self.assertAlmostEqual(mi.boost(word="alpha"), 2.0)

        # 3. SynonymIndex expand(scope=UNIVERSAL) must NOT include META-only entries
        si = SynonymIndex()
        si.add_group(["def", "function"], scope=ExpansionScope.META)
        univ_terms = [e.term for e in si.expand("def", scope=ExpansionScope.UNIVERSAL)]
        self.assertNotIn("function", univ_terms)

    def test_m31_chain_detects_deleted_trailing_blocks_and_is_clean_checks_flags(self):
        """M-31: check_chain detects deleted trailing blocks; IntegrityResult.is_clean checks misordered/duplicates."""
        blocks = ["(fact a 1)", "(fact b 2)"]
        hashes = build_chain(blocks)
        stored = {0: (hashes[0], blocks[0]), 1: (hashes[1], blocks[1])}
        # Now source dropped block 1 (only block 0 remains)
        res = check_chain([blocks[0]], stored)
        self.assertFalse(res.is_clean, "Deleted trailing block in stored companion was ignored!")

        # Clean chain with misordered or duplicates flag must not report is_clean=True
        res2 = check_chain(blocks, stored)
        self.assertTrue(res2.is_clean)
        res2.misordered = True
        self.assertFalse(res2.is_clean)
        res2.misordered = False
        res2.duplicates = [0]
        self.assertFalse(res2.is_clean)


if __name__ == "__main__":
    unittest.main()
