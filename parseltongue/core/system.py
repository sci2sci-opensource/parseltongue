"""
Parseltongue System — composes Engine with defaults, serialization, and introspection.
"""

import logging
from typing import Callable, Self

from .atoms import SILENCE, Evidence, Symbol

# from .engine import Engine, Fact
from .coverage import default_coverage_providers
from .default_system_settings import DEFAULT_OPERATORS, ENGINE_DOCS
from .engine import load_source as _engine_load_source
from .engines.engine_stack import Engine, Fact
from .lang import (
    DSL_KEYWORDS,
    LANG_DOCS,
    Axiom,
    Interpreter,
    PGStringParser,
    Rewriter,
    Sentence,
    Term,
    Theorem,
    to_sexp,
)
from .serialization import (
    deserialize_axiom,
    deserialize_fact,
    deserialize_term,
    deserialize_theorem,
    serialize_axiom,
    serialize_fact,
    serialize_term,
    serialize_theorem,
)

log = logging.getLogger("parseltongue")


def effect_identity(fn: Callable) -> str:
    """Which implementation an effect is: its defining module and qualified name."""
    return f"{getattr(fn, '__module__', '?')}:{getattr(fn, '__qualname__', repr(fn))}"


class AbstractSystem(Rewriter, Interpreter):
    """Composes Engine with serialization and introspection. All args required — no defaults."""

    _unresolved: set[str]

    def __init__(
        self,
        initial_env: dict,
        docs: dict,
        overridable: bool,
        strict_derive: bool,
        effects: dict[str, Callable],
        verifier,
        name: str | None = None,
        evidence_verifiers: dict | None = None,
        coverage_providers: dict | None = None,
        engine: "Engine | None" = None,
    ):
        env: dict = {}
        env.update(initial_env)

        if engine is not None:
            # Caller-composed engine (e.g. a derived language's). Its own
            # bindings win; the base operators only fill the gaps.
            self.engine = engine
            for k, v in env.items():
                self.engine.env.setdefault(k, v)
        else:
            self.engine = Engine(
                env,
                overridable=overridable,
                strict_derive=strict_derive,
                verifier=verifier,
                name=name,
                evidence_verifiers=evidence_verifiers,
            )
        # Coverage is introspection, not language — the registry lives on
        # the composition layer, measuring over the engine's state.
        self._coverage_providers: dict = default_coverage_providers()
        if coverage_providers:
            self._coverage_providers.update(coverage_providers)
        self._docs = docs

        self._unresolved = set()
        self._effects = dict(effects)
        #: Effects this system has run, name → effect_identity of the
        #: implementation that ran. None when unknown (a system restored
        #: from a record that predates it).
        self.effects_used: dict[str, str] | None = {}
        self._bind_effects()

    def _bind_effects(self) -> None:
        """Bind each effect into the engine env; every call is recorded in effects_used."""

        def bound(name: str, fn: Callable) -> Callable:
            def run(*args):
                if self.effects_used is not None:
                    self.effects_used[name] = effect_identity(fn)
                return fn(self, *args)

            return run

        for name, fn in self._effects.items():
            self.engine.env[Symbol(name)] = bound(name, fn)

    def register_coverage_provider(self, coverage_type: str, provider) -> None:
        """Register (or replace) the provider measuring one coverage type."""
        self._coverage_providers[coverage_type] = provider

    def coverage(self) -> list:
        """Run every registered coverage provider over the engine's state."""
        out: list = []
        for _type, provider in sorted(self._coverage_providers.items()):
            out.extend(provider.measure(self.engine))
        return out

    @property
    def facts(self):
        return self.engine.facts

    @property
    def axioms(self):
        return self.engine.axioms

    @property
    def theorems(self):
        return self.engine.theorems

    @property
    def terms(self):
        return self.engine.terms

    @property
    def diffs(self):
        return self.engine.diffs

    @property
    def documents(self):
        return self.engine.documents

    def evaluate(self, expr: Sentence, local_env=None) -> Sentence:
        return self.engine.evaluate(expr, local_env)

    def interpret(self, source: str) -> tuple["AbstractSystem", Sentence]:
        from .grammar import read_tokens, tokenize

        tokens = tokenize(source)
        exprs: list = []
        while tokens:
            exprs.append(read_tokens(tokens))
        if not exprs:
            return (self, SILENCE)
        for expr in exprs[:-1]:
            self.engine.dsl.execute_directive(expr)
        last = exprs[-1]
        if isinstance(last, (list, tuple)) and last and last[0] in DSL_KEYWORDS:
            self.engine.dsl.execute_directive(last)
            return (self, SILENCE)
        return (self, self.engine.evaluate(last))

    def set_fact(self, name, value, origin):
        self.engine.set_fact(name, value, origin)

    def verify_manual(self, name, signature: str = "system"):
        self.engine.verify_manual(name, signature=signature)

    def register_document(self, name, text):
        self.engine.register_document(name, text)

    def load_document(self, name, path):
        self.engine.load_document(name, path)

    def introduce_axiom(self, name, wff, origin, using=None):
        return self.engine.introduce_axiom(name, wff, origin, using)

    def introduce_term(self, name, definition, origin):
        return self.engine.introduce_term(name, definition, origin)

    def copy(self, name: str | None = None, overridable: bool | None = None) -> "AbstractSystem":
        """Shallow-copy: new system with independent dicts sharing the same values.

        The copy can accumulate new defterms/axioms without mutating the original.
        Existing entries (env, axioms, terms, theorems, facts, diffs, documents)
        are shared by reference — cheap and correct for read-only parent state.
        """
        from .quote_verifier import QuoteVerifier
        from .quote_verifier.index import DocumentIndex

        clone = object.__new__(type(self))
        clone._coverage_providers = dict(self._coverage_providers)
        clone._unresolved = set(getattr(self, "_unresolved", ()))
        # Clone verifier index so registering documents on clone never mutates original
        cloned_verifier = QuoteVerifier()
        if getattr(self.engine, "_verifier", None) is not None and self.engine.documents:
            cloned_index = DocumentIndex.from_dict(
                self.engine._verifier.index.to_dict(), dict(self.engine.documents)
            )
            cloned_verifier.set_index(cloned_index)
        extra_verifiers = {
            k: v
            for k, v in getattr(self.engine, "_evidence_verifiers", {}).items()
            if k != "doc_quote"
        }
        clone.engine = type(self.engine)(
            env={},
            overridable=overridable if overridable is not None else self.engine.overridable,
            strict_derive=self.engine.strict_derive,
            verifier=cloned_verifier,
            name=name or f"{self.engine.name}.copy",
            evidence_verifiers=extra_verifiers or None,
            dsl_loader_cls=type(self.engine.dsl),
        )
        clone._docs = dict(self._docs)
        # Shallow-copy all engine data dicts (mutate documents in place so DocQuoteEvidenceVerifier stays attached)
        clone.engine.env = dict(self.engine.env)
        clone.engine.axioms = dict(self.engine.axioms)
        clone.engine.terms = dict(self.engine.terms)
        clone.engine.theorems = dict(self.engine.theorems)
        clone.engine.facts = dict(self.engine.facts)
        clone.engine.diffs = dict(self.engine.diffs)
        clone.engine.diff_refs = {k: set(v) for k, v in self.engine.diff_refs.items()}
        clone.engine.documents.update(self.engine.documents)
        clone.engine._entity_aliases = dict(getattr(self.engine, "_entity_aliases", {}))
        clone.engine.dsl.typing = self.engine.dsl.typing.copy()
        clone.engine.dsl._rules = {k: list(v) for k, v in getattr(self.engine.dsl, "_rules", {}).items()}
        clone.engine.dsl._rule_owners = dict(getattr(self.engine.dsl, "_rule_owners", {}))
        clone.engine.dsl._derived = dict(getattr(self.engine.dsl, "_derived", {}))
        # Rebind effects to the clone, not the original
        clone._effects = dict(self._effects)
        clone.effects_used = dict(self.effects_used) if self.effects_used is not None else None
        clone._bind_effects()
        return clone

    def derive(self, name, wff, using, written=None):
        return self.engine.derive(name, wff, using, written)

    def instantiate(self, name, bindings):
        return self.engine.instantiate(name, bindings)

    def retract(self, name):
        self.engine.retract(name)

    def register_diff(self, name, replace, with_):
        self.engine.register_diff(name, replace, with_)

    def eval_diff(self, name):
        return self.engine.eval_diff(name)

    def rederive(self, name):
        self.engine.rederive(name)

    def consistency(self):
        return self.engine.consistency()

    # ----------------------------------------------------------
    # Introspection
    # ----------------------------------------------------------

    def _format_origin(self, origin) -> dict | str:
        if isinstance(origin, Evidence):
            result = {
                "document": origin.document,
                "quotes": origin.quotes,
                "explanation": origin.explanation,
                "verified": origin.verified,
                "verify_manual": origin.verify_manual,
                "grounded": origin.is_grounded,
            }
            if origin.verification:
                result["verification"] = origin.verification
            return result
        return origin

    def provenance(self, name: str) -> dict:
        if name in self.engine.facts:
            return {
                "name": name,
                "type": "fact",
                "origin": self._format_origin(self.engine.facts[name].origin),
            }

        if name in self.engine.axioms:
            ax = self.engine.axioms[name]
            return {
                "name": name,
                "type": "axiom",
                "wff": to_sexp(ax.wff),
                "origin": self._format_origin(ax.origin),
            }

        if name in self.engine.terms:
            term = self.engine.terms[name]
            defn = to_sexp(term.definition) if term.definition is not None else "(forward declaration)"
            return {
                "name": name,
                "type": "term",
                "definition": defn,
                "origin": self._format_origin(term.origin),
            }

        if name in self.engine.theorems:
            thm = self.engine.theorems[name]
            return {
                "name": name,
                "type": "theorem",
                "wff": to_sexp(thm.wff),
                "origin": self._format_origin(thm.origin),
                "derivation_chain": [self.provenance(dep) for dep in thm.derivation],
            }

        if name in self.engine.diffs:
            diff = self.engine.diffs[name]
            result = self.engine.eval_diff(name)
            return {
                "name": name,
                "type": "diff",
                "replace": diff["replace"],
                "with": diff["with"],
                "value_a": result.value_a,
                "value_b": result.value_b,
                "divergences": result.divergences,
                "provenance_a": self.provenance(diff["replace"]),
                "provenance_b": self.provenance(diff["with"]),
            }

        raise KeyError(f"Unknown: {name}")

    def list_axioms(self) -> list[Axiom]:
        result = list(self.engine.axioms.values())
        for ax in result:
            log.info("%s", ax)
        return result

    def list_theorems(self) -> list[Theorem]:
        result = list(self.engine.theorems.values())
        for thm in result:
            log.info("%s", thm)
        return result

    def list_terms(self) -> list[Term]:
        result = list(self.engine.terms.values())
        for term in result:
            log.info("%s", term)
        return result

    def list_facts(self) -> list[Fact]:
        result = list(self.engine.facts.values())
        for fact in result:
            log.info("%s", fact)
        return result

    # ----------------------------------------------------------
    # Serialization
    # ----------------------------------------------------------

    def to_dict(self) -> dict:
        """Serialize system state: terms, facts, axioms, theorems, verifier index."""
        return {
            "terms": {n: serialize_term(t) for n, t in self.engine.terms.items()},
            "facts": {n: serialize_fact(f) for n, f in self.engine.facts.items()},
            "axioms": {n: serialize_axiom(a) for n, a in self.engine.axioms.items()},
            "theorems": {n: serialize_theorem(t) for n, t in self.engine.theorems.items()},
            "diffs": dict(self.engine.diffs),
            "documents": dict(self.engine.documents),
            "verifier_index": self.engine._verifier.index.to_dict(),
            "effects_used": dict(self.effects_used) if self.effects_used is not None else None,
            "typing": self.engine.dsl.typing.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict, **kwargs) -> Self:
        from .quote_verifier import QuoteVerifier
        from .quote_verifier.index import DocumentIndex

        documents = data.get("documents", {})

        # Restore verifier with pre-built index if available
        verifier = None
        if "verifier_index" in data:
            index = DocumentIndex.from_dict(data["verifier_index"], documents)
            verifier = QuoteVerifier()
            verifier.set_index(index)

        system = cls(verifier=verifier, **kwargs)
        system.engine.terms = {n: deserialize_term(n, d) for n, d in data.get("terms", {}).items()}
        system.engine.facts = {n: deserialize_fact(n, d) for n, d in data.get("facts", {}).items()}
        system.engine.axioms = {n: deserialize_axiom(n, d) for n, d in data.get("axioms", {}).items()}
        system.engine.theorems = {n: deserialize_theorem(n, d) for n, d in data.get("theorems", {}).items()}
        for name, diff in data.get("diffs", {}).items():
            system.engine.register_diff(name, diff["replace"], diff["with"])
        for name, text in documents.items():
            system.engine.register_document(name, text)
        used = data.get("effects_used")
        system.effects_used = dict(used) if isinstance(used, dict) else None
        if "typing" in data:
            from .types import TypeState

            system.engine.dsl.restore_typing(TypeState.from_dict(data["typing"]))
        system._unresolved = system._rebuild_env()
        return system

    def _rebuild_env(self) -> set[str]:
        from dataclasses import replace

        from .atoms import Evidence
        from .lang import EQ

        # Re-verify all evidence and update atoms with verification results
        items: dict[str, Fact | Axiom | Term] = {**self.engine.facts, **self.engine.axioms, **self.engine.terms}
        for name, item in items.items():
            if isinstance(item.origin, Evidence):
                verified_ev = self.engine._verify_evidence(item.origin, caller=name)
                if verified_ev is not item.origin:
                    updated = replace(item, origin=verified_ev)
                    if name in self.engine.facts:
                        self.engine.facts[name] = updated  # type: ignore[assignment]
                    elif name in self.engine.axioms:
                        self.engine.axioms[name] = updated  # type: ignore[assignment]
                    elif name in self.engine.terms:
                        self.engine.terms[name] = updated  # type: ignore[assignment]

        for name, fact in self.engine.facts.items():
            self.engine.env[Symbol(name)] = fact.wff

        for _name, axiom in self.engine.axioms.items():
            wff = axiom.wff
            if isinstance(wff, (list, tuple)) and len(wff) == 3 and wff[0] == EQ and isinstance(wff[1], Symbol):
                try:
                    self.engine.env[wff[1]] = self.engine.evaluate(wff[2])
                except (NameError, TypeError):
                    pass

        remaining = {n for n, t in self.engine.terms.items() if t.definition is not None}
        for _ in range(len(remaining) + 1):
            progress = False
            for name in list(remaining):
                try:
                    defn = self.engine.terms[name].definition
                    assert defn is not None  # filtered by remaining set
                    val = self.engine.evaluate(defn)
                    self.engine.env[Symbol(name)] = val
                    remaining.discard(name)
                    progress = True
                except (NameError, TypeError, KeyError):
                    pass
            if not remaining or not progress:
                break

        if remaining:
            log.warning("_rebuild_env: %d unresolved terms: %s", len(remaining), ", ".join(sorted(remaining)))

        return remaining

    # ----------------------------------------------------------
    # Display
    # ----------------------------------------------------------

    def doc(self) -> str:
        all_docs = {**LANG_DOCS, **self._docs}
        lines = ["Parseltongue System Documentation", "=" * 40]

        categories: dict[str, list] = {}
        documented = set()
        for sym in self.engine.env:
            if isinstance(sym, Symbol) and sym in all_docs:
                d = all_docs[sym]
                categories.setdefault(d["category"], []).append((sym, d))
                documented.add(sym)

        for sym, d in all_docs.items():
            if sym not in documented and d["category"] in ("special", "directive", "structural", "keyword"):
                categories.setdefault(d["category"], []).append((sym, d))
                documented.add(sym)

        order = ["special", "arithmetic", "comparison", "logic", "directive", "structural", "keyword"]
        titles = {
            "special": "Special Forms",
            "arithmetic": "Arithmetic Operators",
            "comparison": "Comparison Operators",
            "logic": "Logic Operators",
            "directive": "DSL Directives",
            "structural": "Structural",
            "keyword": "Keyword Arguments",
        }
        all_cats = order + [c for c in categories if c not in order]

        for cat in all_cats:
            entries = categories.get(cat, [])
            if not entries:
                continue
            title = titles.get(cat, cat.replace("_", " ").title())
            lines += ["", f"  {title}", f"  {'-' * len(title)}"]
            for sym, d in entries:
                lines.append(f"    {sym}")
                lines.append(f"      {d['description'].split(chr(10))[0]}")
                lines.append(f"      Example: {d['example']}")
                if "expected" in d:
                    lines.append(f"      => {d['expected']}")
                if "patterns" in d:
                    lines.append("      Patterns:")
                    for pattern in d["patterns"]:
                        for pline in pattern.split("\n"):
                            lines.append(f"        {pline}")
                        lines.append("")

        return "\n".join(lines)

    def state(self) -> str:
        lines = []
        if self.engine.facts:
            lines += ["  Facts", "  -----"]
            lines += [f"    {n} = {f.wff}" for n, f in self.engine.facts.items()]
        if self.engine.terms:
            lines += ["", "  Terms", "  -----"]
            for n, t in self.engine.terms.items():
                defn = to_sexp(t.definition) if t.definition is not None else "(forward declaration)"
                lines.append(f"    {n} := {defn}")
        if self.engine.axioms:
            lines += ["", "  Axioms", "  ------"]
            lines += [f"    {n}: {to_sexp(a.wff)}" for n, a in self.engine.axioms.items()]
        if self.engine.theorems:
            lines += ["", "  Theorems", "  --------"]
            for n, thm in self.engine.theorems.items():
                lines.append(f"    {n}: {to_sexp(thm.wff)}  [from: {', '.join(thm.derivation)}]")
        if self.engine.diffs:
            lines += ["", "  Diffs", "  -----"]
            lines += [f"    {n}: {p['replace']} vs {p['with']}" for n, p in self.engine.diffs.items()]
        return "\n".join(lines) if lines else "  (empty)"

    def __repr__(self):
        e = self.engine
        return (
            f"System[{e.name}]({len(e.axioms)} axioms, "
            f"{len(e.theorems)} theorems, "
            f"{len(e.terms)} terms, "
            f"{len(e.facts)} facts, "
            f"{len(e.diffs)} diffs, "
            f"{len(e.documents)} docs)"
        )


