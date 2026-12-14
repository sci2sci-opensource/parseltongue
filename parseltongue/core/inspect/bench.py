"""Bench — workstation for observing .pltg samples.

Prepare a sample, then observe: ``lens()`` for structure,
``evaluate()`` for health. Backed by Merkle tree caching.

The Bench owns sample status and integrity labels. A Technician
handles loading (cold, cache hit, hot-patch, background reload),
scope registration, and screening cache. A Store handles
all disk I/O.

Usage::

    from parseltongue.core.inspect.bench import Bench

    bench = Bench()
    bench.prepare("parseltongue/core/validation/core_clean.pltg")

    lens = bench.lens()          # structural observation
    dx   = bench.evaluate()      # consistency observation

    dx.summary()
    dx.focus("readme.").issues()
    dx.find("count")
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Collection

from ..loader.fs import LoaderFS
from ..loader.lazy_loader import LazyLoadResult
from .optics import Lens
from .optics.hologram import Hologram
from .perspectives.md_debugger import MDebuggerPerspective
from .screen import Screen
from .store import Store
from .technician import Sample, Technician

log = logging.getLogger("parseltongue.bench")


class Bench:
    """Workstation for .pltg samples.

    ``prepare(path)`` loads the file (cached via Merkle trees).
    ``lens()`` returns structural observation.
    ``evaluate()`` returns consistency observation.
    Both are first-class objects with focus, search, and filtering.
    """

    class Integrity:
        """Integrity state of a prepared sample.

        - verified:  full load completed, or hot-patch confirmed by background reload
        - unknown:   hot-patched but not yet verified by background reload
        - corrupted: change detected, not yet patched
        """

        VERIFIED = "verified"
        UNKNOWN = "unknown"
        CORRUPTED = "corrupted"

        def __init__(self):
            self._state: dict[str, str] = {}

        def __getitem__(self, path: str) -> str:
            return self._state.get(path, self.CORRUPTED)

        def __repr__(self) -> str:
            if not self._state:
                return "Integrity(empty)"
            parts = [f"{Path(p).name}: {s}" for p, s in self._state.items()]
            return f"Integrity({', '.join(parts)})"

    class Status:
        """Lifecycle status of a prepared sample.

        - initialized: bench created, no sample loaded yet
        - loading:     background reload in progress (hot-patched system available)
        - live:        full loader completed, fully operational
        """

        INITIALIZED = "initialized"
        LOADING = "loading"
        LIVE = "live"

        def __init__(self):
            self._state: dict[str, str] = {}

        def __getitem__(self, path: str) -> str:
            return self._state.get(path, self.INITIALIZED)

        def __repr__(self) -> str:
            if not self._state:
                return "Status(initialized)"
            parts = [f"{Path(p).name}: {s}" for p, s in self._state.items()]
            return f"Status({', '.join(parts)})"

    #: Default lib paths — includes parseltongue core/std for standard library imports.
    STD_PATH = str(Path(__file__).resolve().parent.parent)
    #: bench.pltg — right next to this file, imports bench_pg/*.pltg modules.
    BENCH_PG = str(Path(__file__).resolve().parent / "bench.pltg")
    BENCH_PG_DIR = str(Path(__file__).resolve().parent)

    def __init__(
        self,
        bench_dir: str | Path | None = None,
        lib_paths: list[str] | None = None,
        fs: LoaderFS | None = None,
        builtin_effects: Collection[str] | None = None,
    ):
        """`fs` and `builtin_effects` configure how bench paths are loaded (see Loader)."""
        self._store = Store(bench_dir)
        self._lib_paths = lib_paths if lib_paths is not None else [self.STD_PATH]
        self._technician = Technician(
            self._store,
            self._on_status,
            lib_paths=self._lib_paths + [self.BENCH_PG_DIR],
            bench_pg=self.BENCH_PG,
            fs=fs,
            builtin_effects=builtin_effects,
        )
        self._mem: dict[str, Sample] = {}
        self._current_path: str | None = None
        self.integrity = self.Integrity()
        self.status = self.Status()

    # ── Booking ──

    def book(self, user: str, assistant: str):
        """Book this bench for a session. Logs user/assistant with the technician."""
        self._technician.log_session(user, assistant)

    @property
    def session(self) -> dict | None:
        """Current session info, or None if not booked."""
        return self._technician.session

    @property
    def logbook(self) -> list[dict]:
        """All session entries from the logbook."""
        return self._technician.logbook

    # ── Status callback (given to Technician) ──

    def _on_status(self, path: str, integrity: str, status: str):
        """Called by the Technician to update labels."""
        if integrity:
            self.integrity._state[path] = integrity
        if status:
            self.status._state[path] = status
        # Background reload completed — swap in fresh live result (both VERIFIED and CORRUPTED)
        if integrity in (Technician.VERIFIED, Technician.CORRUPTED) and status == Technician.LIVE:
            bg = getattr(self._technician, "_bg_result", None)
            if bg is not None and bg[0] == path:
                self._mem[path] = bg[1]
                self._technician._bg_result = None
        # Live transition registers new scopes (hologram etc.) — invalidate
        # cached eval/experiment systems so they get a fresh copy with all scopes.
        if status == Technician.LIVE:
            if hasattr(self, "_eval_mem"):
                self._eval_mem.pop(path, None)
            if hasattr(self, "_experiment_mem"):
                self._experiment_mem.pop(path, None)
            if hasattr(self, "_hologram_mem"):
                self._hologram_mem.pop(path, None)

    # ── Prepare ──

    def prepare(self, path: str, effects: dict | None = None) -> "Bench":
        """Prepare a .pltg file for observation. Returns self for chaining.

        Args:
            effects: Optional dict of effect name → callable for this path.
                     Different paths can have different effects.
        """
        path = str(Path(path).resolve())
        if effects is not None:
            self._technician._effects[path] = effects
        self._current_path = path
        sample, _ = self._technician.prepare(path, self._mem.get(path))
        self._mem[path] = sample
        return self

    def _require_current(self) -> str:
        if self._current_path is None:
            raise RuntimeError("No sample prepared. Call bench.prepare(path) first.")
        return self._current_path

    # ── Observe: structure ──

    def lens(self, path: str | None = None) -> Lens:
        """Structural observation — a Lens with MDebuggerPerspective."""
        path = str(Path(path).resolve()) if path else self._require_current()
        if path not in self._mem:
            self.prepare(path)
        # Pre-warmed by technician._register_scopes (avoids GIL contention with bg thread)
        cached = self._technician._lens_mem.get(path)
        if cached is not None:
            return cached
        # Fallback: should not happen after prepare, but safe to have
        _, _, structure, loader = self._mem[path]
        return Lens(structure, [MDebuggerPerspective(loader)], loader=loader)

    def dissect(self, diff_name: str, path: str | None = None, perspectives: list | None = None) -> Hologram:
        """Dissect a diff into a Hologram — two lenses, one per side."""
        path = str(Path(path).resolve()) if path else self._require_current()
        result = self._ensure_live_result(path)
        engine = result.system.engine
        diff = engine.diffs[diff_name]
        from .probe_core_to_consequence import Consumer, ConsumerInput, InputType, Layer, Node, NodeKind
        from .probe_core_to_consequence import probe as _probe

        l_struct = _probe(diff["replace"], engine)
        r_struct = _probe(diff["with"], engine)

        # Inject the diff node itself into both structures
        for struct in (l_struct, r_struct):
            inputs = [diff["replace"], diff["with"]]
            max_d = max(struct.depths.values()) if struct.depths else 0
            diff_depth = max_d + 1
            diff_node = Node(name=diff_name, kind=NodeKind.DIFF, value="", inputs=inputs)
            struct.graph[diff_name] = diff_node
            struct.depths[diff_name] = diff_depth
            if struct.max_depth < diff_depth:
                struct.max_depth = diff_depth
            # Add to layers as proper Layer/Consumer objects
            pulls = [
                ConsumerInput(name=inp, input_type=InputType.PULL, source_depth=struct.depths.get(inp, 0))
                for inp in inputs
                if inp in struct.graph
            ]
            diff_consumer = Consumer(node=diff_node, pulls=pulls)
            existing_layer = next((layer for layer in struct.layers if layer.depth == diff_depth), None)
            if existing_layer is not None:
                existing_layer.consumers.append(diff_consumer)
            else:
                struct.layers.append(Layer(depth=diff_depth, consumers=[diff_consumer]))

        diff_result = engine.eval_diff(diff_name)

        _, _, _, loader = self._mem[path]
        persp = perspectives or [MDebuggerPerspective(loader)]
        left = Lens(l_struct, list(persp))
        right = Lens(r_struct, list(persp))
        return Hologram([left, right], name=diff_name, labels=[diff["replace"], diff["with"]], diff_result=diff_result)

    def compose(self, *names: str, path: str | None = None, perspectives: list | None = None) -> Hologram:
        """Compose N system names into a Hologram — one lens per name."""
        path = str(Path(path).resolve()) if path else self._require_current()
        result = self._ensure_live_result(path)
        engine = result.system.engine
        _, _, _, loader = self._mem[path]
        persp = perspectives or [MDebuggerPerspective(loader)]
        from .probe_core_to_consequence import probe as _probe

        lenses = []
        for name in names:
            structure = _probe(name, engine)
            lenses.append(Lens(structure, list(persp)))
        return Hologram(lenses, labels=list(names))

    def stain(
        self,
        *names: str,
        path: str | None = None,
        perspectives: list | None = None,
        capture: str | int = "names",
        store: str | int = "names",
    ) -> Hologram:
        """Live-probe N terms with tracing — one lens per name.

        Traces the engine (auto-detects Tracer vs Stain), re-evaluates
        each term's theorem WFF to capture runtime edges, then builds
        lenses with live_probe.

        Parameters:
            names: Term names to probe (theorems are re-evaluated under trace).
            capture: Capture mode (only affects legacy Stain engine).
            store: live_probe store mode ("names", "heads", "all", or int N).
        """
        path = str(Path(path).resolve()) if path else self._require_current()
        result = self._ensure_live_result(path)
        engine = result.system.engine
        _, _, _, loader = self._mem[path]
        persp = perspectives or [MDebuggerPerspective(loader)]
        from .vital import live_probe, trace_engine

        traced = trace_engine(engine, names=list(names), capture=capture)

        lenses = []
        for name in names:
            structure = live_probe(name, engine, traced, store=store)
            lenses.append(Lens(structure, list(persp)))
        return Hologram(lenses, labels=list(names))

    # ── Observe: health ──

    def screen(self, path: str | None = None) -> Screen:
        """Consistency observation — a Screen with focus, search, filtering."""
        path = str(Path(path).resolve()) if path else self._require_current()
        if path not in self._mem:
            self.prepare(path)
        return self._technician._load_screen(path, self._mem.get(path))

    # Backwards compat
    evaluate = screen

    def module_aliases(self, path: str | None = None) -> dict:
        """alias → canonical module mappings the loader registered.

        Import aliases live in the pltg evaluation namespace; pages that
        resolve prose refs need the same mapping so a name valid in a
        code block is valid in a ref.
        """
        path = str(Path(path).resolve()) if path else self._require_current()
        sample = self._mem.get(path)
        loader = sample[3] if sample else None
        engine = getattr(loader, "_engine", None)
        return dict(getattr(engine, "module_aliases", None) or {})

    def coverage(self, path: str | None = None) -> list:
        """Typed coverage measurements — live introspection over the system."""
        path = str(Path(path).resolve()) if path else self._require_current()
        if path not in self._mem:
            self.prepare(path)
        sample = self._mem.get(path)
        result = sample[3].last_result if sample else None
        if result is None or not hasattr(result.system, "coverage"):
            result, _ = self._technician.ensure_live(path, sample)
        return result.system.coverage()

    # ── Search ──

    def search(
        self,
        query: str,
        max_lines: int = 20,
        max_callers: int = 5,
        offset: int = 0,
        rank: str = "callers",
        highlights: bool = False,
    ) -> dict:
        """Full-text search across all loaded documents with pltg provenance."""
        path = self._require_current()
        if path not in self._mem:
            self.prepare(path)
        return self._technician.search_engine(path).query(
            query, max_lines=max_lines, max_callers=max_callers, offset=offset, rank=rank, highlights=highlights
        )

    def eval(self, query: str):
        """Evaluate an S-expression. Pure — never polluted by interpret()."""
        from parseltongue.core.lang import PGStringParser

        path = self._require_current()
        loader, system = self._ensure_eval_system(path)
        expr = PGStringParser.translate(query)
        expr = loader.prepare_script(expr, system)
        return system.engine.evaluate(expr)

    def interpret(self, query: str):
        """Interpret a directive or expression. Accumulates state; clean() resets."""
        path = self._require_current()
        _, system = self._ensure_experiment_system(path)
        _, result = system.interpret(query)
        return result

    def _prepare_bench_system(self, path: str):
        """Get the best available bench system — live if ready, frozen otherwise.

        Scopes (lens, screen, search, ops, viz) are registered by the
        Technician's _register_scopes — no need to re-register here.
        """
        live = self._technician._live.get(path)
        if live:
            return live, False

        # Fall back to frozen
        frozen = self._technician._frozen
        if frozen:
            log.warning("Serving from frozen system (live still loading)")
            return frozen, True

        raise RuntimeError(f"No bench system for {path} — is it loaded?")

    def _copy_bench_system(self, path: str, name: str) -> tuple:
        """Copy the best available bench system."""
        bench_sys, is_frozen = self._prepare_bench_system(path)
        copy = bench_sys.system.copy(name=name, overridable=True)
        return bench_sys._loader, copy

    def _ensure_eval_system(self, path: str):
        """Cached clean copy of live. Never mutated."""
        if not hasattr(self, "_eval_mem"):
            self._eval_mem: dict[str, tuple] = {}
        if path not in self._eval_mem:
            self._eval_mem[path] = self._copy_bench_system(path, "eval")
        return self._eval_mem[path]

    def _ensure_experiment_system(self, path: str):
        """Cached copy of live for interpret(). clean() resets it."""
        if not hasattr(self, "_experiment_mem"):
            self._experiment_mem: dict[str, tuple] = {}
        if path not in self._experiment_mem:
            self._experiment_mem[path] = self._copy_bench_system(path, "experiment")
        return self._experiment_mem[path]

    @property
    def index(self):
        """The Search index for the current sample."""
        path = self._require_current()
        return self._technician.search_engine(path)

    def index_dir(
        self,
        directory: str,
        extensions: list[str] | None = None,
        exclude: list[str] | None = None,
        on_progress=None,
        force: bool = False,
    ) -> int:
        """Index a directory — the bench-level corpus mutation.

        When files actually land, cached screens hold verdicts for a corpus
        that no longer exists: they are invalidated (their cache key embeds
        the corpus fingerprint, so they can never resurrect) and the sample
        is re-observed so the live pass re-grounds corpus claims.
        """
        count = self.index.index_dir(directory, extensions, exclude=exclude, on_progress=on_progress, force=force)
        if count:
            self._on_corpus_moved()
        return count

    def reindex(self, on_progress=None, force: bool = False, defer_save: bool = False) -> int:
        """Re-walk tracked directories — the bench-level corpus refresh.

        Same contract as index_dir: a pass that picked up changes drops
        cached screens and re-observes so verdicts follow the corpus.
        """
        count = self.index.reindex(on_progress=on_progress, force=force, defer_save=defer_save)
        if count:
            self._on_corpus_moved()
        return count

    def cache_choice(self, choice: str, on_progress=None) -> str:
        """Settle a v1 (legacy layout) corpus cache found at start — the
        operator's explicit decision; see Search.cache_choice. A rebuild
        re-reads the corpus, so cached screens are dropped as for index_dir."""
        text = self.index.cache_choice(choice, on_progress=on_progress)
        if choice == "rebuild":
            self._on_corpus_moved()
        return text

    def _on_corpus_moved(self) -> None:
        """The corpus changed under the current sample — refresh its screen.

        No reload: the .pltg sources didn't change. The technician
        re-grounds corpus claims against the moved index and recomputes
        the screen in the background (coalesced per path).
        """
        self._technician.invalidate_screens()
        if self._current_path is not None:
            self._technician.refresh_screen(self._current_path, self._mem.get(self._current_path))

    # ── Access ──

    def result(self, path: str | None = None) -> LazyLoadResult:
        """The LazyLoadResult for the sample. Triggers full load if needed."""
        path = str(Path(path).resolve()) if path else self._require_current()
        return self._ensure_live_result(path)

    @property
    def engine(self):
        """The engine of the current sample."""
        return self.result().system.engine

    @property
    def hologram(self):
        """HologramSystem for the current sample — exposes find/fuzzy over diffs."""
        path = self._require_current()
        if not hasattr(self, "_hologram_mem"):
            self._hologram_mem: dict = {}
        if path not in self._hologram_mem:
            from .systems.hologram import HologramSystem

            self._hologram_mem[path] = HologramSystem(result=self.result(path))
        return self._hologram_mem[path]

    @property
    def eval_system(self):
        """The eval system — clean copy of live with scopes registered."""
        path = self._require_current()
        _, system = self._ensure_eval_system(path)
        return system

    # ── Cache management ──

    def clean(self):
        """Reset the experiment system. Eval and live stay warm."""
        if hasattr(self, "_experiment_mem"):
            self._experiment_mem.clear()

    def invalidate(self, path: str | None = None):
        """Clear cache for a path, or all if None."""
        if path is None:
            self._mem.clear()
            self._technician.invalidate()
        else:
            path = str(Path(path).resolve())
            self._mem.pop(path, None)
            self._technician.invalidate(path)

    def purge(self):
        """Purge all caches — memory and disk. Nuclear option."""
        self._mem.clear()
        self._store.remove_all()
        self._technician.invalidate()

    # ── Internal ──

    def _ensure_live_result(self, path: str) -> LazyLoadResult:
        """Get a live LazyLoadResult (with engine)."""
        if path not in self._mem:
            self.prepare(path)
        result, sample = self._technician.ensure_live(path, self._mem.get(path))
        self._mem[path] = sample
        return result
