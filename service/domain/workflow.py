"""Connect measured operation evidence to incident reports and live decisions."""
from . import diagnostics, dispatches, inventory, loading, observations
from . import bakery_splits as rules


def configure(db):
    inventory.configure(db)
    observations.configure(db)
    diagnostics.configure(db)
    dispatches.configure(db)
    loading.configure(db)


def stage(db, data):
    return inventory.stage(db, data, rules.asset)


def record(db, data):
    frame = observations.append(db, data, rules.measurement)
    return diagnostics.report(db, frame, rules.analyze)


def recommend(db, data):
    return dispatches.compose(db, data, rules)


ACTIONS = {
    "stage-bakery-donation-lots": stage,
    "publish-donation-windows": inventory.publish,
    "measure-donation-lot-splits": record,
    "recommend-bakery-donation-pickup": recommend,
    "release-donation-handoff": dispatches.release,
    "inventory-history": inventory.history,
    "diagnose-incidents": diagnostics.review,
    "incident-history": diagnostics.events,
    "compare-invariant-residuals": diagnostics.drift,
    "list-inventory-incidents": diagnostics.open_by_inventory,
    "list-measurement-frames": observations.history,
    "list-measurement-streams": observations.streams,
    "inspect-measurements-at": observations.by_time,
    "compare-measurement-frames": observations.difference,
    "inspect-recommendation": dispatches.inspect,
    "inspect-release": dispatches.receipt_detail,
    "list-releases": dispatches.release_history,
    "analyze-bay-queue": loading.analyze,
    "release-bay-handoff": loading.release,
    "check-bay-arrival": loading.check_in,
    "inspect-bay-handoff": loading.inspect,
    **getattr(rules, "ACTIONS", {}),
}

REPLAY_ACTIONS = {"release-bay-handoff", "check-bay-arrival"}
