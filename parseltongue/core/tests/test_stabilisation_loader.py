"""Regression tests for Batch 3 stabilisation: Loader, LazyLoader, and Screen.incremental."""

import os
import tempfile
import unittest

from parseltongue.core.engine import IssueType, WarningType
from parseltongue.core.inspect.screen import Screen
from parseltongue.core.loader import LazyLoader, Loader


class TestLoaderStabilisation(unittest.TestCase):
    """C-12, H-17, H-18, H-19, H-20, M-12."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pg_stab_loader_")

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write(self, rel: str, content: str) -> str:
        path = os.path.join(self.tmpdir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content)
        return path

    def test_top_level_special_forms_in_loader_and_lazy_loader(self):
        """C-12: top-level SPECIAL_FORMS (let, if) are evaluated, not corrupted or dropped."""
        self._write("helper.pltg", '(let ((x 1)) (+ x 1))\n(fact ok 42 :origin "o")\n')
        main = self._write("main.pltg", '(import (quote helper))\n')
        sys_classic = Loader().load_main(main)
        self.assertEqual(sys_classic.facts["helper.ok"].wff, 42)

        ran = []
        main2 = self._write("main2.pltg", '(if true (ping) false)\n(fact a 1 :origin "o")\n')
        ll = LazyLoader()
        ll.load_main(main2, effects={"ping": lambda sys: ran.append(1) or True})
        self.assertEqual(ll.last_result.errors, {})
        self.assertEqual(ran, [1])

    def test_lazy_loader_deftype_enum_in_imported_module(self):
        """H-17: LazyLoader namespaces deftype (one-of ...) members in imported modules."""
        self._write(
            "sev.pltg",
            """
            (deftype Severity (one-of note warning error) :order (note < warning < error) :origin "o")
            (fact cur warning :type Severity :origin "o")
            (derive check (> cur note) :using (cur note))
            """,
        )
        main = self._write("main.pltg", "(import (quote sev))\n")
        ll = LazyLoader()
        system = ll.load_main(main)
        self.assertEqual(ll.last_result.errors, {}, f"Unexpected loader errors: {ll.last_result.errors}")
        self.assertEqual(system.engine.dsl.typing.errors, {})

    def test_incremental_consistency_and_screen_include_typing_findings(self):
        """H-18: LazyLoader.consistency_incremental and Screen.incremental include TYPE_ERROR / UNMET_EXPECTATION / VACUOUS_RULE."""
        main = self._write(
            "main.pltg",
            """
            (fact bad 1 :type Bool :origin "o")
            (axiom r (implies (= ?x 0) true) :origin "o")
            (derive d-vac r :bind ((?x 1)))
            (derive d-unmet r :bind ((?x 1)) :expect fired)
            """,
        )
        ll = LazyLoader()
        ll.load_main(main)
        res = ll.last_result
        inc_lc = res.consistency_incremental(set())
        issue_types = {i.type for i in inc_lc.report.issues}
        warn_types = {w.type for w in inc_lc.report.warnings}
        self.assertIn(IssueType.TYPE_ERROR, issue_types)
        self.assertIn(IssueType.UNMET_EXPECTATION, issue_types)
        self.assertIn(WarningType.VACUOUS_RULE, warn_types)

        # Screen.incremental must also drop fixed type errors instead of freezing them as ghosts
        scr1 = Screen.from_report(res.consistency(), res)
        self.assertTrue(any(i.type == "type_error" for i in scr1.issues()))
        res.system.engine.dsl.typing.errors.clear()
        scr2 = scr1.incremental(set(), res.consistency_incremental(set()))
        self.assertFalse(any(i.type == "type_error" for i in scr2.issues()))

    def test_entity_import_in_main_resolves_in_type_annotation(self):
        """H-19: entity import in main module resolves in :type annotations."""
        self._write(
            "types_mod.pltg",
            '(deftype Severity (one-of note warning error) :origin "o")\n',
        )
        main = self._write(
            "main.pltg",
            """
            (import (quote types_mod.Severity Sev))
            (fact cur types_mod.warning :type Sev :origin "o")
            """,
        )
        sys_classic = Loader().load_main(main)
        self.assertEqual(sys_classic.engine.dsl.typing.errors, {})

    def test_lazy_loader_zero_arg_effect_and_cyclic_defterm(self):
        """H-20: LazyLoader runs 0-arg effects and does not crash with RecursionError on cyclic defterms."""
        ran = []
        main = self._write(
            "main.pltg",
            """
            (defterm a (+ b 1) :origin "o")
            (defterm b (+ a 1) :origin "o")
            (ping)
            """,
        )
        ll = LazyLoader()
        system = ll.load_main(main, effects={"ping": lambda sys: ran.append(1) or True})
        self.assertEqual(ran, [1])
        self.assertIn("a", system.terms)
        self.assertIn("b", system.terms)

    def test_circular_import_via_lib_paths_raises(self):
        """M-12: circular import resolved through lib_paths must raise ImportError."""
        lib = os.path.join(self.tmpdir, "lib")
        self._write("lib/a.pltg", "(import (quote sub.b))\n")
        self._write("lib/sub/b.pltg", "(import (quote a))\n")
        main = self._write("app/main.pltg", "(import (quote a))\n")
        with self.assertRaises(Exception) as ctx:
            Loader(lib_paths=[lib]).load_main(main)
        self.assertIn("Circular import", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
