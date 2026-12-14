"""Regression tests for Batch 1 stabilisation: parseltongue.pltg entry point,
type system, DSL loader, default operators, lang.py, and ast.py.
"""

import os
import unittest

from parseltongue.core import System, load_source
from parseltongue.core.ast import parse_directive
from parseltongue.core.atoms import Symbol
from parseltongue.core.lang import PGStringParser, get_keyword, match
from parseltongue.core.loader import load_pltg
from parseltongue.core.types import (
    BOOL,
    NUM,
    STR,
    NodeType,
    assignable,
    is_subtype,
    record,
    substitute_type,
    tvar,
    union,
)

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))


class TestEntryPointSelfValidation(unittest.TestCase):
    """C-1: Top-level parseltongue.pltg must load without DiffCheckError."""

    def test_parseltongue_pltg_loads_cleanly(self):
        path = os.path.join(REPO_ROOT, "parseltongue.pltg")
        system = load_pltg(path)
        report = system.consistency()
        self.assertTrue(report.consistent, f"parseltongue.pltg inconsistent: {report}")


class TestRecordAndUnionTypes(unittest.TestCase):
    """C-2, C-4, H-2, H-7, H-8, H-9."""

    def test_substitute_type_preserves_record_labels_and_unify_checks_record(self):
        """C-2: substitute_type preserves labels; function taking/returning Record checks fields."""
        rec = record({"x": tvar("?T"), "y": NUM})
        subbed = substitute_type(rec, {"?T": STR})
        self.assertEqual(subbed.labels, ("x", "y"))
        self.assertEqual(subbed.field("x"), STR)

        s = System()
        load_source(
            s,
            """
            (defterm f :type (-> (Record :x Num) (Record :y Str)) :origin "t")
            (fact r (:x 1) :origin "t")
            (fact bad-rec (:wrong "oops") :origin "t")
            (defterm call-bad (f bad-rec) :origin "t")
            (defterm field-ok (get (f r) :y) :origin "t")
            """,
        )
        self.assertIn("call-bad", s.engine.dsl.typing.errors)
        self.assertNotIn("field-ok", s.engine.dsl.typing.errors)
        self.assertEqual(s.engine.dsl.typing.nodes["field-ok"].type, STR)

    def test_polymorphic_record_unification(self):
        """C-2: polymorphic record field binds type variable ?T."""
        s = System()
        load_source(
            s,
            """
            (defterm read-x :type (-> (Record :x ?T) ?T) :origin "t")
            (fact r (:x "hello") :origin "t")
            (defterm res (read-x r) :origin "t")
            """,
        )
        self.assertEqual(s.engine.dsl.typing.errors, {})
        self.assertEqual(s.engine.dsl.typing.nodes["res"].type, STR)

    def test_union_subtyping_and_assignability(self):
        """C-4: union subtyping & assignability handle union-to-union and nominal wrappers of unions."""
        self.assertTrue(is_subtype(union(NUM, BOOL), union(NUM, BOOL, STR)))
        self.assertTrue(is_subtype(union(NUM, BOOL), union(BOOL, NUM)))
        self.assertTrue(assignable(NodeType(union(NUM, STR)), union(NUM, STR)))

        s = System()
        load_source(
            s,
            """
            (defterm x (if true 1 "a") :type (union Num Str) :origin "t")
            (deftype MyU (union Num Str) :origin "t")
            (fact u 1 :type MyU :origin "t")
            (defterm g :type (-> (union Num Str) Bool) :origin "t")
            (defterm call-u (g u) :origin "t")
            """,
        )
        self.assertEqual(s.engine.dsl.typing.errors, {})

    def test_hof_unify_rejects_mismatch_and_handles_variadics(self):
        """H-2: unify checks return value of recursive unify, fixed prefix of variadic args, and variadic-to-variadic."""
        s = System()
        load_source(
            s,
            """
            (defterm apply-it :type (-> ?T (-> ?T Bool) Bool) :origin "t")
            (defterm is-pos :type (-> Num Bool) :origin "t")
            (defterm bad-hof (apply-it "hello" is-pos) :origin "t")

            (defterm take-0 :type (-> (-> (List Str)) Bool) :origin "t")
            (defterm bad-pyast (take-0 py-ast) :origin "t")

            (defterm take-var :type (-> (-> (Rest Num) Bool) Bool) :origin "t")
            (defterm var-fn :type (-> (Rest Num) Bool) :origin "t")
            (defterm ok-var (take-var var-fn) :origin "t")
            """,
        )
        self.assertIn("bad-hof", s.engine.dsl.typing.errors)
        self.assertIn("bad-pyast", s.engine.dsl.typing.errors)
        self.assertNotIn("ok-var", s.engine.dsl.typing.errors)

    def test_mod_operator_is_typed_as_arith(self):
        """H-7: mod is checked as arithmetic and infers Num."""
        s = System()
        load_source(
            s,
            """
            (defterm bad-mod (mod "hello" true) :origin "t")
            (defterm ok-mod (mod 10 3) :origin "t")
            """,
        )
        self.assertIn("bad-mod", s.engine.dsl.typing.errors)
        self.assertNotIn("ok-mod", s.engine.dsl.typing.errors)
        self.assertEqual(s.engine.dsl.typing.nodes["ok-mod"].type, NUM)

    def test_nominality_preserved_in_if_and_record_get(self):
        """H-8: nominal types are not erased through if or anonymous record get."""
        s = System()
        load_source(
            s,
            """
            (deftype Severity (one-of note warning error) :origin "t")
            (deftype Serious (one-of warning error :of Severity) :origin "t")
            (deftype Color (one-of red blue) :origin "t")
            (fact a warning :type Serious :origin "t")
            (fact b note :type Severity :origin "t")
            (defterm paint :type (-> Color Bool) :origin "t")
            (defterm bad-if (paint (if true a b)) :origin "t")

            (deftype Score Num :origin "t")
            (deftype Age Num :origin "t")
            (fact sc 10 :type Score :origin "t")
            (defterm takes-age :type (-> Age Bool) :origin "t")
            (defterm bad-rec (takes-age (get (:x sc) :x)) :origin "t")
            """,
        )
        self.assertIn("bad-if", s.engine.dsl.typing.errors)
        self.assertIn("bad-rec", s.engine.dsl.typing.errors)

    def test_infer_signature_patterns_ordered_enums_and_symbolic_derives(self):
        """H-9: constructor patterns, ordered-enum comparisons in rules, and irreducible symbolic derives."""
        s = System()
        load_source(
            s,
            """
            (deftype Nat Sym :origin "t")
            (defterm zero :type Nat :origin "t")
            (defterm succ :type (-> Nat Nat) :origin "t")
            (derive one (succ zero) :type Nat)
            (defterm pred :origin "t")
            (axiom pred-succ (= (pred (succ ?n)) ?n) :origin "t")
            (defterm p1 (pred (succ zero)) :origin "t")

            (deftype Severity (one-of note warning error) :order (note < warning < error) :origin "t")
            (defterm is-severe :origin "t")
            (axiom is-severe-def (= (is-severe ?s) (> ?s note)) :origin "t")
            (defterm sev-check (is-severe error) :origin "t")
            """,
        )
        self.assertEqual(s.engine.dsl.typing.errors, {})


