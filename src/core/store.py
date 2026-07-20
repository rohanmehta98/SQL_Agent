"""In-memory dataset store with time-based eviction (the cleanup job).

Each browser session that uploads a file gets one ``DatasetEntry`` holding an
in-memory DuckDB database (a ``base`` connection that owns the data + a
SQLAlchemy engine whose pool hands out per-thread cursors) and its compiled
agent. Nothing is persisted to disk, so "cleanup" means freeing RAM: a
background janitor thread disposes any entry that has been idle longer than the
TTL, and uploading a new file disposes the session's previous entry immediately.

Concurrency: queries do NOT serialize -- per-thread cursors let concurrent reads
run in parallel. An entry only tracks how many queries are in flight so the
janitor never evicts (and closes ``base``) out from under a running query. On
dispose, ``engine.dispose()`` tears down the cursors and ``base.close()`` drops
the in-memory database (and its data) from RAM; the agent, with its conversation
history, is then dereferenced and garbage-collected.
"""
import os
import threading
import time
from dataclasses import dataclass, field


@dataclass
class DatasetEntry:
    engine: object          # SQLAlchemy engine (pool of per-thread cursors)
    base: object            # DuckDB connection owning the in-memory database
    tables: dict            # table name -> row count
    name: str               # original filename (for display)
    agent: object           # compiled LangGraph agent bound to this engine
    last_used: float        # epoch seconds of last access
    profile: dict = field(default_factory=dict)  # data-quality report
    _active: int = 0        # queries currently in flight
    _guard: threading.Lock = field(default_factory=threading.Lock)

    def begin(self) -> None:
        """Mark a query as started (keeps the entry alive while it runs)."""
        with self._guard:
            self._active += 1
            self.last_used = time.time()

    def end(self) -> None:
        """Mark a query as finished."""
        with self._guard:
            self._active = max(0, self._active - 1)
            self.last_used = time.time()

    def in_use(self) -> bool:
        with self._guard:
            return self._active > 0


class DatasetStore:
    """Session-keyed store of in-memory datasets with TTL eviction."""

    def __init__(self, ttl_seconds: int = 1800, sweep_interval: int = 300):
        self._entries: dict[str, DatasetEntry] = {}
        self._guard = threading.Lock()
        self._ttl = ttl_seconds
        self._sweep_interval = sweep_interval
        janitor = threading.Thread(
            target=self._janitor_loop, name="dataset-janitor", daemon=True
        )
        janitor.start()

    def create(self, session_id, engine, base, tables, name, agent, profile=None) -> DatasetEntry:
        """Store a new dataset for a session, disposing any previous one."""
        entry = DatasetEntry(
            engine=engine,
            base=base,
            tables=tables,
            name=name,
            agent=agent,
            last_used=time.time(),
            profile=profile or {},
        )
        with self._guard:
            old = self._entries.get(session_id)
            self._entries[session_id] = entry
        if old is not None:
            self._dispose(old)
        return entry

    def get(self, session_id) -> DatasetEntry | None:
        """Return the session's dataset (touching its last-used time)."""
        with self._guard:
            entry = self._entries.get(session_id)
            if entry is not None:
                entry.last_used = time.time()
        return entry

    def remove(self, session_id) -> None:
        """Explicitly evict a session's dataset (e.g. on 'use sample DB')."""
        with self._guard:
            entry = self._entries.pop(session_id, None)
        if entry is not None:
            self._dispose(entry)

    def _dispose(self, entry: DatasetEntry) -> None:
        # Order matters: drop the cursors, then the base connection frees the data.
        try:
            entry.engine.dispose()
        except Exception:
            pass
        try:
            entry.base.close()
        except Exception:
            pass

    def _janitor_loop(self) -> None:
        while True:
            time.sleep(self._sweep_interval)
            try:
                self.sweep()
            except Exception:
                # A janitor crash must never take down the process.
                pass

    def sweep(self) -> int:
        """Evict every idle, not-in-use entry past the TTL. Returns count evicted."""
        now = time.time()
        expired: list[DatasetEntry] = []
        with self._guard:
            for session_id in list(self._entries):
                entry = self._entries[session_id]
                if now - entry.last_used <= self._ttl:
                    continue
                # Never evict a dataset that has a query in flight.
                if entry.in_use():
                    continue
                expired.append(self._entries.pop(session_id))
        for entry in expired:
            self._dispose(entry)
        return len(expired)


# Single process-wide store. TTL/sweep configurable via env for demos.
dataset_store = DatasetStore(
    ttl_seconds=int(os.getenv("DATASET_TTL_SECONDS", "1800")),
    sweep_interval=int(os.getenv("DATASET_SWEEP_SECONDS", "300")),
)
