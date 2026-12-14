"""
Default operator environment and documentation for Parseltongue systems.
"""

import operator
from typing import Any

from .atoms import Symbol
from .lang import EQ

# ============================================================
# Operator Constants
# ============================================================

# Arithmetic
ADD = Symbol("+")
SUB = Symbol("-")
MUL = Symbol("*")
DIV = Symbol("/")
MOD = Symbol("mod")

# Comparison
GT = Symbol(">")
LT = Symbol("<")
GE = Symbol(">=")
LE = Symbol("<=")
NE = Symbol("!=")

# Logic
AND = Symbol("and")
OR = Symbol("or")
NOT = Symbol("not")
IMPLIES = Symbol("implies")

# Records
GET = Symbol("get")

ARITHMETIC_OPS = (ADD, SUB, MUL, DIV, MOD)
COMPARISON_OPS = (GT, LT, GE, LE, EQ, NE)
LOGIC_OPS = (AND, OR, NOT, IMPLIES)
RECORD_OPS = (GET,)


# ============================================================
# Engine Documentation
# ============================================================

ENGINE_DOCS = {
    # Arithmetic
    ADD: {
        "category": "arithmetic",
        "description": "Add two numbers.  Also used symbolically in formal terms: (+ eve-morning adam-morning).",
        "example": "(+ 2 3)",
        "expected": 5,
    },
    SUB: {
        "category": "arithmetic",
        "description": "Subtract second from first.  Useful for computing "
        "differences between terms: (- morning-total afternoon-total).",
        "example": "(- 10 4)",
        "expected": 6,
    },
    MUL: {
        "category": "arithmetic",
        "description": "Multiply two numbers.  Used in computed terms like "
        "bonus calculations: (* base-salary bonus-rate).",
        "example": "(* 3 7)",
        "expected": 21,
    },
    DIV: {
        "category": "arithmetic",
        "description": "Divide first by second (true division).  Used for computing ratios: (/ (- q3 q2) q2).",
        "example": "(/ 10 2)",
        "expected": 5.0,
    },
    MOD: {
        "category": "arithmetic",
        "description": "Remainder of first divided by second.",
        "example": "(mod 10 3)",
        "expected": 1,
    },
    # Comparison
    GT: {
        "category": "comparison",
        "description": "True if first is strictly greater than second.  "
        "Common in term definitions: (> sensitivity 90).",
        "example": "(> 5 3)",
        "expected": True,
    },
    LT: {
        "category": "comparison",
        "description": "True if first is strictly less than second.",
        "example": "(< 2 8)",
        "expected": True,
    },
    GE: {
        "category": "comparison",
        "description": "True if first is greater than or equal to second.",
        "example": "(>= 5 5)",
        "expected": True,
    },
    LE: {
        "category": "comparison",
        "description": "True if first is less than or equal to second.",
        "example": "(<= 3 5)",
        "expected": True,
    },
    EQ: {
        "category": "comparison",
        "description": "True if both values are equal.  Also the core of "
        "rewrite rules — axioms of the form (= LHS RHS) are "
        "applied as left-to-right rewrites during evaluation.",
        "example": "(= 5 5)",
        "expected": True,
    },
    NE: {
        "category": "comparison",
        "description": "True if values are not equal.",
        "example": "(!= 5 6)",
        "expected": True,
    },
    # Logic
    AND: {
        "category": "logic",
        "description": "Logical AND (variadic).  True only if all operands are true.  "
        "Accepts 2 or more arguments: (and a b), (and a b c d).",
        "example": "(and true true false)",
        "expected": False,
    },
    OR: {
        "category": "logic",
        "description": "Logical OR (variadic).  True if at least one operand is true.  "
        "Accepts 2 or more arguments: (or a b), (or a b c d).",
        "example": "(or false false true)",
        "expected": True,
    },
    NOT: {
        "category": "logic",
        "description": "Logical NOT.  Negates a boolean.  Used in derivations: (not (> specificity 90)).",
        "example": "(not true)",
        "expected": False,
    },
    IMPLIES: {
        "category": "logic",
        "description": "Logical implication.  False only when antecedent is true and consequent is false.",
        "example": "(implies true false)",
        "expected": False,
    },
    # Records
    GET: {
        "category": "record",
        "description": "The value of a record's field.  A record is a keyword list, "
        "(:x 1 :y 2); (get r :x) is the value after :x.  Typed by the "
        "record's type: an unknown field is a type error.",
        "example": "(get (quote (:x 1 :y 2)) :y)",
        "expected": 2,
    },
}


# ============================================================
# Default Operator Mapping
# ============================================================


