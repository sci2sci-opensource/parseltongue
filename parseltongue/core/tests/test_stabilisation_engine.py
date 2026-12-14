"""Regression tests for Batch 2 stabilisation: core engines (Engine & EngineImpl),
System copy/serialization, rederive, diff evaluation, and parity.
"""

import json
import unittest

from parseltongue.core import System, load_source
from parseltongue.core.atoms import Evidence, Symbol
from parseltongue.core.default_system_settings import DEFAULT_OPERATORS
from parseltongue.core.engine import ConsistencyReport, EngineImpl, IssueType
from parseltongue.core.engines.engine_stack import Engine as StackEngine
from parseltongue.core.lang import PGStringParser
from parseltongue.core.loader.lazy_loader import LocatedConsistencyReport
from parseltongue.core.serialization import deserialize_evidence, serialize_evidence


class TestEngineSoundnessAndCaching(unittest.TestCase):
    """C-7, C-8, C-9, C-10, H-14, H-15."""

    def test_rederive_does_not_clear_false_theorem(self):
        """C-7: rederive() re-evaluates WFF and never clears a false theorem to 'derived'."""
        for eng_cls in (StackEngine, EngineImpl):
            with self.subTest(engine=eng_cls.__name__):
                s = System(engine=eng_cls(dict(DEFAULT_OPERATORS)))
                s.register_document("doc", "a is 1")
                load_source(
                    s,
                    """
                    (fact a 1 :evidence (evidence "doc" :quotes ("a is 1")))
                    (derive false-claim (= a 2) :using (a))
                    """,
                )
                self.assertFalse(s.consistency().consistent)
                s.rederive("false-claim")
                self.assertIn("does not hold", s.theorems["false-claim"].origin)
                self.assertFalse(s.consistency().consistent)

    def test_rederive_scopes_rules_as_derive_did(self):
        """C-7: a theorem the formula merely names is a source, never a rewrite rule:
        rederive keeps the verdict derive reached, also after a serialization round-trip."""
        source = """
            (defterm g :origin "o")
            (axiom g-two (= (g ?x) 2) :origin "o")
            (fact flag true :origin "o")
            (derive g-rule (= (g ?x) 2) :using (g-two))
            (derive d (and g-rule (= (g 5) 2)) :using (flag))
            """
        for eng_cls in (StackEngine, EngineImpl):
            with self.subTest(engine=eng_cls.__name__):
                s = System(engine=eng_cls(dict(DEFAULT_OPERATORS)))
                load_source(s, source)
                self.assertIn("does not hold", s.theorems["d"].origin)
                s.rederive("d")
                self.assertIn("does not hold", s.theorems["d"].origin)

                s2 = System.from_dict(json.loads(json.dumps(s.to_dict())))
                s2.rederive("d")
                self.assertIn("does not hold", s2.theorems["d"].origin)

    def test_variadic_eq_rewrite_fallback_checks_all_args(self):
        """C-8: (= (quote (1)) (quote (1)) (quote (2))) must evaluate to False."""
        for eng_cls in (StackEngine, EngineImpl):
            with self.subTest(engine=eng_cls.__name__):
                s = System(engine=eng_cls(dict(DEFAULT_OPERATORS)))
                load_source(s, "(derive bogus (= (quote (1)) (quote (1)) (quote (2))) :using ())")
                self.assertIn("does not hold", s.theorems["bogus"].origin)

    def test_stack_engine_rewrite_cache_does_not_collide_on_strict_args(self):
        """C-9: _rewrite_cache must not return stale results across different let bindings."""
        eng = StackEngine(dict(DEFAULT_OPERATORS))
        load_source(
            System(engine=eng),
            """
            (defterm f :origin "o")
            (axiom f-rule (= (f ?n) (+ ?n 10)) :origin "o")
            (defterm helper (f (strict x)) :origin "o")
            """,
        )
        res = eng.evaluate(PGStringParser.translate("(+ (let ((x 1)) helper) (let ((x 2)) helper))"))
        self.assertEqual(res, 23)

    def test_axiom_heads_cache_invalidated_on_retract_and_add(self):
        """C-10: retracting an axiom and adding a new one must not leave _axiom_heads stale."""
        for eng_cls in (StackEngine, EngineImpl):
            with self.subTest(engine=eng_cls.__name__):
                s = System(engine=eng_cls(dict(DEFAULT_OPERATORS)))
                load_source(
                    s,
                    """
                    (defterm f :origin "o")
                    (defterm g :origin "o")
                    (axiom a1 (= (f ?x) 10) :origin "o")
                    """,
                )
                self.assertEqual(s.evaluate(PGStringParser.translate("(f 1)")), 10)
                s.retract("a1")
                load_source(s, '(axiom a2 (= (g ?x) 20) :origin "o")')
                self.assertEqual(s.evaluate(PGStringParser.translate("(g 1)")), 20)

    def test_transitive_taint_propagation_through_grounded_defterm(self):
        """H-14: derive using a grounded defterm that depends on an unverified fact must be tainted."""
        for eng_cls in (StackEngine, EngineImpl):
            with self.subTest(engine=eng_cls.__name__):
                s = System(engine=eng_cls(dict(DEFAULT_OPERATORS)))
                s.register_document("doc", "real formula quote")
                load_source(
                    s,
                    """
                    (fact raw 10 :evidence (evidence "doc" :quotes ("FABRICATED QUOTE")))
                    (defterm computed (+ raw 5) :evidence (evidence "doc" :quotes ("real formula quote")))
                    (derive claim (= computed 15) :using (computed))
                    """,
                )
                self.assertIn("potential fabrication", s.theorems["claim"].origin)

    def test_eval_diff_equal_values_and_bool_vs_int(self):
        """H-15: equal-value diff must not falsely contaminate; True vs 1 must diverge."""
        for eng_cls in (StackEngine, EngineImpl):
            with self.subTest(engine=eng_cls.__name__):
                s = System(engine=eng_cls(dict(DEFAULT_OPERATORS)))
                load_source(
                    s,
                    """
                    (fact a 10 :origin "o")
                    (fact b 10 :origin "o")
                    (defterm t1 (+ a 1) :origin "o")
                    (derive thm (= t1 11) :using (a t1))
                    (diff d-eq :replace a :with b)

                    (fact flag true :origin "o")
                    (fact one 1 :origin "o")
                    (diff d-bn :replace flag :with one)
                    """,
                )
                self.assertEqual(s.eval_diff("d-eq").divergences, {})
                self.assertTrue(s.eval_diff("d-bn").values_diverge)