class TestDslLoaderTyping(unittest.TestCase):
    """C-3, C-5, H-1, H-3, H-4, H-5, H-6."""

    def test_infer_function_does_not_overwrite_builtin_operators(self):
        """C-3: rewrite axiom heading with + or not does not hijack built-in typing."""
        s = System()
        load_source(
            s,
            """
            (defterm zero :origin "t")
            (axiom add-id (= (+ ?n zero) ?n) :origin "t")
            (derive sum-ok (+ 1 2))
            (axiom dbl-neg (= (not (not ?p)) ?p) :origin "t")
            (derive neg-ok (not false))
            """,
        )
        self.assertNotIn("sum-ok", s.engine.dsl.typing.errors)
        self.assertNotIn("neg-ok", s.engine.dsl.typing.errors)

    def test_check_parts_unwraps_quote_and_handles_computed_exprs(self):
        """C-5: quoted lists/records and computed list/record expressions type-check accurately."""
        s = System()
        load_source(
            s,
            """
            (deftype PosNum Num :where (> ?x 0) :origin "t")
            (deftype Pair (Record :a PosNum :b PosNum) :origin "t")
            (fact bad-pair (quote (:a -5 :b -10)) :type Pair :origin "t")
            (fact ok-list (quote (1 2 3)) :type (List Num) :origin "t")
            (defterm ok-rec-expr (:a (+ 1 2) :b (* 3 4)) :type Pair :origin "t")
            (defterm mk-list :type (-> Num (List Num)) :origin "t")
            (defterm ok-call-list (mk-list 5) :type (List Num) :origin "t")
            """,
        )
        self.assertIn("bad-pair", s.engine.dsl.typing.errors)
        self.assertNotIn("ok-list", s.engine.dsl.typing.errors)
        self.assertNotIn("ok-rec-expr", s.engine.dsl.typing.errors)
        self.assertNotIn("ok-call-list", s.engine.dsl.typing.errors)

    def test_type_derive_antecedent_uses_derive_using_scope(self):
        """H-1: rule outcome evaluates antecedent under the derive's :using scope, not global scope."""
        s = System()
        load_source(
            s,
            """
            (defterm flag :origin "t")
            (axiom w1 (= (flag ?x) false) :origin "w1")
            (axiom w2 (= (flag ?x) true) :origin "w2")
            (axiom rule (implies (flag ?x) (= ?x 1)) :origin "r")
            (derive d1 rule :bind ((?x 1)) :using (w2) :expect fired)
            (derive d2 rule :bind ((?x 2)) :using (w2) :expect violated)
            (derive d3 rule :bind ((?x 2)) :using (w1) :expect vacuous)
            """,
        )
        self.assertEqual(s.engine.dsl.typing.outcomes["d1"], "fired")
        self.assertEqual(s.engine.dsl.typing.outcomes["d2"], "violated")
        self.assertEqual(s.engine.dsl.typing.outcomes["d3"], "vacuous")

    def test_check_chain_computed_enum_and_union_refinements(self):
        """H-3: computed defterm of enum type evaluates cleanly; union refinements are enforced."""
        s = System()
        load_source(
            s,
            """
            (deftype Severity (one-of note warning error) :origin "t")
            (defterm comp-sev (if true warning note) :type Severity :origin "t")
            (deftype PosNum Num :where (> ?x 0) :origin "t")
            (fact bad-union -5 :type (union PosNum Str) :origin "t")
            (fact ok-union 5 :type (union PosNum Str) :origin "t")
            (fact ok-union-str "hi" :type (union PosNum Str) :origin "t")
            """,
        )
        self.assertNotIn("comp-sev", s.engine.dsl.typing.errors)
        self.assertIn("bad-union", s.engine.dsl.typing.errors)
        self.assertNotIn("ok-union", s.engine.dsl.typing.errors)
        self.assertNotIn("ok-union-str", s.engine.dsl.typing.errors)

    def test_narrows_multi_hop_subset_enum_and_refinement(self):
        """H-4: 2-level subset enums and nested refinements accept their valid members."""
        s = System()
        load_source(
            s,
            """
            (deftype Severity (one-of note warning error) :origin "t")
            (deftype Serious (one-of warning error :of Severity) :origin "t")
            (deftype Fatal (one-of error :of Serious) :origin "t")
            (fact f-fatal error :type Fatal :origin "t")
            (fact f-bad-fatal note :type Fatal :origin "t")

            (deftype PosNum Num :where (> ?x 0) :origin "t")
            (deftype SmallPos PosNum :where (< ?x 10) :origin "t")
            (fact n 5 :type Num :origin "t")
            (fact sp n :type SmallPos :origin "t")
            """,
        )
        self.assertNotIn("f-fatal", s.engine.dsl.typing.errors)
        self.assertIn("f-bad-fatal", s.engine.dsl.typing.errors)
        self.assertNotIn("sp", s.engine.dsl.typing.errors)

    def test_check_bindings_refinements_subsets_and_axiom_defterm_bind(self):
        """H-5: :bind checks refinements, allows subset enum narrowing, and checks AXIOM/DEFTERM :bind."""
        s = System()
        load_source(
            s,
            """
            (deftype PosNum Num :where (> ?x 0) :origin "t")
            (axiom pos-ax (> ?x -100) :types ((?x PosNum)) :origin "t")
            (derive bad-bind pos-ax :bind ((?x -5)))
            (derive ok-bind pos-ax :bind ((?x 5)))

            (deftype Severity (one-of note warning error) :origin "t")
            (deftype Serious (one-of warning error :of Severity) :origin "t")
            (axiom ser-ax (= ?s ?s) :types ((?s Serious)) :origin "t")
            (derive ok-ser-bind ser-ax :bind ((?s error)))
            (derive bad-ser-bind ser-ax :bind ((?s note)))

            (deftype Score Num :origin "t")
            (deftype Age Num :origin "t")
            (fact my-age 30 :type Age :origin "t")
            (axiom score-ax (> ?x 0) :types ((?x Score)) :origin "t")
            (defterm bad-term-bind score-ax :bind ((?x my-age)) :origin "t")
            """,
        )
        self.assertIn("bad-bind", s.engine.dsl.typing.errors)
        self.assertNotIn("ok-bind", s.engine.dsl.typing.errors)
        self.assertNotIn("ok-ser-bind", s.engine.dsl.typing.errors)
        self.assertIn("bad-ser-bind", s.engine.dsl.typing.errors)
        self.assertIn("bad-term-bind", s.engine.dsl.typing.errors)

    def test_deftype_subset_enum_qualifies_bare_members_in_module(self):
        """H-6: subset enum in namespaced module qualifies bare member names against parent."""
        s = System()
        load_source(
            s,
            """
            (deftype mod.Severity (one-of note warning error) :origin "t")
            (deftype mod.Serious (one-of warning error :of mod.Severity) :origin "t")
            """,
        )
        self.assertEqual(s.engine.dsl.typing.errors, {})
        self.assertEqual(s.engine.dsl.typing.types["mod.Serious"].members, ("mod.warning", "mod.error"))


