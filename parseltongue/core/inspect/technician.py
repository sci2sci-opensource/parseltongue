"""Technician — load orchestration for the Bench.

Uses the loader to load/reload .pltg files, the Store to check cache
and persist results. Updates Bench status via a private callback.

The Technician decides *how* to load (cold, cache hit, hot-patch,
background reload). Owns scope registration, screening,
and search engine lifecycle. The Bench decides *what* to observe.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Collection

if TYPE_CHECKING:
    from .systems.operations_v2 import OperationsSystemV2 as OperationsSystem

from ..integrity.merkle import MerkleNode
from ..loader.fs import LoaderFS, LocalFS
from ..loader.lazy_loader import LazyLoader, LazyLoadResult
from ..system import effect_identity
from .probe_core_to_consequence import (
    CoreToConsequenceStructure,
    Node,
    NodeKind,
    _graph_to_structure,
    probe,
    probe_all,
)
from .store import Store, _collect_tree_leaves

log = logging.getLogger("parseltongue.technician")

# The synthetic node a probe adds over its roots (probe_core_to_consequence.probe)
_OUTPUT = "__output__"

# Type for the (path, structure, loader) tuple stored by the Bench
Sample = tuple[str, MerkleNode, CoreToConsequenceStructure, LazyLoader]

# Callback signature: (path, integrity, status) → None
StatusCallback = Callable[[str, str, str], None]


def _loaded_system(loader: LazyLoader):
    """The system a loader produced, or None."""
    result = loader.last_result
    return result.system if result is not None else None


class Technician:
    """Lab technician — prepares samples for the Bench.

    Coordinates between the loader and the Store. Reports state
    transitions via a callback provided by the Bench. Owns scope
    registration, screening, and search engine.
    """

    # Integrity values (mirrors Bench.Integrity for the callback)
    VERIFIED = "verified"
    UNKNOWN = "unknown"
    CORRUPTED = "corrupted"

    # Status values (mirrors Bench.Status for the callback)
    INITIALIZED = "initialized"
    LOADING = "loading"
    LIVE = "live"

    def __init__(
        self,
        store: Store,
        on_status: StatusCallback,
        lib_paths: list[str] | None = None,
        bench_pg: str | None = None,
        fs: LoaderFS | None = None,
        builtin_effects: Collection[str] | None = None,
    ):
        """`fs` and `builtin_effects` configure every loader this technician
        creates for a bench path (see Loader); the bench's own systems
        (std, bench_pg) are not affected."""
        self._fs: LoaderFS = fs if fs is not None else LocalFS()
        self._builtin_effects = builtin_effects
        self._store = store
        self._on_status = on_status
        self._file_lists: dict[str, list[str]] = {}
        self._file_hashes: dict[str, dict[str, str]] = {}
        self._bg_reload: dict[str, threading.Thread] = {}
        self._screen_refresh: dict[str, threading.Thread] = {}
        self._screen_refresh_again: set[str] = set()
        self._bg_result: tuple[str, Sample] | None = None
        self._lib_paths: list[str] = lib_paths or []
        self._bench_pg = bench_pg
        self._effects: dict[str, dict] = {}  # path → effects dict
        self._frozen = None  # FrozenBench, created lazily on first prepare
        self._live: dict = {}  # path → LiveBench
        self._screen_mem: dict = {}  # path → Screen
        self._lens_mem: dict = {}  # path → Lens
        self._affected: dict[str, set[str]] = {}
        self._search_mem: dict = {}  # path → Search
        # Serializes first-construction of a Search per path so the refresh
        # loop can't race the background prepare thread into loading the
        # cached index twice simultaneously.
        self._search_mem_lock = threading.Lock()
        self._screen_lock = threading.Lock()
        self._ops: "OperationsSystem | None" = None  # shared, stateless
        self._session: dict | None = None  # logbook session entry

        # First logbook entry — marks the origin of this bench instance
        from parseltongue.core.v import ASSISTANT, USER

        self._store.log_session(
            {
                "user": USER,
                "assistant": ASSISTANT,
                "action": {"type": "originate", "target": "Parseltongue"},
                "started": datetime.now(timezone.utc).isoformat(),
            }
        )

    def _new_loader(self) -> LazyLoader:
        """A loader for a bench path, on this technician's fs and effect set."""
        return LazyLoader(lib_paths=self._lib_paths, fs=self._fs, builtin_effects=self._builtin_effects)

    def _source_tree(self, file_list: list[str]) -> tuple[dict[str, str], MerkleNode]:
        """Hash the source files through the fs and build their Merkle tree."""
        hashes = self._store.hash_files(file_list, self._fs)
        return hashes, self._store.build_file_tree(file_list, hashes)

    def _ran_as_now(self, path: str, system) -> bool:
        """Whether a cached system can stand for a load of `path` now.

        Only the effects the system actually ran matter: each must resolve to
        the same implementation under the current setting (the loader's own
        effects, the host's effects over them). A system that ran none of the
        effects that differ is served as is; one whose record is unknown is not.
        """
        used = getattr(system, "effects_used", None)
        if used is None:
            return False
        current = self._new_loader().effects_for(self._effects.get(path))
        return all(name in current and effect_identity(current[name]) == ran for name, ran in used.items())

    @property
    def file_lists(self) -> dict[str, list[str]]:
        return self._file_lists

    @property
    def file_hashes(self) -> dict[str, dict[str, str]]:
        return self._file_hashes

    @property
    def bg_reload(self) -> dict[str, threading.Thread]:
        return self._bg_reload

    # ── Logbook ──

    def _log_action(self, action: str, **extra):
        """Append an action to the logbook, always carrying current session info."""
        entry = dict(self._session) if self._session else {"user": "", "assistant": ""}
        entry["action"] = {"type": action, **extra}
        entry["started"] = datetime.now(timezone.utc).isoformat()
        self._store.log_session(entry)

    def log_session(self, user: str, assistant: str):
        """Record who booked this bench session. Persists to logbook."""
        self._session = {
            "user": user,
            "assistant": assistant,
        }
        self._log_action("booked")
        log.info("Bench booked: user=%s assistant=%s", user, assistant)

    @property
    def session(self) -> dict | None:
        return self._session

    @property
    def logbook(self) -> list[dict]:
        """All session entries from the logbook."""
        return self._store.read_logbook()

    # ── Frozen / Live systems ──

    def _ensure_ops(self):
        """Create OperationsSystem lazily — shared across all scopes."""
        if self._ops is None:
            from .systems.operations_v2 import OperationsSystemV2

            self._ops = OperationsSystemV2()
        return self._ops

    def _ensure_frozen(self):
        """Create FrozenBench lazily on first prepare."""
        if self._frozen is None and self._bench_pg:
            from .systems.frozen_bench import FrozenBench

            self._frozen = FrozenBench(self._bench_pg, self._lib_paths)  # type: ignore[assignment]
            if self._frozen is not None:
                self._frozen.register_scope("ops", self._ensure_ops())
        return self._frozen

    # ── Search engine ──

    def search_engine(self, path: str):
        """Get or create the Search engine for a path.

        First-construction is serialized via ``_search_mem_lock`` so two
        threads calling concurrently can't both enter ``Search(...)`` and
        each deserialize the cached index — that was the observed
        double-load thrash when the refresh loop fired while prepare
        was still building the initial Search instance.
        """
        cached = self._search_mem.get(path)
        if cached is not None:
            return cached
        with self._search_mem_lock:
            cached = self._search_mem.get(path)
            if cached is not None:
                return cached
            from .search import Search
            from .store import SearchStore

            search_store = SearchStore(self._store, path)
            self._search_mem[path] = Search(store=search_store)
        return self._search_mem[path]

    # ── Scope registration ──

    def _register_scopes(self, path: str, sample: Sample, screen=None, live=False):
        """Register all scopes — lens and screen.

        If screen is provided, use it directly. Otherwise load from frozen cache.
        live=False skips expensive work (LiveBench, live_probe_all, search refresh).
        """
        from .optics import Lens
        from .perspectives.md_debugger import MDebuggerPerspective

        _, _, structure, loader = sample
        search = self.search_engine(path)

        # Lens scope — always available from structure
        lens = Lens(structure, [MDebuggerPerspective(loader)], loader=loader)
        _ = lens.search_system  # pre-warm before background thread starts
        self._lens_mem[path] = lens
        search.register_scope("lens", lens.search_system)

        # Screen scope — provided, computed live, or from frozen cache
        if screen is not None:
            dx = screen
        elif live:
            dx = self._load_screen_live(path, sample)
        else:
            dx = self._load_screen(path, sample)
        if dx is not None:
            for _scope_name in ("screen", "diagnose", "evaluation"):
                search.register_scope(_scope_name, dx.search_system)

        # Operations scope — generic composition over tagged forms
        ops = self._ensure_ops()
        ops.register_scope("lens", lens.search_system)
        if dx is not None:
            for _scope_name in ("screen", "diagnose", "evaluation"):
                ops.register_scope(_scope_name, dx.search_system)
        ops.register_scope("search", search._system)
        search.register_scope("ops", ops)

        # Register scopes + renderers on frozen system (always available)
        frozen = self._ensure_frozen()
        if frozen is not None:
            frozen.register_scope("lens", lens.search_system)
            if dx is not None:
                for _scope_name in ("screen", "diagnose", "evaluation"):
                    frozen.register_scope(_scope_name, dx.search_system)
            frozen.register_scope("ops", ops)
            frozen.register_scope("search", search._system)

            from .perspectives.viz import VizRenderer

            frozen.register_renderer(
                "viz",
                VizRenderer(
                    store=self._store,
                    merkle_root=getattr(self, "_merkle_roots", {}).get(path, ""),
                    structure=structure,
                    screen=dx,
                    # frozen = what the store cached; coverage is live introspection
                ),
            )

        # Quote provenance — available from any cached result (frozen or live)
        result = sample[3].last_result
        if result is not None and hasattr(result.system, "engine"):
            vi = result.system.engine._verifier.index
            if vi._quote_ranges:
                log.info("Setting quote_ranges from cached result: %d ranges", len(vi._quote_ranges))
                search.refresh(vi)

        # Populate search docs + create LiveBench — only on live path
        if live and result is not None and hasattr(result.system, "engine"):
            from .systems.live_bench import LiveBench

            self._live[path] = LiveBench(result, frozen)
            self._live[path].register_scope("lens", lens.search_system)
            if dx is not None:
                for _scope_name in ("screen", "diagnose", "evaluation"):
                    self._live[path].register_scope(_scope_name, dx.search_system)
            self._live[path].register_scope("ops", ops)
            self._live[path].register_scope("search", search._system)
            self._live[path].register_hologram_scope(engine=result.system.engine)
            if frozen is not None:
                frozen.register_hologram_scope(engine=result.system.engine)

            # Build live-probed structure — stain all theorems, probe from roots
            live_structure = self._live_probe_all(result)
            from .perspectives.viz import VizRenderer as _VR

            self._live[path].register_renderer(
                "viz",
                _VR(
                    store=self._store,
                    merkle_root=getattr(self, "_merkle_roots", {}).get(path, ""),
                    structure=live_structure,
                    screen=dx,
                    coverage=self._coverage_of(result),
                ),
            )
            vi = result.system.engine._verifier.index
            log.info(
                "Refreshing search with verifier index: docs=%d, quote_ranges=%d",
                len(vi.documents),
                len(vi._quote_ranges),
            )
            search.refresh(vi)

    # ── Screen ──

    def _screen_key(self, path: str, sample: Sample | None) -> str:
        """Cache key for a screen: .pltg Merkle root + corpus fingerprint.

        Screen verdicts for absence/obligation claims depend on the search
        index, so a screen computed against one corpus must never be served
        as current for another. The corpus part is included whenever the
        path's Search is already constructed (the live pass always has it);
        before that, the merkle-only key simply misses and the frozen path
        falls back to its stale-cache semantics.
        """
        merkle_root = sample[1].hash if sample else ""
        search = self._search_mem.get(path)
        if search is not None and search.is_loaded():
            corpus = search.corpus_root()
            if corpus:
                return f"{merkle_root}+corpus:{corpus}"
        return merkle_root

    def _load_screen(self, path: str, sample: Sample | None):
        """Screen for frozen path — never blocks.

        Returns exact cache, stale cache, or empty Screen. Never computes
        cold consistency. Live thread replaces this when ready.
        """
        from .screen import Screen

        # Memory cache
        if path in self._screen_mem:
            return self._screen_mem[path]

        # Disk cache — exact Merkle + corpus match
        if sample:
            disk_dx = self._store.load_diagnosis(path, self._screen_key(path, sample))
            if disk_dx is not None:
                self._screen_mem[path] = disk_dx
                return disk_dx

        # Stale disk cache — frozen uses whatever exists
        stale_dx = self._store.load_stale_diagnosis(path)
        if stale_dx is not None:
            return stale_dx

        # Empty — frozen has no screen yet, live will fill it in
        from .screen import ScreenItem

        return Screen(
            items=[
                ScreenItem(
                    name="frozen-empty",
                    category="loader",
                    type="error",
                    kind=None,
                    loc="?",
                    detail="Frozen cache empty — waiting for live evaluation",
                )
            ],
            consistent=False,
        )

    def _load_screen_live(self, path: str, sample: Sample | None):
        """Screen for live path — full compute on background thread.

        Tries incremental if affected set is known, otherwise cold.
        Replaces whatever frozen had.
        """
        from .screen import Screen

        # Already fresh in memory with matching merkle+corpus — unless the
        # corpus moved underneath (absence claims re-verify against the index)
        if path in self._screen_mem and sample and not getattr(self, "_corpus_dirty", False):
            disk_dx = self._store.load_diagnosis(path, self._screen_key(path, sample))
            if disk_dx is not None:
                return disk_dx

        # Incremental: stale screen + known affected set
        affected = self._affected.get(path)
        if affected is not None:
            old_dx = self._store.load_stale_diagnosis(path)
            if old_dx is not None:
                result, sample = self.ensure_live(path, sample)
                engine = result.system.engine
                self._ground_corpus_evidence(path, result)

                diffs_to_patch: set[str] = set()
                for name in affected:
                    diffs_to_patch |= engine.diff_refs.get(name, set())

                if diffs_to_patch:
                    log.info(
                        "Incremental screen: %d/%d diffs",
                        len(diffs_to_patch),
                        len(engine.diffs),
                    )
                    lc = result.consistency_incremental(diffs_to_patch)
                    dx = old_dx.incremental(diffs_to_patch, lc)
                    self._screen_mem[path] = dx
                    self._save_screen(path, dx, sample)
                    self._affected.pop(path, None)
                    return dx

        # Cold — full consistency
        result, sample = self.ensure_live(path, sample)
        self._ground_corpus_evidence(path, result)
        lc = result.consistency()
        dx = Screen.from_report(lc, result)
        self._screen_mem[path] = dx
        self._save_screen(path, dx, sample)
        self._corpus_dirty = False
        return dx

    def _ground_corpus_evidence(self, path: str, result) -> None:
        """Register the corpus verifier and re-ground corpus_query claims.

        Corpus claims are unverifiable at directive-execution time (the
        core engine owns no corpus). The bench owns the search index, so
        they are grounded here — before consistency computes — and
        re-ground on every screen pass, keeping absence facts honest
        against the current index state.
        """
        try:
            from ..atoms import EVIDENCE_TYPE_CORPUS_QUERY
            from ..engine import reverify_evidence
            from .corpus_evidence import CorpusEvidenceVerifier

            search = self.search_engine(path)
            if not search.is_loaded():
                return
            engine = result.system.engine
            # The verifier's root is the project root the file index is
            # relative to — NOT the .pltg path (a file is no corpus root;
            # closure checks walk root/scope and read root/.pgignore).
            engine.register_evidence_verifier(
                EVIDENCE_TYPE_CORPUS_QUERY, CorpusEvidenceVerifier(search, self._store.project_root)
            )
            n = reverify_evidence(engine, EVIDENCE_TYPE_CORPUS_QUERY)
            if n:
                log.info("Corpus evidence re-grounded: %d origin(s)", n)
        except Exception:
            log.exception("Corpus evidence grounding failed — claims left ungrounded")

    def invalidate_screens(self) -> None:
        """Drop cached screens — call after a corpus reindex changed files."""
        self._screen_mem.clear()
        self._corpus_dirty = True

    def refresh_screen(self, path: str, sample: Sample | None) -> None:
        """Recompute the live screen in the background — the corpus moved.

        The .pltg sources did not change, so no reload happens: this only
        re-grounds corpus claims and re-runs consistency against the live
        result already in memory. Skips when no live result exists yet (the
        boot live pass will screen against the current corpus anyway).
        Coalesces: one refresh in flight per path, at most one queued.
        """
        if sample is None or sample[3].last_result is None:
            return
        with self._screen_lock:
            t = self._screen_refresh.get(path)
            if t is not None and t.is_alive():
                self._screen_refresh_again.add(path)
                return

            def _run():
                while True:
                    try:
                        dx = self._load_screen_live(path, sample)
                        self._register_scopes(path, sample, screen=dx, live=True)
                    except Exception as e:
                        log.warning("Screen refresh failed for %s: %s", path, e)
                    with self._screen_lock:
                        if path in self._screen_refresh_again:
                            self._screen_refresh_again.discard(path)
                            continue
                        break

            th = threading.Thread(target=_run, daemon=True)
            self._screen_refresh[path] = th
            th.start()

    @staticmethod
    def _coverage_of(result) -> "list | None":
        """Typed coverage rows from a live result's system."""
        try:
            if result is not None and hasattr(result.system, "coverage"):
                return result.system.coverage()
        except Exception:
            log.exception("Coverage measurement failed — viz proceeds without it")
        return None

    # Backwards compat
    _load_evaluate = _load_screen

    def _save_screen(self, path: str, dx, sample: Sample | None):
        self._store.save_diagnosis(path, self._screen_key(path, sample), dx)

    # ── Prepare ──

    def prepare(
        self,
        path: str,
        cached: Sample | None,
    ) -> tuple[Sample, set[str] | None]:
        """Prepare a sample at path.

        Returns (sample, affected_names).
        affected_names is None for cold/cache-hit, a set for hot-patch.
        """
        import time

        log.info("Technician.prepare: start path=%s", path)
        t0 = time.perf_counter()
        file_list: list[str] | None = self._file_lists.get(path)
        disk_raw = None

        # Try to get file list from disk if not in memory
        if not file_list:
            disk_raw = self._store.read_raw(path)
            if disk_raw and "source_files" in disk_raw:
                file_list = list(disk_raw["source_files"])
                self._file_lists[path] = file_list

        if file_list:
            log.info("Technician.prepare: hashing %d source files", len(file_list))
            th = time.perf_counter()
            new_hashes, new_tree = self._source_tree(file_list)
            log.info("Technician.prepare: hash+tree %.2fs", time.perf_counter() - th)

            # Memory cache — exact match, run the way a load would run now
            if cached and cached[1].hash == new_tree.hash and self._ran_as_now(path, _loaded_system(cached[3])):
                return cached, None  # integrity unchanged

            self._on_status(path, self.CORRUPTED, "")

            # Disk cache — exact match
            if disk_raw is None:
                disk_raw = self._store.read_raw(path)
            if disk_raw and disk_raw.get("merkle_root") == new_tree.hash:
                log.info("Technician.prepare: disk-cache hit, Store.deserialize start")
                td = time.perf_counter()
                structure, loader = self._store.deserialize(disk_raw, self._new_loader())
                log.info("Technician.prepare: Store.deserialize done in %.2fs", time.perf_counter() - td)
                sample = (path, new_tree, structure, loader)
                if self._ran_as_now(path, _loaded_system(loader)):
                    self._file_hashes[path] = new_hashes
                    self._ensure_frozen()
                    log.info("Technician.prepare: _register_scopes start")
                    tr = time.perf_counter()
                    self._register_scopes(path, sample)
                    log.info(
                        "Technician.prepare: _register_scopes done in %.2fs (total prepare %.2fs)",
                        time.perf_counter() - tr,
                        time.perf_counter() - t0,
                    )
                    load_result = loader.last_result
                    integrity = self._check_load_integrity(path, load_result) if load_result else self.VERIFIED
                    self._on_status(path, integrity, self.LOADING)
                    self._background_reload(path, sample)
                    return sample, None
                # Same sources, but the cached system ran an effect that resolves
                # differently now: it is not a base for anything, cold load below.
                log.info("Technician.prepare: cached system ran other effects — cold load")
                disk_raw = None

            # Tree differs — hot-patch if we have a cached system
            if disk_raw and "system" in disk_raw and "merkle_tree" in disk_raw:
                old_hashes = self._file_hashes.get(path)
                if old_hashes is None and disk_raw.get("file_hashes"):
                    old_hashes = disk_raw["file_hashes"]

                if old_hashes:
                    changed_files = self._store.diff_file_hashes(old_hashes, new_hashes)
                    if changed_files:
                        patch_result = self._hot_patch(path, disk_raw, changed_files)
                        if patch_result is not None:
                            structure, loader, affected = patch_result
                            sample = (path, new_tree, structure, loader)
                            self._file_hashes[path] = new_hashes
                            self._affected[path] = affected
                            self._screen_mem.pop(path, None)
                            self._ensure_frozen()
                            self._register_scopes(path, sample)
                            self._on_status(path, self.UNKNOWN, self.LOADING)
                            self._background_reload(path, sample)
                            return sample, affected

        # Cold — full reload (_cold_load registers live scopes + frozen)
        sample = self._cold_load(path)
        self._log_action("loaded", path=path)
        return sample, None

    def ensure_live(
        self,
        path: str,
        cached: Sample | None,
    ) -> tuple[LazyLoadResult, Sample]:
        """Get a live LazyLoadResult (with engine). Reloads if needed."""
        if cached:
            result: LazyLoadResult | None = cached[3].last_result
            if result is not None:
                return result, cached

        # System is empty or missing — cold load
        sample = self._cold_load(path)
        return sample[3].last_result, sample  # type: ignore[return-value]

    def collect_source_files(self, loader: LazyLoader) -> list[str]:
        """Collect all files the loader touched: .pltg source files + document paths."""
        files = []
        seen: set[str] = set()
        for node in loader._all_nodes:
            if node.source_file and node.source_file not in seen:
                seen.add(node.source_file)
                files.append(node.source_file)
        # Documents with recorded paths (load-document / load-documents)
        for p in sorted(set(getattr(loader, "document_paths", {}).values())):
            if p not in seen and self._fs.is_file(p):
                seen.add(p)
                files.append(p)
        result = loader.last_result
        if result and result.system and result.system.engine:
            for name in sorted(result.system.engine.documents):
                doc_content = result.system.engine.documents[name]
                for ctx in loader.modules_contexts.values():
                    p = str(Path(ctx.current_dir) / name)
                    if self._fs.is_file(p) and self._fs.read_text(p) == doc_content:
                        if p not in seen:
                            seen.add(p)
                            files.append(p)
                        break
        return sorted(files)

    def invalidate(self, path: str | None = None):
        """Clear technician-side caches for a path, or all.

        The indexed corpus is preserved — invalidation re-observes the
        .pltg, it does not forget the files the bench has indexed. Corpus
        wipes go through the store's full remove (purge).
        """
        if path is None:
            self._file_lists.clear()
            self._file_hashes.clear()
            self._store.remove_all(preserve_corpus=True)
            self._screen_mem.clear()
            self._affected.clear()
            self._search_mem.clear()
            self._live.clear()
        else:
            self._file_lists.pop(path, None)
            self._file_hashes.pop(path, None)
            self._store.remove(path, preserve_corpus=True)
            self._screen_mem.pop(path, None)
            self._affected.pop(path, None)
            self._search_mem.pop(path, None)
            self._live.pop(path, None)

    # ── Internal ──

    def _live_probe_all(self, result: LazyLoadResult):
        """Build a live-probed structure: trace all theorems, probe from __output__."""
        from .vital import live_probe

        eng = result.system.engine
        roots = result.roots()
        if not roots:
            from .probe_core_to_consequence import CoreToConsequenceStructure

            return CoreToConsequenceStructure(layers=[], graph={}, depths={}, max_depth=0)
        return live_probe(["__output__"] + roots, eng)

    def _check_load_integrity(self, path: str, result: LazyLoadResult) -> str:
        """Check whether a load completed fully. Returns integrity label."""
        errors = result.errors if result else {}
        unresolved: set[str] = getattr(result.system, "_unresolved", set()) if result and result.system else set()
        if errors or unresolved:
            parts = []
            if errors:
                parts.append(f"{len(errors)} loader errors")
            if unresolved:
                parts.append(f"{len(unresolved)} unresolved: {', '.join(sorted(unresolved)[:10])}")
            log.warning("Incomplete load for %s — %s", path, "; ".join(parts))
            return self.CORRUPTED
        return self.VERIFIED

    def _cold_load(self, path: str) -> Sample:
        """Full reload from scratch."""
        loader = self._new_loader()
        loader.load_main(path, effects=self._effects.get(path), name="Technician.cold")
        load_result = loader.last_result
        assert load_result is not None
        file_list = self.collect_source_files(loader)
        new_hashes, new_tree = self._source_tree(file_list)
        self._file_lists[path] = file_list
        self._file_hashes[path] = new_hashes
        structure = probe_all(load_result)

        sample: Sample = (path, new_tree, structure, loader)
        self._store.save(path, new_tree, structure, loader, file_list, new_hashes)
        self._ensure_frozen()
        self._register_scopes(path, sample, live=True)
        integrity = self._check_load_integrity(path, load_result)
        self._on_status(path, integrity, self.LIVE)
        return sample

    def _hot_patch(
        self, path: str, disk_raw: dict, changed_files: set[str]
    ) -> tuple[CoreToConsequenceStructure, LazyLoader, set[str]] | None:
        """Hot-patch a cached system from changed files.

        Delegates all parsing/patching/execution to the loader — the
        technician only orchestrates deserialization and re-probing. A
        cached system that ran effects resolving differently now is no base.
        """
        try:
            structure, loader = self._store.deserialize(disk_raw, self._new_loader())
        except Exception:
            log.warning("Failed to deserialize cache for hot-patch")
            return None
        if not self._ran_as_now(path, _loaded_system(loader)):
            return None

        node_index = disk_raw.get("node_index", {})
        changed_names = loader.hot_patch(changed_files, node_index)

        if not changed_names:
            return None

        engine = loader.last_result.system.engine  # type: ignore[union-attr]
        log.info("Hot-patch: %d names from %d changed files", len(changed_names), len(changed_files))

        # Trace affected names through probe graph
        dependents: dict[str, set[str]] = {}
        for name, node in structure.graph.items():
            for inp in node.inputs:
                dependents.setdefault(inp, set()).add(name)

        affected = set(changed_names)
        queue = list(changed_names)
        while queue:
            current = queue.pop()
            for dep in dependents.get(current, set()):
                if dep not in affected:
                    affected.add(dep)
                    queue.append(dep)

        # Re-probe affected (preserve full layers for unaffected nodes; full re-probe if >= 50%)
        if affected:
            if len(affected) < len(structure.graph) // 2:
                log.info("Hot-patch re-probe: %d/%d affected", len(affected), len(structure.graph))
                new_sub = probe(list(affected), engine)
                # The unaffected nodes as they were, the affected ones as they are now
                # (an affected name the sub-probe no longer reaches is gone); then laid
                # out by the probe's own layering, so a hot-patched structure is the
                # structure a full probe of the same graph builds.
                merged_graph = {n: nd for n, nd in structure.graph.items() if n not in affected}
                merged_graph.update(new_sub.graph)
                outputs = [structure.graph.get(_OUTPUT), new_sub.graph.get(_OUTPUT)]
                consumed = {i for n, nd in merged_graph.items() if n != _OUTPUT for i in nd.inputs}
                roots = [
                    i
                    for out in outputs
                    if out is not None
                    for i in out.inputs
                    if i in merged_graph and i not in consumed
                ]
                merged_graph[_OUTPUT] = Node(
                    name=_OUTPUT, kind=NodeKind.SYNTHETIC, value="", inputs=list(dict.fromkeys(roots))
                )
                structure = _graph_to_structure(
                    {
                        n: {"kind": nd.kind, "value": nd.value, "inputs": list(nd.inputs), "atom": nd.atom}
                        for n, nd in merged_graph.items()
                    },
                    engine,
                )
            elif loader.last_result is not None:
                log.info("Hot-patch full re-probe: %d/%d affected", len(affected), len(structure.graph))
                structure = probe_all(loader.last_result)

        # Reconnect atoms
        for name, node in structure.graph.items():
            if name in engine.facts:
                node.atom = engine.facts[name]
            elif name in engine.axioms:
                node.atom = engine.axioms[name]
            elif name in engine.theorems:
                node.atom = engine.theorems[name]
            elif name in engine.terms:
                node.atom = engine.terms[name]

        return structure, loader, affected

    def _background_reload(self, path: str, current_sample: Sample):
        """Start a background thread to do a full reload for eventual consistency."""
        if path in self._bg_reload and self._bg_reload[path].is_alive():
            return

        # Capture references needed by the closure
        store = self._store
        on_status = self._on_status
        file_lists = self._file_lists
        file_hashes = self._file_hashes
        technician = self

        # Seed verifier index from frozen sample so add() hits hash check and skips
        cached_verifier = None
        try:
            cr = current_sample[3].last_result
            if cr and cr.system and cr.system.engine:
                from parseltongue.core.quote_verifier import QuoteVerifier

                cached_verifier = QuoteVerifier()
                cached_verifier.index = cr.system.engine._verifier.index
        except Exception:
            pass

        def _reload():
            try:
                kw = {"verifier": cached_verifier} if cached_verifier else {}
                loader = technician._new_loader()
                loader.load_main(path, effects=technician._effects.get(path), name="Technician.bg_reload", **kw)  # type: ignore[arg-type]
                file_list = technician.collect_source_files(loader) or file_lists.get(path) or []
                new_hashes, new_tree = technician._source_tree(file_list)
                bg_result = loader.last_result
                assert bg_result is not None
                structure = probe_all(bg_result)

                # Validate integrity against hot-patched state
                hot_tree = current_sample[1]
                if hot_tree.hash == new_tree.hash:
                    log.info("Background reload: integrity OK — hot-patch matched full load")
                else:
                    hot_leaves = _collect_tree_leaves(hot_tree)
                    full_leaves = _collect_tree_leaves(new_tree)
                    diverged = []
                    for leaf_path in set(hot_leaves) | set(full_leaves):
                        if hot_leaves.get(leaf_path, "") != full_leaves.get(leaf_path, ""):
                            diverged.append(leaf_path)
                    log.warning(
                        "Background reload: integrity DIVERGED — %d files differ: %s",
                        len(diverged),
                        ", ".join(str(p) for p in diverged[:5]),
                    )

                # Report completion — Bench will swap in the result
                file_lists[path] = file_list
                file_hashes[path] = new_hashes
                new_sample: Sample = (path, new_tree, structure, loader)
                technician._bg_result = (path, new_sample)
                integrity = technician._check_load_integrity(path, bg_result)
                on_status(path, integrity, Technician.LIVE)
                # Compute live screen (full consistency) then register scopes
                live_dx = technician._load_screen_live(path, new_sample)
                technician._register_scopes(path, new_sample, screen=live_dx, live=True)
                store.save(path, new_tree, structure, loader, file_list, new_hashes)
                log.info("Background reload complete for %s", path)
            except Exception as e:
                log.warning("Background reload failed for %s: %s", path, e)

        t = threading.Thread(target=_reload, daemon=True)
        self._bg_reload[path] = t
        t.start()
