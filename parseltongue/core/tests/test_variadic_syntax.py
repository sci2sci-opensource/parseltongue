"""Tests for variadic operators and consistent non-breaking syntax expansions
across core engines (EngineImpl + Engine), type checker, ops, search, and std.
"""

import unittest

from parseltongue.core import System, load_source
from parseltongue.core.atoms import Symbol
from parseltongue.core.engine import EngineImpl
from parseltongue.core.engines.engine_stack import Engine as StackEngine
from parseltongue.core.inspect.systems.operations_v2 import OperationsSystemV2
from parseltongue.core.quote_verifier.index import DocumentIndex
from parseltongue.core.search_engine.engine import QueryEngine


def _both_systems():
    """Yield (label, System) for both stack Engine and recursive EngineImpl."""
    s_stack = System()
    yield "stack", s_stack
    s_rec = System()
    s_rec.engine = EngineImpl(
        env=dict(s_stack.engine.env),
        overridable=False,
        strict_derive=True,
        verifier=s_rec.engine._verifier,
        name="rec",
    )
    yield "recursive", s_rec


class TestVariadicOperators(unittest.TestCase):
    """Variadic +, -, *, /, <, <=, >, >=, !=, implies, and, or, get."""

    def test_variadic_and_or(self):
        for label, s in _both_systems():
            with self.subTest(engine=label):
                self.assertIs(s.evaluate([Symbol("and")]), True)
                self.assertIs(s.evaluate([Symbol("and"), True]), True)
                self.assertIs(s.evaluate([Symbol("and"), False]), False)
                self.assertIs(s.evaluate([Symbol("and"), True, True, True, True]), True)
                self.assertIs(s.evaluate([Symbol("and"), True, True, False, True]), False)

                self.assertIs(s.evaluate([Symbol("or")]), False)
                self.assertIs(s.evaluate([Symbol("or"), True]), True)
                self.assertIs(s.evaluate([Symbol("or"), False]), False)
                self.assertIs(s.evaluate([Symbol("or"), False, False, False, True]), True)
                self.assertIs(s.evaluate([Symbol("or"), False, False, False]), False)

    def test_variadic_arithmetic_and_unary_sub_div(self):
        for label, s in _both_systems():
            with self.subTest(engine=label):
                # + variadic (0, 1, 2, 3+ args; lists; strings)
                self.assertEqual(s.evaluate([Symbol("+")]), 0)
                self.assertEqual(s.evaluate([Symbol("+"), 7]), 7)
                self.assertEqual(s.evaluate([Symbol("+"), 1, 2, 3, 4]), 10)
                self.assertEqual(
                    s.evaluate(
                        [Symbol("+"), [Symbol("quote"), [1]], [Symbol("quote"), [2, 3]], [Symbol("quote"), [4]]]
                    ),
                    [1, 2, 3, 4],
                )
                self.assertEqual(s.evaluate([Symbol("+"), "a", "b", "c"]), "abc")

                # - unary negation and variadic left-fold
                self.assertEqual(s.evaluate([Symbol("-"), 5]), -5)
                self.assertEqual(s.evaluate([Symbol("-"), 10, 3, 2]), 5)
                with self.assertRaises(TypeError):
                    s.evaluate([Symbol("-")])

                # * variadic (0, 1, 2, 3+ args)
                self.assertEqual(s.evaluate([Symbol("*")]), 1)
                self.assertEqual(s.evaluate([Symbol("*"), 9]), 9)
                self.assertEqual(s.evaluate([Symbol("*"), 2, 3, 4]), 24)

                # / unary reciprocal and variadic left-fold
                self.assertAlmostEqual(s.evaluate([Symbol("/"), 4]), 0.25)
                self.assertAlmostEqual(s.evaluate([Symbol("/"), 100, 2, 5]), 10.0)
                with self.assertRaises(TypeError):
                    s.evaluate([Symbol("/")])

    def test_chained_comparisons_and_variadic_ne_implies(self):
        for label, s in _both_systems():
            with self.subTest(engine=label):
                # Chained <, <=, >, >=
                self.assertIs(s.evaluate([Symbol("<"), 1, 2, 3, 4]), True)
                self.assertIs(s.evaluate([Symbol("<"), 1, 3, 2, 4]), False)
                self.assertIs(s.evaluate([Symbol("<="), 1, 2, 2, 5]), True)
                self.assertIs(s.evaluate([Symbol(">"), 10, 5, 1]), True)
                self.assertIs(s.evaluate([Symbol(">="), 10, 5, 5, 1]), True)
                self.assertIs(s.evaluate([Symbol(">="), 10, 5, 6]), False)
                with self.assertRaises(TypeError):
                    s.evaluate([Symbol("<"), 1])

                # Pairwise distinct !=
                self.assertIs(s.evaluate([Symbol("!="), 1, 2, 3]), True)
                self.assertIs(s.evaluate([Symbol("!="), 1, 2, 1]), False)
                self.assertIs(s.evaluate([Symbol("!="), True, 1]), True)

                # Right-associative curried implies: a -> (b -> c)
                self.assertIs(s.evaluate([Symbol("implies"), True, True, True]), True)
                self.assertIs(s.evaluate([Symbol("implies"), True, True, False]), False)
                self.assertIs(s.evaluate([Symbol("implies"), True, False, False]), True)
                self.assertIs(s.evaluate([Symbol("implies"), False, True, False]), True)

    def test_chained_ordered_enum_comparisons_and_variadic_implies_outcome(self):
        s = System()
        load_source(
            s,
            """
            (deftype Sev (one-of low mid high) :order (low < mid < high) :origin "o")
            (fact p1 true :origin "o")
            (fact p2 false :origin "o")
            (defterm ordered-ok (< low mid high) :type Bool :origin "o")
            (defterm sum3 (+ 1 2 3) :type Num :origin "o")
            (defterm neg (- 5) :type Num :origin "o")
            (axiom r (implies ?a ?b (= 1 2)) :origin "o")
            (derive d-vac r :bind ((?a p1) (?b p2)) :using (r p1 p2) :expect vacuous)
            """,
        )
        self.assertIs(s.evaluate(s.terms["ordered-ok"].definition), True)
        self.assertEqual(s.evaluate(s.terms["sum3"].definition), 6)
        self.assertEqual(s.evaluate(s.terms["neg"].definition), -5)
        self.assertEqual(s.engine.dsl.typing.errors, {})
        self.assertEqual(s.engine.dsl.typing.outcomes.get("d-vac"), "vacuous")

    def test_variadic_nested_record_get_runtime_and_typing(self):
        for label, s in _both_systems():
            with self.subTest(engine=label):
                load_source(
                    s,
                    """
                    (deftype Inner (Record :port Num) :origin "o")
                    (deftype Outer (Record :db Inner) :origin "o")
                    (fact cfg (:db (:port 5432)) :type Outer :origin "o")
                    (defterm db-port (get cfg :db :port) :type Num :origin "o")
                    (defterm bad-port (get cfg :db :missing) :type Num :origin "o")
                    """,
                )
                self.assertEqual(s.evaluate(s.terms["db-port"].definition), 5432)
                self.assertNotIn("db-port", s.engine.dsl.typing.errors)
                self.assertIn("bad-port", s.engine.dsl.typing.errors)


