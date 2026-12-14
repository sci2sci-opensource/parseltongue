"""TDD regression tests for Batch C (remaining Medium + Low sweep):
M-18, M-19, M-20 (remainder), M-21, M-23, M-25, M-27, M-34, L-6, L-7, L-8.
"""

import io
import json
import mmap
import shutil
import tempfile
import tomllib
import unittest
from pathlib import Path

from parseltongue.core import System
from parseltongue.core.atoms import Symbol
from parseltongue.core.inspect.bench import Bench
from parseltongue.core.inspect.config import _migrate_index_guardrails, init as init_project
from parseltongue.core.inspect.legacy import _iter_v1_documents
from parseltongue.core.inspect.perspectives.visualisation.notebook_renderer import (
    _block_def_names,
    _highlight_pltg,
    build_notebook_html,
)
from parseltongue.core.inspect.pgz import pgz_stream_to_file, pgz_write
from parseltongue.core.inspect.probe_core_to_consequence import CoreToConsequenceStructure, Node, NodeKind
from parseltongue.core.inspect.screen import Screen, ScreenItem
from parseltongue.core.inspect.systems.hologram import HologramSystem
from parseltongue.core.inspect.systems.lens import LensSearchSystem
from parseltongue.core.inspect.systems.operations_v2 import OperationsSystemV2
from parseltongue.core.inspect.systems.screen import ScreenSearchSystem
from parseltongue.core.inspect.systems.search_system_2 import SearchSystem2
from parseltongue.core.inspect.technician import Technician
from parseltongue.core.inspect.vital.live_probe import trace_engine
from parseltongue.core.quote_verifier.index import DocumentIndex


