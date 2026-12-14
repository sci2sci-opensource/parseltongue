"""Serialize and deserialize Parseltongue core types to/from JSON-safe dicts."""

from typing import Any

from ..atoms import (
    EVIDENCE_TYPE_CORPUS_QUERY,
    EVIDENCE_TYPE_DOC_QUOTE,
    SILENCE,
    CorpusSource,
    Evidence,
    QueryClaim,
    Silence,
    Symbol,
)
from ..engine import Fact
from ..lang import Axiom, Term, Theorem
from ..types import EnumMember

# ============================================================
# S-expression
# ============================================================


def serialize_sexp(obj) -> Any:
    """Convert an s-expression (with Symbols) to JSON-safe form."""
    if isinstance(obj, (list, tuple)):
        return [serialize_sexp(x) for x in obj]
    if isinstance(obj, EnumMember):
        return {"__enum_member__": str(obj), "enum": obj.enum, "rank": obj.rank}
    if isinstance(obj, Symbol):
        return {"__symbol__": str(obj)}
    if isinstance(obj, Silence):
        return {"__silence__": True}
    if isinstance(obj, bool):
        return obj
    return obj


def deserialize_sexp(obj) -> Any:
    """Reconstruct an s-expression from JSON-safe form."""
    if isinstance(obj, (list, tuple)):
        return [deserialize_sexp(x) for x in obj]
    if isinstance(obj, dict):
        if "__enum_member__" in obj:
            return EnumMember(obj["__enum_member__"], obj["enum"], obj.get("rank"))
        if "__symbol__" in obj:
            return Symbol(obj["__symbol__"])
        if obj.get("__silence__"):
            return SILENCE
    return obj


# ============================================================
# Evidence / Origin
# ============================================================


def serialize_evidence(ev: Evidence) -> dict:
    d = {
        "__evidence__": True,
        "document": ev.document,
        "quotes": ev.quotes,
        "explanation": ev.explanation,
        "verification": ev.verification,
        "verified": ev.verified,
        "verify_manual": ev.verify_manual,
    }
    if ev.signature is not None:
        d["signature"] = ev.signature
    if ev.type != EVIDENCE_TYPE_DOC_QUOTE:
        claim = ev.claims[0] if ev.claims else None
        d["type"] = ev.type
        d["satisfies"] = claim.satisfies if isinstance(claim, QueryClaim) else None
        d["excludes"] = list(ev.source.excludes) if isinstance(ev.source, CorpusSource) else []
        if ev.type == EVIDENCE_TYPE_CORPUS_QUERY and ev.claims:
            d["claims"] = [
                {"query": c.query, "polarity": c.polarity, "satisfies": c.satisfies}
                for c in ev.claims
                if isinstance(c, QueryClaim)
            ]
    return d


def deserialize_evidence(d: dict) -> Evidence:
    ev_type = d.get("type", EVIDENCE_TYPE_DOC_QUOTE)
    if ev_type == EVIDENCE_TYPE_CORPUS_QUERY:
        satisfies = d.get("satisfies") or None
        raw_claims = d.get("claims")
        if raw_claims:
            claims = tuple(
                QueryClaim(
                    query=str(c["query"]),
                    polarity=str(c.get("polarity", "forall" if c.get("satisfies") else "absent")),
                    satisfies=c.get("satisfies") or None,
                )
                for c in raw_claims
            )
        else:
            claims = tuple(
                QueryClaim(query=str(q), polarity="forall" if satisfies else "absent", satisfies=satisfies)
                for q in d.get("quotes", [])
            )
        return Evidence(
            source=CorpusSource(pattern=d["document"], excludes=tuple(d.get("excludes", []))),
            claims=claims,
            explanation=d.get("explanation", ""),
            verification=d.get("verification", []),
            verified=d.get("verified", False),
            verify_manual=d.get("verify_manual", False),
            signature=d.get("signature"),
            type=ev_type,
        )
    # Third-party types round-trip generically: claims as their display
    # strings, the type preserved so the owning verifier still recognizes
    # the instance after a cache reload.
    return Evidence(
        document=d["document"],
        quotes=d.get("quotes", []),
        explanation=d.get("explanation", ""),
        verification=d.get("verification", []),
        verified=d.get("verified", False),
        verify_manual=d.get("verify_manual", False),
        signature=d.get("signature"),
        type=ev_type,
    )


def serialize_origin(origin) -> Any:
    if isinstance(origin, Evidence):
        return serialize_evidence(origin)
    return origin


def deserialize_origin(origin) -> Any:
    if isinstance(origin, dict) and origin.get("__evidence__"):
        return deserialize_evidence(origin)
    return origin


# ============================================================
# Core types
# ============================================================


