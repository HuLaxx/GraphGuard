"""SQLite store that joins served scores with delayed labels, point-in-time correct.

Scores and labels arrive on separate feeds, in any order, possibly more than once.
The store is append-only for labels: every verdict is kept with the business time it
was made (``labelled_at_ms``), so the label of an event "as of" time t is the latest
verdict per source with ``labelled_at_ms <= t``. That makes any past evaluation exactly
replayable (a later revision never leaks into an earlier checkpoint) and makes ingest
order irrelevant.

Idempotency rules:
- a score is keyed by event_id; an identical redelivery is a ``duplicate``; a different
  score for the same event is a ``conflict`` and the first one wins (the decision that
  was actually served is the one being measured);
- a label is keyed by (event_id, source, labelled_at_ms); an identical redelivery is a
  ``duplicate``, a different value under the same key is a ``conflict`` (first wins);
  a later verdict for the same event and source is a ``revision`` and is appended.

SYNTHETIC ONLY in this repo: no customer data ever reaches this store.
"""
from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass

SOURCES = ("analyst", "chargeback")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS scores (
    event_id      TEXT PRIMARY KEY,
    scored_at_ms  INTEGER NOT NULL,
    score         REAL    NOT NULL CHECK (score >= 0 AND score <= 1),
    flagged       INTEGER NOT NULL CHECK (flagged IN (0, 1)),
    model_sha256  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS scores_by_time ON scores (scored_at_ms);
CREATE TABLE IF NOT EXISTS label_events (
    event_id        TEXT    NOT NULL,
    source          TEXT    NOT NULL CHECK (source IN ('analyst', 'chargeback')),
    labelled_at_ms  INTEGER NOT NULL,
    label           INTEGER NOT NULL CHECK (label IN (0, 1)),
    PRIMARY KEY (event_id, source, labelled_at_ms)
);
CREATE INDEX IF NOT EXISTS labels_by_source_time ON label_events (source, labelled_at_ms);
"""

# Effective label as of :as_of for every scored event in (:lo, :hi] served by :model.
# Chargeback (issuer ground truth) overrides the analyst verdict when both exist.
_WINDOW_SQL = """
WITH s AS (
    SELECT event_id, flagged FROM scores
    WHERE scored_at_ms > :lo AND scored_at_ms <= :hi AND model_sha256 = :model
),
ranked AS (
    SELECT l.event_id, l.source, l.label,
           ROW_NUMBER() OVER (PARTITION BY l.event_id, l.source ORDER BY l.labelled_at_ms DESC) AS rn
    FROM label_events AS l JOIN s ON s.event_id = l.event_id
    WHERE l.labelled_at_ms <= :as_of
),
effective AS (
    SELECT event_id,
           MAX(CASE WHEN source = 'chargeback' THEN label END) AS chargeback,
           MAX(CASE WHEN source = 'analyst' THEN label END) AS analyst
    FROM ranked WHERE rn = 1 GROUP BY event_id
)
SELECT
    SUM(s.flagged)                                                              AS flagged,
    SUM(CASE WHEN s.flagged = 1 AND COALESCE(e.chargeback, e.analyst) IS NOT NULL THEN 1 ELSE 0 END) AS flagged_labelled,
    SUM(CASE WHEN s.flagged = 1 AND COALESCE(e.chargeback, e.analyst) = 1 THEN 1 ELSE 0 END)         AS true_positive,
    SUM(CASE WHEN s.flagged = 1 AND COALESCE(e.chargeback, e.analyst) = 0 THEN 1 ELSE 0 END)         AS false_positive,
    SUM(CASE WHEN s.flagged = 0 AND COALESCE(e.chargeback, e.analyst) = 1 THEN 1 ELSE 0 END)         AS false_negative,
    COUNT(*)                                                                    AS events
FROM s LEFT JOIN effective AS e ON e.event_id = s.event_id
"""


@dataclass(frozen=True)
class WindowCounts:
    events: int
    flagged: int
    flagged_labelled: int
    true_positive: int
    false_positive: int
    false_negative: int

    @property
    def flagged_label_coverage(self) -> float | None:
        return self.flagged_labelled / self.flagged if self.flagged else None


class PerformanceStore:
    """Thread-safe; one connection guarded by a lock (the service runs one process)."""

    def __init__(self, path: str = ":memory:") -> None:
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        if path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # -- ingest ---------------------------------------------------------------
    def add_scores(self, events: list[dict]) -> dict[str, int]:
        out = {"new": 0, "duplicate": 0, "conflict": 0}
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                for e in events:
                    row = (e["event_id"], int(e["scored_at_ms"]), float(e["score"]),
                           int(bool(e["flagged"])), e["model_sha256"])
                    cur = self._db.execute(
                        "INSERT INTO scores VALUES (?, ?, ?, ?, ?) ON CONFLICT (event_id) DO NOTHING", row)
                    if cur.rowcount == 1:
                        out["new"] += 1
                        continue
                    existing = self._db.execute(
                        "SELECT event_id, scored_at_ms, score, flagged, model_sha256 FROM scores WHERE event_id = ?",
                        (row[0],)).fetchone()
                    out["duplicate" if tuple(existing) == row else "conflict"] += 1
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return out

    def add_labels(self, labels: list[dict]) -> dict[str, int]:
        out = {"new": 0, "revision": 0, "duplicate": 0, "conflict": 0}
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                for item in labels:
                    if item["source"] not in SOURCES:
                        raise ValueError(f"unknown label source {item['source']!r}")
                    row = (item["event_id"], item["source"], int(item["labelled_at_ms"]), int(item["label"]))
                    prior = self._db.execute(
                        "SELECT COUNT(*) FROM label_events WHERE event_id = ? AND source = ?", row[:2]).fetchone()[0]
                    cur = self._db.execute(
                        "INSERT INTO label_events VALUES (?, ?, ?, ?) "
                        "ON CONFLICT (event_id, source, labelled_at_ms) DO NOTHING", row)
                    if cur.rowcount == 1:
                        out["revision" if prior else "new"] += 1
                        continue
                    existing = self._db.execute(
                        "SELECT label FROM label_events WHERE event_id = ? AND source = ? AND labelled_at_ms = ?",
                        row[:3]).fetchone()[0]
                    out["duplicate" if existing == row[3] else "conflict"] += 1
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return out

    # -- queries --------------------------------------------------------------
    def window(self, *, lo_ms: int, hi_ms: int, as_of_ms: int, model_sha256: str) -> WindowCounts:
        if hi_ms > as_of_ms:
            raise ValueError("a window cannot end after the evaluation time (future leakage)")
        with self._lock:
            row = self._db.execute(_WINDOW_SQL, {"lo": lo_ms, "hi": hi_ms, "as_of": as_of_ms,
                                                 "model": model_sha256}).fetchone()
        return WindowCounts(
            events=int(row[5] or 0), flagged=int(row[0] or 0), flagged_labelled=int(row[1] or 0),
            true_positive=int(row[2] or 0), false_positive=int(row[3] or 0), false_negative=int(row[4] or 0),
        )

    def last_label_ms(self, source: str, as_of_ms: int) -> int | None:
        with self._lock:
            row = self._db.execute(
                "SELECT MAX(labelled_at_ms) FROM label_events WHERE source = ? AND labelled_at_ms <= ?",
                (source, as_of_ms)).fetchone()
        return None if row[0] is None else int(row[0])

    def counts(self, model_sha256: str) -> dict[str, int]:
        with self._lock:
            scores = self._db.execute("SELECT COUNT(*) FROM scores").fetchone()[0]
            foreign = self._db.execute(
                "SELECT COUNT(*) FROM scores WHERE model_sha256 != ?", (model_sha256,)).fetchone()[0]
            labels = dict(self._db.execute(
                "SELECT source, COUNT(*) FROM label_events GROUP BY source").fetchall())
        return {"scores": int(scores), "scores_other_model": int(foreign),
                **{f"labels_{s}": int(labels.get(s, 0)) for s in SOURCES}}