def typed_equal(a: Any, b: Any) -> bool:
    """Equality that keeps Bool and Num apart (recursively) and equates list/tuple sequences."""
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(typed_equal(x, y) for x, y in zip(a, b))
    return bool(a == b)


def typed_add(*args: Any) -> Any:
    """Variadic addition for numbers or concatenation for list/tuple/str sequences."""
    if not args:
        return 0
    acc = args[0]
    for nxt in args[1:]:
        if isinstance(acc, (list, tuple)) and isinstance(nxt, (list, tuple)):
            acc = list(acc) + list(nxt)
        else:
            acc = operator.add(acc, nxt)
    return acc


def typed_sub(*args: Any) -> Any:
    """Unary negation (- x) or left-associative variadic subtraction (- a b c …)."""
    if not args:
        raise TypeError("- expects at least 1 argument")
    if len(args) == 1:
        return -args[0]
    acc = args[0]
    for nxt in args[1:]:
        acc = operator.sub(acc, nxt)
    return acc


def typed_mul(*args: Any) -> Any:
    """Variadic multiplication (* a b c …)."""
    if not args:
        return 1
    acc = args[0]
    for nxt in args[1:]:
        acc = operator.mul(acc, nxt)
    return acc


def typed_div(*args: Any) -> Any:
    """Unary reciprocal (/ x) or left-associative variadic division (/ a b c …)."""
    if not args:
        raise TypeError("/ expects at least 1 argument")
    if len(args) == 1:
        return operator.truediv(1, args[0])
    acc = args[0]
    for nxt in args[1:]:
        acc = operator.truediv(acc, nxt)
    return acc


def typed_order(compare: Any) -> Any:
    """Chained order comparison (2+ args) that orders members of one enumeration by rank
    and refuses to order unordered members, members of different enumerations, or Bool."""

    def _pair(a: Any, b: Any) -> bool:
        if isinstance(a, bool) or isinstance(b, bool):
            raise TypeError(f"cannot order Bool values: {a!r} and {b!r}")
        ea, eb = getattr(a, "enum", None), getattr(b, "enum", None)
        ra, rb = getattr(a, "rank", None), getattr(b, "rank", None)
        if ea is None and eb is None and ra is None and rb is None:
            return bool(compare(a, b))
        if ra is None or rb is None or ea != eb:
            raise TypeError(f"{a} and {b} are not members of one ordered enumeration")
        return bool(compare(ra, rb))

    def ordered(*args: Any) -> bool:
        if len(args) < 2:
            raise TypeError("order comparison expects at least 2 arguments")
        return all(_pair(args[i], args[i + 1]) for i in range(len(args) - 1))

    return ordered


def typed_ne(*args: Any) -> bool:
    """Pairwise inequality (2+ args): True iff no two arguments are typed_equal."""
    if len(args) < 2:
        raise TypeError("!= expects at least 2 arguments")
    return all(not typed_equal(args[i], args[j]) for i in range(len(args)) for j in range(i + 1, len(args)))


def typed_implies(*args: Any) -> bool:
    """Right-associative logical implication (2+ args): a → (b → c)."""
    if len(args) < 2:
        raise TypeError("implies expects at least 2 arguments")
    return bool(any(not p for p in args[:-1]) or args[-1])


def record_get(record: Any, *fields: Any) -> Any:
    """The value after ``field`` in a keyword list ``(:k v :k v …)``; variadic for nested records."""
    if not fields:
        raise TypeError("get expects at least one field")
    current = record
    for field in fields:
        if not isinstance(current, (list, tuple)):
            raise TypeError(f"expected record list, got {type(current).__name__}")
        items = list(current)
        found = False
        for i in range(0, len(items) - 1, 2):
            if items[i] == field:
                current = items[i + 1]
                found = True
                break
        if not found:
            raise KeyError(f"record has no field {field}")
    return current


DEFAULT_OPERATORS: dict[Symbol, Any] = {
    # Special case, eq from lang can act as operator (variadic: all args equal)
    EQ: lambda *args: all(typed_equal(a, args[0]) for a in args[1:]),
    # Arithmetic (variadic)
    ADD: typed_add,
    SUB: typed_sub,
    MUL: typed_mul,
    DIV: typed_div,
    MOD: operator.mod,
    # Comparison (chained / variadic)
    GT: typed_order(operator.gt),
    LT: typed_order(operator.lt),
    GE: typed_order(operator.ge),
    LE: typed_order(operator.le),
    NE: typed_ne,
    # Logic (variadic)
    AND: lambda *args: all(args),
    OR: lambda *args: any(args),
    NOT: lambda a: not a,
    IMPLIES: typed_implies,
    # Records (variadic nested path)
    GET: record_get,
}