class TestSpecialFormExpansions(unittest.TestCase):
    """Multi-branch if and multi-body / flat-pair let across both engines and type checker."""

    def test_multi_branch_if_is_lazy_and_typed(self):
        for label, s in _both_systems():
            with self.subTest(engine=label):
                # Chained else-if: (if c1 t1 c2 t2 c3 t3 else)
                res1 = s.evaluate(
                    [Symbol("if"), False, Symbol("boom1"), True, "second", True, Symbol("boom2"), "default"]
                )
                self.assertEqual(res1, "second")
                res2 = s.evaluate([Symbol("if"), False, Symbol("boom1"), False, Symbol("boom2"), "fallback"])
                self.assertEqual(res2, "fallback")

                # Typing: checks all conditions as Bool and unions branch types
                load_source(
                    s,
                    """
                    (defterm grade (if false "A" true "B" "C") :type Str :origin "o")
                    (defterm bad-cond (if false 1 42 2 3) :type Num :origin "o")
                    """,
                )
                self.assertEqual(s.evaluate(s.terms["grade"].definition), "B")
                self.assertNotIn("grade", s.engine.dsl.typing.errors)
                self.assertIn("bad-cond", s.engine.dsl.typing.errors)

    def test_let_flat_pairs_and_multi_body(self):
        for label, s in _both_systems():
            with self.subTest(engine=label):
                # Flat binding pairs: (let (x 3 y (+ x 4)) (* x y))
                res_flat = s.evaluate(
                    [
                        Symbol("let"),
                        [Symbol("x"), 3, Symbol("y"), [Symbol("+"), Symbol("x"), 4]],
                        [Symbol("*"), Symbol("x"), Symbol("y")],
                    ]
                )
                self.assertEqual(res_flat, 21)

                # Multi-body sequential let: (let ((x 2)) (+ x 1) (* x 5))
                res_multi = s.evaluate(
                    [Symbol("let"), [[Symbol("x"), 2]], [Symbol("+"), Symbol("x"), 1], [Symbol("*"), Symbol("x"), 5]]
                )
                self.assertEqual(res_multi, 10)

                # Typing supports both flat pairs and multi-body
                load_source(
                    s,
                    """
                    (defterm flat-let (let (x 3 y (+ x 4)) (+ x y)) :type Num :origin "o")
                    (defterm multi-let (let ((x 2)) (+ x 1) (* x 5)) :type Num :origin "o")
                    """,
                )
                self.assertEqual(s.evaluate(s.terms["flat-let"].definition), 10)
                self.assertEqual(s.evaluate(s.terms["multi-let"].definition), 10)
                self.assertEqual(s.engine.dsl.typing.errors, {})


