"""Loading-bay handoff planning.

The yard collects one application per truck: the bays it can use, how many whole
minutes it occupies a bay, and the whole-minute arrival marks it can reach.  This
module answers three operational questions:

1. ``analyze-bay-queue`` — under the original applications, how large a share of
   the independent arrival combinations make waiting unavoidable?
2. ``release-bay-handoff`` — sign a handoff slip that keeps at least one offered
   minute per truck and lends one named bay to the washing crew for as long as the
   remaining choices stay jointly servable.
3. ``check-bay-arrival`` / ``inspect-bay-handoff`` — dock arriving trucks online
   without moving trucks already at a bay, and read back the signed choices and
   confirmed bays by slip number.

Minutes are integer marks.  An occupation starting at ``m`` for ``d`` minutes uses
the half-open interval ``[m, m+d)``; two occupations on the same bay conflict when
their intervals overlap.
"""
import itertools
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import inventory as inputs

MAX_BAYS = 16
MAX_TRUCKS = 16
MAX_TIMES = 8
MAX_DURATION = 600
MAX_WINDOW = 4320
MAX_BORROW = 1440
QUEUE_COMBINATION_CAP = 1_000_000
ENUMERATION_CAP = 100_000


# --------------------------------------------------------------------------- #
# Admission
# --------------------------------------------------------------------------- #

def parse_bays(data):
    raw = data.get("bays")
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_BAYS:
        raise ValueError(f"bays requires a list of 1–{MAX_BAYS} identifiers")
    bays = [inputs.token(value, "bay_id") for value in raw]
    if len(set(bays)) != len(bays):
        raise ValueError("bay_id values must be distinct")
    return bays


def parse_trucks(data, bays):
    raw = data.get("trucks")
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_TRUCKS:
        raise ValueError(f"trucks requires a list of 1–{MAX_TRUCKS} applications")
    known = set(bays)
    trucks, seen = [], set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError("each truck application must be an object")
        truck_id = inputs.token(entry.get("truck_id"), "truck_id")
        if truck_id in seen:
            raise ValueError(f"duplicate truck_id {truck_id}")
        seen.add(truck_id)
        usable = entry.get("bays")
        if not isinstance(usable, list) or not usable:
            raise ValueError(f"truck {truck_id} must name at least one usable bay")
        allowed = [inputs.token(value, "bays") for value in usable]
        if len(set(allowed)) != len(allowed) or not set(allowed) <= known:
            raise ValueError(f"truck {truck_id} lists an unknown or repeated bay")
        duration = inputs.number(entry.get("duration_minutes"), "duration_minutes", 1, MAX_DURATION)
        times = entry.get("times")
        if not isinstance(times, list) or not 1 <= len(times) <= MAX_TIMES:
            raise ValueError(f"truck {truck_id} requires 1–{MAX_TIMES} reachable minute marks")
        marks = [inputs.number(value, "times", 0, inputs.MAX_AT) for value in times]
        if len(set(marks)) != len(marks):
            raise ValueError(f"truck {truck_id} repeats a reachable minute mark")
        trucks.append({"truck_id": truck_id, "bays": sorted(allowed),
                       "duration_minutes": duration, "times": sorted(marks)})
    return trucks


def parse_cleaning(data, bays):
    raw = data.get("cleaning")
    if not isinstance(raw, dict):
        raise ValueError("cleaning must describe the wash crew request")
    inputs.fields(raw, ("bay_id", "window_start", "window_end"))
    bay_id = inputs.token(raw["bay_id"], "bay_id")
    if bay_id not in bays:
        raise ValueError("cleaning bay_id must be one of the open bays")
    start = inputs.number(raw["window_start"], "window_start", 0, inputs.MAX_AT)
    end = inputs.number(raw["window_end"], "window_end", 0, inputs.MAX_AT)
    if not 0 < end - start <= MAX_WINDOW:
        raise ValueError(f"cleaning window must be nonempty and at most {MAX_WINDOW} minutes")
    return {"bay_id": bay_id, "window_start": start, "window_end": end}


# --------------------------------------------------------------------------- #
# Feasibility engine
# --------------------------------------------------------------------------- #

def _overlaps(start_a, end_a, start_b, end_b):
    return start_a < end_b and start_b < end_a