class TestOperatorsLangAndAst(unittest.TestCase):
    """H-10, H-11, H-12, H-13."""

    def test_typed_order_rejects_unordered_enums_and_bool_vs_num(self):
        """H-10: unordered enum members and bool-vs-num raise TypeError under < / >."""
        s = System()
        load_source(
            s,
            """
            (deftype Color (one-of red blue) :origin "t")
            (deftype Shape (one-of circle square) :origin "t")
            """,
        )
        with self.assertRaises(TypeError):
            s.evaluate(PGStringParser.translate("(< blue red)"))
        with self.assertRaises(TypeError):
            s.evaluate(PGStringParser.translate("(< circle red)"))
        with self.assertRaises(TypeError):
            s.evaluate(PGStringParser.translate("(< true 2)"))

    def test_typed_equal_add_and_match_type_safety(self):
        """H-11: tuple/list consistency for =, !=, +; nested bool/int; match() bool/int."""
        s = System()
        load_source(
            s,
            """
            (fact xs (1 2 3) :origin "t")
            (defterm ys (quote (1 2 3)) :origin "t")
            """,
        )
        self.assertTrue(s.evaluate(PGStringParser.translate("(= xs ys)")))
        self.assertFalse(s.evaluate(PGStringParser.translate("(!= xs ys)")))
        self.assertEqual(s.evaluate(PGStringParser.translate("(+ xs ys)")), [1, 2, 3, 1, 2, 3])
        self.assertFalse(s.evaluate(PGStringParser.translate("(= (quote (true)) (quote (1)))")))
        self.assertIsNone(match(0, False))
        self.assertIsNone(match([Symbol("?x"), Symbol("?x")], [True, 1]))

    def test_get_keyword_and_colon_prefixed_string_values(self):
        """H-12: colon-prefixed string literals in directive body don't collide with keywords."""
        expr = PGStringParser.translate('(fact k ":origin" :origin "real")')
        self.assertEqual(get_keyword(expr, ":origin"), "real")
        s = System()
        load_source(s, '(defterm kw ":bind" :origin "t")')
        self.assertEqual(s.terms["kw"].definition, ":bind")

    def test_ast_parse_directive_extracts_compound_type_and_bind_deps(self):
        """H-13: parse_directive extracts symbols from compound :type, :types, DEFTYPE, and :bind."""
        d1 = parse_directive(PGStringParser.translate('(fact xs (quote (note)) :type (List Severity) :origin "t")'))
        self.assertIn("Severity", d1.dep_names)

        d2 = parse_directive(PGStringParser.translate('(deftype Serious (one-of warning :of Severity) :origin "t")'))
        self.assertIn("Severity", d2.dep_names)

        d3 = parse_directive(PGStringParser.translate('(axiom ax (= ?x ?x) :types ((?x (List Severity))) :origin "t")'))
        self.assertIn("Severity", d3.dep_names)

        d4 = parse_directive(PGStringParser.translate('(defterm t1 ax :bind ((?x my-fact)) :origin "t")'))
        self.assertIn("my-fact", d4.dep_names)


if __name__ == "__main__":
    unittest.main()
