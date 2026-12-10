"""Reconcile measured split quantities and choose a same-package donation pickup."""
from collections import defaultdict

from ..codec import payload_hash
from . import diagnostics as diag, inventory as fields


REQUIRED = ("depots", "capacity", "minimum", "pickup_from", "pickup_until", "receive_by", "transit_seconds")
OPTIONAL = ("limit",)
LOT = ("id", "depot", "packed_at", "pickup_end", "accept_until", "units", "package", "split_size")
MOVEMENT = ("event", "lot", "parcel", "kind", "units", "at", "package")


def asset(data):
    fields.fields(data, LOT)
    first, close = fields.interval(data, "packed_at", "pickup_end")
    deadline = fields.timestamp(data["accept_until"], "accept_until")
    if not close <= deadline <= first + 86400 * 7:
        raise ValueError("Receipt deadline must follow pickup and be within seven days of packing")
    units = fields.number(data["units"], "units", 1, 250)
    size = fields.number(data["split_size"], "split_size", 1, units)
    if units % size:
        raise ValueError("Declare all units as complete sealed packs")
    return {"id": fields.token(data["id"], "id"), "depot": fields.token(data["depot"], "depot"), "packed_at": first,
            "pickup_end": close, "accept_until": deadline, "units": units, "split_size": size,
            "package": fields.token(data["package"], "package").lower()}


def measurement(data):
    fields.fields(data, MOVEMENT)
    if data["kind"] not in ("picked", "received", "withdrawn"):
        raise ValueError("Movement must be picked, received or withdrawn")
    return {key: fields.token(data[key], key) for key in ("event", "lot", "parcel")} | {
        "package": fields.token(data["package"], "package").lower(), "kind": data["kind"],
        "at": fields.timestamp(data["at"], "at"), "units": fields.number(data["units"], "units", 1, 500)}


def analyze(catalog, rows):
    issues, lots, parcels = [], defaultdict(int), defaultdict(list)
    for row in rows:
        lot = catalog.get(row["lot"])
        event = row["event"]
        if lot is None:
            issues.append(diag.finding("unlisted_lot", event, 1, {"lot": row["lot"]}))
            continue
        if row["package"] != lot["package"] or row["units"] % lot["split_size"]:
            issues.append(diag.finding("package_integrity", event, row["units"] % lot["split_size"] or 1,
                                      {"package": row["package"], "sealed_pack_units": lot["split_size"]}))
        if row["kind"] == "picked":
            seconds = max(0, lot["packed_at"] - row["at"], row["at"] - lot["pickup_end"] + 1)
        else:
            seconds = max(0, lot["packed_at"] - row["at"], row["at"] - lot["accept_until"])
        if seconds:
            issues.append(diag.finding("lot_time_window", event, seconds, {"at": row["at"], "kind": row["kind"], "lot": lot["id"]}))
        if row["kind"] in ("picked", "withdrawn"):
            lots[lot["id"]] += row["units"]
        parcels[lot["id"], row["parcel"]].append(row)
    for identity, used in lots.items():
        total = catalog[identity]["units"]
        if used > total:
            issues.append(diag.finding("lot_input_conservation", identity, used - total, {"allocated": used, "lot_units": total}))
    for (lot_id, parcel), events in parcels.items():
        counts = defaultdict(int)
        for row in events:
            counts[row["kind"]] += row["units"]
        batch_key = f"{lot_id}+{parcel}"
        received, picked = counts["received"], counts["picked"]
        if received > picked:
            issues.append(diag.finding("split_output_conservation", batch_key, received - picked,
                                      {"received": received, "picked": picked}))
        spent = 0
        for row in sorted(events, key=lambda move: (move["at"], move["kind"] != "picked", move["event"])):
            if row["kind"] == "picked":
                spent += row["units"]
            if row["kind"] == "received":
                spent -= row["units"]
                if spent < 0:
                    issues.append(diag.finding("receipt_before_pickup", row["event"], -spent, {"parcel": parcel, "at": row["at"]}))
    return issues


def query(data):
    first, last = fields.interval(data, "pickup_from", "pickup_until")
    receive = fields.timestamp(data["receive_by"], "receive_by")
    capacity = fields.number(data["capacity"], "capacity", 1, 240)
    if receive < first:
        raise ValueError("Receipt deadline cannot predate pickup")
    return {"depots": fields.tags(data["depots"], "depots", 6), "capacity": capacity,
            "minimum": fields.number(data["minimum"], "minimum", 1, capacity), "pickup_from": first,
            "pickup_until": last, "receive_by": receive,
            "transit_seconds": fields.number(data["transit_seconds"], "transit_seconds", 30, 14400),
            "limit": fields.number(data.get("limit", 3), "limit", 1, 8)}


def allocate(group, capacity):
    frontier = {0: ()}
    for lot, available in sorted(group, key=lambda entry: (entry[0]["accept_until"], entry[0]["id"])):
        after = frontier.copy()
        for used, chosen in frontier.items():
            for take in range(lot["split_size"], min(capacity - used, available) + 1, lot["split_size"]):
                target = used + take
                # Preserve earlier-expiring stock in equivalent-capacity solutions.
                current = after.get(target)
                trial = (*chosen, (lot["accept_until"], lot["id"], take))
                if current is None or trial < current:
                    after[target] = trial
        frontier = after
    return frontier


def rank(catalog, rows, request, at):
    available, pools = defaultdict(int), defaultdict(list)
    for row in rows:
        if row["kind"] in ("picked", "withdrawn"):
            available[row["lot"]] -= row["units"]
    for lot in catalog.values():
        remaining = lot["units"] + available[lot["id"]]
        if remaining > 0 and lot["depot"].lower() in request["depots"]:
            pools[lot["depot"], lot["package"]].append((lot, remaining))
    plans = {}
    for (depot, package), pool in pools.items():
        first = max(at, request["pickup_from"])
        departures = sorted({first, *(max(first, lot["packed_at"]) for lot, _ in pool)})
        for when in departures:
            arrived = when + request["transit_seconds"]
            if when >= request["pickup_until"] or arrived > request["receive_by"]:
                continue
            suitable = [(lot, stock) for lot, stock in pool if lot["packed_at"] <= when < lot["pickup_end"] and arrived <= lot["accept_until"]]
            quantity_map = allocate(suitable, request["capacity"])
            for units, picks in quantity_map.items():
                if units < request["minimum"]:
                    continue
                selected = [{"lot": identity, "units": quantity, "accept_until": deadline} for deadline, identity, quantity in picks]
                key = "+".join(f"{pick['lot']}:{pick['units']}" for pick in selected)
                if len(key) > 260:
                    key = payload_hash(key)
                if key not in plans:
                    plans[key] = {"id": key, "score": units, "pickup_at": when, "arrival_at": arrived,
                                  "depot": depot, "package": package, "allocations": selected, "release_until": when}
    return sorted(plans.values(), key=lambda item: (-item["score"], item["allocations"][0]["accept_until"], item["arrival_at"], item["id"]))[:request["limit"]]
