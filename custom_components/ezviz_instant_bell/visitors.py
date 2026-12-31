"""What the visitor log shows for one day: events paired with their recordings.

Pure Python (no Home Assistant imports), so it can be tested on its own.
"""

from __future__ import annotations

from datetime import datetime

try:
    from .history import HistoryItem
    from .parsing import RING_SUBTYPE
    from .recordings import Recording
except ImportError:  # imported on its own by the tests that do not load Home Assistant
    from history import HistoryItem
    from parsing import RING_SUBTYPE
    from recordings import Recording

KIND_RING = "ring"
KIND_UNLOCK = "unlock"
KIND_OTHER = "other"

UNLOCK_SUBTYPE = 2401  # "EZVIZ app open the door / gate", as seen on real entries
CLIP_MATCH_SECONDS = 60  # a recording belongs to an event that happened this close to it


def kind_of(item: HistoryItem) -> str:
    if item.subtype == RING_SUBTYPE:
        return KIND_RING
    if item.subtype == UNLOCK_SUBTYPE:
        return KIND_UNLOCK
    return KIND_OTHER


def clip_for(occurred: datetime | None, recordings: list[Recording]) -> Recording | None:
    """The recording that was running (or about to start) when the event happened.

    Recording times are the door station's local clock without a zone, so the
    zone of the event is dropped before comparing.
    """
    if occurred is None:
        return None
    moment = occurred.replace(tzinfo=None)
    best: tuple[tuple[int, float], Recording] | None = None
    for rec in recordings:
        gap = abs((moment - rec.begin).total_seconds())
        running = rec.begin <= moment <= rec.end
        if not running and gap > CLIP_MATCH_SECONDS:
            continue
        score = (0 if running else 1, gap)  # a running recording first; then the nearest start
        if best is None or score < best[0]:
            best = (score, rec)
    return best[1] if best else None


RING_START_SLACK = 3  # seconds a recording may start before the ring and still be its own


def clips_for_ring(occurred: datetime, recordings: list[Recording]) -> list[Recording]:
    """Every recording of a ring, oldest first (#38).

    A ring after a motion has two: the detection recording that was already
    running, and the one the ring started (often longer, and still growing
    while the first is long over). Recording times are the door station's
    local clock, so the zone of the ring is dropped before comparing.
    """
    moment = occurred.replace(tzinfo=None)
    found = []
    for rec in recordings:
        running = rec.begin <= moment <= rec.end
        starts = -RING_START_SLACK <= (rec.begin - moment).total_seconds() <= CLIP_MATCH_SECONDS
        if running or starts:
            found.append(rec)
    return sorted(found, key=lambda r: r.begin)


def started_by_ring(occurred: datetime, rec: Recording) -> bool:
    """Whether a recording began with the ring (not one that was already running)."""
    return (rec.begin - occurred.replace(tzinfo=None)).total_seconds() >= -RING_START_SLACK
