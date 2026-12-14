"""Regression tests for Batch 4 stabilisation: Inspect, Bench, Store,
Visualisation, Perspectives, and Notebooks.
"""

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from parseltongue.core.atoms import Evidence, Symbol, Theorem
from parseltongue.core.inspect.bench import Bench
from parseltongue.core.inspect.notebooks.executor import execute_pgmd
from parseltongue.core.inspect.perspectives.ascii import AsciiPerspective
from parseltongue.core.inspect.perspectives.visualisation.items import _enrich_evidence
from parseltongue.core.inspect.perspectives.visualisation.notebook_renderer import render_notebook
from parseltongue.core.inspect.perspectives.visualisation.renderer import VizRenderer
from parseltongue.core.inspect.perspectives.visualisation.taints import compute_taints
from parseltongue.core.inspect.probe_core_to_consequence import probe_all
from parseltongue.core.inspect.store import SearchStore, Store
from parseltongue.core.inspect.systems.hologram import HologramSystem
from parseltongue.core.inspect.systems.operations_v2 import OpsView
from parseltongue.core.notebooks.companion_integrity import build_chain, check_integrity, format_block
from parseltongue.core.notebooks.pgmd import parse_pgmd
from parseltongue.core import System, load_source


class TestInspectNotebooksAndViz(unittest.TestCase):
    """C-13, C-14, H-22, H-23, H-24, H-25."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pg_stab_inspect_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_execute_pgmd_does_not_purge_cwd_bench_corpus(self):
        """C-13: execute_pgmd must not wipe existing .parseltongue-bench corpus files in cwd."""
        bench_dir = Path(self.tmpdir) / ".parseltongue-bench"
        bench_dir.mkdir(parents=True)
        sentinel = bench_dir / "existing.idx.pgz"
        sentinel.write_bytes(b"precious-corpus-index")

        pgmd = Path(self.tmpdir) / "note.pgmd"
        pgmd.write_text('# Demo\n\n```scheme\n;; pltg\n(fact a 1 :origin "o")\n```\n')

        old_cwd = os.getcwd()
        try:
            os.chdir(self.tmpdir)
            res = execute_pgmd(pgmd)
            self.assertIsNone(res.error)
            self.assertTrue(sentinel.exists(), "execute_pgmd wiped .parseltongue-bench corpus file!")
        finally:
            os.chdir(old_cwd)

    def test_viz_and_notebook_html_escape_script_json_and_template_dollars(self):
        """C-14: JSON inside <script> escapes </script>, and notebook_html is not Template-expanded."""
        html_viz = VizRenderer().render_form(
            [Symbol("dx"), "n", "issue", "fact", "t", "</script><script>alert(1)</script>"]
        )
        self.assertNotIn("</script><script>alert(1)</script>", html_viz)

        html_nb = render_notebook(
            "MyTitle",
            "<p>Cost $$100, $form_type, $title, $data_json</p>",
            [
                {
                    "id": "a",
                    "kind": "fact",
                    "value": "</script><img onerror=1>",
                    "depth": 0,
                    "inputs": [],
                    "evidence": [],
                }
            ],
            {"layers": [], "edges": []},
        )
        self.assertIn("<p>Cost $$100, $form_type, $title, $data_json</p>", html_nb)
        self.assertNotIn("</script><img onerror=1>", html_nb)

    def test_store_remove_preserve_corpus_keeps_history_texts(self):
        """H-22: Store.remove(preserve_corpus=True) preserves History texts, and fallback reads disk."""
        from parseltongue.core.quote_verifier.index import DocumentIndex

        proj = Path(self.tmpdir) / "proj"
        proj.mkdir()
        (proj / "hello.py").write_text("def greet():\n    return 'hi'\n")
        bench_dir = Path(self.tmpdir) / "cache"
        store = Store(bench_dir)
        sstore = SearchStore(store, str(proj))
        idx, count, _ = sstore.index_incremental(DocumentIndex(), str(proj), extensions=[".py"])
        self.assertGreater(count, 0)
        sstore.flush_pending_save()
        self.assertIn("greet", idx.documents["hello.py"].original_text)

        # 1. Invalidate with preserve_corpus=True must NOT wipe History texts
        store.remove(str(proj), preserve_corpus=True)
        texts = store.load_texts(str(proj))
        self.assertIsNotNone(texts)
        self.assertIn("hello.py", texts)
        self.assertIn("greet", texts["hello.py"])

        # 2. If History is absent, fallback load_index must read missing texts from disk
        #    even when _file_stats matches on-disk stat.
        store.history(str(proj)).remove_all()
        sstore2 = SearchStore(store, str(proj))
        loaded = sstore2.load_index()
        self.assertIsNotNone(loaded)
        self.assertIn("greet", loaded.documents["hello.py"].original_text)

    def test_viz_ln_transitive_taint_and_false_theorem_taint(self):
        """H-23: VizRenderer ln view catches 2-hop upstream taint; false theorems are tainted."""
        from parseltongue.core.loader.lazy_loader import lazy_load_pltg

        doc = Path(self.tmpdir) / "doc.txt"
        doc.write_text("mid formula\n")
        pltg = Path(self.tmpdir) / "taint.pltg"
        pltg.write_text(
            '(load-document "doc" "doc.txt")\n'
            '(fact bad-root 10 :evidence (evidence "doc" :quotes ("MISSING QUOTE")))\n'
            '(defterm mid (+ bad-root 1) :evidence (evidence "doc" :quotes ("mid formula")))\n'
            '(derive top (= mid 11) :using (mid))\n'
        )
        res = lazy_load_pltg(str(pltg))
        struct = probe_all(res)
        html = VizRenderer(structure=struct).render_form([Symbol("ln"), "top", "theorem", "true", 2, ["mid"]])
        # Extract TAINT_DATA JSON from rendered HTML
        import json, re

        m = re.search(r"const TAINT_DATA = (\{.*?\});", html)
        self.assertIsNotNone(m)
        taints = json.loads(m.group(1))
        self.assertIn("top", taints["tainted"])
        self.assertIn("bad-root", taints["sources"])

        # False theorem with verified sources must still be tainted in _enrich_evidence
        false_thm = Theorem(
            name="bad-thm",
            wff=[Symbol("="), 1, 2],
            derivation=["a"],
            origin="potential fabrication — does not hold (evaluated to False)",
        )
        item = {"id": "bad-thm", "kind": "theorem", "evidence": []}
        _enrich_evidence(item, false_thm)
        tr = compute_taints([item], [])
        self.assertIn("bad-thm", tr.sources)

    def test_bench_dissect_view_does_not_crash(self):
        """H-24a: Bench.dissect().view() must build valid Layer objects."""
        pltg = Path(self.tmpdir) / "d.pltg"
        pltg.write_text('(fact a 10 :origin "o")\n(fact b 20 :origin "o")\n(diff d1 :replace a :with b)\n')
        bench = Bench(bench_dir=Path(self.tmpdir) / "bcache")
        bench.prepare(str(pltg))
        holo = bench.dissect("d1", str(pltg))
        view_text = holo.view()
        self.assertIsInstance(view_text, str)
        self.assertIn("d1", view_text)

    def test_viz_renderer_sr_with_no_structure_does_not_crash(self):
        """H-24b: VizRenderer(structure=None).render_form(sr) must not raise KeyError: 'id'."""
        html = VizRenderer(structure=None).render_form([Symbol("sr"), "foo.py", 10, 1, "def bar():", []])
        self.assertIn("foo.py", html)

    def test_hologram_ops_morphism_key_is_hashable(self):
        """H-24c: HologramSystem._HnOpsMorphism.key returns a hashable node name."""
        view = OpsView(
            [[Symbol("hn"), [Symbol("ln"), "a", "fact", "1", 0, []], []]],
            HologramSystem._HnOpsMorphism().key,
        )
        self.assertEqual(view.key_set(), {"a"})

    def test_ascii_perspective_skips_perspective_slot_on_fmt_forms(self):
        """H-24d: AsciiPerspective skips form[1] perspective name on ln-fmt and doesn't crash on depth>0."""
        out = AsciiPerspective().render_form([Symbol("ln-fmt"), "ascii", "my-fact", "fact", "42", 1, ["dep1"]])
        rendered = str(out)
        self.assertIn("my-fact", rendered)
        self.assertIn("dep1", rendered)
        self.assertNotIn("│ ascii", rendered)

    def test_companion_integrity_rejects_tampered_headers_and_duplicates(self):
        """H-25: companion_integrity checks stored hash, rejects stray code, and rejects duplicate blocks."""
        pgmd = '```scheme\n;; pltg\n(fact a 1 :origin "x")\n```\n'
        content = next(b.content for b in parse_pgmd(pgmd) if b.kind == "pltg")
        chain = build_chain(pgmd)
        genuine = format_block(0, content, chain[0])
        # The companion as the notebook writes it is clean: what follows tampers with a valid block
        self.assertTrue(check_integrity(pgmd, genuine).is_clean)

        # Genuine content under a tampered stored hash header
        self.assertFalse(check_integrity(pgmd, genuine.replace(chain[0], "f" * 64)).is_clean)

        # The genuine block twice
        self.assertFalse(check_integrity(pgmd, genuine + "\n" + genuine).is_clean)

        # A forged block 0 prepended to the genuine one
        forged = format_block(0, '(fact evil 999 :origin "x")\n', "0" * 64)
        self.assertFalse(check_integrity(pgmd, forged + "\n" + genuine).is_clean)


