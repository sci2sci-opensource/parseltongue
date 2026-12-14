"""TDD regression tests for Batch A (Medium + Low sweep):
M-3, M-5, M-6, M-8, M-9, M-16 (multi-claim), M-32, M-33, L-3, L-4, L-7 (StringMorphism).
"""

import unittest
from pathlib import Path

from parseltongue.core import System, load_source
from parseltongue.core.atoms import CorpusSource, Evidence, QueryClaim, Symbol
from parseltongue.core.grammar import ParseltongueGrammar, atom, tokenize
from parseltongue.core.lang import ClauseMorphism
from parseltongue.core.loader.loader import Loader
from parseltongue.core.morphism import StringMorphism
from parseltongue.core.py_structure import py_structure
from parseltongue.core.serialization import deserialize_evidence, serialize_evidence
from parseltongue.core.types import TypeState, _keyword_list, parse_type


class TestBatchA(unittest.TestCase):
    def test_m3_keyword_list_rejects_non_identifier_colon_strings(self):
        """M-3: _keyword_list must not misclassify (':80' 'http') or duplicate keys as a Record."""
        self.assertFalse(_keyword_list([":80", "http"]))
        self.assertFalse(_keyword_list([":", "val"]))
        self.assertFalse(_keyword_list(["://host", "val"]))
        self.assertFalse(_keyword_list([":a", 1, ":a", 2]))
        self.assertTrue(_keyword_list([":host", "localhost", ":port", 80]))

    def test_m5_retract_referenced_deftype_survives_serialization(self):
        """M-5: Retracting a referenced deftype must not crash TypeState.to_dict -> from_dict."""
        s = System()
        load_source(
            s,
            """
            (deftype Base Num :origin "o")
            (deftype Derived Base :origin "o")
            (fact x 42 :type Base :origin "o")
            """,
        )
        s.retract("Base")
        data = s.to_dict()
        s2 = System.from_dict(data)
        self.assertIn("Derived", s2.engine.dsl.typing.types)
        self.assertIn("x", s2.facts)

    def test_m6_bind_members_respects_overridable_false(self):
        """M-6: deftype (one-of ...) must not silently overwrite an existing fact when overridable=False."""
        s = System(overridable=False)
        load_source(s, '(fact red 999 :origin "o")')
        with self.assertRaises(ValueError):
            load_source(s, '(deftype Color (one-of red green) :origin "o")')

    def test_m8_clause_morphism_preserves_evidence_metadata_and_handles_short_forms(self):
        """M-8: ClauseMorphism preserves explanation/verify_manual/signature/verification and guards short forms."""
        ev = Evidence(
            document="doc.txt",
            quotes=["hello"],
            explanation="grounded quote",
            verification=[{"quote": "hello", "verified": True}],
            verified=False,
            verify_manual=True,
            signature="alice",
        )
        self.assertTrue(ev.is_grounded)
        sexp = ClauseMorphism.transform(ev)
        ev2 = ClauseMorphism.inverse(sexp)
        self.assertIsInstance(ev2, Evidence)
        self.assertEqual(ev2.explanation, "grounded quote")
        self.assertTrue(ev2.verify_manual)
        self.assertEqual(ev2.signature, "alice")
        self.assertEqual(ev2.verification, [{"quote": "hello", "verified": True}])
        self.assertTrue(ev2.is_grounded)

        # Short malformed forms must not raise IndexError
        short = [Symbol("fact"), "x"]
        self.assertEqual(ClauseMorphism.inverse(short), short)

    def test_m9_py_structure_spreads_annotated_members_and_reassignment(self):
        """M-9: py_structure resolves dict spreads, annotated/unpacked class members, and last assignment."""
        src = """
BASE = {"a": 1, "b": 2}
MERGED = {**BASE, "c": 3}

X = [1, 2]
X = [3, 4, 5]

class C:
    A = 1
    B: int = 2
    C, D = 3, 4
"""
        self.assertEqual(py_structure(src, "keys", "MERGED"), ["'a'", "'b'", "'c'"])
        self.assertEqual(py_structure(src, "items", "X"), ["3", "4", "5"])
        self.assertEqual(py_structure(src, "members", "C"), ["A", "B", "C", "D"])

    def test_m16_serialize_evidence_preserves_multi_claim_corpus_query(self):
        """M-16: serialize_evidence/deserialize_evidence preserves heterogeneous multi-claim corpus_query."""
        ev = Evidence(
            source=CorpusSource(pattern="src/*.py", excludes=("tests/",)),
            claims=(
                QueryClaim(query='(re "md5")', polarity="absent", satisfies=None),
                QueryClaim(query='(re "open\\(")', polarity="forall", satisfies='(re "with ")'),
            ),
            verified=True,
            type="corpus_query",
        )
        ev2 = deserialize_evidence(serialize_evidence(ev))
        self.assertEqual(len(ev2.claims), 2)
        self.assertEqual(ev2.claims[0].polarity, "absent")
        self.assertIsNone(ev2.claims[0].satisfies)
        self.assertEqual(ev2.claims[1].polarity, "forall")
        self.assertEqual(ev2.claims[1].satisfies, '(re "with ")')

    def test_m32_grammar_unterminated_string_concat_inf_nan_and_trailing_tokens(self):
        """M-32: grammar rejects unterminated strings & trailing tokens, splits foo"bar", keeps inf/nan as Symbol."""
        with self.assertRaises(SyntaxError):
            tokenize('"unterminated')
        self.assertEqual(tokenize('foo"bar"'), ["foo", '"bar"'])
        self.assertIsInstance(atom("inf"), Symbol)
        self.assertIsInstance(atom("nan"), Symbol)
        self.assertIsInstance(atom("-inf"), Symbol)
        with self.assertRaises(SyntaxError):
            ParseltongueGrammar.dec("(+ 1 2) trailing")

    def test_m32_an_infinite_float_reads_back_as_written(self):
        """M-32: with inf a symbol, an infinite float is written as a literal that reads back as the float."""
        for value in (float("inf"), float("-inf")):
            back = ParseltongueGrammar.dec(ParseltongueGrammar.enc([Symbol("x"), value]))
            self.assertEqual(back[1], value)
            self.assertIsInstance(back[1], float)

    def test_m33_std_cons_prepend_and_heterogeneous_apply_and_export_base(self):
        """M-33: lists.cons preserves callable head without executing; apply accepts heterogeneous multi-arg fn."""
        core_dir = str(Path(__file__).resolve().parent.parent)
        import tempfile, shutil

        tmpdir = tempfile.mkdtemp(prefix="pg_stab_a_")
        try:
            p = Path(tmpdir) / "t.pltg"
            p.write_text(
                '(import (quote std.lists))\n'
                '(import (quote std.higher_order))\n'
                '(defterm pair-fn :type (-> Num Str Bool) :origin "o")\n'
                '(defterm applied (std.higher_order.apply pair-fn 1 "hi") :type Bool :origin "o")\n'
                '(derive cons-plus (std.lists.cons + 1 2)\n'
                '    :using (std.lists.cons std.lists.cons-base std.lists.cons-step\n'
                '            std.lists.cons-prepend std.lists.cons-prepend-rule))\n'
            )
            s = Loader(lib_paths=[core_dir]).load_main(str(p))
            # Heterogeneous apply must not raise a type error
            self.assertNotIn("applied", s.engine.dsl.typing.errors)
            # (cons + 1 2) must return a list starting with Symbol('+'), NOT execute (+ 1 2) => 3
            res = s.engine.dsl._derived["cons-plus"]
            self.assertIsInstance(res, (list, tuple))
            self.assertEqual(len(res), 3)
            self.assertEqual(res[0], Symbol("+"))
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_l3_parse_type_rejects_standalone_rest(self):
        """L-3: parse_type rejects standalone top-level (Rest Num)."""
        ts = TypeState()
        res = parse_type([Symbol("Rest"), Symbol("Num")], ts.types)
        self.assertIsInstance(res, str)
        # Inside (-> (Rest Num) Num) it must still succeed
        ok = parse_type([Symbol("->"), [Symbol("Rest"), Symbol("Num")], Symbol("Num")], ts.types)
        self.assertNotIsInstance(ok, str)

    def test_l4_dsl_loader_load_source_handles_leading_atom(self):
        """L-4: DslLoader.load_source executes directives even when preceded by a bare atom."""
        s = System()
        s.engine.dsl.load_source('42\n(fact a 10 :origin "o")\n')
        self.assertIn("a", s.facts)
        self.assertEqual(s.facts["a"].wff, 10)

    def test_l7_string_morphism_parse_errors_initialized(self):
        """L-7: StringMorphism.parse_errors exists before transform() is called."""
        sm = StringMorphism(ParseltongueGrammar.grammar)
        self.assertEqual(sm.parse_errors, [])


if __name__ == "__main__":
    unittest.main()
