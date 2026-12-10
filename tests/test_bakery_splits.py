"""Test split conservation, chronological handoff and sealed-package pickup planning."""
from service.domain import bakery_splits
from tests.test_domain_workflow import Workbench


class DonationTests(Workbench):
    def setUp(self):
        super().setUp()
        self.catalog = {item["id"]: bakery_splits.asset(item) for item in self.inventory["rows"][:-1]}
        self.rows = [bakery_splits.measurement(row) for row in self.initial["measurements"]]
        data = self.steps[3]["data"]
        self.query = bakery_splits.query({key: data[key] for key in bakery_splits.REQUIRED})

    def test_recommendation_deducts_picked_units_and_keeps_packaging_separate(self):
        recommendation = bakery_splits.rank(self.catalog, self.rows, self.query, self.at)[0]
        self.assertEqual(recommendation["score"], 20)
        self.assertEqual(recommendation["package"], "paper-sealed")
        self.assertEqual({row["lot"]: row["units"] for row in recommendation["allocations"]}, {"country-loaf": 8, "butter-roll": 12})

    def test_late_arrival_disqualifies_the_whole_candidate(self):
        inquiry = self.query | {"transit_seconds": 7200, "receive_by": self.at + 10800}
        self.assertFalse(bakery_splits.rank(self.catalog, self.rows, inquiry, self.at))

    def test_output_can_balance_eventually_but_receive_still_cannot_predate_pickup(self):
        picked, receipt = self.rows
        receipt = receipt | {"at": picked["at"] - 1}
        complaints = bakery_splits.analyze(self.catalog, [picked, receipt])
        self.assertEqual([item["rule"] for item in complaints], ["receipt_before_pickup"])

    def test_picked_plus_withdrawn_exceeding_source_is_measurable(self):
        picked, receipt = self.rows
        removal = picked | {"event": "removed-parcel", "parcel": "remove-1", "kind": "withdrawn", "units": 16}
        problems = bakery_splits.analyze(self.catalog, [picked, receipt, removal])
        self.assertIn(("lot_input_conservation", 4), {(item["rule"], item["residual"]) for item in problems})

    def test_scope_requires_complete_sealed_packs(self):
        first = self.rows[0] | {"units": 3}
        faults = bakery_splits.analyze(self.catalog, [first])
        self.assertEqual([(item["rule"], item["residual"]) for item in faults], [("package_integrity", 3)])

    def test_pickup_end_is_exclusive(self):
        row = self.rows[0] | {"at": self.catalog["butter-roll"]["pickup_end"]}
        errors = bakery_splits.analyze(self.catalog, [row])
        self.assertEqual([(item["rule"], item["residual"]) for item in errors], [("lot_time_window", 1)])
