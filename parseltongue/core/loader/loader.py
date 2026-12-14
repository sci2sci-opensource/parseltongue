"""
Parseltongue Loader — file-based loading for .pltg files.

Provides Loader as the main class and load_pltg() as a convenience entry
point for loading .pltg files with import resolution, run-on-entry gating,
document loading, and runtime context.

Context follows an onion model: each file gets its own immutable
ModuleContext, linked to its parent LoaderContext. A registry maps module
names to their contexts so any definition can resolve back to its file's
context — even under lazy evaluation.

DSL usage::

    (load-document "report" "data/report.txt")
    (import (quote utils.math))
    (run-on-entry (quote (fact demo true :origin "standalone")))
    (context :file)
"""

import logging
import os
from abc import ABC
from dataclasses import dataclass
from typing import Any, Collection

from ..atoms import Symbol
from ..engine import _execute_directive
from ..system import System
from .fs import LoaderFS, LocalFS
from .loader_engine import LoaderEngine
from .loader_morphism import ModuleSource

log = logging.getLogger("parseltongue")

#: The loader's own effects, by name. A Loader registers all of them unless
#: given a narrower `builtin_effects`.
LOADER_EFFECTS = (
    "import",
    "run-on-entry",
    "load-document",
    "load-documents",
    "context",
    "print",
    "consistency",
    "verify-manual",
    "dangerously-eval",
    "py-ast",
    "outcome",
    "fired?",
    "vacuous?",
    "violated?",
)


class PltgError(Exception):
    """Error with .pltg source location and import stack."""

    def __init__(
        self,
        message: str,
        file: str = "",
        line: int = 0,
        stack: list[str] | None = None,
        cause: Exception | None = None,
    ):
        self.file = file
        self.line = line
        self.stack = stack or []
        self.cause = cause
        super().__init__(message)

    def __str__(self):
        from .lazy_loader import format_loc

        loc = format_loc(self.file, self.line)
        parts = [f"{loc}: {Exception.__str__(self)}"]
        for frame in self.stack:
            parts.append(f"  imported from {format_loc(frame)}")
        return "\n".join(parts)


class DiffCheckError(PltgError, KeyError):
    """A diff check's ``KeyError`` at the source location of the diff it was raised in.
    Still a ``KeyError``, as the diff check raises it."""


class Context(ABC):
    """Base class for loader contexts."""

    pass


@dataclass(frozen=True)
class LoaderContext(Context):
    """Root context for the loader entry point."""

    current_file: str
    current_dir: str
    module_name: str


@dataclass(frozen=True)
class ModuleContext(Context):
    """Immutable per-module context, created once per file load."""

    current_file: str
    current_dir: str
    module_name: str
    is_main: bool
    parent: "Context | None" = None


