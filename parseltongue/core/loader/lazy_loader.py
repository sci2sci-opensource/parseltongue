"""
Parseltongue Lazy Loader — fault-tolerant loading for .pltg files.

Unlike the standard Loader which aborts on first error, LazyLoader
parses all directives into an AST, builds a dependency graph, and
executes in topological order.  When a directive fails, only its
dependents are skipped — everything else continues loading.

Usage::

    from parseltongue.core.loader import lazy_load_pltg

    result = lazy_load_pltg("demo.pltg")
    result.system       # the (partially) loaded System
    result.errors       # {node: exception} for failed directives
    result.skipped      # {node: failed_dep_node} — the skip subtree
    result.loaded       # set of successfully loaded nodes
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Collection

from ..ast import DirectiveNode, parse_directive, resolve_graph
from ..atoms import Symbol
from ..engine import DiffKeyError, _execute_directive
from ..lang import Sentence
from ..system import System
from .fs import LoaderFS
from .loader import DiffCheckError, Loader
from .loader_morphism import LoaderAnnotatedDirective, ModuleSource

log = logging.getLogger("parseltongue")


def format_loc(file: str | None, line: int = 0, col: int = 1) -> str:
    """Format source location as a clickable file:// link with URL-encoded path.

    Error messages keep the absolute clickable form; use display_loc for
    report/screen surfaces where the project root is already known.
    """
    if not file:
        return "?"
    from urllib.parse import quote

    loc = "file://" + quote(file, safe="/")
    if line:
        loc += f":{line}:{col}"
    return loc


def display_loc(file: str | None, line: int = 0, col: int = 1) -> str:
    """Format a source location for display.

    Paths under the process working directory render project-relative —
    the reader knows the project root; the machine prefix is noise. Paths
    outside it keep the clickable file:// form.
    """
    if not file:
        return "?"
    from pathlib import Path

    try:
        loc = Path(file).resolve().relative_to(Path.cwd()).as_posix()
    except ValueError:
        return format_loc(file, line, col)
    if line:
        loc += f":{line}:{col}"
    return loc


def collapse_alias_shadows(dangling, referenced, engine) -> set:
    """Collapse import-alias shadows out of a dangling set.

    The loader registers an imported module's directives under every alias
    prefix, so several store keys can bind the *same* frozen directive
    object (e.g. ``lists.map`` and ``std.lists.map``). Likewise an alias
    defterm — a Term whose definition is a bare Symbol naming another
    directive — is a name-binding, not content. A directive therefore
    dangles only if NO name bound to it is referenced, and an alias
    defterm is referenced iff its target is. Single source of truth for
    this measure — the coverage tests import it too.
    """
    from ..atoms import Symbol

    stores = (engine.facts, engine.axioms, engine.terms, engine.theorems)

    def _lookup(name):
        for store in stores:
            if name in store:
                return store[name]
        return None

    referenced_ids = {id(obj) for obj in map(_lookup, referenced) if obj is not None}

    def _is_referenced(name):
        if name in referenced:
            return True
        obj = _lookup(name)
        return obj is not None and id(obj) in referenced_ids

    def _alias_referenced(name, seen):
        if name in seen:
            return False  # cycle guard
        seen.add(name)
        term = engine.terms.get(name)
        if term is None or not isinstance(term.definition, Symbol):
            return False
        target = str(term.definition)
        return _is_referenced(target) or _alias_referenced(target, seen)

    return {n for n in dangling if not _is_referenced(n) and not _alias_referenced(n, set())}


@dataclass
class LocatedItem:
    """A consistency item enriched with source location."""

    name: str
    source_file: str | None
    source_line: int
    item: Any  # original item from ConsistencyIssue/ConsistencyWarning
    kind: str | None = None  # directive kind: fact, axiom, defterm, derive, diff, etc.

    @property
    def loc(self) -> str:
        return display_loc(self.source_file, self.source_line)


@dataclass
class LocatedConsistencyReport:
    """Wraps a ConsistencyReport with source locations from the loader AST."""

    report: Any  # ConsistencyReport
    _node_index: dict[str, DirectiveNode] = field(default_factory=dict, repr=False)
    _engine: Any = field(default=None, repr=False)  # Engine

    def _locate(self, name: str) -> tuple[str | None, int, str | None]:
        node = self._node_index.get(name)
        if node:
            return node.source_file, node.source_line, node.kind
        return None, 0, None

    def located_issues(self) -> list[tuple[Any, list[LocatedItem]]]:
        """Return (issue, [LocatedItem, ...]) for each issue."""
        from ..engine import IssueType

        result = []
        for issue in self.report.issues:
            located = []
            for item in issue.items:
                if issue.type in (IssueType.DIFF_DIVERGENCE, IssueType.DIFF_VALUE_DIVERGENCE):
                    name = item.name
                elif isinstance(item, tuple):
                    name = item[0]
                else:
                    name = str(item)
                sf, sl, kind = self._locate(name)
                located.append(LocatedItem(name=name, source_file=sf, source_line=sl, item=item, kind=kind))
            result.append((issue, located))
        return result

    def danglings(self) -> list[LocatedItem]:
        """Find definitions referenced by nothing (not consumed by diffs, theorems, or terms)."""
        if self._engine is None:
            return []
        engine = self._engine

        referenced_by: dict[str, set[str]] = {}
        for name in list(engine.facts) + list(engine.axioms) + list(engine.terms):
            referenced_by.setdefault(name, set())

        for thm_name, thm in engine.theorems.items():
            for dep in thm.derivation:
                referenced_by.setdefault(dep, set()).add(thm_name)
            referenced_by.setdefault(thm_name, set())

        for diff_name, params in engine.diffs.items():
            referenced_by.setdefault(params["replace"], set()).add(diff_name)
            referenced_by.setdefault(params["with"], set()).add(diff_name)

        for term_name, term in engine.terms.items():
            if term.definition is not None:
                for sym in self._collect_symbols(term.definition):
                    referenced_by.setdefault(sym, set()).add(term_name)

        for ax_name, ax in engine.axioms.items():
            for sym in self._collect_symbols(ax.wff):
                if sym in engine.terms or sym in engine.facts or sym in engine.axioms or sym in engine.theorems:
                    referenced_by.setdefault(ax_name, set()).add(sym)

        # A declared type is referenced by every node that declares it
        for referrer, type_names in engine.dsl.typing.references().items():
            for type_name in type_names:
                referenced_by.setdefault(type_name, set()).add(referrer)

        diff_names = set(engine.diffs.keys())
        all_names = set(engine.facts) | set(engine.axioms) | set(engine.terms) | set(engine.theorems)
        dangling = {name for name in all_names if not referenced_by.get(name) and name not in diff_names}
        referenced = {name for name, parents in referenced_by.items() if parents}
        dangling_names = sorted(collapse_alias_shadows(dangling, referenced, engine))

        result = []
        for name in dangling_names:
            sf, sl, kind = self._locate(name)
            result.append(LocatedItem(name=name, source_file=sf, source_line=sl, item=name, kind=kind))
        return result

    @staticmethod
    def _collect_symbols(expr) -> set[str]:
        from ..atoms import Symbol

        if isinstance(expr, Symbol):
            return {str(expr)}
        if isinstance(expr, (list, tuple)):
            result: set[str] = set()
            for item in expr:
                result |= LocatedConsistencyReport._collect_symbols(item)
            return result
        return set()

    def located_warnings(self) -> list[tuple[Any, list[LocatedItem]]]:
        """Return (warning, [LocatedItem, ...]) for each warning."""
        result = []
        for warning in self.report.warnings:
            located = []
            for item in warning.items:
                name = str(item)
                sf, sl, kind = self._locate(name)
                located.append(LocatedItem(name=name, source_file=sf, source_line=sl, item=item, kind=kind))
            result.append((warning, located))
        return result

    @property
    def consistent(self) -> bool:
        return self.report.consistent

    def __str__(self) -> str:
        if self.consistent and not self.report.warnings:
            return "System is fully consistent"
        lines = []
        if not self.consistent:
            lines.append(f"System inconsistent: {len(self.report.issues)} issue(s)")
        for issue, items in self.located_issues():
            lines.append(f"  {issue.type.value}:")
            for li in items:
                lines.append(f"    {li.name} @ {li.loc}")
        for warning, items in self.located_warnings():
            lines.append(f"  [warning] {warning.type.value}:")
            for li in items:
                lines.append(f"    {li.name} @ {li.loc}")
        return "\n".join(lines)


@dataclass
class LazyLoadResult:
    """Result of a lazy load — partial success is possible.

    ``errors``  maps failed DirectiveNode -> Exception (root causes).
    ``skipped`` maps skipped DirectiveNode -> the DirectiveNode whose
                failure caused the skip (walk .children to trace).
    ``loaded``  is the set of DirectiveNodes that executed successfully.
    """

    system: System
    errors: dict[DirectiveNode, Exception] = field(default_factory=dict)
    skipped: dict[DirectiveNode, DirectiveNode] = field(default_factory=dict)
    loaded: set[DirectiveNode] = field(default_factory=set)
    loader_warnings: list[tuple[str, str | None, int]] = field(default_factory=list, repr=False)
    _all_nodes: list[DirectiveNode] = field(default_factory=list, repr=False)

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def partial(self) -> bool:
        return bool(self.errors) and bool(self.loaded)

    def root_cause(self, node: DirectiveNode) -> DirectiveNode | None:
        """Trace a skipped node back to the root error node."""
        seen: set[int] = set()
        current = node
        while current in self.skipped and id(current) not in seen:
            seen.add(id(current))
            current = self.skipped[current]
        return current if current in self.errors else None

    def error_trees(self) -> dict[DirectiveNode, list[DirectiveNode]]:
        """Map each root error node to the list of nodes it caused to skip."""
        trees: dict[DirectiveNode, list[DirectiveNode]] = {n: [] for n in self.errors}
        for node in self.skipped:
            root = self.root_cause(node)
            if root is not None:
                trees[root].append(node)
        return trees

    @staticmethod
    def _loc(node: DirectiveNode) -> str:
        """Format source location as a clickable file:// link."""
        return format_loc(node.source_file, node.source_line)

    def summary(self) -> str:
        lines = [f"Loaded: {len(self.loaded)}, Errors: {len(self.errors)}, Skipped: {len(self.skipped)}"]
        for error_node, cascade in self.error_trees().items():
            loc = self._loc(error_node)
            lines.append(f"  ERROR {error_node.name} ({error_node.kind}) at {loc}: {self.errors[error_node]}")
            for skipped_node in sorted(cascade, key=lambda n: n.source_order):
                loc = self._loc(skipped_node)
                lines.append(f"    SKIP {skipped_node.name} ({skipped_node.kind}) at {loc}")
        return "\n".join(lines)

    def roots(self) -> list[str]:
        """Names not consumed by any other directive — the roots for a full probe."""
        if hasattr(self, '_roots_cache'):
            return self._roots_cache  # type: ignore[has-type]
        engine = self.system.engine
        referenced: set[str] = set()
        for thm in engine.theorems.values():
            referenced.update(thm.derivation)
        for term in engine.terms.values():
            if term.definition is not None:
                referenced.update(LocatedConsistencyReport._collect_symbols(term.definition))
        # Don't count diff sides as referenced — probe doesn't walk diffs
        all_names = [n.name for n in self._all_nodes if n.name and n.kind != "diff"]
        self._roots_cache = [n for n in all_names if n not in referenced]
        return self._roots_cache

    def _build_node_index(self) -> dict[str, DirectiveNode]:
        if not hasattr(self, '_node_index_cache'):
            self._node_index_cache = {node.name: node for node in self._all_nodes if node.name}
        return self._node_index_cache

    def _at_diff(self, error: DiffKeyError) -> DiffCheckError:
        """The diff check's error, at the source location of the diff it was raised in."""
        node = self._build_node_index().get(error.diff)
        file, line = (node.source_file or "", node.source_line) if node else ("", 0)
        return DiffCheckError(error.args[0], file=file, line=line, cause=error)

    def consistency(self) -> LocatedConsistencyReport:
        """Run consistency check and enrich with source locations from AST."""
        try:
            report = self.system.engine.consistency()
        except DiffKeyError as e:
            raise self._at_diff(e) from e
        return LocatedConsistencyReport(report=report, _node_index=self._build_node_index(), _engine=self.system.engine)

    def consistency_incremental(self, diffs_to_patch: set[str]) -> LocatedConsistencyReport:
        """Run evidence checks (full) + diff checks (only diffs_to_patch) + typing findings."""
        from ..engine import ConsistencyReport, _typing_findings

        engine = self.system.engine
        issues, warnings = engine._check_evidence()
        try:
            diff_issues, diff_warnings = engine._check_diffs(diffs_to_patch)
        except DiffKeyError as e:
            raise self._at_diff(e) from e
        issues.extend(diff_issues)
        warnings.extend(diff_warnings)
        type_issues, type_warnings = _typing_findings(engine.dsl)
        issues.extend(type_issues)
        warnings.extend(type_warnings)
        report = ConsistencyReport(consistent=len(issues) == 0, issues=issues, warnings=warnings)
        return LocatedConsistencyReport(report=report, _node_index=self._build_node_index(), _engine=engine)


