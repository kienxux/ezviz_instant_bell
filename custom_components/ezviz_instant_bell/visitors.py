"""What the visitor log shows for one day: events paired with their recordings.

Pure Python (no Home Assistant imports), so it can be tested on its own.
"""

from __future__ import annotations

from datetime import datetime

try:
    from .alarms import UNLOCK_KEYS, detection_kind, kinds_for
    from .history import HistoryItem
    from .parsing import RING_SUBTYPE
    from .recordings import Recording
except ImportError:  # imported on its own by the tests that do not load Home Assistant
    from alarms import UNLOCK_KEYS, detection_kind, kinds_for
    from history import HistoryItem
    from parsing import RING_SUBTYPE
    from recordings import Recording

KIND_RING = "ring"
KIND_UNLOCK = "unlock"
KIND_MOTION = "motion"  # motion and person (smart detection)
KIND_OTHER = "other"

# Openings by their own codes. 2401 is no such code: it is the general "alarm"
# of the list, used for "EZVIZ app open the gate" and for "Smart Detection
# Alarm" alike (#38 screenshot), so the title decides.
UNLOCK_SUBTYPES = frozenset({10242, 10243})
CLIP_MATCH_SECONDS = 60  # a recording belongs to an event that happened this close to it


def kind_of(item: HistoryItem) -> str:
    """ring, unlock, motion (also person) or other, for the visitor log card."""
    if item.subtype == RING_SUBTYPE:
        return KIND_RING
    if item.subtype in UNLOCK_SUBTYPES or UNLOCK_KEYS & set(kinds_for(item.title)):
        return KIND_UNLOCK
    if detection_kind(item.title, item.subtype, item.alarm_type) is not None:
        return KIND_MOTION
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


def ring_recording(occurred: datetime, candidates: list[Recording]) -> Recording | None:
    """The recording that stands for a ring: the one the ring started, else the one it fell into.

    On a CP7 the ring extends the recording that was already running, so that
    one is the ring's recording (#38).
    """
    started = [r for r in candidates if started_by_ring(occurred, r)]
    if started:
        return min(started, key=lambda r: r.begin)
    moment = occurred.replace(tzinfo=None)
    running = [r for r in candidates if r.begin <= moment <= r.end]
    return max(running, key=lambda r: r.end) if running else None