def serialize_term(term: Term) -> dict:
    return {
        "definition": serialize_sexp(term.definition),
        "origin": serialize_origin(term.origin),
    }


def deserialize_term(name: str, d: dict) -> Term:
    return Term(
        name=name,
        definition=deserialize_sexp(d["definition"]),
        origin=deserialize_origin(d["origin"]),
    )


def serialize_fact(fact: Fact) -> dict:
    return {
        "wff": serialize_sexp(fact.wff),
        "origin": serialize_origin(fact.origin),
    }


def deserialize_fact(name: str, d: dict) -> Fact:
    return Fact(
        name=name,
        wff=deserialize_sexp(d.get("wff", d.get("value"))),
        origin=deserialize_origin(d.get("origin", "")),
    )


def serialize_axiom(axiom: Axiom) -> dict:
    return {
        "wff": serialize_sexp(axiom.wff),
        "origin": serialize_origin(axiom.origin),
        **({"using": list(axiom.using)} if axiom.using else {}),
    }


def deserialize_axiom(name: str, d: dict) -> Axiom:
    return Axiom(
        name=name,
        wff=deserialize_sexp(d["wff"]),
        origin=deserialize_origin(d["origin"]),
        using=tuple(d.get("using", ())),
    )


def serialize_theorem(thm: Theorem) -> dict:
    out = {
        "wff": serialize_sexp(thm.wff),
        "derivation": thm.derivation,
        "origin": serialize_origin(thm.origin),
    }
    if thm.rules_from is not None:
        out["rules_from"] = list(thm.rules_from)
    return out


def deserialize_theorem(name: str, d: dict) -> Theorem:
    return Theorem(
        name=name,
        wff=deserialize_sexp(d["wff"]),
        derivation=d.get("derivation", []),
        origin=deserialize_origin(d["origin"]),
        rules_from=d.get("rules_from"),
    )


# ============================================================
# Result types (DiffResult, ConsistencyReport)
# ============================================================


def serialize_diff_result(result) -> dict:

    return {
        "name": result.name,
        "replace": result.replace,
        "with": result.with_,
        "value_a": serialize_sexp(result.value_a),
        "value_b": serialize_sexp(result.value_b),
        "divergences": {k: [serialize_sexp(a), serialize_sexp(b)] for k, (a, b) in result.divergences.items()},
    }


def deserialize_diff_result(data: dict):
    from ..engine import DiffResult

    return DiffResult(
        name=data["name"],
        replace=data["replace"],
        with_=data["with"],
        value_a=deserialize_sexp(data["value_a"]),
        value_b=deserialize_sexp(data["value_b"]),
        divergences={
            k: [deserialize_sexp(a), deserialize_sexp(b)] for k, (a, b) in data.get("divergences", {}).items()
        },
    )


def serialize_consistency_issue(issue) -> dict:

    if issue.type in ("diff_divergence", "diff_value_divergence"):
        return {"type": str(issue.type), "items": [serialize_diff_result(d) for d in issue.items]}
    items = [list(i) if isinstance(i, tuple) else i for i in issue.items]
    return {"type": str(issue.type), "items": items}


def deserialize_consistency_issue(data: dict):
    from ..engine import ConsistencyIssue, IssueType

    raw_t = data["type"]
    try:
        t: Any = IssueType(raw_t)
    except ValueError:
        t = raw_t
    if t in ("diff_divergence", "diff_value_divergence"):
        items = [deserialize_diff_result(d) for d in data["items"]]
    else:
        items = [tuple(i) if isinstance(i, list) else i for i in data["items"]]
    return ConsistencyIssue(type=t, items=items)


def serialize_consistency_warning(warning) -> dict:
    d = {"type": str(warning.type), "items": warning.items}
    if warning.details:
        d["details"] = warning.details
    return d


def deserialize_consistency_warning(data: dict):
    from ..engine import ConsistencyWarning, WarningType

    raw_t = data["type"]
    try:
        t: Any = WarningType(raw_t)
    except ValueError:
        t = raw_t
    return ConsistencyWarning(type=t, items=data["items"], details=data.get("details", {}))


def serialize_consistency_report(report) -> dict:
    return {
        "consistent": report.consistent,
        "issues": [serialize_consistency_issue(i) for i in report.issues],
        "warnings": [serialize_consistency_warning(w) for w in report.warnings],
    }


def deserialize_consistency_report(data: dict):
    from ..engine import ConsistencyReport

    return ConsistencyReport(
        consistent=data["consistent"],
        issues=[deserialize_consistency_issue(i) for i in data.get("issues", [])],
        warnings=[deserialize_consistency_warning(w) for w in data.get("warnings", [])],
    )