def _fixed_feasible(allowed_bays, intervals, fixed_blocks):
    """Color trucks onto bays when every truck has one fixed arrival minute.

    ``fixed_blocks`` maps a bay to intervals already committed (washing, docked
    trucks).  Returns ``True`` when every truck can be placed without overlap.
    """
    placed = {bay: list(blocks) for bay, blocks in fixed_blocks.items()}
    order = sorted(range(len(allowed_bays)), key=lambda i: len(allowed_bays[i]))

    def visit(position):
        if position == len(order):
            return True
        index = order[position]
        start, end = intervals[index]
        for bay in allowed_bays[index]:
            blocks = placed.setdefault(bay, [])
            if all(not _overlaps(start, end, *block) for block in blocks):
                blocks.append((start, end))
                if visit(position + 1):
                    return True
                blocks.pop()
        return False

    return visit(0)


def _spans(choice_trucks):
    return [(min(truck["times"]), max(truck["times"]) + truck["duration_minutes"])
            for truck in choice_trucks]


def _blocks(bays, fixed_trucks, cleaning):
    blocks = {bay: [] for bay in bays}
    for truck, minute, bay_id in fixed_trucks:
        blocks.setdefault(bay_id, []).append((minute, minute + truck["duration_minutes"]))
    if cleaning is not None:
        blocks.setdefault(cleaning["bay_id"], []).append(
            (cleaning["start_at"], cleaning["end_at"]))
    return blocks


def universally_feasible(bays, choice_trucks, fixed_trucks=(), cleaning=None):
    """Every independent choice of offered minute must remain jointly servable.

    A fast sufficient coloring uses each truck's full option span (earliest start
    to latest release); when that cannot prove safety, the exact answer enumerates
    the arrival combinations within :data:`ENUMERATION_CAP`.
    """
    blocks = _blocks(bays, fixed_trucks, cleaning)
    allowed = [truck["bays"] for truck in choice_trucks]
    if _fixed_feasible(allowed, _spans(choice_trucks), blocks):
        return True
    option_lists = [truck["times"] for truck in choice_trucks]
    combination_count = 1
    for options in option_lists:
        combination_count *= len(options)
    if combination_count > ENUMERATION_CAP:
        raise ServiceError(422, "combination_space_too_large",
                           "Offered choices create too many arrival combinations to verify")
    for combination in itertools.product(*option_lists):
        intervals = [(minute, minute + truck["duration_minutes"])
                     for truck, minute in zip(choice_trucks, combination)]
        if not _fixed_feasible(allowed, intervals, blocks):
            return False
    return True


def queue_metrics(bays, trucks):
    """Count independent arrival combinations where waiting is unavoidable."""
    option_lists = [truck["times"] for truck in trucks]
    total = 1
    for options in option_lists:
        total *= len(options)
    if total > QUEUE_COMBINATION_CAP:
        raise ServiceError(422, "combination_space_too_large",
                           "Applications create too many arrival combinations to analyze")
    allowed = [truck["bays"] for truck in trucks]
    queued = 0
    for combination in itertools.product(*option_lists):
        intervals = [(minute, minute + truck["duration_minutes"])
                     for truck, minute in zip(trucks, combination)]
        if not _fixed_feasible(allowed, intervals, {bay: [] for bay in bays}):
            queued += 1
    return total, queued


def _first_feasible_combination(bays, trucks):
    option_lists = [truck["times"] for truck in trucks]
    total = 1
    for options in option_lists:
        total *= len(options)
    if total > ENUMERATION_CAP:
        raise ServiceError(422, "combination_space_too_large",
                           "Applications create too many arrival combinations to sign")
    allowed = [truck["bays"] for truck in trucks]
    for combination in itertools.product(*option_lists):
        intervals = [(minute, minute + truck["duration_minutes"])
                     for truck, minute in zip(trucks, combination)]
        if _fixed_feasible(allowed, intervals, {bay: [] for bay in bays}):
            return combination
    return None


# --------------------------------------------------------------------------- #
# Persistence
# --------------------------------------------------------------------------- #