class TestSystemCopyAndSerialization(unittest.TestCase):
    """C-6, C-11, H-21."""

    def test_from_dict_preserves_enum_members_and_transitive_diffs(self):
        """C-6: round-trip preserves EnumMember rank on facts, evaluates enum terms accurately, and keeps diffs live."""
        s = System()
        load_source(
            s,
            """
            (deftype Priority (one-of low high) :order (low < high) :origin "o")
            (fact cur high :type Priority :origin "o")
            (defterm high-beats-low (> high low) :origin "o")
            (fact a 10 :origin "o")
            (fact b 20 :origin "o")
            (defterm t1 (+ a 1) :origin "o")
            (defterm t2 (+ t1 5) :origin "o")
            (diff d :replace a :with b)
            """,
        )
        s2 = System.from_dict(json.loads(json.dumps(s.to_dict())))
        self.assertTrue(s2.evaluate(Symbol("high-beats-low")))
        self.assertTrue(s2.evaluate(PGStringParser.translate("(> cur low)")))
        diff = s2.eval_diff("d")
        self.assertIn("t1", diff.divergences)
        self.assertIn("t2", diff.divergences)
        self.assertEqual(diff.divergences["t2"], [16, 26])

    def test_system_copy_verifies_documents_and_preserves_state(self):
        """C-11: copied system verifies quotes against copied documents and copies aliases/rules/_unresolved."""
        s = System()
        s.register_document("doc", "hello world")
        load_source(
            s,
            """
            (defterm f :origin "o")
            (axiom r1 (= (f 0 ?y) "zero") :origin "o")
            """,
        )
        s.engine.register_entity_alias("alias-f", "f")
        c = s.copy()
        self.assertTrue(hasattr(c, "_unresolved"))
        self.assertEqual(c.engine._entity_aliases.get("alias-f"), "f")
        c.set_fact("f1", 1, Evidence(document="doc", quotes=["hello world"]))
        self.assertTrue(c.facts["f1"].origin.verified)
        # Adding a document to clone must not pollute original
        c.register_document("only_clone", "clone text")
        self.assertNotIn("only_clone", s.documents)

    def test_consistency_report_and_evidence_signature_serialization_roundtrip(self):
        """H-21: Evidence.signature and ConsistencyReport tuples/enums survive JSON round-trip."""
        ev = Evidence(document="manual", quotes=[], verify_manual=True, signature="alice")
        rt_ev = deserialize_evidence(json.loads(json.dumps(serialize_evidence(ev))))
        self.assertEqual(rt_ev.signature, "alice")

        s = System()
        load_source(s, '(fact bad 1 :type Bool :origin "o")')
        rep = s.consistency()
        rep2 = ConsistencyReport.from_dict(json.loads(json.dumps(rep.to_dict())))
        self.assertEqual(rep, rep2)
        type_issue = next(i for i in rep2.issues if i.type == IssueType.TYPE_ERROR)
        self.assertIsInstance(type_issue.type, IssueType)
        self.assertIsInstance(type_issue.items[0], tuple)
        # LocatedConsistencyReport string formatting must not crash
        self.assertIsInstance(str(LocatedConsistencyReport(report=rep2)), str)