class LazyLoader(Loader):
    """Extends Loader with fault-tolerant, dependency-aware loading.

    Overrides _load_source to:
    1a. Parse all directives and collect defined names
    1b. Execute effects by priority rank (imports first, prints last)
    1c. Patch bare symbols against collected names, build DirectiveNodes
    2. Resolve the dependency graph (children/dependents)
    3. Separate and execute remaining effects
    4. Topological execution of named directives; on error skip dependents
    """

    # Effects that must run before directives, ranked by priority.
    # Lower rank = runs first.  Stable sort preserves source order within rank.
    # Effects that must run before directives (sorted by rank within this group).
    PRE_DIRECTIVE_EFFECTS: list[list[str]] = [
        ["context"],
        ["load-document", "load-documents"],
        ["import"],
    ]
    # Effects that run after all directives have executed.
    POST_DIRECTIVE_EFFECTS: list[list[str]] = [
        ["run-on-entry"],
        ["verify-manual"],
        ["print", "consistency", "dangerously-eval"],
    ]

    def _effect_rank(self, head: str, ranking: list[list[str]]) -> int:
        for rank, names in enumerate(ranking):
            if head in names:
                return rank
        return len(ranking)

    def _is_pre_directive(self, head: str) -> bool:
        return any(head in names for names in self.PRE_DIRECTIVE_EFFECTS)

    def __init__(
        self,
        lib_paths: list[str] | None = None,
        fs: LoaderFS | None = None,
        builtin_effects: Collection[str] | None = None,
    ):
        super().__init__(lib_paths=lib_paths, fs=fs, builtin_effects=builtin_effects)
        self._all_nodes: list[DirectiveNode] = []
        self._result: LazyLoadResult | None = None
        self._failed_names: dict[str, DirectiveNode] = {}  # global across modules

    def _patch_symbols_from_names(self, expr, known_names, skip_index=None):
        """Like _patch_symbols but resolves against a set of known names
        instead of checking the engine. Used during lazy parsing when
        the engine hasn't registered anything yet.

        Also resolves module aliases (e.g. pass1.X → sources.pass1.X)
        for cross-module references."""
        if not isinstance(expr, list):
            return
        for i, item in enumerate(expr):
            if i == skip_index:
                continue
            if isinstance(item, Symbol) and not str(item).startswith(("?", ":")):
                s = str(item)
                candidate = f"{self._current.module_name}.{s}"
                if candidate in known_names:
                    expr[i] = Symbol(candidate)
                else:
                    for alias, canonical in self._module_aliases.items():
                        prefix = alias + "."
                        if s.startswith(prefix):
                            expr[i] = Symbol(canonical + s[len(alias) :])
                            break
            elif isinstance(item, list):
                self._patch_symbols_from_names(item, known_names)

    def _load_source(self, system, source):
        """Parse all directives, build dep graph, execute with fault tolerance."""
        order = len(self._all_nodes)

        # Phase 1a: Parse via engine — get analyzed directives with
        # source metadata, definition analysis, and skip indices.
        ms = ModuleSource(
            source="",
            source_file=self._current.current_file,
            module_name=self._current.module_name,
            is_main=self._current.is_main,
        )
        result = self._engine.evaluate(source, local_env=ms)

        # Record any parse errors — the morphism recovered what it could
        if self._result and result.parse_errors:
            from .loader import PltgError

            for err_line, err in result.parse_errors:
                node = parse_directive([], order)
                node.source_file = self._current.current_file
                node.source_line = err_line
                self._result.errors[node] = PltgError(
                    str(err),
                    file=self._current.current_file,
                    line=err_line,
                    stack=list(self._file_stack),
                    cause=err,
                )

        raw_exprs: list[tuple[Sentence, int, int]] = []  # (expr, order, line)
        defined_names: set[str] = set()
        # Map order → LAD for later phases that need analysis metadata.
        # MUST be local — recursive _load_source calls (via imports) would
        # overwrite an instance variable, losing the parent module's LADs.
        lad_by_order: dict[int, LoaderAnnotatedDirective] = {}

        for lad in result.directives:
            ad = lad.directive
            expr = ad.sentence.expr
            line = ad.sentence.line

            if lad.is_definition and ad.node.name:
                # Collect the namespaced name (what it will be after patching)
                bare_name = str(ad.node.name)
                name = f"{self._current.module_name}.{bare_name}" if lad.needs_namespace else bare_name
                if name in defined_names:
                    log.warning("Duplicate name '%s' at %s:%d", name, self._current.current_file, line)
                    if self._result:
                        self._result.loader_warnings.append(
                            (f"Duplicate name '{name}'", self._current.current_file, line)
                        )
                defined_names.add(name)
                # Also collect enumeration members declared by (deftype Name (one-of ...))
                from ..lang import DEFTYPE, KW_OF, ONE_OF, get_keyword

                if (
                    isinstance(expr, (list, tuple))
                    and len(expr) >= 3
                    and expr[0] == DEFTYPE
                    and isinstance(expr[2], (list, tuple))
                    and expr[2]
                    and expr[2][0] == ONE_OF
                    and get_keyword(expr[2], KW_OF, None) is None
                ):
                    idx_m = 1
                    spec = expr[2]
                    while idx_m < len(spec):
                        item = spec[idx_m]
                        if isinstance(item, str) and not isinstance(item, Symbol) and item.startswith(":"):
                            idx_m += 2
                            continue
                        m_name = str(item)
                        if lad.needs_namespace and "." not in m_name:
                            m_name = f"{self._current.module_name}.{m_name}"
                        defined_names.add(m_name)
                        idx_m += 1

            lad_by_order[order] = lad
            raw_exprs.append((expr, order, line))
            order += 1

        # Phase 1b: Separate effects into pre/post-directive, execute pre now.
        directive_exprs: list[tuple[list | tuple, int, int]] = []
        pre_effects: list[tuple[list | tuple, int, int]] = []
        post_effects: list[tuple[list | tuple, int, int]] = []
        for expr, ord_idx, line in raw_exprs:
            if not isinstance(expr, (list, tuple)) or not expr:
                continue
            maybe_lad = lad_by_order.get(ord_idx)
            if maybe_lad and maybe_lad.is_definition:
                directive_exprs.append((expr, ord_idx, line))
            elif self._is_pre_directive(str(expr[0])):
                pre_effects.append((expr, ord_idx, line))
            else:
                post_effects.append((expr, ord_idx, line))

        pre_effects.sort(key=lambda e: self._effect_rank(str(e[0][0]), self.PRE_DIRECTIVE_EFFECTS))

        ctx = result.context
        for expr, ord_idx, line in pre_effects:
            maybe_lad = lad_by_order.get(ord_idx)
            try:
                if maybe_lad:
                    self._engine.patch_one(maybe_lad, ctx)
                    self._engine.delegate_one(maybe_lad)
                else:
                    _execute_directive(system.engine, expr)
            except Exception as e:
                log.warning("Effect at %s:%d failed: %s", self._current.current_file, line, e)
                if self._result:
                    node = parse_directive(expr, ord_idx)
                    node.source_file = self._current.current_file
                    node.source_line = line
                    self._result.errors[node] = e

        # Phase 1c: Patch all directives via engine, then build DirectiveNodes.
        # Include cross-module failed names so dotted refs resolve for dep tracking
        # (e.g. base.base-fail → sources.base.base-fail matches _failed_names).
        patch_names = defined_names | set(self._failed_names)
        lad_by_node: dict[int, LoaderAnnotatedDirective] = {}  # id(node) → LAD
        for expr, ord_idx, line in directive_exprs:
            maybe_lad = lad_by_order.get(ord_idx)
            if maybe_lad:
                self._engine.patch_one(maybe_lad, ctx, extra_names=patch_names)

        nodes: list[DirectiveNode] = []
        for expr, ord_idx, line in directive_exprs:
            node = parse_directive(expr, ord_idx)
            node.source_file = self._current.current_file
            node.source_line = line
            nodes.append(node)
            maybe_lad = lad_by_order.get(ord_idx)
            if maybe_lad:
                lad_by_node[id(node)] = maybe_lad

        # Phase 2: Resolve the dependency graph
        resolve_graph(nodes)

        # Phase 3: Named directives only (effects already executed in Phase 1b)
        named_nodes = [n for n in nodes if n.name is not None]

        # Phase 4: Topological execution — engine patches + delegates per directive
        executed: set[str] = set()
        executed_ids: set[int] = set()
        visiting: set[str] = set()

        def _execute_node(node: DirectiveNode) -> bool:
            assert node.name is not None
            if system.engine.overridable:
                if id(node) in executed_ids:
                    return True
            elif node.name in executed:
                return True
            if node.name in self._failed_names:
                return False
            if node.name in visiting:
                return True
            visiting.add(node.name)

            # Check intra-module children (graph-linked dependencies)
            for child in node.children:
                if not _execute_node(child):
                    self._failed_names[node.name] = node
                    if self._result:
                        self._result.skipped[node] = child
                    log.info("Skipping '%s': dependency '%s' failed", node.name, child.name)
                    visiting.discard(node.name)
                    return False

            # Check cross-module dependencies (not graph-linked)
            for dep_name in node.dep_names:
                if dep_name in self._failed_names:
                    failed_dep = self._failed_names[dep_name]
                    self._failed_names[node.name] = node
                    if self._result:
                        self._result.skipped[node] = failed_dep
                    log.info("Skipping '%s': cross-module dependency '%s' failed", node.name, dep_name)
                    visiting.discard(node.name)
                    return False

            try:
                lad = lad_by_node.get(id(node))
                if lad:
                    self._engine.delegate_one(lad)
                else:
                    _execute_directive(system.engine, node.expr)
                executed.add(node.name)
                executed_ids.add(id(node))
                if self._result:
                    self._result.loaded.add(node)
                return True
            except Exception as e:
                # import traceback as _tb
                #
                # e._loader_tb = _tb.format_exc()
                self._failed_names[node.name] = node
                if self._result:
                    self._result.errors[node] = e
                log.warning("Directive '%s' failed: %s", node.name, e)
                return False
            finally:
                visiting.discard(node.name)

        # Execute all named nodes in source order
        for node in named_nodes:
            _execute_node(node)

        # Phase 5: Post-directive effects (print, verify-manual, consistency, etc.)
        # Engine is populated — patch symbols against it before executing.
        post_effects.sort(key=lambda e: self._effect_rank(str(e[0][0]), self.POST_DIRECTIVE_EFFECTS))
        for expr, ord_idx, line in post_effects:
            maybe_lad = lad_by_order.get(ord_idx)
            try:
                if maybe_lad:
                    self._engine.patch_one(maybe_lad, ctx)
                    self._engine.delegate_one(maybe_lad)
                else:
                    self._engine.patch_expr(expr, module_name=self._current.module_name)
                    _execute_directive(system.engine, expr)
            except Exception as e:
                log.warning("Effect at %s:%d failed: %s", self._current.current_file, line, e)
                if self._result:
                    node = parse_directive(expr, ord_idx)
                    node.source_file = self._current.current_file
                    node.source_line = line
                    self._result.errors[node] = e

        self._all_nodes.extend(nodes)

    def load_main(
        self, path: str, effects: dict[str, Any] | None = None, strict: bool = False, **system_kwargs
    ) -> System:
        """Load with fault tolerance. Access result via .last_result.

        Args:
            strict: If True, raise on first error with full traceback.
        """
        self._result = LazyLoadResult(system=System())
        system = super().load_main(path, effects=effects, **system_kwargs)
        self._result.system = system
        self._result._all_nodes = self._all_nodes
        if strict and self._result.errors:
            import os
            import traceback
            from urllib.parse import quote

            parts = []
            for node, exc in self._result.errors.items():
                src = (node.source_file or "(unknown)").replace("\\", "/")
                rel = os.path.relpath(src) if node.source_file else "(unknown)"
                line = max(node.source_line, 1)
                uri = f"file://{quote(src, safe='/')}:{line}:1"
                tb = ''.join(traceback.format_exception(type(exc), exc, exc.__traceback__))
                parts.append(
                    f"\n{'='*60}\n"
                    f"ERROR in {node.name or '(unnamed)'} at {rel}:{line}\n"
                    f"  {exc}\n"
                    f"{uri}\n"
                    f"\n{tb}"
                )
            raise SystemError(f"{len(self._result.errors)} error(s) during load:\n{''.join(parts)}")
        return system

    def hot_patch(
        self,
        changed_files: set[str],
        node_index: dict[str, dict],
    ) -> set[str]:
        """Re-process changed files through the loader pipeline.

        1. Find names defined in changed files (via node_index)
        2. Retract old names from engine
        3. Re-parse changed .pltg files through LoaderEngine (full pipeline)
        4. Re-register changed document files

        The result's directive nodes follow: a changed file's nodes are the
        ones its patched directives parse to now, so its roots (and a probe
        from them) see the names the change added and not the ones it removed.

        Returns the set of changed definition names: those the changed files
        defined before, and those they define now.
        """
        from pathlib import Path

        from .loader_engine import LoaderEngine

        assert self._result is not None, "hot_patch requires a prior load"
        engine = self._result.system.engine

        # Re-register any changed non-.pltg document files first (even when no .pltg changed)
        changed_pltg_files: list[str] = []
        for f in changed_files:
            if not f.endswith(".pltg"):
                try:
                    content = self.fs.read_text(f)
                    for doc_name in list(engine.documents):
                        if f.endswith(doc_name) or Path(f).stem == doc_name or Path(f).name == doc_name:
                            engine.register_document(doc_name, content)
                            break
                except OSError:
                    pass
            else:
                changed_pltg_files.append(f)

        # Find names defined in changed .pltg files
        changed_names: set[str] = set()
        for name, info in node_index.items():
            if info.get("source_file", "") in changed_files:
                changed_names.add(name)

        if not changed_names and not changed_pltg_files:
            return set()

        # Retract old definitions
        for name in changed_names:
            try:
                engine.retract(name)
            except KeyError:
                pass

        # Build a LoaderEngine wrapping the live engine, preserving alias tables
        loader_engine = LoaderEngine(inner=engine)
        if getattr(self, "_engine", None) is not None:
            loader_engine.module_aliases.update(self._engine.module_aliases)
            loader_engine.entity_aliases.update(self._engine.entity_aliases)
            loader_engine.names_to_modules.update(self._engine.names_to_modules)

        # Restore module aliases from node_index (infer from dotted names)
        for name in node_index:
            if "." in name:
                module = name.rsplit(".", 1)[0]
                loader_engine.names_to_modules.setdefault(name, module)

        new_nodes: list[DirectiveNode] = []
        for f in changed_pltg_files:

            try:
                content = self.fs.read_text(f)
            except OSError:
                continue

            # Determine module context from node_index
            module_name = ""
            is_main = True
            for name, info in node_index.items():
                if info.get("source_file") == f and "." in name:
                    module_name = name.rsplit(".", 1)[0]
                    is_main = False
                    break

            ms = ModuleSource(
                source="",
                source_file=f,
                module_name=module_name,
                is_main=is_main,
            )

            try:
                result = loader_engine.evaluate(content, local_env=ms)
                ctx = result.context
                for lad in result.directives:
                    # Only re-execute definitions — effects (load-document,
                    # import, context, print, etc.) were already run
                    if not lad.is_definition:
                        continue
                    try:
                        loader_engine.patch_one(lad, ctx)
                        loader_engine.delegate_one(lad)
                    except Exception as e:
                        log.warning("Hot-patch directive failed for %s: %s", lad.directive.node.name, e)
                        continue
                    # As a load builds them: parsed after patching, so namespaced
                    node = parse_directive(lad.directive.sentence.expr, len(new_nodes))
                    node.source_file = f
                    node.source_line = lad.directive.sentence.line
                    new_nodes.append(node)
            except Exception as e:
                log.warning("Hot-patch failed for %s: %s", f, e)

        changed_names |= {n.name for n in new_nodes if n.name}
        patched_files = set(changed_pltg_files)
        kept = [
            n for n in self._result._all_nodes if n.source_file not in patched_files and n.name not in changed_names
        ]
        self._result._all_nodes[:] = kept + new_nodes
        for cache in ("_roots_cache", "_node_index_cache"):
            self._result.__dict__.pop(cache, None)

        return changed_names

    @property
    def last_result(self) -> LazyLoadResult | None:
        return self._result

    @property
    def ast(self) -> list[DirectiveNode]:
        """All parsed DirectiveNodes from the most recent load."""
        return self._all_nodes


def lazy_load_pltg(
    path: str, effects: dict[str, Any] | None = None, strict: bool = False, **system_kwargs
) -> LazyLoadResult:
    """Load a .pltg file with fault tolerance.

    Unlike load_pltg which fails on first error, this parses all
    directives, builds a dependency graph, and executes what it can.
    Failed directives and their dependents are recorded but don't
    block the rest.

    Args:
        strict: If True, raise on first error with full traceback.

    Returns:
        LazyLoadResult with system, errors, skipped, and loaded.
        Use ``result.error_trees()`` to see each failure and its
        skipped subtree.  Use ``node.walk_dependents()`` to see
        everything downstream of a specific node.
    """
    loader = LazyLoader()
    loader.load_main(path, effects=effects, strict=strict, **system_kwargs)
    assert loader.last_result is not None
    return loader.last_result