class TestHotPatchPartialReprobe(unittest.TestCase):
    """An edit to a small module of a larger project takes the partial re-probe
    (fewer than half the nodes affected): the structure it leaves is the one a
    full probe of the same load builds, unaffected layers included."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pg_stab_hotpatch_")
        # Background reloads would replace the hot-patched sample with a fresh load
        self._bg = patch("parseltongue.core.inspect.technician.Technician._background_reload")
        self._bg.start()

    def tearDown(self):
        self._bg.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _project(self, small: str) -> str:
        root = Path(self.tmpdir)
        (root / "small.pltg").write_text(small)
        big = [f'(fact b{i} {i} :origin "o")' for i in range(20)]
        big += [f"(derive bd{i} (> b{i} -1) :using (b{i}))" for i in range(20)]
        (root / "big.pltg").write_text("\n".join(big) + "\n")
        main = root / "main.pltg"
        main.write_text("(import (quote small))\n(import (quote big))\n")
        return str(main.resolve())

    @staticmethod
    def _layout(structure):
        layers = {layer.depth: sorted(c.name for c in layer.consumers) for layer in structure.layers}
        return layers, set(structure.graph), dict(structure.depths)

    def test_an_edit_to_one_small_module_is_laid_out_as_a_full_probe(self):
        main = self._project('(fact s1 1 :origin "o")\n(fact s2 2 :origin "o")\n(derive sd (> s1 0) :using (s1))\n')
        bench = Bench(bench_dir=Path(self.tmpdir) / "bcache")
        bench.prepare(main)

        # s1 changes, s2 is removed, s3 is new
        (Path(self.tmpdir) / "small.pltg").write_text(
            '(fact s1 5 :origin "o")\n(derive sd (> s1 0) :using (s1))\n(fact s3 3 :origin "o")\n'
        )
        with self.assertLogs("parseltongue.technician", level="INFO") as logs:
            bench.prepare(main)
        self.assertTrue(any("Hot-patch re-probe" in m for m in logs.output), "the partial path did not run")

        _, _, structure, loader = bench._mem[main]
        self.assertEqual(self._layout(structure), self._layout(probe_all(loader.last_result)))
        names = set(structure.graph)
        self.assertIn("small.s3", names)
        self.assertNotIn("small.s2", names)
        self.assertIn("big.bd0", names)

    def test_an_edit_to_a_single_file_project_reprobes_its_names_as_they_are_now(self):
        """The full re-probe (one file: every name affected) probes the load's roots,
        which follow the edit: the added name is there, the removed one is not."""
        main = Path(self.tmpdir) / "only.pltg"
        main.write_text('(fact a 1 :origin "o")\n(fact gone 2 :origin "o")\n')
        bench = Bench(bench_dir=Path(self.tmpdir) / "bcache")
        bench.prepare(str(main.resolve()))

        main.write_text('(fact a 1 :origin "o")\n(fact added 3 :origin "o")\n')
        bench.prepare(str(main.resolve()))
        names = set(bench._mem[str(main.resolve())][2].graph)
        self.assertIn("added", names)
        self.assertNotIn("gone", names)


if __name__ == "__main__":
    unittest.main()
