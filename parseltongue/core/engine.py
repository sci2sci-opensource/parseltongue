"""
Parseltongue Engine — evaluation core.

Accepts an env dict and provides: evaluation, rewriting, derivation,
diffs, consistency checking, document management (direct registration,
loading from files, and ground-truth indexing for evidence verification),
evidence verification, and DSL loading.

TODO: Engine uses isinstance(x, (list, tuple)) throughout as a mechanical
fix for grammar returning tuples. Should instantiate lang-level rewriters
(match/substitute/free_vars) properly instead of duck-typing both containers.
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Callable, Protocol, runtime_checkable

from .atoms import (
    EVIDENCE_TYPE_CORPUS_QUERY,
    EVIDENCE_TYPE_DOC_QUOTE,
    SILENCE,
    WFF,
    Evidence,
    QueryClaim,
    Silence,
    Symbol,
)
from .dsl_loader import DslLoader
from .lang import (
    DELEGATE,
    EQ,
    IF,
    KW_BIND,
    LET,
    PROJECT,
    QUOTE,
    SCOPE,
    SELF,
    SPECIAL_FORMS,
    STRICT,
    Axiom,
    Executor,
    PGStringParser,
    Rewriter,
    Sentence,
    Term,
    Theorem,
    free_vars,
    get_keyword,
    match,
    substitute,
    to_sexp,
)
from .quote_verifier import QuoteVerifier
from .quote_verifier.evidence_verifiers import DocQuoteEvidenceVerifier, DocumentCorpusVerifier, EvidenceVerifier

log = logging.getLogger("parseltongue")


# ============================================================
# Consistency classification
# ============================================================


class IssueType(StrEnum):
    """Types of consistency issues (errors — break consistent=True)."""

    UNVERIFIED_EVIDENCE = "unverified_evidence"
    NO_EVIDENCE = "no_evidence"
    POTENTIAL_FABRICATION = "potential_fabrication"
    DIFF_DIVERGENCE = "diff_divergence"
    DIFF_VALUE_DIVERGENCE = "diff_value_divergence"
    ABSENCE_VIOLATED = "absence_violated"
    OBLIGATION_VIOLATED = "obligation_violated"
    TYPE_ERROR = "type_error"
    UNMET_EXPECTATION = "unmet_expectation"


class WarningType(StrEnum):
    """Types of consistency warnings (noted but don't break consistency)."""

    MANUALLY_VERIFIED = "manually_verified"
    DIFF_CONTAMINATION = "diff_contamination"
    CONFOUNDED_EVIDENCE = "confounded_evidence"
    VACUOUS_RULE = "vacuous_rule"


def _evidence_quote_provenance(engine, root: str) -> dict[tuple[str, str], set[str]]:
    """Collect transitive doc-quote evidence reachable from one diff side.

    Keys include the document as well as the quote: identical text in two
    independent documents is not shared evidence. Values record the entities
    through which the evidence enters the side's proof graph.
    """
    found: dict[tuple[str, str], set[str]] = {}
    pending = [root]
    visited: set[str] = set()

    while pending:
        name = pending.pop()
        name = engine._entity_aliases.get(name, name)
        if name in visited:
            continue
        visited.add(name)

        item = None
        expr = None
        dependencies: list[str] = []
        for store_name in ("facts", "axioms", "theorems", "terms"):
            store = getattr(engine, store_name)
            if name not in store:
                continue
            item = store[name]
            if store_name == "terms":
                expr = item.definition
            else:
                expr = item.wff
            if store_name == "theorems":
                dependencies.extend(str(dep) for dep in item.derivation)
            if store_name == "axioms":
                dependencies.extend(item.using)
            break

        if item is not None:
            origin = item.origin
            if isinstance(origin, Evidence) and origin.type == EVIDENCE_TYPE_DOC_QUOTE:
                for quote in origin.quotes:
                    found.setdefault((origin.document, quote), set()).add(name)
            if expr is not None:
                dependencies.extend(engine._expr_symbols(expr))
        elif name in engine.diffs:
            diff = engine.diffs[name]
            dependencies.extend((diff["replace"], diff["with"]))

        for dependency in dependencies:
            canonical = engine._entity_aliases.get(dependency, dependency)
            if canonical not in visited:
                pending.append(canonical)

    return found


def _confounded_quote_pairs(
    replace_quotes: dict[tuple[str, str], set[str]],
    with_quotes: dict[tuple[str, str], set[str]],
) -> list[tuple[str, str, str]]:
    """Return same-document quote pairs where either quote contains the other."""
    pairs = set()
    for replace_document, replace_quote in replace_quotes:
        if not replace_quote:
            continue
        for with_document, with_quote in with_quotes:
            if replace_document != with_document or not with_quote:
                continue
            if replace_quote in with_quote or with_quote in replace_quote:
                pairs.add((replace_document, replace_quote, with_quote))
    return sorted(pairs)


def _corpus_counter_examples(origin: Evidence) -> list | None:
    """Counter-examples from a checked-and-refuted corpus_query evidence.

    Returns None when the evidence is not a corpus claim or was never
    checked against a corpus (empty verification payload) — the generic
    unverified-evidence path applies then. Returns the (possibly empty)
    list of (doc, line, context) rows only for a claim a verifier refuted.
    """
    if origin.type != EVIDENCE_TYPE_CORPUS_QUERY or not origin.verification:
        return None
    refuted = [r for r in origin.verification if isinstance(r, dict) and not r.get("verified", False)]
    if not refuted:
        return None
    examples = [ce for r in refuted for ce in r.get("counter_examples", [])]
    return examples if examples else None


def reverify_evidence(engine, evidence_type: str) -> int:
    """Re-ground every origin of one evidence type via the engine's registry.

    Called after a verifier is registered for a type that was unverifiable
    when the directives executed (e.g. corpus claims grounded by a bench).
    Returns the number of store keys whose directive origin changed. Aliases
    count separately because each sharing key is updated.
    """
    changed = 0
    # Import aliases bind multiple store keys to one frozen directive.
    # Re-verify each directive once and reuse the replacement under every
    # sharing key; replacing each key independently would split the alias
    # identity and make later identity-aware operations update only one name.
    replacements: dict[int, tuple[Fact | Axiom | Theorem | Term, Fact | Axiom | Theorem | Term]] = {}
    for store in (engine.facts, engine.axioms, engine.theorems, engine.terms):
        for name, item in list(store.items()):
            shared = replacements.get(id(item))
            if shared is not None and shared[0] is item:
                replacement = shared[1]
                if replacement is not item:
                    store[name] = replacement
                    changed += 1
                continue
            origin = item.origin
            if isinstance(origin, Evidence) and origin.type == evidence_type:
                # item.name is the directive's canonical name; `name` may be
                # one of several loader-created aliases for the same object.
                new_origin = engine._verify_evidence(origin, caller=item.name)
                if new_origin != origin:
                    replacement = replace(item, origin=new_origin)
                    replacements[id(item)] = (item, replacement)
                    store[name] = replacement
                    changed += 1
                else:
                    replacements[id(item)] = (item, item)
    return changed


def _corpus_polarity(origin: Evidence) -> str:
    claim = origin.claims[0] if origin.claims else None
    return claim.polarity if isinstance(claim, QueryClaim) else "absent"


def _corpus_reasons(origin: Evidence) -> list[str]:
    """Verifier reasons for an unground corpus claim (e.g. closure failures)."""
    if origin.type != EVIDENCE_TYPE_CORPUS_QUERY:
        return []
    return [
        f"reason: {r['reason']}"
        for r in origin.verification
        if isinstance(r, dict) and not r.get("verified", False) and r.get("reason")
    ]


# ============================================================
# Result Types
# ============================================================


@dataclass(frozen=True)
class Fact(Axiom):
    """A fact: non-parametric axiom — ground truth value with evidence."""


@dataclass
class DiffResult:
    """Result of evaluating a diff between two symbols."""

    name: str
    replace: str
    with_: str
    value_a: Sentence
    value_b: Sentence
    divergences: dict[str, list] = field(default_factory=dict)

    @property
    def empty(self) -> bool:
        return not self.divergences

    @property
    def values_diverge(self) -> bool:
        from .default_system_settings import typed_equal

        return not typed_equal(self.value_a, self.value_b)

    @property
    def diff_contamination_only(self) -> bool:
        """True when all divergences are sibling-diff contamination (no theorem/fact/term/axiom hits)."""
        if self.empty:
            return False
        return all(isinstance(v[0], str) and v[0].startswith("diff(") for v in self.divergences.values())

    def to_dict(self) -> dict:
        from .serialization import serialize_diff_result

        return serialize_diff_result(self)

    @classmethod
    def from_dict(cls, data: dict) -> "DiffResult":
        from .serialization import deserialize_diff_result

        return deserialize_diff_result(data)

    def __str__(self):
        va = to_sexp(self.value_a) if isinstance(self.value_a, (list, Symbol)) else self.value_a
        vb = to_sexp(self.value_b) if isinstance(self.value_b, (list, Symbol)) else self.value_b
        header = f"{self.name}: {self.replace} ({va}) vs {self.with_} ({vb})"
        if self.empty and not self.values_diverge:
            return f"{header} — no divergences"
        if self.empty and self.values_diverge:
            return f"{header} — values differ"
        lines = [header]
        for term, (a, b) in sorted(self.divergences.items()):
            a_s = to_sexp(a) if isinstance(a, (list, Symbol)) else a
            b_s = to_sexp(b) if isinstance(b, (list, Symbol)) else b
            lines.append(f"{term}: {a_s} → {b_s}")
        return "\n".join(lines)


class DiffKeyError(KeyError):
    """A ``KeyError`` raised checking a diff, carrying the ``diff`` it was raised in."""

    def __init__(self, diff: str, replace: str | None, with_: str | None, cause: KeyError):
        self.diff = diff
        reason = cause.args[0] if cause.args else cause
        super().__init__(f"diff '{diff}' (:replace {replace} :with {with_}): {reason}")


def _eval_diffs(engine, names) -> list[DiffResult]:
    """Evaluate the named diffs, ordered by name. A side resolves when the diff
    is checked, so a name the env holds only at run time can be a side; one
    that resolves to nothing raises the ``DiffKeyError`` naming the diff it is in."""
    results = []
    for name in names:
        try:
            results.append(engine.eval_diff(name))
        except KeyError as e:
            params = engine.diffs.get(name, {})
            raise DiffKeyError(name, params.get("replace"), params.get("with"), e) from e
    return sorted(results, key=lambda d: d.name)


@dataclass
class ConsistencyIssue:
    """A single consistency issue."""

    type: IssueType
    items: list

    def to_dict(self) -> dict:
        from .serialization import serialize_consistency_issue

        return serialize_consistency_issue(self)

    @classmethod
    def from_dict(cls, data: dict) -> "ConsistencyIssue":
        from .serialization import deserialize_consistency_issue

        return deserialize_consistency_issue(data)

    def __str__(self):
        labels = {
            IssueType.UNVERIFIED_EVIDENCE: "Unverified evidence",
            IssueType.NO_EVIDENCE: "No evidence provided",
            IssueType.POTENTIAL_FABRICATION: "Potential fabrication",
            IssueType.DIFF_DIVERGENCE: "Diff divergence",
            IssueType.DIFF_VALUE_DIVERGENCE: "Diff value divergence",
            IssueType.ABSENCE_VIOLATED: "Absence violated",
            IssueType.OBLIGATION_VIOLATED: "Obligation violated",
            IssueType.TYPE_ERROR: "Type error",
            IssueType.UNMET_EXPECTATION: "Unmet expectation",
        }
        label = labels.get(self.type, self.type)
        parts = [f"{label}:"]
        if self.type in (IssueType.DIFF_DIVERGENCE, IssueType.DIFF_VALUE_DIVERGENCE):
            for d in self.items:
                for i, line in enumerate(str(d).splitlines()):
                    parts.append(f"    {line}" if i else f"  {line}")
        elif self.type == IssueType.UNVERIFIED_EVIDENCE:
            for item in self.items:
                if isinstance(item, tuple):
                    name, quotes = item
                    parts.append(f"    {name}")
                    for q in quotes or []:
                        parts.append(f"      quote: {q!r}")
                else:
                    parts.append(f"    {item}")
        elif self.type == IssueType.NO_EVIDENCE:
            for item in self.items:
                if isinstance(item, tuple):
                    name, origin = item
                    parts.append(f"    {name} (origin: {origin})")
                else:
                    parts.append(f"    {item}")
        elif self.type in (IssueType.ABSENCE_VIOLATED, IssueType.OBLIGATION_VIOLATED):
            for item in self.items:
                if isinstance(item, (tuple, list)) and len(item) == 2:
                    name, examples = item
                    parts.append(f"    {name}")
                    for ex in examples or []:
                        doc, line, context = (list(ex) + ["", "", ""])[:3]
                        parts.append(f"      {doc}:{line}: {str(context).strip()}")
                else:
                    parts.append(f"    {item}")
        else:
            for item in self.items:
                parts.append(f"    {item}")
        return "\n".join(parts)


@dataclass
class ConsistencyWarning:
    """A single consistency warning."""

    type: WarningType
    items: list[str]
    details: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict:
        from .serialization import serialize_consistency_warning

        return serialize_consistency_warning(self)

    @classmethod
    def from_dict(cls, data: dict) -> "ConsistencyWarning":
        from .serialization import deserialize_consistency_warning

        return deserialize_consistency_warning(data)

    def __str__(self):
        if self.type == WarningType.MANUALLY_VERIFIED:
            return f"Manually verified: {', '.join(self.items)}"
        return f"{self.type}: {', '.join(self.items)}"

    def verbose(self) -> str:
        """Detailed warning with per-item context."""
        if not self.details:
            return str(self)
        lines = [f"{self.type} ({len(self.items)} items):"]
        for item in self.items:
            detail = self.details.get(item)
            if detail:
                lines.append(f"  {item}: {detail}")
            else:
                lines.append(f"  {item}")
        return "\n".join(lines)


@dataclass
class ConsistencyReport:
    """Full consistency report for the system."""

    consistent: bool
    issues: list[ConsistencyIssue] = field(default_factory=list)
    warnings: list[ConsistencyWarning] = field(default_factory=list)

    def to_dict(self) -> dict:
        from .serialization import serialize_consistency_report

        return serialize_consistency_report(self)

    @classmethod
    def from_dict(cls, data: dict) -> "ConsistencyReport":
        from .serialization import deserialize_consistency_report

        return deserialize_consistency_report(data)

    def __str__(self):
        if self.consistent and not self.warnings:
            return "System is fully consistent"
        lines = []
        if self.consistent:
            lines.append("System is consistent")
        else:
            lines.append(f"System inconsistent: {len(self.issues)} issue(s)")
            for issue in self.issues:
                issue_str = str(issue)
                for line in issue_str.splitlines():
                    lines.append(f"  {line}")
        for w in self.warnings:
            lines.append(f"  [warning] {w}")
        return "\n".join(lines)

    def verbose(self) -> str:
        """Full report with detailed warnings."""
        lines = [str(self)]
        if any(w.details for w in self.warnings):
            lines.append("")
            lines.append("  Detailed warnings:")
            for w in self.warnings:
                for line in w.verbose().splitlines():
                    lines.append(f"    {line}")
        return "\n".join(lines)


def _typing_findings(dsl) -> "tuple[list[ConsistencyIssue], list[ConsistencyWarning]]":
    """What the DSL loader's typing found: type errors and unmet expectations
    (issues), and rule applications that were vacuous with no :expect (warnings)."""
    typing = getattr(dsl, "typing", None)
    if typing is None:
        return [], []
    issues: list[ConsistencyIssue] = []
    warnings: list[ConsistencyWarning] = []
    type_errors = [(name, message) for name in sorted(typing.errors) for message in typing.errors[name]]
    if type_errors:
        issues.append(ConsistencyIssue(IssueType.TYPE_ERROR, type_errors))
    unmet = [
        (name, f"expected {expected}, {typing.outcomes[name]}")
        for name, expected in sorted(typing.expectations.items())
        if name in typing.outcomes and typing.outcomes[name] != expected
    ]
    if unmet:
        issues.append(ConsistencyIssue(IssueType.UNMET_EXPECTATION, unmet))
    vacuous = sorted(n for n, o in typing.outcomes.items() if o == "vacuous" and n not in typing.expectations)
    if vacuous:
        warnings.append(
            ConsistencyWarning(
                WarningType.VACUOUS_RULE,
                vacuous,
                {n: "the rule's antecedent is false: it held without being exercised" for n in vacuous},
            )
        )
    return issues, warnings


# ============================================================
# Delegate helpers
# ============================================================


# ============================================================
# Engine Protocol
# ============================================================


@runtime_checkable
class Engine(Rewriter, Executor, Protocol):
    """Protocol describing the engine interface.

    Both ``EngineImpl`` (engine.py) and ``engines.engine_stack.Engine``
    satisfy this protocol. Use ``Engine`` in type hints everywhere;
    instantiate the concrete implementation you need.
    """

    name: str
    dsl: DslLoader  # the engine's DSL loader — parses and executes directives
    axioms: dict[str, Axiom]
    theorems: dict[str, Theorem]
    terms: dict[str, Term]
    facts: dict[str, Fact]
    env: dict
    diffs: dict[str, dict]
    diff_refs: dict[str, set[str]]
    documents: dict[str, str]
    overridable: bool
    strict_derive: bool

    def register_document(self, name: str, text: str) -> None: ...
    def register_entity_alias(self, alias: str, canonical: str) -> None: ...
    def load_document(self, name: str, path: str) -> None: ...
    def set_fact(self, name: str, value: WFF, origin: object) -> None: ...
    def introduce_axiom(self, name: str, wff: object, origin: object, using: list[str] | None = None) -> Axiom: ...
    def introduce_term(self, name: str, definition: object, origin: object) -> Term: ...
    def derive(self, name: str, wff: object, using: list[str], written: list[str] | None = None) -> Theorem: ...
    def register_diff(self, name: str, replace: str, with_: str) -> None: ...
    def eval_diff(self, name: str) -> DiffResult: ...
    def consistency(self, suppress_log: bool = True) -> ConsistencyReport: ...
    def verify_manual(self, name: str, signature: str = "system") -> None: ...
    def instantiate(self, name: str, bindings: dict) -> object: ...
    def retract(self, name: str) -> None: ...
    def rederive(self, name: str) -> None: ...


# ============================================================
# Engine Implementation
# ============================================================


class EngineImpl(Engine):
    """Evaluation engine with document management. No serialization."""

    def __init__(
        self,
        env: dict,
        overridable: bool = False,
        strict_derive: bool = True,
        verifier: QuoteVerifier | None = None,
        name: str | None = None,
        max_eval_depth: int = 10_000,
        evidence_verifiers: "dict[str, EvidenceVerifier] | None" = None,
        dsl_loader_cls: "type[DslLoader]" = DslLoader,
    ):
        self.name: str = name or self._infer_name()
        self.dsl = dsl_loader_cls(self)
        self.axioms: dict[str, Axiom] = {}
        self.theorems: dict[str, Theorem] = {}
        self.terms: dict[str, Term] = {}
        self.facts: dict[str, Fact] = {}
        self.env: dict = dict(env)
        self.diffs: dict[str, dict] = {}
        self.diff_refs: dict[str, set[str]] = {}  # name → diff names that reference it
        self.documents: dict[str, str] = {}
        self._entity_aliases: dict[str, str] = {}
        self._verifier = verifier or QuoteVerifier()
        self._evidence_verifiers: dict[str, EvidenceVerifier] = {
            EVIDENCE_TYPE_DOC_QUOTE: DocQuoteEvidenceVerifier(self._verifier, self.documents),
            EVIDENCE_TYPE_CORPUS_QUERY: DocumentCorpusVerifier(self._verifier.index),
        }
        if evidence_verifiers:
            self._evidence_verifiers.update(evidence_verifiers)
        self.overridable = overridable
        self.strict_derive = strict_derive
        self.max_eval_depth = max_eval_depth
        import sys

        if sys.getrecursionlimit() < max_eval_depth:
            sys.setrecursionlimit(max_eval_depth)

    def register_evidence_verifier(self, evidence_type: str, verifier: "EvidenceVerifier") -> None:
        """Register (or replace) the verifier grounding one evidence type."""
        self._evidence_verifiers[evidence_type] = verifier

    def register_entity_alias(self, alias: str, canonical: str) -> None:
        self._entity_aliases[alias] = canonical
        self._rules_version = getattr(self, "_rules_version", 0) + 1

    def _resolve_entity_alias(self, name: str) -> str:
        seen: set[str] = set()
        while name in self._entity_aliases and name not in seen:
            seen.add(name)
            name = self._entity_aliases[name]
        return name

    def _canonicalize_entity_aliases(self, expr):
        if not self._entity_aliases:
            return expr
        if isinstance(expr, Symbol):
            return Symbol(self._resolve_entity_alias(str(expr)))
        if isinstance(expr, (list, tuple)):
            return [self._canonicalize_entity_aliases(item) for item in expr]
        return expr

    @staticmethod
    def _infer_name() -> str:
        """Infer engine name from instantiation site."""
        import inspect

        for frame in inspect.stack()[2:]:  # skip _infer_name + __init__
            module = frame.filename.rsplit("/", 1)[-1].removesuffix(".py")
            # Skip generic infrastructure — find the real caller
            if module not in ("system", "engine", "abc"):
                cls_name = ""
                local_self = frame[0].f_locals.get("self")
                if local_self is not None:
                    cls_name = type(local_self).__name__
                if cls_name:
                    return f"{cls_name}@{module}:{frame.lineno}"
                return f"{module}:{frame.lineno}"
        return "engine"

    # ----------------------------------------------------------
    # Executor protocol
    # ----------------------------------------------------------

    def execute(self, directive: Sentence) -> Silence:
        """Execute a parsed directive for its side effects."""
        self.dsl.execute_directive(directive)
        return SILENCE

    # ----------------------------------------------------------
    # Document Registry
    # ----------------------------------------------------------

    def register_document(self, name: str, text: str):
        self.documents[name] = text
        self._verifier.index.add(name, text)
        # Corpus claims quantify over the registered documents — a new
        # document changes their closed world, so re-ground them.
        reverify_evidence(self, EVIDENCE_TYPE_CORPUS_QUERY)

    def load_document(self, name: str, path: str):
        with open(path) as f:
            text = f.read()
        self.register_document(name, text)

    # ----------------------------------------------------------
    # Evidence Verification
    # ----------------------------------------------------------

    def _verify_evidence(self, evidence: Evidence, caller: str | None = None) -> Evidence:
        v = self._evidence_verifiers.get(evidence.type)
        if v is None:
            log.warning("No verifier registered for evidence type '%s' — left ungrounded", evidence.type)
            return evidence
        return v.verify(evidence, caller=caller)

    def _lookup(self, name: str) -> Axiom | Theorem | Term | None:
        """Find a named item across all stores."""
        if name in self.facts:
            return self.facts[name]
        if name in self.axioms:
            return self.axioms[name]
        if name in self.theorems:
            return self.theorems[name]
        if name in self.terms:
            return self.terms[name]
        return None

    def verify_manual(self, name: str, signature: str = "system"):
        item = self._lookup(name)
        if item is None:
            raise KeyError(f"Unknown: {name}")

        origin = item.origin
        if isinstance(origin, Evidence):
            explanation = (
                f"{origin.explanation} [Signed: {signature}]" if origin.explanation else f"[Signed: {signature}]"
            )
            new_origin = replace(origin, verify_manual=True, signature=signature, explanation=explanation)
        else:
            base = origin if isinstance(origin, str) else str(origin)
            new_origin = Evidence(
                document="manual",
                quotes=[],
                explanation=f"{base} [Signed: {signature}]",
                verify_manual=True,
                signature=signature,
            )

        # Write back under every key that shares this item (import aliases)
        def _sign_store(store: dict) -> None:
            new_item = None
            for key, value in store.items():
                if value is item:
                    if new_item is None:
                        new_item = replace(value, origin=new_origin)
                    store[key] = new_item

        _sign_store(self.facts)
        _sign_store(self.axioms)
        _sign_store(self.theorems)
        _sign_store(self.terms)

        log.info("'%s' manually marked as grounded", name)

    # ----------------------------------------------------------
    # Evaluation
    # ----------------------------------------------------------

    def evaluate(self, expr: Sentence, local_env=None) -> Sentence:
        """Evaluate an s-expression in the current system."""
        env = {**self.env, **(local_env or {})}
        return self._eval(expr, env)

    def _eval_rewritten(self, expr, env, axiom_scope, restricted):
        """Rewrite an expression then re-evaluate the result."""
        rewritten = self._rewrite(expr, axiom_scope=axiom_scope)
        if rewritten != expr and isinstance(rewritten, (list, tuple)):
            return self._eval(rewritten, env, axiom_scope, restricted)
        return rewritten

    def _axiom_heads(self, axiom_scope=None) -> tuple[set, set]:
        """(head_symbols, var_head_arities) from axiom/theorem LHS patterns.

        Used to skip _rewrite recursion into data whose head has no rules.
        var_head_arities: set of LHS lengths for axioms with ?-var in head
        position (e.g. (map ?f (?x)) has length 3). An expression can only
        match these if its length is in this set.
        Cached per engine; invalidated when axioms/theorems change.
        """
        if axiom_scope is not None:
            heads: set[Symbol] = set()
            var_arities: set[int] = set()
            for rule in axiom_scope:
                wff = rule.wff
                if isinstance(wff, (list, tuple)) and len(wff) == 3 and wff[0] == EQ:
                    lhs = wff[1]
                    if isinstance(lhs, (list, tuple)) and lhs:
                        h = lhs[0]
                        if isinstance(h, Symbol) and str(h).startswith("?"):
                            var_arities.add(len(lhs))
                        else:
                            heads.add(self._canonicalize_entity_aliases(h) if isinstance(h, Symbol) else h)
            return heads, var_arities
        cache_key = (getattr(self, "_rules_version", 0), len(self.axioms), len(self.theorems))
        if getattr(self, "_axiom_heads_cache_key", None) != cache_key:
            heads = set()
            var_arities = set()
            for rule in list(self.axioms.values()) + list(self.theorems.values()):
                wff = rule.wff
                if isinstance(wff, (list, tuple)) and len(wff) == 3 and wff[0] == EQ:
                    lhs = wff[1]
                    if isinstance(lhs, (list, tuple)) and lhs:
                        h = lhs[0]
                        if isinstance(h, Symbol) and str(h).startswith("?"):
                            var_arities.add(len(lhs))
                        else:
                            heads.add(self._canonicalize_entity_aliases(h) if isinstance(h, Symbol) else h)
            self._axiom_heads_cache = (heads, var_arities)
            self._axiom_heads_cache_key = cache_key
        return self._axiom_heads_cache

    def _rewrite_eval_callables(self, expr):
        """Evaluate callable subexpressions in a rewrite result.

        After axiom substitution, expressions like (- 2 1) remain symbolic
        because _rewrite doesn't consult env.  Recurse and evaluate any
        subexpression whose head is a Python callable in self.env with
        fully concrete args.
        """
        if not isinstance(expr, (list, tuple)):
            return expr
        # Recurse first so inner callables reduce before outer ones
        resolved = [self._rewrite_eval_callables(sub) for sub in expr]
        # Now check if this expression itself is a callable with concrete args
        if resolved and isinstance(resolved[0], Symbol) and resolved[0] in self.env and callable(self.env[resolved[0]]):
            args = resolved[1:]
            if all(isinstance(a, (int, float, bool)) for a in args):
                try:
                    return self.env[resolved[0]](*args)
                except Exception:
                    pass
        return resolved

    def _rewrite(self, expr, depth=0, axiom_scope=None, _prev=None):
        """Reduce an expression by applying axioms as rewrite rules.

        Axioms of the form (= LHS RHS) are used left-to-right:
        if expr matches LHS, substitute to get RHS.

        When *axiom_scope* is provided, only those rules are tried;
        otherwise all axioms and theorems in the system are used.
        """
        expr = self._canonicalize_entity_aliases(expr)
        log.info("_rewrite depth=%d expr=%r", depth, expr)
        if depth > 100:
            return expr
        if not isinstance(expr, (list, tuple)):
            return expr

        # (self ...) is an evaluation boundary — contents are evaluated
        # by _eval in the current engine, not rewritten here.
        if expr and expr[0] == SELF:
            return expr

        # Reduce subexpressions first (innermost-first).
        # Skip entirely if head has no axioms — pure data, nothing to rewrite.
        # No axiom LHS starts with a non-Symbol head, so lists/ints/strings
        # as head mean this expression is data — skip immediately.
        heads, var_arities = self._axiom_heads(axiom_scope)
        head = expr[0] if expr else None
        if isinstance(head, Symbol) and str(head) in self._entity_aliases:
            expr = [Symbol(self._entity_aliases[str(head)]), *expr[1:]]
            head = expr[0]
        if not isinstance(head, Symbol):
            return list(expr) if isinstance(expr, tuple) else expr
        if head not in heads:
            if not var_arities or len(expr) not in var_arities:
                return list(expr) if isinstance(expr, tuple) else expr
        expr = [self._rewrite(sub, depth + 1, axiom_scope) for sub in expr]

        # Try axioms and theorems as rewrite rules
        if axiom_scope is not None:
            rules = axiom_scope
        else:
            rules = list(self.axioms.values()) + list(self.theorems.values())
        for rule in rules:
            wff = rule.wff
            if not (isinstance(wff, (list, tuple)) and len(wff) == 3 and wff[0] == EQ):
                continue
            lhs, rhs = self._canonicalize_entity_aliases(wff[1]), wff[2]
            if not isinstance(lhs, (list, tuple)):
                continue
            bindings = match(lhs, expr)
            if bindings is not None:
                result = substitute(rhs, bindings)
                if result == expr or result == _prev:
                    continue  # 1-cycle or 2-cycle — skip
                log.info("_rewrite rule %s: %r -> %r", rule.name, expr, result)
                result = self._rewrite_eval_callables(result)
                return self._rewrite(result, depth + 1, axiom_scope, _prev=expr)

        return expr

    def _eval(self, expr: Sentence, env, axiom_scope=None, restricted=False) -> Sentence:
        log.info("_eval expr=%r restricted=%s", expr, restricted)
        if not hasattr(self, "_eval_trace"):
            self._eval_trace = []
        self._eval_trace.append(expr)
        if len(self._eval_trace) > 200:
            self._eval_trace = self._eval_trace[-100:]
        if isinstance(expr, Symbol):
            canonical = self._resolve_entity_alias(str(expr)) if self._entity_aliases else str(expr)
            if canonical != str(expr):
                expr = Symbol(canonical)
            if expr in env:
                val = env[expr]
                log.info("_eval symbol %r -> %r", expr, val)
                return val
            name = str(expr)
            # In restricted mode, symbols must be in env — no global fallthrough
            if not restricted and name in self.terms:
                defn = self.terms[name].definition
                if defn is not None:
                    return self._eval(defn, env, axiom_scope, restricted)
                return expr  # forward-declared / primitive term
            if not restricted and name in self.theorems:
                return self._eval(self.theorems[name].wff, env, axiom_scope, restricted)
            if self.strict_derive:
                import traceback

                trace_str = "\n".join(f"  [{i}] {t!r}" for i, t in enumerate(self._eval_trace[-20:]))
                stack_str = "".join(traceback.format_stack())
                log.error(
                    "Unresolved symbol: %s (restricted=%s)\n" "  last 20 eval steps:\n%s\n" "  Python stack:\n%s",
                    expr,
                    restricted,
                    trace_str,
                    stack_str,
                )
                raise NameError(
                    f"Unresolved symbol: {expr} — not in :using"
                    if restricted
                    else f"Unresolved symbol: {expr} — not in current system"
                )
        if not isinstance(expr, (list, tuple)):
            return expr
        #
        # if expr == SILENCE:
        #     return expr

        if not expr:
            return []

        head = expr[0]

        # :bind — eval-time parameterisation of terms/theorems
        # Must check before head resolution, which eagerly evaluates definitions.
        # Evaluates binding values. Simple values (non-list) are substituted
        # directly into the body so axiom patterns see concrete values (e.g. 0).
        # Complex values (lists) go into env only — substitute would inline them
        # as raw data that _eval would re-interpret as code.
        if isinstance(head, Symbol) and not str(head).startswith(("?", ":")):
            # O(1) check: :bind is always second-to-last in the expression.
            # Avoids O(n) get_keyword scan on large rewritten expressions.
            bind_raw = expr[-1] if len(expr) >= 3 and expr[-2] == KW_BIND else None
            if bind_raw is not None:
                name = str(head)
                defn = None
                if name in self.terms and self.terms[name].definition is not None:
                    defn = self.terms[name].definition
                elif name in self.theorems:
                    defn = self.theorems[name].wff
                if defn is not None and isinstance(bind_raw, (list, tuple)):
                    sub_bindings = {}  # simple values → substitute into body
                    bind_env = env.copy()
                    for pair in bind_raw:
                        if isinstance(pair, (list, tuple)) and len(pair) >= 2:
                            val = self._eval(pair[1], env, axiom_scope, restricted)
                            bind_env[pair[0]] = val
                            if not isinstance(val, (list, tuple)):
                                sub_bindings[pair[0]] = val
                    bound = substitute(defn, sub_bindings) if sub_bindings else defn
                    return self._eval(bound, bind_env, axiom_scope, restricted)

        if head == IF:
            if len(expr) < 4 or len(expr) % 2 != 0:
                raise SyntaxError(f"if expects an odd number of arguments >= 3: {to_sexp(expr)}")
            for i in range(1, len(expr) - 1, 2):
                if self._eval(expr[i], env, axiom_scope, restricted):
                    return self._eval(expr[i + 1], env, axiom_scope, restricted)
            return self._eval(expr[-1], env, axiom_scope, restricted)

        if head == LET:
            if len(expr) < 3:
                raise SyntaxError(f"let expects bindings and body: {to_sexp(expr)}")
            bindings_expr = expr[1]
            bodies = expr[2:]
            assert isinstance(bindings_expr, (list, tuple)), f"let bindings must be a list, got {type(bindings_expr)}"
            new_env = env.copy()
            if bindings_expr and isinstance(bindings_expr[0], Symbol) and len(bindings_expr) % 2 == 0:
                pairs = [(bindings_expr[i], bindings_expr[i + 1]) for i in range(0, len(bindings_expr), 2)]
            else:
                pairs = []
                for binding in bindings_expr:
                    assert isinstance(binding, (list, tuple)), f"let binding must be a list, got {type(binding)}"
                    pairs.append((binding[0], binding[1]))
            for bname, bval in pairs:
                new_env[bname] = self._eval(bval, new_env, axiom_scope, restricted)
            res: Sentence = []
            for b in bodies:
                res = self._eval(b, new_env, axiom_scope, restricted)
            return res

        if head == QUOTE:
            return expr[1]

        if head == STRICT:
            inner = expr[1]
            # Propagate strict through scope boundaries:
            # (strict (scope name expr ...)) → (scope name (strict expr) ...)
            if isinstance(inner, (list, tuple)) and inner and inner[0] == SCOPE and len(inner) > 2:
                wrapped = [SCOPE, inner[1]] + [[STRICT, arg] for arg in inner[2:]]
                return self._eval(wrapped, env, axiom_scope, restricted)
            return self._eval(inner, env, axiom_scope, restricted)

        if head == SELF:
            # (self expr ...) — evaluate all args in the current engine
            result: Sentence = []
            for arg in expr[1:]:
                result = self._eval(arg, env, axiom_scope, restricted)
            return result

        if head == PROJECT:
            # (project expr) — evaluate expr in current engine (self basis)
            # (project basis expr) — resolve basis to a callable, evaluate expr in that basis
            if len(expr) == 2:
                return self._eval(expr[1], env, axiom_scope, restricted)
            basis = expr[1]
            if basis == SELF:
                return self._eval(expr[2], env, axiom_scope, restricted)
            basis_val = self._eval(basis, env, axiom_scope, restricted)
            if callable(basis_val):
                return basis_val(basis, *expr[2:])
            raise TypeError(f"project basis is not callable: {basis_val!r}")

        if head == DELEGATE:
            # (delegate body :bind (...)) or (delegate pattern body :bind (...))
            # Count nesting depth — each delegate layer = +1 level.
            depth = 0
            delegate_pattern: Sentence | None = None
            e: Sentence = expr
            while isinstance(e, (list, tuple)) and e and e[0] == DELEGATE:
                depth += 1
                if len(e) > 2 and e[2] != KW_BIND:
                    delegate_pattern = e[1]
                    e = e[2]
                else:
                    e = e[1]
            delegate_body: Sentence = e
            binds = get_keyword(expr, KW_BIND, [])

            # Self-proposal: resolve body in this engine, expose as ?_self
            # but do NOT append to binds — delegate depth counts parent scopes only.
            def _resolve_proj_delegate(ex: Sentence) -> Sentence:
                if not isinstance(ex, (list, tuple)) or not ex:
                    return ex
                if ex[0] == PROJECT:
                    return self._eval(ex, env, axiom_scope, restricted)
                return [_resolve_proj_delegate(x) for x in ex]

            self_proposal: Sentence = []
            try:
                resolved_body: Sentence = _resolve_proj_delegate(delegate_body)
                self_proposal = self._eval(resolved_body, env, axiom_scope, restricted)
            except (NameError, TypeError):
                pass
            log.info("_delegate self_proposal=%r", self_proposal)
            env[Symbol("?_self")] = self_proposal

            # Self-resolution: if pattern references ?_self, check it now.
            # If it passes, self can handle this — return ?_self directly.
            if delegate_pattern is not None and self_proposal != [] and Symbol("?_self") in free_vars(delegate_pattern):
                try:
                    pattern_result = self._eval(delegate_pattern, env, axiom_scope, restricted)
                    if pattern_result:
                        return self_proposal
                except (NameError, TypeError):
                    pass

            # Pick the depth-th non-[] entry from closest (end)
            found = 0
            for proposal in reversed(binds):
                if proposal != []:
                    found += 1
                    if found == depth:
                        return proposal
            raise NameError(f"delegate depth {depth} but only {found} matching proposals: " f"{to_sexp(expr)}")

        if head == SCOPE:
            # (scope name expr ...) — resolve name to callable, pass args with:
            #   - (project ...) eagerly evaluated by THIS engine
            #   - (delegate ...) pattern evaluated, proposal posted to :bind
            scope_name: Sentence = expr[1]
            if scope_name == SELF:
                # self is a proper scope — process delegate proposals
                # and evaluate args in the current engine, just like
                # any external scope would.
                def _self_scope(_name, *args):
                    result = None
                    for arg in args:
                        if isinstance(arg, (list, tuple)):
                            result = self._eval(arg, env, axiom_scope, restricted)
                        else:
                            result = arg
                    return result

                scope_val: Sentence | Callable = _self_scope
            else:
                scope_val = self._eval(scope_name, env, axiom_scope, restricted)
            if callable(scope_val):

                def _resolve_projects(expr):
                    """Eagerly resolve (project ...) anywhere in expr."""
                    if not isinstance(expr, (list, tuple)) or not expr:
                        return expr
                    if expr[0] == PROJECT:
                        resolved = self._eval(expr, env, axiom_scope, restricted)
                        log.info("_resolve_projects %r -> %r", expr, resolved)
                        return resolved
                    return [_resolve_projects(x) for x in expr]

                def _delegate_proposal(delegate_expr):
                    """Post a proposal for this scope level.

                    Peel all delegate nesting to find the innermost body.
                    Collect ?-vars, bind ?name → env[name], ?level → stack pos.
                    If conditional (pattern present): evaluate pattern first,
                    return [] if it doesn't hold.
                    Evaluate body with bindings → return result.
                    """
                    # Peel to innermost body, collect any patterns
                    pattern = None
                    e = delegate_expr
                    while isinstance(e, (list, tuple)) and e and e[0] == DELEGATE:
                        # Check for conditional: e[2] exists and isn't :bind
                        if len(e) > 2 and e[2] != KW_BIND:
                            pattern = e[1]
                            e = e[2]
                        else:
                            e = e[1]
                    body = e
                    log.info("_delegate_proposal body=%r pattern=%r", body, pattern)

                    existing = get_keyword(delegate_expr, KW_BIND, [])
                    level = len(existing) + 1
                    log.info("_delegate_proposal level=%d existing=%d", level, len(existing))

                    # Collect ?-vars from pattern + body
                    all_vars = set()
                    if pattern:
                        all_vars |= free_vars(pattern)
                    all_vars |= free_vars(body)

                    # Bind ?name → resolved(name), ?...name → resolved(name),
                    # ?_level → stack position, ?_self → body evaluated in this engine.
                    bindings: dict[Symbol, Sentence] = {}
                    self_var = Symbol("?_self")
                    needs_self = self_var in all_vars

                    for var in all_vars:
                        vname = str(var)
                        if vname == "?_level":
                            bindings[var] = level
                            continue
                        if vname == "?_self":
                            continue  # bound after body evaluation below
                        if vname.startswith("?..."):
                            plain = Symbol(vname[4:])
                        else:
                            plain = Symbol(vname[1:])
                        try:
                            bindings[var] = self._eval(plain, env, axiom_scope, restricted)
                        except (NameError, TypeError):
                            return []

                    # Substitute ?-vars first, THEN resolve (project ...) so
                    # projects see concrete values instead of unbound ?-vars.
                    bound_body = substitute(body, bindings)
                    bound_body = _resolve_projects(bound_body)

                    # Evaluate body → this is what this scope produces.
                    # If ?_self is referenced, bind it for pattern evaluation.
                    result = self._eval(bound_body, env, axiom_scope, restricted)
                    if needs_self:
                        bindings[self_var] = result

                    if pattern is not None:
                        bound_pattern = substitute(pattern, bindings)
                        bound_pattern = _resolve_projects(bound_pattern)
                        try:
                            pattern_ok = self._eval(bound_pattern, env, axiom_scope, restricted)
                        except (NameError, TypeError):
                            return []
                        if not pattern_ok:
                            return []
                    log.info("_delegate_proposal result=%r", result)
                    return result

                def _rp(e):
                    """Resolve (project ...) and build delegate proposals."""
                    if not isinstance(e, (list, tuple)) or not e:
                        return e
                    if e[0] == PROJECT:
                        return self._eval(e, env, axiom_scope, restricted)
                    if e[0] == DELEGATE:
                        # Post this level's proposal, keep body unevaluated
                        existing = get_keyword(e, KW_BIND, [])
                        try:
                            proposal = _delegate_proposal(e)
                            new_binds = existing + [proposal]
                        except (NameError, TypeError):
                            new_binds = existing + [[]]
                        # Rebuild: strip old :bind, attach new
                        base = []
                        for x in e:
                            if x == KW_BIND:
                                break
                            base.append(x)
                        return base + [KW_BIND, new_binds]
                    log.info("_rp recurse head=%r len=%d", e[0], len(e))
                    return [_rp(x) for x in e]

                resolved = [_rp(a) for a in expr[2:]]
                log.info("_rp scope=%r resolved=%r", scope_name, resolved)
                return scope_val(scope_name, *resolved)
            raise TypeError(f"scope target is not callable: {scope_val!r}")

        head_val = self._eval(head, env, axiom_scope, restricted)

        # Lazy: if head is not callable, try rewrite before evaluating args
        if not callable(head_val):
            # Bang: force-eval any (strict ...) args before rewrite
            lazy_args = []
            for arg in expr[1:]:
                if isinstance(arg, (list, tuple)) and arg and arg[0] == STRICT:
                    lazy_args.append(self._eval(arg[1], env, axiom_scope, restricted))
                else:
                    lazy_args.append(arg)
            formal_expr = [head_val] + lazy_args
            rewritten = self._rewrite(formal_expr, axiom_scope=axiom_scope)
            if rewritten != formal_expr:
                # Only re-eval if the head changed (avoids infinite recursion)
                new_head = rewritten[0] if isinstance(rewritten, (list, tuple)) and rewritten else rewritten
                if new_head != head_val:
                    log.info("_eval lazy rewrite %r -> %r", formal_expr, rewritten)
                    return self._eval(rewritten, env, axiom_scope, restricted)
            # No rewrite or same head — evaluate args and return as formal result.
            # Data guard: if head_val is a list (not a symbol/callable), this is
            # a data expression (e.g. splat-expanded ((ln ...) (ln ...) ×1000)).
            # Skip arg evaluation to avoid O(n) recursion into data.
            if isinstance(head_val, (list, tuple)):
                return formal_expr
            args = [self._eval(arg, env, axiom_scope, restricted) for arg in expr[1:]]
            evaluated = [head_val] + args
            # Args may have reduced (e.g. (- 2 1) → 1), enabling rewrites
            # that couldn't match the unevaluated form. Try once more.
            if evaluated != formal_expr:
                rewritten2 = self._rewrite(evaluated, axiom_scope=axiom_scope)
                if rewritten2 != evaluated:
                    new_head2 = rewritten2[0] if isinstance(rewritten2, (list, tuple)) and rewritten2 else rewritten2
                    if new_head2 != head_val:
                        log.info("_eval post-arg rewrite %r -> %r", evaluated, rewritten2)
                        return self._eval(rewritten2, env, axiom_scope, restricted)
            log.info("_eval formal result=%r", evaluated)
            return evaluated

        args = [self._eval(arg, env, axiom_scope, restricted) for arg in expr[1:]]
        log.info("_eval head_val=%r callable=%s args=%r", head_val, callable(head_val), args)

        result = head_val(*args)
        log.info("_eval callable result=%r", result)
        # For equality: if direct comparison fails on formal (list) args,
        # try axiom rewriting — e.g. commutativity can't be checked structurally
        if result is False and head == EQ and any(isinstance(a, (list, tuple)) for a in args):
            if len(args) >= 2:
                from .default_system_settings import typed_equal

                rewritten_args = [self._rewrite(a, axiom_scope=axiom_scope) for a in args]
                log.info("_eval EQ rewrite fallback: rewritten=%r args=%r", rewritten_args, args)
                a0, r0 = args[0], rewritten_args[0]
                if all(
                    typed_equal(r0, ri) or typed_equal(r0, ai) or typed_equal(a0, ri)
                    for ai, ri in zip(args[1:], rewritten_args[1:])
                ):
                    return True
        return result

    # ----------------------------------------------------------
    # Validation
    # ----------------------------------------------------------

    def _check_wff(self, expr):
        """Check that an expression is well-formed in the current system."""
        if isinstance(expr, Symbol):
            if expr in self.env or str(expr) in self.terms:
                return
            if expr in SPECIAL_FORMS:
                return
            # if expr == SILENCE:
            #     return
            if len(expr) == 1 and expr.isalpha():
                return
            if expr.startswith("?"):
                return
            raise NameError(f"Symbol '{expr}' not in current system. Introduce it first.")
        if isinstance(expr, (list, tuple)):
            for sub in expr:
                self._check_wff(sub)

    def _check_consistency(self, new_wff):
        """Check that adding this WFF doesn't create contradiction."""
        try:
            result = self.evaluate(new_wff)
            for name, ax in self.axioms.items():
                try:
                    existing = self.evaluate(ax.wff)
                    if isinstance(result, bool) and isinstance(existing, bool):
                        if to_sexp(new_wff) == to_sexp(ax.wff) and result != existing:
                            raise ValueError(f"Contradiction: new axiom contradicts '{name}'")
                except (NameError, TypeError):
                    continue
        except (NameError, TypeError):
            pass

    def _register_if_definition(self, name: str, wff):
        """If the axiom defines a value, register it."""
        if isinstance(wff, (list, tuple)) and len(wff) == 3 and wff[0] == EQ and isinstance(wff[1], Symbol):
            try:
                val = self.evaluate(wff[2])
                self.env[wff[1]] = val
            except (NameError, TypeError):
                pass

    # ----------------------------------------------------------
    # Derivation
    # ----------------------------------------------------------

    def _check_sources_grounded(self, using: list[str]) -> list[str]:
        """Check if any source in `:using` (transitively) has unverified evidence.

        Returns list of ungrounded source names.
        """
        ungrounded = []
        for src_name in self._expand_using(using):
            origins = []
            if src_name in self.facts:
                origins.append(self.facts[src_name].origin)
            if src_name in self.axioms:
                origins.append(self.axioms[src_name].origin)
            if src_name in self.theorems:
                origins.append(self.theorems[src_name].origin)
            if src_name in self.terms:
                origins.append(self.terms[src_name].origin)

            for origin in origins:
                if (isinstance(origin, Evidence) and not origin.is_grounded) or (
                    isinstance(origin, str) and "potential fabrication" in origin
                ):
                    ungrounded.append(src_name)
                    break

        return ungrounded

    @staticmethod
    def _expr_symbols(expr) -> list[str]:
        """The non-?-prefixed symbol names of an expression, once each, in the order written."""
        names: dict[str, None] = {}

        def walk(sub):
            if isinstance(sub, Symbol) and not str(sub).startswith("?"):
                names.setdefault(str(sub))
            elif isinstance(sub, (list, tuple)):
                for item in sub:
                    walk(item)

        walk(expr)
        return list(names)

    def _expand_using(self, using: list[str]) -> list[str]:
        """Transitively expand :using by pulling in symbols referenced by axioms/terms.

        The expansion is ordered: the listed names as listed, then what each references, in
        the order written, breadth first. A derive tries its rewrite rules in this order, so
        which of two matching rules applies follows the derive, never the interpreter's hashing.
        """
        expanded: dict[str, None] = {}
        pending = deque(using)
        while pending:
            name = pending.popleft()
            if name in expanded:
                continue
            expanded[name] = None
            canonical = self._entity_aliases.get(name)
            if canonical is not None and canonical not in expanded:
                pending.append(canonical)
            # Collect symbols from axiom/theorem WFFs
            if name in self.axioms:
                pending.extend(self._expr_symbols(self.axioms[name].wff))
            if name in self.theorems:
                pending.extend(self._expr_symbols(self.theorems[name].wff))
            # Collect symbols from term definitions
            if name in self.terms and self.terms[name].definition is not None:
                pending.extend(self._expr_symbols(self.terms[name].definition))
        return list(expanded)

    def _build_restricted_env(self, using: list[str]) -> dict:
        """Build an evaluation environment restricted to :using sources.

        Transitively expands :using — symbols referenced in axiom WFFs
        and term definitions are automatically included.
        """
        expanded = self._expand_using(using)
        log.info("_build_restricted_env: %r expanded to %r", using, expanded)
        env: dict = {}
        # Include callable operators (arithmetic, comparison, logic)
        for sym, val in self.env.items():
            if callable(val):
                env[sym] = val
        for src_name in expanded:
            if src_name in self.facts:
                env[Symbol(src_name)] = self.facts[src_name].wff
            elif src_name in self.terms:
                term = self.terms[src_name]
                if term.definition is not None:
                    try:
                        env[Symbol(src_name)] = self.evaluate(term.definition)
                    except (NameError, TypeError):
                        env[Symbol(src_name)] = Symbol(src_name)
                else:
                    # Forward-declared: resolve to own symbol for rewriting — to the value the
                    # system holds for it when that is the symbol itself (an enumeration's
                    # member, which carries its enumeration and rank)
                    held = self.env.get(Symbol(src_name))
                    is_itself = isinstance(held, Symbol) and held == src_name
                    env[Symbol(src_name)] = held if is_itself else Symbol(src_name)
            elif src_name in self.theorems:
                env[Symbol(src_name)] = self.evaluate(self.theorems[src_name].wff)
        return env

    def _with_declared_rules(self, using: list[str]) -> list[str]:
        """*using* with the rules each listed axiom declares (its own :using) spliced in right
        after it, and theirs after them, once each. Only what a rule's author named comes along:
        nothing is found by a term's name."""
        names: dict[str, None] = {}

        def add(name: str) -> None:
            if name in names:
                return
            names[name] = None
            axiom = self.axioms.get(name)
            for declared in axiom.using if axiom is not None else ():
                add(declared)

        for name in using:
            add(name)
        return list(names)

    def _collect_using_rules(self, using: list[str]) -> list[Axiom | Theorem]:
        """Collect axiom/theorem objects from :using (expanded transitively)."""
        expanded = self._expand_using(using)
        rules: list[Axiom | Theorem] = []
        seen: set[int] = set()
        for src_name in expanded:
            if src_name in self.axioms:
                ax = self.axioms[src_name]
                if id(ax) not in seen:
                    seen.add(id(ax))
                    rules.append(ax)
            if src_name in self.theorems:
                thm = self.theorems[src_name]
                if id(thm) not in seen:
                    seen.add(id(thm))
                    rules.append(thm)
        return rules

    def derive(self, name: str, wff, using: list[str], written: list[str] | None = None) -> Theorem:
        """Derive a theorem from existing axioms/terms.

        Evaluation is restricted to the derive's sources: what :using lists and what its own
        form names (*written*: the facts, terms and theorems its formula and :bind values
        mention). Rewrite rules are scoped to the axioms/theorems in :using alone: a node the
        form names is evaluated and grounded, never applied as a rule, so the rules of two
        worlds for one head meet only in a derive that lists both. A listed axiom brings the
        rules its own :using declares, right after it: its author chose them where it is written.
        If any source has unverified evidence, the theorem is
        marked as 'potential fabrication' with a trace to the unverified sources.
        """
        if isinstance(wff, str):
            wff = PGStringParser.translate(wff)
        using = self._with_declared_rules(using)
        rules_from = using
        using = using + [s for s in written or () if s not in using]

        for ax_name in using:
            if (
                ax_name not in self.axioms
                and ax_name not in self.facts
                and ax_name not in self.terms
                and ax_name not in self.theorems
            ):
                raise ValueError(f"Unknown axiom, fact, term, or theorem: {ax_name}")

        # Evaluate: restricted (strict) or global (legacy) mode
        if self.strict_derive:
            restricted_env = self._build_restricted_env(using)
            axiom_scope = self._collect_using_rules(rules_from)
            try:
                result = self._eval(wff, restricted_env, axiom_scope=axiom_scope, restricted=True)
            except NameError as e:
                raise NameError(f"Derivation '{name}' references symbols not in :using: {e}") from e
        else:
            result = self.evaluate(wff)
        does_not_hold = result is False or result is None
        self.dsl.derived(name, result)

        if does_not_hold:
            log.warning("Derivation '%s' does not hold: %s evaluated to False", name, to_sexp(wff))

        # Check fabrication propagation
        ungrounded = self._check_sources_grounded(using)
        issues = []
        if does_not_hold:
            issues.append("does not hold (evaluated to False)")
        if ungrounded:
            issues.append(f"derived from unverified: {', '.join(ungrounded)}")
            log.warning(
                "Derivation '%s' marked as potential fabrication (unverified sources: %s)",
                name,
                ", ".join(ungrounded),
            )

        if issues:
            origin = f"potential fabrication — {'; '.join(issues)}"
        else:
            origin = "derived"

        thm = Theorem(name=name, wff=wff, derivation=using, origin=origin, rules_from=list(rules_from))
        self.theorems[name] = thm
        self._rules_version = getattr(self, "_rules_version", 0) + 1
        return thm

    # ----------------------------------------------------------
    # Diff
    # ----------------------------------------------------------

    @staticmethod
    def _expr_references(expr, name: str) -> bool:
        """Check if an expression tree contains a Symbol matching name."""
        if isinstance(expr, Symbol):
            return str(expr) == name
        if isinstance(expr, (list, tuple)):
            return any(EngineImpl._expr_references(sub, name) for sub in expr)
        return False

    def _dependents(self, symbol_name: str, exclude_diff: str | None = None) -> list[tuple[str, str]]:
        """Find all definitions that transitively reference a symbol.

        Returns a list of (name, kind) tuples where kind is one of
        'term', 'fact', 'axiom', 'theorem', or 'diff'.

        Args:
            exclude_diff: diff name to exclude (the calling diff itself).
        """
        references = self._expr_references

        def _all_named_exprs():
            for n, t in self.terms.items():
                yield n, "term", t.definition
            for n, f in self.facts.items():
                yield n, "fact", f.wff
            for n, a in self.axioms.items():
                yield n, "axiom", a.wff
            for n, th in self.theorems.items():
                yield n, "theorem", th.wff
            for n, d in self.diffs.items():
                if n != exclude_diff:
                    yield n, "diff", [Symbol(d["replace"]), Symbol(d["with"])]

        def _mentions(name_to_find, n, kind, expr):
            """Check if a definition mentions name_to_find — via expression
            symbols OR via the theorem's derivation (`:using`) list.

            Theorems whose WFF was evaluated to a literal at derive-time
            no longer contain Symbol references, but their .derivation
            records the names they depended on.
            """
            if references(expr, name_to_find):
                return True
            if kind == "theorem" and name_to_find in self.theorems[n].derivation:
                return True
            return False

        direct: set[tuple[str, str]] = set()
        for n, kind, expr in _all_named_exprs():
            if _mentions(symbol_name, n, kind, expr):
                direct.add((n, kind))

        result: set[tuple[str, str]] = set()
        frontier = direct
        while frontier:
            result |= frontier
            frontier_names = {n for n, _ in frontier}
            next_frontier: set[tuple[str, str]] = set()
            for n, kind, expr in _all_named_exprs():
                if (n, kind) not in result and any(_mentions(fn, n, kind, expr) for fn in frontier_names):
                    next_frontier.add((n, kind))
            frontier = next_frontier
        return list(result)

    def register_diff(self, name: str, replace: str, with_: str):
        """Register a diff — a lazy comparison between two symbols.

        Stores only the parameters. The result is computed fresh on
        every call to eval_diff() or consistency().
        """
        self.diffs[name] = {"replace": replace, "with": with_}
        self.diff_refs.setdefault(replace, set()).add(name)
        self.diff_refs.setdefault(with_, set()).add(name)
        log.debug("Diff registered '%s': %s vs %s", name, replace, with_)

    def _resolve_value(self, name: str):
        """Resolve a symbol to its value (evaluated) or definition (formal)."""
        if Symbol(name) in self.env:
            return self.env[Symbol(name)]
        if name in self.terms:
            defn = self.terms[name].definition
            if defn is None:
                return Symbol(name)
            try:
                return self.evaluate(defn)
            except (NameError, TypeError):
                return defn
        if name in self.facts:
            return self.facts[name].wff
        if name in self.theorems:
            try:
                return self.evaluate(self.theorems[name].wff)
            except (NameError, TypeError):
                return self.theorems[name].wff
        if name in self.axioms:
            return self.axioms[name].wff
        raise KeyError(f"Unknown symbol: {name}")

    def eval_diff(self, name: str) -> DiffResult:
        """Evaluate a registered diff against current system state.

        Transitively scans dependencies via _dependents, following not
        just direct references but also theorem derivation chains.
        Excludes itself from its own dependency scan to avoid circular
        self-contamination.  Dependent diffs that reference the replaced
        symbol are flagged as contaminated.  Theorems whose derivation
        chain used the replaced symbol — even when their WFF is a literal
        — are flagged as contaminated.
        """
        if name not in self.diffs:
            raise KeyError(f"Unknown diff: {name}")

        params = self.diffs[name]
        replace = params["replace"]
        with_ = params["with"]

        original = self._resolve_value(replace)
        substitute_val = self._resolve_value(with_)

        affected = self._dependents(replace, exclude_diff=name)
        saved_terms = {
            Symbol(dn): self.env.pop(Symbol(dn)) for dn, dk in affected if dk == "term" and Symbol(dn) in self.env
        }

        divergences: dict[str, list] = {}
        try:
            for dep_name, dep_kind in affected:
                if dep_kind == "term":
                    term_def = self.terms[dep_name].definition
                    if term_def is None:
                        continue  # forward-declared primitive — no definition to diverge
                    defn = term_def
                elif dep_kind == "fact":
                    defn = self.facts[dep_name].wff
                elif dep_kind == "axiom":
                    defn = self.axioms[dep_name].wff
                elif dep_kind == "theorem":
                    defn = self.theorems[dep_name].wff
                elif dep_kind == "diff":
                    # The dependent diff references the replaced symbol
                    # in its :replace or :with — flag as contaminated.
                    dep_params = self.diffs[dep_name]
                    divergences[dep_name] = [
                        f"diff({dep_params['replace']} vs {dep_params['with']})",
                        f"<contaminated: references {replace}>",
                    ]
                    continue
                else:
                    continue

                # For theorems found via .derivation whose WFF is already
                # evaluated to a literal: substitution into the WFF won't
                # change anything, but the derivation *used* the replaced
                # symbol so the result is contaminated.  Flag as divergent
                # since re-derivation with different input could change
                # the outcome.
                from .default_system_settings import typed_equal

                if (
                    dep_kind == "theorem"
                    and not typed_equal(original, substitute_val)
                    and not self._expr_references(defn, replace)
                    and replace in self.theorems[dep_name].derivation
                ):
                    divergences[dep_name] = [defn, f"<contaminated: uses {replace}>"]
                    continue

                try:
                    result_a = self.evaluate(defn)
                    result_b = self.evaluate(defn, {Symbol(replace): substitute_val})
                except (NameError, TypeError):
                    # Formal expressions — compare structurally via substitution
                    result_a = defn
                    result_b = substitute(defn, {Symbol(replace): substitute_val})
                if not typed_equal(result_a, result_b):
                    divergences[dep_name] = [result_a, result_b]
        finally:
            self.env.update(saved_terms)

        return DiffResult(
            name=name,
            replace=replace,
            with_=with_,
            value_a=original,
            value_b=substitute_val,
            divergences=divergences,
        )

    # ----------------------------------------------------------
    # Retract / Rederive
    # ----------------------------------------------------------

    def retract(self, name: str):
        """Remove a fact, axiom, term, theorem, or diff from the system."""
        removed = False
        if name in self.facts:
            del self.facts[name]
            removed = True
        if name in self.axioms:
            del self.axioms[name]
            removed = True
        if name in self.theorems:
            del self.theorems[name]
            removed = True
        if name in self.terms:
            del self.terms[name]
            removed = True
        if name in self.diffs:
            params = self.diffs[name]
            for ref in (params["replace"], params["with"]):
                if ref in self.diff_refs:
                    self.diff_refs[ref].discard(name)
                    if not self.diff_refs[ref]:
                        del self.diff_refs[ref]
            del self.diffs[name]
            removed = True
        if Symbol(name) in self.env:
            del self.env[Symbol(name)]
        if not removed:
            raise KeyError(f"Unknown: {name}")
        self._rules_version = getattr(self, "_rules_version", 0) + 1
        self.dsl.forget(name)
        log.debug("'%s' retracted from system", name)

    def rederive(self, name: str):
        """Re-run a derivation to refresh its fabrication status.

        Useful after overriding evidence on a source that was previously
        flagged, which made derived theorems stale.
        """
        if name not in self.theorems:
            raise KeyError(f"Unknown theorem: {name}")
        thm = self.theorems[name]

        # Re-evaluate WFF as in derive() so false theorems are never cleared:
        # its sources are its derivation, its rules the ones derive scoped
        if self.strict_derive:
            restricted_env = self._build_restricted_env(thm.derivation)
            axiom_scope = self._collect_using_rules(thm.rules_from if thm.rules_from is not None else thm.derivation)
            result = self._eval(thm.wff, restricted_env, axiom_scope=axiom_scope, restricted=True)
        else:
            result = self.evaluate(thm.wff)
        does_not_hold = result is False or result is None
        self.dsl.derived(name, result)

        # Re-derive: re-check sources and replace with updated origin
        ungrounded = self._check_sources_grounded(thm.derivation)
        issues = []
        if does_not_hold:
            issues.append("does not hold (evaluated to False)")
        if ungrounded:
            issues.append(f"derived from unverified: {', '.join(ungrounded)}")
            log.warning("Rederive '%s': still has unverified sources: %s", name, ", ".join(ungrounded))
        if issues:
            new_origin = f"potential fabrication — {'; '.join(issues)}"
        else:
            new_origin = "derived"
            log.info("Rederive '%s': sources now verified — cleared", name)
        self.theorems[name] = replace(thm, origin=new_origin)
        self._rules_version = getattr(self, "_rules_version", 0) + 1

    # ----------------------------------------------------------
    # Consistency
    # ----------------------------------------------------------

    def _check_evidence(self) -> tuple[list[ConsistencyIssue], list[ConsistencyWarning]]:
        """Check evidence grounding and fabrication propagation."""
        issues: list[ConsistencyIssue] = []
        warnings: list[ConsistencyWarning] = []

        # 1. Evidence grounding
        unverified = []
        manually_verified = []
        no_evidence = []
        absence_violated = []
        obligation_violated = []
        for store in [self.facts, self.axioms, self.theorems, self.terms]:
            for name, item in store.items():  # type: ignore[attr-defined]
                origin = item.origin
                if isinstance(origin, Evidence):
                    if not origin.verified and origin.verify_manual:
                        manually_verified.append(name)
                    elif not origin.is_grounded:
                        violated = _corpus_counter_examples(origin)
                        if violated is not None:
                            if _corpus_polarity(origin) == "forall":
                                obligation_violated.append((name, violated))
                            else:
                                absence_violated.append((name, violated))
                        else:
                            unverified.append((name, origin.quotes + _corpus_reasons(origin)))
                elif isinstance(origin, str):
                    if (
                        origin not in ("unknown", "derived")
                        and not origin.startswith("diff ")
                        and "potential fabrication" not in origin
                    ):
                        no_evidence.append((name, origin))

        if unverified:
            issues.append(ConsistencyIssue(IssueType.UNVERIFIED_EVIDENCE, sorted(unverified, key=lambda x: x[0])))
        if no_evidence:
            issues.append(ConsistencyIssue(IssueType.NO_EVIDENCE, sorted(no_evidence, key=lambda x: x[0])))
        if absence_violated:
            issues.append(ConsistencyIssue(IssueType.ABSENCE_VIOLATED, sorted(absence_violated, key=lambda x: x[0])))
        if obligation_violated:
            issues.append(
                ConsistencyIssue(IssueType.OBLIGATION_VIOLATED, sorted(obligation_violated, key=lambda x: x[0]))
            )
        if manually_verified:
            manual_details = {}
            for name in manually_verified:
                stores: list[dict] = [self.facts, self.axioms, self.theorems, self.terms]
                for store in stores:
                    if name in store:
                        origin = store[name].origin
                        if isinstance(origin, Evidence):
                            parts = []
                            if origin.explanation:
                                parts.append(origin.explanation)
                            if origin.quotes:
                                parts.append(f"quotes: {origin.quotes}")
                            if origin.document and origin.document != "manual":
                                parts.append(f"(source: {origin.document})")
                            manual_details[name] = " ".join(parts) if parts else "manually verified"
                        elif origin:
                            manual_details[name] = str(origin)
                        else:
                            manual_details[name] = "no origin provided"
                        break
                else:
                    manual_details[name] = "no origin provided"
            warnings.append(
                ConsistencyWarning(WarningType.MANUALLY_VERIFIED, sorted(manually_verified), manual_details)
            )

        # 2. Fabrication propagation
        fabrications = sorted(
            name
            for name, thm in self.theorems.items()
            if isinstance(thm.origin, str) and "potential fabrication" in thm.origin
        )
        if fabrications:
            issues.append(ConsistencyIssue(IssueType.POTENTIAL_FABRICATION, fabrications))

        return issues, warnings

    def _check_diffs(
        self, diff_names: set[str] | None = None
    ) -> tuple[list[ConsistencyIssue], list[ConsistencyWarning]]:
        """Evaluate diffs and return issues/warnings.

        If diff_names is given, only those diffs are evaluated.
        If None, all diffs are evaluated.
        """
        issues: list[ConsistencyIssue] = []
        warnings: list[ConsistencyWarning] = []

        names = diff_names if diff_names is not None else set(self.diffs)
        all_diffs = _eval_diffs(self, names)
        # Each diff lands in exactly one class. Sibling-diff contamination is a warning
        # only when the two values agree: it never masks a direct disagreement.
        downstream_divergent = [d for d in all_diffs if not d.empty and not d.diff_contamination_only]
        value_divergent = [d for d in all_diffs if d.values_diverge and (d.empty or d.diff_contamination_only)]
        diff_contamination = [d for d in all_diffs if d.diff_contamination_only and not d.values_diverge]
        if downstream_divergent:
            issues.append(ConsistencyIssue(IssueType.DIFF_DIVERGENCE, downstream_divergent))
        if value_divergent:
            issues.append(ConsistencyIssue(IssueType.DIFF_VALUE_DIVERGENCE, value_divergent))
        if diff_contamination:
            contam_details = {}
            for d in diff_contamination:
                contam_details[d.name] = "; ".join(f"{k}: {v[1]}" for k, v in sorted(d.divergences.items()))
            warnings.append(
                ConsistencyWarning(WarningType.DIFF_CONTAMINATION, [d.name for d in diff_contamination], contam_details)
            )

        confounded_details = {}
        for name in sorted(names):
            params = self.diffs[name]
            replace_quotes = _evidence_quote_provenance(self, params["replace"])
            with_quotes = _evidence_quote_provenance(self, params["with"])
            overlap = _confounded_quote_pairs(replace_quotes, with_quotes)
            if overlap:
                entries = []
                for document, replace_quote, with_quote in overlap:
                    replace_via = ", ".join(sorted(replace_quotes[(document, replace_quote)]))
                    with_via = ", ".join(sorted(with_quotes[(document, with_quote)]))
                    quote_display = (
                        repr(replace_quote)
                        if replace_quote == with_quote
                        else f"{replace_quote!r} overlaps {with_quote!r}"
                    )
                    entries.append(f"{document}: {quote_display} (replace via {replace_via}; with via {with_via})")
                confounded_details[name] = "; ".join(entries)
        if confounded_details:
            warnings.append(
                ConsistencyWarning(
                    WarningType.CONFOUNDED_EVIDENCE,
                    sorted(confounded_details),
                    confounded_details,
                )
            )

        return issues, warnings

    def consistency(self, suppress_log: bool = True) -> ConsistencyReport:
        """Check full consistency state of the system.

        Checks three layers:
          1. Evidence grounding — are all quotes verified?
          2. Fabrication propagation — any derived axioms tainted?
          3. Diff agreement — do cross-checked values agree?
        """
        issues, warnings = self._check_evidence()
        diff_issues, diff_warnings = self._check_diffs()
        issues.extend(diff_issues)
        warnings.extend(diff_warnings)
        type_issues, type_warnings = _typing_findings(self.dsl)
        issues.extend(type_issues)
        warnings.extend(type_warnings)

        report = ConsistencyReport(
            consistent=len(issues) == 0,
            issues=issues,
            warnings=warnings,
        )

        if not suppress_log:
            log.info("%s", report) if report.consistent else log.warning("%s", report)
        return report

    # ----------------------------------------------------------
    # Axiom / Term / Fact introduction (engine-level)
    # ----------------------------------------------------------

    def introduce_axiom(self, name: str, wff, origin, using: list[str] | None = None) -> Axiom:
        """Introduce a new axiom. Validates WFF and checks consistency.

        *using* names the rules the axiom's right-hand side resolves with (axioms or theorems
        already introduced); a derive that lists the axiom gets them with it."""
        if isinstance(wff, str):
            wff = PGStringParser.translate(wff)
        for rule in using or ():
            if rule not in self.axioms and rule not in self.theorems:
                raise ValueError(f"Axiom '{name}' :using names an unknown axiom or theorem: {rule}")

        if isinstance(origin, Evidence):
            origin = self._verify_evidence(origin, caller=name)

        if not free_vars(wff):
            raise ValueError(
                f"Axiom '{name}' has no ?-variables — it is a ground statement. "
                f"Use (fact ...) for ground values or (derive ...) for provable claims."
            )

        self._check_wff(wff)

        ax = Axiom(name=name, wff=wff, origin=origin, using=tuple(using or ()))
        self.axioms[name] = ax
        self._rules_version = getattr(self, "_rules_version", 0) + 1
        self._register_if_definition(name, wff)
        return ax

    def introduce_term(self, name: str, definition, origin) -> Term:
        """Introduce a new term/concept."""
        if isinstance(definition, str):
            definition = PGStringParser.translate(definition)

        if isinstance(origin, Evidence):
            origin = self._verify_evidence(origin, caller=name)

        term = Term(name=name, definition=definition, origin=origin)
        self.terms[name] = term
        return term

    def set_fact(self, name: str, value: WFF, origin):
        """Set a ground truth value with evidence."""
        if isinstance(origin, Evidence):
            origin = self._verify_evidence(origin, caller=name)

        if name in self.facts:
            if not self.overridable:
                raise ValueError(
                    f"Fact '{name}' already exists. Use retract() first, or create System(overridable=True)"
                )
            log.info("Overwriting fact '%s': %s → %s", name, self.facts[name].wff, value)

        self.facts[name] = Fact(name=name, wff=value, origin=origin)
        self.env[Symbol(name)] = value

    def instantiate(self, name: str, bindings: dict):
        """Look up a parameterized axiom or term, substitute ?-vars, return concrete expression."""
        if name in self.axioms:
            template = self.axioms[name].wff
        elif name in self.theorems:
            template = self.theorems[name].wff
        elif name in self.terms:
            defn = self.terms[name].definition
            if defn is None:
                raise KeyError(f"Cannot instantiate forward-declared term: {name}")
            template = defn
        else:
            raise KeyError(f"Unknown axiom, theorem, or term: {name}")

        return substitute(template, bindings)


# ============================================================
# DSL Loader
# ============================================================


def load_source(engine: Engine, source: str) -> Silence:
    result = PGStringParser.translate(source)
    if isinstance(result, (list, tuple)) and result and isinstance(result[0], (list, tuple)):
        for expr in result:
            _execute_directive(engine, expr)
    elif isinstance(result, (list, tuple)) and result:
        _execute_directive(engine, result)
    return SILENCE


def _resolve_origin(engine, expr) -> "str | Evidence":
    """Back-compat shim — the logic lives on engine.dsl (DslLoader)."""
    return engine.dsl.resolve_origin(expr)


def _parse_bindings(bind_raw):
    bindings = {}
    for pair in bind_raw:
        if not isinstance(pair, (list, tuple)) or len(pair) < 2:
            log.warning("Skipping malformed bind pair: %s", pair)
            continue
        bindings[pair[0]] = pair[1]
    return bindings


def _execute_directive(engine: Engine, expr):
    """Back-compat shim — the logic lives on engine.dsl (DslLoader)."""
    return engine.dsl.execute_directive(expr)