def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS bay_handoff_slips (
            slip_id TEXT PRIMARY KEY, digest TEXT NOT NULL,
            bays TEXT NOT NULL, trucks TEXT NOT NULL, cleaning_request TEXT NOT NULL,
            plan TEXT NOT NULL, queue_rate REAL NOT NULL,
            total_outcomes INTEGER NOT NULL, queued_outcomes INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS bay_handoff_arrivals (
            slip_id TEXT NOT NULL REFERENCES bay_handoff_slips(slip_id),
            truck_id TEXT NOT NULL, bay_id TEXT NOT NULL,
            arrival_minute INTEGER NOT NULL, duration_minutes INTEGER NOT NULL,
            PRIMARY KEY(slip_id, truck_id)
        )
    """)


def _load_slip(db, slip_id):
    row = db.execute("SELECT * FROM bay_handoff_slips WHERE slip_id=?", (slip_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "slip_unknown", "No handoff slip carries this identifier")
    return row


def _arrivals(db, slip_id):
    return db.execute(
        "SELECT * FROM bay_handoff_arrivals WHERE slip_id=? ORDER BY truck_id", (slip_id,))


def _detail(row, arrival_rows):
    plan = json.loads(row["plan"])
    docked = {arrival["truck_id"]: arrival for arrival in arrival_rows}
    arrivals = []
    for truck in plan["trucks"]:
        record = docked.get(truck["truck_id"])
        if record is None:
            arrivals.append({"truck_id": truck["truck_id"], "status": "pending",
                             "arrival_minute": None, "bay_id": None,
                             "duration_minutes": truck["duration_minutes"]})
        else:
            arrivals.append({"truck_id": record["truck_id"], "status": "docked",
                             "arrival_minute": record["arrival_minute"],
                             "bay_id": record["bay_id"],
                             "duration_minutes": record["duration_minutes"]})
    return {"slip_id": row["slip_id"], "status": "signed", "bays": plan["bays"],
            "trucks": plan["trucks"], "cleaning": plan["cleaning"],
            "queue_rate": row["queue_rate"], "queued_outcomes": row["queued_outcomes"],
            "total_outcomes": row["total_outcomes"], "arrivals": arrivals}


# --------------------------------------------------------------------------- #
# Actions
# --------------------------------------------------------------------------- #

def analyze(db, data):
    inputs.fields(data, ("bays", "trucks"))
    bays = parse_bays(data)
    trucks = parse_trucks(data, bays)
    total, queued = queue_metrics(bays, trucks)
    return {"bays": bays, "total_outcomes": total, "queued_outcomes": queued,
            "queue_rate": queued / total}


def _choice_view(trucks, offered):
    return [{"truck_id": truck["truck_id"], "bays": truck["bays"],
             "duration_minutes": truck["duration_minutes"], "times": offered[truck["truck_id"]]}
            for truck in trucks]


def _try_universal(bays, trucks, offered, cleaning):
    try:
        return universally_feasible(bays, _choice_view(trucks, offered), cleaning=cleaning)
    except ServiceError as exc:
        if exc.code == "combination_space_too_large":
            return False
        raise


def release(db, data):
    inputs.fields(data, ("slip_id", "bays", "trucks", "cleaning"))
    slip_id = inputs.token(data["slip_id"], "slip_id")
    bays = parse_bays(data)
    trucks = parse_trucks(data, bays)
    cleaning_request = parse_cleaning(data, bays)
    digest = payload_hash(data)
    previous = db.execute("SELECT * FROM bay_handoff_slips WHERE slip_id=?", (slip_id,)).fetchone()
    if previous is not None:
        if previous["digest"] != digest:
            raise ServiceError(409, "slip_conflict", "Slip identifier already names another handoff")
        return _detail(previous, _arrivals(db, slip_id))

    total, queued = queue_metrics(bays, trucks)
    seed = _first_feasible_combination(bays, trucks)
    if seed is None:
        raise ServiceError(409, "handoff_unsignable",
                           "No arrangement keeps every truck served; hold all trucks")
    offered = {truck["truck_id"]: [minute] for truck, minute in zip(trucks, seed)}

    # Grow each truck's offered minutes while every retained choice stays safe.
    for truck in trucks:
        for minute in truck["times"]:
            if minute in offered[truck["truck_id"]]:
                continue
            offered[truck["truck_id"]].append(minute)
            offered[truck["truck_id"]].sort()
            if not _try_universal(bays, trucks, offered, None):
                offered[truck["truck_id"]].remove(minute)

    # Lend the wash crew one bay minute by minute, extending while choices hold.
    window_start = cleaning_request["window_start"]
    window_end = cleaning_request["window_end"]
    start = end = window_start
    borrowed = False
    while end - start < MAX_BORROW:
        if end < window_end:
            candidate = {"bay_id": cleaning_request["bay_id"],
                         "start_at": start, "end_at": end + 1}
            if _try_universal(bays, trucks, offered, candidate):
                end += 1
                borrowed = True
                continue
        if start > window_start:
            candidate = {"bay_id": cleaning_request["bay_id"],
                         "start_at": start - 1, "end_at": end}
            if _try_universal(bays, trucks, offered, candidate):
                start -= 1
                borrowed = True
                continue
        break
    if borrowed:
        cleaning = {"bay_id": cleaning_request["bay_id"], "start_at": start,
                    "end_at": end, "duration_minutes": end - start}
    else:
        cleaning = {"bay_id": cleaning_request["bay_id"], "start_at": 0,
                    "end_at": 0, "duration_minutes": 0}

    plan = {"bays": bays,
            "trucks": [{"truck_id": truck["truck_id"], "bays": truck["bays"],
                        "duration_minutes": truck["duration_minutes"],
                        "requested_times": truck["times"],
                        "offered_times": offered[truck["truck_id"]]} for truck in trucks],
            "cleaning": cleaning}
    db.execute(
        "INSERT INTO bay_handoff_slips"
        "(slip_id, digest, bays, trucks, cleaning_request, plan, queue_rate, total_outcomes, queued_outcomes)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (slip_id, digest, encode(bays), encode(trucks), encode(cleaning_request), encode(plan),
         queued / total, total, queued),
    )
    return _detail(_load_slip(db, slip_id), [])


def check_in(db, data):
    inputs.fields(data, ("slip_id", "truck_id", "arrival_minute"))
    slip_id = inputs.token(data["slip_id"], "slip_id")
    truck_id = inputs.token(data["truck_id"], "truck_id")
    minute = inputs.number(data["arrival_minute"], "arrival_minute", 0, inputs.MAX_AT)
    row = _load_slip(db, slip_id)
    plan = json.loads(row["plan"])
    truck = next((item for item in plan["trucks"] if item["truck_id"] == truck_id), None)
    if truck is None:
        raise ServiceError(404, "truck_unknown", "This truck is not on the handoff slip")

    existing = db.execute(
        "SELECT * FROM bay_handoff_arrivals WHERE slip_id=? AND truck_id=?",
        (slip_id, truck_id)).fetchone()
    if existing is not None:
        if existing["arrival_minute"] != minute:
            raise ServiceError(409, "arrival_conflict",
                               "Truck already reported at a different minute; the bay cannot change")
        return {"slip_id": slip_id, "truck_id": truck_id, "status": "docked",
                "arrival_minute": existing["arrival_minute"], "bay_id": existing["bay_id"],
                "duration_minutes": existing["duration_minutes"]}
    if minute not in truck["offered_times"]:
        raise ServiceError(422, "minute_not_offered",
                           "Choose one of the minutes signed on this handoff slip")

    arrival_rows = list(_arrivals(db, slip_id))
    docked_ids = {record["truck_id"] for record in arrival_rows}
    fixed_trucks = []
    truck_by_id = {item["truck_id"]: item for item in plan["trucks"]}
    for record in arrival_rows:
        fixed_trucks.append((truck_by_id[record["truck_id"]], record["arrival_minute"],
                             record["bay_id"]))
    cleaning = plan["cleaning"] if plan["cleaning"]["duration_minutes"] else None
    pending = [{"truck_id": item["truck_id"], "bays": item["bays"],
                "duration_minutes": item["duration_minutes"], "times": item["offered_times"]}
               for item in plan["trucks"]
               if item["truck_id"] not in docked_ids and item["truck_id"] != truck_id]

    release_at = minute + truck["duration_minutes"]
    chosen_bay = None
    for bay_id in truck["bays"]:
        blocks = _blocks(plan["bays"], fixed_trucks, cleaning).get(bay_id, [])
        if any(_overlaps(minute, release_at, *block) for block in blocks):
            continue
        committed = (*fixed_trucks, (truck, minute, bay_id))
        if universally_feasible(plan["bays"], pending, fixed_trucks=committed, cleaning=cleaning):
            chosen_bay = bay_id
            break
    if chosen_bay is None:
        raise ServiceError(409, "bay_unavailable", "No usable bay can keep the signed choices")

    db.execute(
        "INSERT INTO bay_handoff_arrivals VALUES (?, ?, ?, ?, ?)",
        (slip_id, truck_id, chosen_bay, minute, truck["duration_minutes"]))
    return {"slip_id": slip_id, "truck_id": truck_id, "status": "docked",
            "arrival_minute": minute, "bay_id": chosen_bay,
            "duration_minutes": truck["duration_minutes"]}


def inspect(db, data):
    inputs.fields(data, ("slip_id",))
    slip_id = inputs.token(data["slip_id"], "slip_id")
    return _detail(_load_slip(db, slip_id), list(_arrivals(db, slip_id)))