class TestBatchC(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pg_stab_c_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_m18_bench_on_status_swaps_bg_result_on_corrupted(self):
        """M-18: Bench._on_status swaps in fresh bg_result when integrity == CORRUPTED."""
        bench = Bench(bench_dir=Path(self.tmpdir) / "b")
        sentinel = ("new-sample",)
        bench._technician._bg_result = ("/fake.pltg", sentinel)
        bench._on_status("/fake.pltg", Technician.CORRUPTED, Technician.LIVE)
        self.assertIs(bench._mem.get("/fake.pltg"), sentinel)

    def test_m19_live_bench_created_even_with_zero_facts(self):
        """M-19: Technician._register_scopes creates LiveBench even when a .pltg has 0 facts."""
        pltg = Path(self.tmpdir) / "nofacts.pltg"
        pltg.write_text('(defterm x (+ 1 2) :origin "o")\n')
        bench = Bench(bench_dir=Path(self.tmpdir) / "b")
        bench.prepare(str(pltg))
        resolved = str(pltg.resolve())
        self.assertIn(resolved, bench._technician._live)

    def test_m20_screen_search_multiline_detail_and_duplicate_node_findings(self):
        """M-20: ScreenSearchSystem does not shift lines on multi-line detail or drop multi-finding nodes."""
        items = [
            ScreenItem("node-a", "issue", "type_error", "fact", "a.pltg:1", "line1\nline2"),
            ScreenItem("node-a", "issue", "type_error", "fact", "a.pltg:1", "second error"),
            ScreenItem("node-b", "issue", "unverified", "fact", "a.pltg:2", "missing quote"),
        ]
        dx = Screen(items, consistent=False)
        ss = ScreenSearchSystem(dx)
        # All 3 items must map to lines 1, 2, 3 without shift
        self.assertEqual(len(ss._item_index), 3)
        self.assertEqual(ss._item_index[("issue", 3)].name, "node-b")
        # Inverse posting must preserve both findings for node-a
        forms = [
            [Symbol("dx"), "node-a", "issue", "fact", "type_error", "err1"],
            [Symbol("dx"), "node-a", "issue", "fact", "type_error", "err2"],
        ]
        posting = ss.posting_morphism.inverse(forms)
        self.assertEqual(len(posting), 2)

    def test_m21_ops_v2_vectorize_mismatched_lengths_and_direct_scope_call(self):
        """M-21: _vectorize_call handles mismatched vector lengths; direct scope call passes unwrapped arg."""
        ops = OperationsSystemV2()
        res = ops._vectorize_call(
            [[Symbol("V"), "a", "b", "c"], [Symbol("V"), 1]],
            lambda x, y: (x, y),
        )
        self.assertEqual(res, [("a", 1)])

        seen = []

        class _FakeScope:
            tag = Symbol("fake")

            def evaluate(self, expr):
                seen.append(expr)
                return ["ok"]

        ops.register_scope("fake", _FakeScope())
        out = ops._resolve_arg([Symbol("fake"), [Symbol("kind"), "fact"]])
        self.assertEqual(out, ["ok"])
        self.assertEqual(seen, [[Symbol("kind"), "fact"]])

    def test_m25_config_migrate_table_placement_and_append_no_duplicate_keys(self):
        """M-25: _migrate_index_guardrails inserts under [index]; toml_mode='append' never creates duplicate keys."""
        proj = Path(self.tmpdir) / "proj"
        proj.mkdir()
        (proj / "app.py").write_text("x = 1\n")
        toml_path = proj / "pg.toml"
        # [index] followed by [custom] table — migration must place keys under [index], not [custom]
        toml_path.write_text('[detect]\nlanguages = ["python"]\n\n[index]\nextensions = [".py"]\n\n[custom]\nfoo = 1\n')
        from parseltongue.core.inspect import config as cfg_mod

        cfg_mod._migrated_dirs.discard(proj)
        changed = _migrate_index_guardrails(proj)
        self.assertTrue(changed)
        parsed = tomllib.loads(toml_path.read_text())
        self.assertIn("max_file_size_bytes", parsed["index"])
        self.assertNotIn("max_file_size_bytes", parsed["custom"])

        # User customizes max_file_size_bytes; init_project(toml_mode="append") must stay valid TOML
        toml_path.write_text(
            '[detect]\nlanguages = ["python"]\n\n[index]\nextensions = [".py"]\nmax_file_size_bytes = 2048\n'
        )
        init_project(proj, toml_mode="append")
        parsed2 = tomllib.loads(toml_path.read_text())
        self.assertEqual(parsed2["index"]["max_file_size_bytes"], 2048)

    def test_m27_multi_word_plain_text_queries_in_lens_screen_hologram(self):
        """M-27: Multi-word plain text queries must not crash with NameError in Lens/Screen/Hologram."""
        node = Node(name="rev", kind=NodeKind.FACT, value="hello world", inputs=[], atom=None)
        struct = CoreToConsequenceStructure(layers=[], graph={"rev": node}, depths={"rev": 0}, max_depth=0)
        ls = LensSearchSystem(struct)
        res_lens = ls.evaluate("hello world")
        self.assertIsInstance(res_lens, dict)

        dx = Screen([ScreenItem("rev", "issue", "unverified", "fact", "a.pltg:1", "hello world")], consistent=False)
        ss = ScreenSearchSystem(dx)
        res_screen = ss.evaluate("hello world")
        self.assertIsInstance(res_screen, dict)

        hs = HologramSystem()
        hs._lens_systems = [ls]
        hs._names_per_lens = [{"rev"}]
        res_holo = hs.evaluate("hello world")
        self.assertIsInstance(res_holo, list)

    def test_l6_notebook_highlighter_and_summary_bar_counts(self):
        """L-6: _highlight_pltg & _block_def_names recognize deftype/:type; summary bar distinguishes info/warnings."""
        hl = _highlight_pltg('(deftype Sev (one-of low high) :order (low < high) :origin "o")')
        self.assertIn('<span class="text-mauve">deftype</span>', hl)
        self.assertIn('<span class="text-peach">:order</span>', hl)
        self.assertEqual(_block_def_names('(deftype Sev (one-of low high) :origin "o")'), ["Sev"])

        # Only an info/warning diagnostic (0 errors) must NOT render "1 issues" in red
        s = System()
        diag = [{"severity": "info", "type": "dangling", "node": "w1", "message": "unused"}]
        html = build_notebook_html([], {}, {}, engine=s.engine, diagnostics=diag)
        self.assertNotIn("1 issues", html)
        self.assertIn("1 info", html)

    def test_l7_unregister_scope_shared_tag_pgz_verify_and_legacy_backslash_key(self):
        """L-7: unregister_scope keeps shared tag; pgz_stream_to_file checks magic/hash; legacy handles trailing \\\\."""
        # 1. SearchSystem2.unregister_scope must keep shared tag when another scope uses it
        ss2 = SearchSystem2(DocumentIndex())

        class _DxScope:
            tag = Symbol("dx")

            class _PM:
                def transform(self, p):
                    return []

                def inverse(self, f):
                    return {}

            posting_morphism = _PM()

            def evaluate(self, e):
                return []

        s1, s2 = _DxScope(), _DxScope()
        ss2.register_scope("screen", s1)
        ss2.register_scope("evaluation", s2)
        ss2.unregister_scope("evaluation")
        self.assertIn(Symbol("dx"), ss2.posting_morphism._dispatch)

        # 2. pgz_stream_to_file must reject corrupted/wrong-magic PGZ file
        bad_pgz = Path(self.tmpdir) / "bad.pgz"
        out_bin = Path(self.tmpdir) / "out.bin"
        pgz_write(bad_pgz, b"valid payload")
        raw = bytearray(bad_pgz.read_bytes())
        raw[10] ^= 0xFF  # corrupt SHA-256 digest in header
        bad_pgz.write_bytes(bytes(raw))
        with self.assertRaises(ValueError):
            pgz_stream_to_file(bad_pgz, out_bin)

        # 3. legacy _iter_v1_documents handles JSON key ending with escaped backslash \\
        payload = json.dumps({"documents": {"dir\\": {"ok": 1}, "next": {"ok": 2}}}).encode()
        buf_file = Path(self.tmpdir) / "legacy.json"
        buf_file.write_bytes(payload)
        entries = dict(_iter_v1_documents(buf_file, b'"documents": {'))
        self.assertIn("dir\\", entries)
        self.assertIn("next", entries)

    def test_l7_trace_engine_restores_tracer_on_exception(self):
        """L-7: trace_engine cleans up tracer even if an unexpected exception interrupts tracing."""
        from unittest.mock import patch

        from parseltongue.core import load_source
        from parseltongue.core.default_system_settings import DEFAULT_OPERATORS
        from parseltongue.core.engine import EngineImpl

        # The stack engine traces natively (Tracer), the reference engine is stained (Stain).
        for engine in (System().engine, System(engine=EngineImpl(dict(DEFAULT_OPERATORS))).engine):
            with self.subTest(engine=type(engine).__name__):
                load_source(System(engine=engine), '(fact a 1 :origin "o")\n(derive d (= a 1) :using (a))')
                eval_before = engine._eval
                # An interrupt escapes the per-theorem `except Exception`
                with patch.object(engine, "evaluate", side_effect=KeyboardInterrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        trace_engine(engine, ["d"])
                self.assertFalse(getattr(engine, "_tracing", False))
                self.assertEqual(engine._eval, eval_before)

    def test_m34_self_test_uses_sys_executable_and_try_finally(self):
        """M-34: self_test.pltg uses sys.executable and restores core.pltg in try...finally."""
        st = Path(__file__).resolve().parent.parent / "validation" / "self_test.pltg"
        text = st.read_text()
        self.assertIn("sys.executable", text)
        self.assertIn("finally:", text)


if __name__ == "__main__":
    unittest.main()