class TestEngineParity(unittest.TestCase):
    """H-16: parity between Engine (engine_stack.py) and EngineImpl (engine.py)."""

    def test_stack_engine_alias_defterm_head(self):
        eng = StackEngine(dict(DEFAULT_OPERATORS))
        load_source(System(engine=eng), '(defterm plus + :origin "o")')
        self.assertEqual(eng.evaluate(PGStringParser.translate("(plus 2 3)")), 5)

    def test_stack_engine_simultaneous_bind(self):
        """:bind binds simultaneously: (y x) reads the outer x (1), not the x bound beside it (10)."""
        for eng_cls in (StackEngine, EngineImpl):
            with self.subTest(engine=eng_cls.__name__):
                s = System(engine=eng_cls(dict(DEFAULT_OPERATORS)))
                load_source(s, '(fact x 1 :origin "o")\n(fact y 0 :origin "o")\n(defterm addxy (+ x y) :origin "o")')
                self.assertEqual(s.evaluate(PGStringParser.translate("(addxy :bind ((x 10) (y x)))")), 11)

    def test_stack_engine_no_env_leak_on_caught_exception(self):
        eng = StackEngine(dict(DEFAULT_OPERATORS))
        env = {**DEFAULT_OPERATORS, Symbol("x"): 1}
        eng._eval(PGStringParser.translate("(delegate (let ((x 99)) unknown-sym) :bind (42))"), env)
        self.assertEqual(env[Symbol("x")], 1)

    def test_stack_engine_project_preserves_extra_args(self):
        eng = StackEngine(dict(DEFAULT_OPERATORS))
        env = {**DEFAULT_OPERATORS, Symbol("basis"): lambda b, *a: (b, a)}
        self.assertEqual(
            eng._eval(PGStringParser.translate("(project basis 1 2 3)"), env), (Symbol("basis"), (1, 2, 3))
        )

    def test_stack_engine_none_callable_return(self):
        eng = StackEngine(dict(DEFAULT_OPERATORS))
        env = {**DEFAULT_OPERATORS, Symbol("noop"): lambda: None}
        self.assertIsNone(eng._eval(PGStringParser.translate("(noop)"), env))

    def test_engine_impl_verify_manual_updates_aliases_and_eval_resolves_entity_aliases(self):
        eng = EngineImpl(dict(DEFAULT_OPERATORS))
        eng.set_fact("canonical.x", 42, Evidence(document="missing", quotes=["q"]))
        eng.facts["alias.x"] = eng.facts["canonical.x"]
        eng.register_entity_alias("alias.x", "canonical.x")
        eng.verify_manual("canonical.x", signature="alice")
        self.assertTrue(eng.facts["alias.x"].origin.is_grounded)
        self.assertEqual(eng.evaluate(Symbol("alias.x")), 42)


if __name__ == "__main__":
    unittest.main()