class TestOpsAndSearchVariadicConsistency(unittest.TestCase):
    """Variadic and-forms/or-forms/not-forms in OperationsSystemV2; 0-arg search ops."""

    def test_ops_v2_variadic_and_or_not_forms(self):
        ops = OperationsSystemV2()
        f1 = [Symbol("ln"), "a", "fact", "1", 0, []]
        f2 = [Symbol("ln"), "b", "fact", "2", 0, []]
        f3 = [Symbol("ln"), "c", "fact", "3", 0, []]

        class _LnMorph:
            def key(self, form):
                return form[1]

        ops._ops_morphisms[Symbol("ln")] = _LnMorph()

        # 3-way intersection: {a,b} ∩ {b,c} ∩ {b} = {b}
        res_and = ops._fast_and([[f1, f2], [f2, f3], [f2]])
        self.assertEqual([x[1] for x in res_and], ["b"])

        # 3-way union: {a} ∪ {b} ∪ {c} = {a, b, c}
        res_or = ops._fast_or([[f1], [f2], [f3]])
        self.assertEqual([x[1] for x in res_or], ["a", "b", "c"])

        # 3-way difference: {a,b,c} \ {a} \ {c} = {b}
        res_not = ops._fast_not([[f1, f2, f3], [f1], [f3]])
        self.assertEqual([x[1] for x in res_not], ["b"])

    def test_search_engine_zero_arg_logic_and_count_do_not_crash(self):
        idx = DocumentIndex()
        idx.add("a.py", "alpha\n")
        eng = QueryEngine(idx)
        self.assertEqual(eng.evaluate_posting("(and)"), {})
        self.assertEqual(eng.evaluate_posting("(or)"), {})
        self.assertEqual(eng.evaluate_posting("(not)"), {})
        self.assertEqual(eng._pltg_system.evaluate([Symbol("count")]), 0)


if __name__ == "__main__":
    unittest.main()