class Loader:
    """Loads .pltg files with import resolution and per-module context.

    Each loaded file gets an immutable ModuleContext stored in a registry
    keyed by module name.  The registry allows lazy evaluation of
    (context :key) to resolve back to the correct file's context at any
    time — the definition→module mapping tells us where to look.
    """

    def __init__(
        self,
        lib_paths: list[str] | None = None,
        fs: LoaderFS | None = None,
        builtin_effects: Collection[str] | None = None,
    ):
        """
        Args:
            lib_paths: Lib entry points and roots imports resolve against.
            fs: Where sources and documents are read from; the local disk by default.
            builtin_effects: Names of the loader's own effects to register
                (see LOADER_EFFECTS); all of them by default.
        """
        unknown = set(builtin_effects or ()) - set(LOADER_EFFECTS)
        if unknown:
            raise ValueError(f"Unknown loader effects: {sorted(unknown)}")
        self.fs: LoaderFS = fs if fs is not None else LocalFS()
        self.builtin_effects: frozenset[str] = frozenset(LOADER_EFFECTS if builtin_effects is None else builtin_effects)
        self.main_ctx: LoaderContext = None  # type: ignore[assignment]
        self.modules_contexts: dict[str, ModuleContext] = {}
        self._current: ModuleContext = None  # type: ignore[assignment]
        self._file_stack: list[str] = []
        self._imported: set[str] = set()
        self._path_to_module: dict[str, str] = {}
        self._module_aliases: dict[str, str] = {}
        self.names_to_modules: dict[str, str] = {}
        self.names_to_lines: dict[str, int] = {}
        self._lib_paths: list[str] = lib_paths or []
        self.document_paths: dict[str, str] = {}  # doc name → absolute file path
        self._engine: LoaderEngine = None  # type: ignore[assignment]  # created in load_main

    def create_md_ctx(self, abs_path, module_name):
        """Create and register a ModuleContext for a file."""
        md_ctx = ModuleContext(
            current_file=abs_path,
            current_dir=os.path.dirname(abs_path),
            module_name=module_name,
            is_main=(self.main_ctx.current_file == abs_path),
            parent=self.main_ctx,
        )
        self.modules_contexts[module_name] = md_ctx
        self._path_to_module[abs_path] = module_name
        return md_ctx

    def resolve_md_ctx(self, module_name):
        """Look up a module's context by name."""
        return self.modules_contexts[module_name]

    def _lib_dirs(self) -> list[str]:
        """The directories lib imports resolve against: a lib entry file's directory, or the lib root itself."""
        return [
            os.path.dirname(os.path.abspath(lp)) if self.fs.is_file(os.path.abspath(lp)) else os.path.abspath(lp)
            for lp in self._lib_paths
        ]

    # ----------------------------------------------------------
    # Source loading with definition tracking which we patch
    # ----------------------------------------------------------

    #
    def _patch_context(self, expr):
        """Recursively patch (context :key) → (context "module.:key")."""
        self._engine.patch_context_expr(expr, module_name=self._current.module_name)

    def _patch_symbols(self, expr, engine, skip_index=None):
        """Recursively namespace bare symbols in expression bodies."""
        self._engine.patch_expr(expr, module_name=self._current.module_name)

    def _load_source(self, system, source):
        """Parse and execute directives, namespacing definitions and context keys."""
        ms = ModuleSource(
            source="",
            source_file=self._current.current_file,
            module_name=self._current.module_name,
            is_main=self._current.is_main,
        )
        result = self._engine.evaluate(source, local_env=ms)
        if result.parse_errors:
            line, err = result.parse_errors[0]
            raise PltgError(
                str(err),
                file=self._current.current_file,
                line=line,
                stack=list(self._file_stack),
                cause=err,
            )
        ctx = result.context
        for lad in result.directives:
            try:
                self._engine.patch_one(lad, ctx)
                self._engine.delegate_one(lad)
            except PltgError as e:
                raise PltgError(
                    e.args[0] if e.args else str(e),
                    file=self._current.current_file,
                    line=lad.directive.sentence.line,
                    stack=list(self._file_stack),
                    cause=e,
                ) from e
            except Exception as e:
                raise PltgError(
                    str(e),
                    file=self._current.current_file,
                    line=lad.directive.sentence.line,
                    stack=list(self._file_stack),
                    cause=e,
                ) from e

    # ----------------------------------------------------------
    # Effects
    # ----------------------------------------------------------

    def _make_loader_effects(self):
        """Create loader-specific effects that close over this Loader."""

        def _register_alias(engine, alias: str, canonical: str):
            """Register alias on loader engine + system engine (facts, terms, axioms, theorems, env)."""
            self._engine.register_alias(alias, canonical)
            for reg in (engine.facts, engine.terms, engine.axioms, engine.theorems):
                for key in list(reg):
                    if key.startswith(f"{canonical}."):
                        reg[alias + key[len(canonical) :]] = reg[key]
            for key in list(engine.env):
                ks = str(key)
                if ks.startswith(f"{canonical}."):
                    engine.env[Symbol(alias + ks[len(canonical) :])] = engine.env[key]
            log.info("Aliased '%s' → '%s'", alias, canonical)

        def _register_entity_alias(engine, alias: str, canonical: str):
            """Bind one imported directive under a local name, preserving identity."""
            local = alias if self._current.is_main else f"{self._current.module_name}.{alias}"
            for reg in (engine.facts, engine.terms, engine.axioms, engine.theorems):
                if canonical in reg:
                    reg[local] = reg[canonical]
                    self._engine.register_entity_alias(local, canonical)
                    engine.register_entity_alias(local, canonical)
                    self._engine.names_to_modules[local] = self._current.module_name
                    if Symbol(canonical) in engine.env:
                        engine.env[Symbol(local)] = engine.env[Symbol(canonical)]
                    return
            raise ImportError(f"Entity '{canonical}' not found in imported module")

        def import_effect(system: System, module_sym) -> bool:
            """Effect: (import (quote some.module [alias]))

            Supports Python-style relative imports with leading dots:
              (import (quote .sibling))       →  ./sibling.pltg
              (import (quote ..std.counting)) →  ../std/counting.pltg
              (import (quote ...pkg.mod))     →  ../../pkg/mod.pltg
            Without leading dots, resolves relative to current directory.

            A path ending in an entity imports that entity under its own name:
              (import (quote std.counting.count-exists))

            Optional alias (second element in quote) aliases either a module
            or a single entity, depending on what the dotted path resolves to:
              (import (quote ..facts.ai2ai_facts ai2ai_facts))
            makes ai2ai_facts.X resolve to facts.ai2ai_facts.X.
              (import (quote std.counting.count-exists ce))
            binds the count-exists entity as ce.
            """
            from .loader_engine import module_to_path, parse_module_name

            # Support (import (quote module alias)) — module_sym is a list
            alias_sym = None
            entity_name = None
            entity_alias = None
            if isinstance(module_sym, (list, tuple)) and len(module_sym) == 2:
                alias_sym = module_sym[1]
                module_sym = module_sym[0]

            raw_name = str(module_sym)
            module_name, dots = parse_module_name(raw_name)
            abs_path = module_to_path(module_name, dots, self._current.current_dir)

            # Resolve the longest module prefix. If the full dotted path is
            # not a module but its parent is, the last segment is an entity.
            lib_dirs = self._lib_dirs()

            def _module_exists(name: str, candidate: str) -> bool:
                return self.fs.is_file(candidate) or any(
                    self.fs.is_file(os.path.join(root, name.replace(".", os.sep) + ".pltg")) for root in lib_dirs
                )

            if not _module_exists(module_name, abs_path) and "." in module_name:
                parent_name, candidate_entity = module_name.rsplit(".", 1)
                canonical_parent = self._engine.module_aliases.get(parent_name, parent_name)
                if canonical_parent != parent_name:
                    parent_name = canonical_parent
                parent_path = module_to_path(parent_name, dots, self._current.current_dir)
                if not _module_exists(parent_name, parent_path):
                    for known_path, known_module in self._path_to_module.items():
                        if known_module == parent_name:
                            parent_path = known_path
                            break
                if _module_exists(parent_name, parent_path):
                    module_name = parent_name
                    entity_name = candidate_entity
                    entity_alias = str(alias_sym) if alias_sym is not None else entity_name
                    alias_sym = None
                    abs_path = parent_path

            def _bind_requested(canonical_module: str):
                if entity_name is not None:
                    _register_entity_alias(
                        system.engine, entity_alias or entity_name, f"{canonical_module}.{entity_name}"
                    )
                elif alias_sym is not None:
                    _register_alias(system.engine, str(alias_sym), canonical_module)

            # Circular check MUST come before _path_to_module check:
            # a module currently being loaded is in _path_to_module
            # (registered by create_md_ctx) but not yet finished.
            if abs_path in self._file_stack:
                chain = " -> ".join(self._file_stack + [abs_path])
                raise ImportError(f"Circular import detected: {chain}")

            if abs_path in self._path_to_module:
                original = self._path_to_module[abs_path]
                if self._engine.register_or_alias(module_name, original):
                    if module_name != original:
                        log.debug(
                            "Module '%s' already imported as '%s', registered alias",
                            module_name,
                            original,
                        )
                        _register_alias(system.engine, module_name, original)
                    else:
                        log.debug("Module '%s' already imported, skipping", module_name)
                _bind_requested(original)
                return True

            from .loader_engine import resolve_module_path

            lib_dirs = self._lib_dirs()
            abs_path = resolve_module_path(module_name, abs_path, lib_dirs, is_file=self.fs.is_file)

            if abs_path in self._file_stack:
                chain = " -> ".join(self._file_stack + [abs_path])
                raise ImportError(f"Circular import detected: {chain}")

            # Re-check after lib-path resolution — the initial abs_path may
            # have pointed to a non-existent local path while the resolved
            # one matches an already-loaded lib module.
            if abs_path in self._path_to_module:
                original = self._path_to_module[abs_path]
                if self._engine.register_or_alias(module_name, original):
                    if module_name != original:
                        log.debug(
                            "Module '%s' already imported as '%s', registered alias (post-resolve)",
                            module_name,
                            original,
                        )
                        # Create engine store aliases so module_name.X entries
                        # exist and share objects with original.X entries.
                        _register_alias(system.engine, module_name, original)
                    else:
                        log.debug("Module '%s' already imported, skipping (post-resolve)", module_name)
                _bind_requested(original)
                return True

            # Mark as lib if resolved from a lib path
            lib_dirs = self._lib_dirs()
            if any(abs_path == ld or abs_path.startswith(ld.rstrip(os.sep) + os.sep) for ld in lib_dirs):
                self._engine.register_lib_module(module_name)

            # Register module + auto-alias dotted names (may qualify name for lib sub-modules)
            module_name, _ = self._engine.register_module(module_name, parent=self._current.module_name)

            child_ctx = self.create_md_ctx(abs_path, module_name)

            saved = self._current
            self._current = child_ctx
            try:
                self._file_stack.append(abs_path)

                source = self.fs.read_text(abs_path)

                self._load_source(system, source)
                self._imported.add(abs_path)
            finally:
                self._current = saved
                self._file_stack.pop()

            log.info("Imported module '%s' from %s", module_name, abs_path)

            _bind_requested(module_name)

            return True

        def run_on_entry_effect(system: System, *quoted_exprs) -> bool:
            """Effect: (run-on-entry (quote (directive1)) ...)"""
            if not self._current.is_main:
                log.debug("Skipping run-on-entry (not main)")
                return False

            for expr in quoted_exprs:
                _execute_directive(system.engine, expr)
            return True

        def load_document_effect(system: System, name, path) -> bool:
            """Effect: (load-document "name" "relative/path.txt")"""
            resolved = os.path.normpath(os.path.join(self._current.current_dir, str(path)))
            system.register_document(str(name), self.fs.read_text(resolved))
            self.document_paths[str(name)] = resolved
            log.info("Loaded document '%s' from %s", name, resolved)
            return True

        def load_documents_effect(system: System, prefix, pattern, *kv) -> bool:
            """Effect: (load-documents "prefix" "glob" :except (...) :pgignore "file" :max-bytes N :allow-large (...))

            Bulk registration through the core selection machinery — the
            same classification indexing uses, parameterized here by the
            author: permissive by default (no size cap, no implicit
            config), every knob of select_files reachable by keyword.
            Documents register as "<prefix>/<relative-posix-path>".
            """
            from ..lang import get_keyword
            from ..search_engine.select import DEFAULT_IGNORE, select_entries

            base = self._current.current_dir
            excepts = get_keyword(kv, ":except", ())
            excepts = list(excepts) if isinstance(excepts, (list, tuple)) else [str(excepts)]
            ignore_file = get_keyword(kv, ":pgignore", None)
            max_bytes = get_keyword(kv, ":max-bytes", None)
            allow_large = get_keyword(kv, ":allow-large", ())

            glob_pattern = str(pattern)
            parts = glob_pattern.replace("\\", "/").split("/")
            static_parts: list[str] = []
            idx = 0
            while idx < len(parts) - 1 and not any(ch in parts[idx] for ch in "*?["):
                static_parts.append(parts[idx])
                idx += 1
            root_dir = os.path.normpath(os.path.join(base, *static_parts)) if static_parts else base
            rel_pattern = "/".join(parts[idx:])

            ignore_path = os.path.normpath(os.path.join(base, str(ignore_file))) if ignore_file else None
            selected, skipped = select_entries(
                self.fs.list_files(root_dir, rel_pattern),
                ignore_patterns=list(DEFAULT_IGNORE) + [str(e) for e in excepts],
                ignore_lines=self.fs.read_text(ignore_path).splitlines() if ignore_path else (),
                max_bytes=int(max_bytes) if max_bytes is not None else None,
                allow_large=[
                    str(g) for g in (allow_large if isinstance(allow_large, (list, tuple)) else (allow_large,))
                ],
            )
            for rel in selected:
                abs_path = os.path.join(root_dir, rel)
                doc_name = f"{prefix}/{rel}"
                system.register_document(doc_name, self.fs.read_text(abs_path))
                self.document_paths[doc_name] = abs_path
            oversized = {r: v for r, v in skipped.items() if v == "oversized"}
            if oversized:
                log.error("load-documents skipped %d oversized file(s): %s", len(oversized), sorted(oversized)[:5])
            log.info("Loaded %d documents under '%s' from %s", len(selected), prefix, root_dir)
            return True

        def context_effect(system: System, key) -> Any:
            """Effect: (context :file) / (context :dir) / (context :name) / (context :main)

            Keys are patched by _load_source to carry the module name,
            e.g. "lib.:main".  We split to find the module context and
            the actual property.
            """
            key_str = str(key)
            module = self._engine.names_to_modules.get(key_str)
            if module is not None:
                ctx = self.modules_contexts[module]
                prop = key_str[len(module) + 1 :]  # strip "module." prefix
            else:
                ctx = self._current
                prop = key_str
            if prop == ":file":
                return ctx.current_file
            if prop == ":dir":
                return ctx.current_dir
            if prop == ":name":
                return ctx.module_name
            if prop == ":main":
                return ctx.is_main
            raise ValueError(f"Unknown context key: {prop}")

        def print_effect(_system: System, *args) -> bool:
            """Effect: (print "hello" value ...)"""
            print(*[str(a).replace("\\n", "\n") for a in args])
            return True

        def consistency_effect(system: System, *args) -> Any:
            """Effect: (consistency) — print the full consistency report.

            Optional modes:
                (consistency)        — print report, return True
                (consistency :raise) — print report, raise if inconsistent
                (consistency :bool)  — return True/False without printing
                (consistency :report) — return the ConsistencyReport object
            """
            try:
                report = system.consistency()
            except KeyError as e:
                # Resolve the diff it was raised in to its .pltg source location
                file, line = self._current.current_file, 0
                diff_name = getattr(e, "diff", None)
                if diff_name is not None:
                    mod = self._engine.names_to_modules.get(diff_name)
                    if mod:
                        file = self.modules_contexts[mod].current_file
                    line = self._engine.names_to_lines.get(diff_name, 0)
                raise (DiffCheckError if diff_name is not None else PltgError)(
                    str(e.args[0] if e.args else e),
                    file=file,
                    line=line,
                    stack=list(self._file_stack),
                    cause=e,
                ) from e
            mode = str(args[0]) if args else None
            if mode == ":raise":
                print(report)
                if not report.consistent:
                    raise SystemError(f"System inconsistent:\n{report}") from SystemError(
                        f"System inconsistent:\n{report}"
                    )
                return True
            elif mode == ":bool":
                return report.consistent
            elif mode == ":report":
                return report
            else:
                print(report)
                return True

        def verify_manual_effect(system: System, name, signature="system") -> bool:
            """Effect: (verify-manual name [signature]) — manually verify a fact/term/axiom."""
            system.verify_manual(str(name), signature=str(signature))
            return True

        def py_ast_effect(system: System, document, kind, *name) -> list[str]:
            """Effect: (py-ast "document" "kind" "NAME") — the structure of a registered
            Python document, by Python's own parser (``py_structure``)."""
            from ..py_structure import py_structure

            text = system.engine.documents.get(str(document))
            if text is None:
                raise ValueError(f"py-ast: no registered document {document!r}")
            return py_structure(text, str(kind), str(name[0]) if name else None)

        def outcome_effect(system: System, rule) -> Symbol:
            """Effect: (outcome (quote rule)) — the outcome of a derive that applies an
            implication rule: fired, vacuous or violated."""
            found = system.engine.dsl.typing.outcomes.get(str(rule))
            if found is None:
                raise ValueError(f"outcome: {rule} is not a derive that applies an implication rule")
            return Symbol(found)

        def outcome_is(expected: str):
            def effect(system: System, rule) -> bool:
                return system.engine.dsl.typing.outcomes.get(str(rule)) == expected

            effect.__doc__ = f"Effect: ({expected}? (quote rule)) — whether a rule application {expected}."
            return effect

        def dangerously_eval_effect(system: System, *args):
            """Effect: (dangerously-eval code) — execute arbitrary Python string.

            Returns the result of exec/eval. The code runs with 'system'
            available in its namespace.
            """
            code = " ".join(str(a) for a in args)
            ns = {"system": system, "__builtins__": __builtins__, "_ctx": self._current}
            try:
                log.warning("DANGEROUS EVAL '%s'", str(args))
                return eval(code, ns)
            except SyntaxError:
                exec(code, ns)
                return ns.get("result", True)

        effects = {
            "import": import_effect,
            "run-on-entry": run_on_entry_effect,
            "load-document": load_document_effect,
            "load-documents": load_documents_effect,
            "context": context_effect,
            "print": print_effect,
            "consistency": consistency_effect,
            "verify-manual": verify_manual_effect,
            "dangerously-eval": dangerously_eval_effect,
            "py-ast": py_ast_effect,
            "outcome": outcome_effect,
            "fired?": outcome_is("fired"),
            "vacuous?": outcome_is("vacuous"),
            "violated?": outcome_is("violated"),
        }
        return {name: effect for name, effect in effects.items() if name in self.builtin_effects}

    # ----------------------------------------------------------
    # Context-aware evaluation
    # ----------------------------------------------------------

    # def evaluate(self, system, name):
    #     """Evaluate a definition's wff in its source module's context."""
    #     self._current = self._resolve_definition_ctx(name)
    #     if name in system.facts:
    #         return system.evaluate(system.facts[name].wff)
    #     if name in system.theorems:
    #         return system.evaluate(system.theorems[name].wff)
    #     raise KeyError(f"Unknown definition: {name}")

    def effects_for(self, effects: dict[str, Any] | None = None) -> dict[str, Any]:
        """The effects a load registers: the loader's own (builtin_effects),
        with the host's `effects` over them by name."""
        return {**self._make_loader_effects(), **(effects or {})}

    # ----------------------------------------------------------
    # Entry point
    # ----------------------------------------------------------

    def load_main(
        self, path: str, effects: dict[str, Any] | None = None, strict: bool = False, **system_kwargs
    ) -> System:
        """Load a .pltg file as a standalone entry point.

        Args:
            path: Path to the .pltg file.
            effects: Optional additional effects to register.
            **system_kwargs: Passed through to System() constructor.

        Returns:
            The fully-loaded System.
        """
        abs_path = os.path.abspath(path)
        if not self.fs.is_file(abs_path):
            raise FileNotFoundError(f"File not found: {abs_path}")

        module_name = os.path.splitext(os.path.basename(abs_path))[0]

        self.main_ctx = LoaderContext(
            current_file=abs_path,
            current_dir=os.path.dirname(abs_path),
            module_name=module_name,
        )

        root_md = self.create_md_ctx(abs_path, module_name)
        self._current = root_md

        system = System(effects=self.effects_for(effects), **system_kwargs)
        self._engine = LoaderEngine(inner=system.engine)
        self._engine.register_module(module_name)  # main module, no parent

        # Auto-load lib entry points before main
        for lib_path in self._lib_paths:
            lib_abs = os.path.abspath(lib_path)
            if self.fs.is_file(lib_abs):
                lib_name = os.path.splitext(os.path.basename(lib_abs))[0]
                self._engine.register_lib_module(lib_name)
                self._engine.register_module(lib_name)
                lib_ctx = self.create_md_ctx(lib_abs, lib_name)
                saved = self._current
                self._current = lib_ctx
                try:
                    self._file_stack.append(lib_abs)
                    lib_source = self.fs.read_text(lib_abs)
                    self._load_source(system, lib_source)
                    self._imported.add(lib_abs)
                finally:
                    self._current = saved
                    self._file_stack.pop()

        source = self.fs.read_text(abs_path)

        self._file_stack.append(abs_path)
        try:
            self._load_source(system, source)
        finally:
            self._file_stack.pop()
        self._imported.add(abs_path)

        # Sync name→module mapping from engine so callers (TUI, etc.) can see it
        self.names_to_modules = self._engine.names_to_modules

        return system

    def prepare_script(self, expr, system: "System"):
        """Patch a parsed expression for evaluation in the given system.

        Resolves module aliases (counting.X → std.counting.X) and
        namespaces bare symbols to their registered names.
        """
        if isinstance(expr, (list, tuple)):
            self._engine.patch_expr(expr, module_name=self._current.module_name if self._current else "")
        return expr

    def load_module(self, system: "System", module_name: str):
        """Import a module into an existing system (post-load_main).

        Resolves via lib_paths, same as (import (quote module_name)).
        """

        effects = self._make_loader_effects()
        import_effect = effects["import"]
        import_effect(system, Symbol(module_name))


def load_pltg(path: str, effects: dict[str, Any] | None = None, **system_kwargs) -> System:
    """Convenience function — creates a Loader and loads the file.

    Returns:
        The loaded System with all modules resolved.
    """
    loader = Loader()
    system = loader.load_main(path, effects=effects, **system_kwargs)
    return system