class DefaultSystem(AbstractSystem):
    """System with default operators and docs. The standard entry point."""

    def __init__(
        self,
        overridable: bool = False,
        initial_env: dict | None = None,
        docs: dict | None = None,
        strict_derive: bool = True,
        effects: dict[str, Callable] | None = None,
        verifier=None,
        name: str | None = None,
        evidence_verifiers: dict | None = None,
        coverage_providers: dict | None = None,
        engine: "Engine | None" = None,
    ):
        super().__init__(
            initial_env=initial_env if initial_env is not None else DEFAULT_OPERATORS,
            docs=docs if docs is not None else ENGINE_DOCS,
            overridable=overridable,
            strict_derive=strict_derive,
            effects=effects or {},
            verifier=verifier,
            name=name,
            evidence_verifiers=evidence_verifiers,
            coverage_providers=coverage_providers,
            engine=engine,
        )


class EmptySystem(AbstractSystem):
    """System with no operators — a blank slate."""

    def __init__(
        self,
        overridable: bool = False,
        initial_env: dict | None = None,
        docs: dict | None = None,
        strict_derive: bool = True,
        effects: dict[str, Callable] | None = None,
        verifier=None,
        name: str | None = None,
        evidence_verifiers: dict | None = None,
        coverage_providers: dict | None = None,
        engine: "Engine | None" = None,
    ):
        super().__init__(
            initial_env=initial_env if initial_env is not None else {},
            docs=docs if docs is not None else {},
            overridable=overridable,
            strict_derive=strict_derive,
            effects=effects or {},
            verifier=verifier,
            name=name,
            evidence_verifiers=evidence_verifiers,
            coverage_providers=coverage_providers,
            engine=engine,
        )


# Backward-compatible alias — System() gives DefaultSystem
System = DefaultSystem


def load_source(system: AbstractSystem, source: str):
    _engine_load_source(system.engine, source)
