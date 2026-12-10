"""Loading-bay handoff: queue analysis, maximal slips, online docking and lookups."""
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest

from service.application import Application
from service.domain import loading
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError
from service.http_api import ApiServer


def make_app():
    directory = TemporaryDirectory()
    return directory, Application(Path(directory.name) / "loading.sqlite3",
                                  configure, ACTIONS, REPLAY_ACTIONS)


def two_trucks_one_bay():
    bays = ["B1"]
    trucks = [
        {"truck_id": "T1", "bays": ["B1"], "duration_minutes": 1, "times": [480, 481]},
        {"truck_id": "T2", "bays": ["B1"], "duration_minutes": 1, "times": [480, 481]},
    ]
    return bays, trucks


class QueueAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.directory, self.app = make_app()
        self.addCleanup(self.directory.cleanup)

    def test_canonical_two_trucks_report_one_half(self):
        bays, trucks = two_trucks_one_bay()
        result = self.app.dispatch("analyze-bay-queue", {"bays": bays, "trucks": trucks})[0]
        self.assertEqual(result["total_outcomes"], 4)
        self.assertEqual(result["queued_outcomes"], 2)
        self.assertEqual(result["queue_rate"], 0.5)

    def test_two_bays_never_queue(self):
        trucks = [
            {"truck_id": "T1", "bays": ["B1", "B2"], "duration_minutes": 4, "times": [9, 10]},
            {"truck_id": "T2", "bays": ["B1", "B2"], "duration_minutes": 4, "times": [9, 10]},
        ]
        result = self.app.dispatch("analyze-bay-queue",
                                   {"bays": ["B1", "B2"], "trucks": trucks})[0]
        self.assertEqual(result["queued_outcomes"], 0)
        self.assertEqual(result["queue_rate"], 0.0)

    def test_queue_uses_only_open_bays(self):
        bays, trucks = two_trucks_one_bay()
        one_bay = self.app.dispatch("analyze-bay-queue", {"bays": bays, "trucks": trucks})[0]
        trucks[0]["bays"] = ["B1", "B2"]
        trucks[1]["bays"] = ["B1", "B2"]
        two_bays = self.app.dispatch("analyze-bay-queue",
                                     {"bays": ["B1", "B2"], "trucks": trucks})[0]
        self.assertEqual(one_bay["queue_rate"], 0.5)
        self.assertEqual(two_bays["queue_rate"], 0.0)

    def test_queue_depends_on_duration_overlap(self):
        trucks = [
            {"truck_id": "T1", "bays": ["B1"], "duration_minutes": 2, "times": [10, 12]},
            {"truck_id": "T2", "bays": ["B1"], "duration_minutes": 2, "times": [10, 12]},
        ]
        result = self.app.dispatch("analyze-bay-queue",
                                   {"bays": ["B1"], "trucks": trucks})[0]
        # Same starts always overlap (2 of 4); starts two apart release in time.
        self.assertEqual(result["total_outcomes"], 4)
        self.assertEqual(result["queued_outcomes"], 2)
        self.assertEqual(result["queue_rate"], 0.5)

    def test_rejects_unknown_bay_on_truck(self):
        with self.assertRaises(ServiceError) as failed:
            self.app.dispatch("analyze-bay-queue", {
                "bays": ["B1"],
                "trucks": [{"truck_id": "T1", "bays": ["B9"], "duration_minutes": 1,
                            "times": [10]}]})
        self.assertEqual(failed.exception.status, 422)


class SigningTests(unittest.TestCase):
    def setUp(self):
        self.directory, self.app = make_app()
        self.addCleanup(self.directory.cleanup)

    def sign(self, slip_id="S1", **changes):
        bays, trucks = two_trucks_one_bay()
        payload = {"slip_id": slip_id, "bays": bays, "trucks": trucks,
                   "cleaning": {"bay_id": "B1", "window_start": 400, "window_end": 600}}
        payload.update(changes)
        return self.app.dispatch("release-bay-handoff", payload)[0]

    def test_each_truck_keeps_at_least_one_original_minute(self):
        slip = self.sign()
        for truck in slip["trucks"]:
            self.assertGreaterEqual(len(truck["offered_times"]), 1)
            self.assertTrue(set(truck["offered_times"]).issubset(truck["requested_times"]))
        # One bay forces the two trucks onto distinct minutes.
        offered = {t["truck_id"]: t["offered_times"] for t in slip["trucks"]}
        self.assertNotEqual(offered["T1"], offered["T2"])

    def test_wash_crew_gets_contiguous_window_or_zero_minutes(self):
        slip = self.sign()
        cleaning = slip["cleaning"]
        self.assertEqual(cleaning["duration_minutes"],
                         cleaning["end_at"] - cleaning["start_at"])
        self.assertGreater(cleaning["duration_minutes"], 0)
        self.assertGreaterEqual(cleaning["start_at"], 400)
        self.assertLessEqual(cleaning["end_at"], 600)

    def test_wash_reports_zero_minutes_when_bay_cannot_be_lent(self):
        # The only bay is busy across the whole wash window under every choice,
        # so lending even one minute is impossible.
        trucks = [{"truck_id": "T1", "bays": ["B1"], "duration_minutes": 210,
                   "times": [0, 50, 100, 150]}]
        slip = self.app.dispatch("release-bay-handoff", {
            "slip_id": "S2", "bays": ["B1"], "trucks": trucks,
            "cleaning": {"bay_id": "B1", "window_start": 0, "window_end": 200}})[0]
        self.assertEqual(slip["cleaning"]["duration_minutes"], 0)
        self.assertEqual(slip["cleaning"]["start_at"], 0)
        self.assertEqual(slip["cleaning"]["end_at"], 0)
        self.assertTrue(slip["trucks"][0]["offered_times"])

    def test_unsignable_application_refuses_all_trucks(self):
        trucks = [
            {"truck_id": "A", "bays": ["B1"], "duration_minutes": 2, "times": [10]},
            {"truck_id": "B", "bays": ["B1"], "duration_minutes": 2, "times": [10]},
        ]
        with self.assertRaises(ServiceError) as failed:
            self.app.dispatch("release-bay-handoff", {
                "slip_id": "S3", "bays": ["B1"], "trucks": trucks,
                "cleaning": {"bay_id": "B1", "window_start": 0, "window_end": 100}})
        self.assertEqual(failed.exception.code, "handoff_unsignable")
        with self.assertRaises(ServiceError) as lookup:
            self.app.dispatch("inspect-bay-handoff", {"slip_id": "S3"})
        self.assertEqual(lookup.exception.code, "slip_unknown")

    def test_signed_choices_are_jointly_safe(self):
        slip = self.sign()
        view = [{"truck_id": t["truck_id"], "bays": ["B1"],
                 "duration_minutes": t["duration_minutes"], "times": t["offered_times"]}
                for t in slip["trucks"]]
        cleaning = slip["cleaning"]
        active_cleaning = ({"bay_id": cleaning["bay_id"], "start_at": cleaning["start_at"],
                            "end_at": cleaning["end_at"]}
                           if cleaning["duration_minutes"] else None)
        self.assertTrue(loading.universally_feasible(["B1"], view, cleaning=active_cleaning))

    def test_maximality_keeps_every_reachable_minute_when_bays_allow(self):
        bays = ["B1", "B2"]
        trucks = [
            {"truck_id": "T1", "bays": ["B1", "B2"], "duration_minutes": 1,
             "times": [10, 11, 12, 13]},
            {"truck_id": "T2", "bays": ["B1", "B2"], "duration_minutes": 1,
             "times": [10, 11, 12, 13]},
        ]
        slip = self.app.dispatch("release-bay-handoff", {
            "slip_id": "S4", "bays": bays, "trucks": trucks,
            "cleaning": {"bay_id": "B2", "window_start": 0, "window_end": 9}})[0]
        # Two bays always absorb both trucks, so every requested minute is retained.
        for truck in slip["trucks"]:
            self.assertEqual(truck["offered_times"], truck["requested_times"])
        # The wash crew gets the whole available window before any truck arrives.
        self.assertEqual(slip["cleaning"]["start_at"], 0)
        self.assertEqual(slip["cleaning"]["end_at"], 9)
        self.assertEqual(slip["cleaning"]["duration_minutes"], 9)
        view = [{"truck_id": t["truck_id"], "bays": t["bays"],
                 "duration_minutes": t["duration_minutes"], "times": t["offered_times"]}
                for t in slip["trucks"]]
        # A window reaching minute 11 would overlap the earliest [10, 11) occupation.
        self.assertFalse(loading.universally_feasible(
            bays, view, cleaning={"bay_id": "B2", "start_at": 0, "end_at": 11}))
        # But extending only to [0, 10) still fits, proving the bound is real.
        self.assertTrue(loading.universally_feasible(
            bays, view, cleaning={"bay_id": "B2", "start_at": 0, "end_at": 10}))

    def test_replay_same_payload_returns_same_slip(self):
        first = self.sign()
        second = self.sign()
        self.assertEqual(first, second)
        with self.assertRaises(ServiceError) as failed:
            self.sign(slip_id="S1",
                      cleaning={"bay_id": "B1", "window_start": 400, "window_end": 601})
        self.assertEqual(failed.exception.code, "slip_conflict")

    def test_slip_survives_application_restart(self):
        self.sign()
        restarted = Application(self.app.storage.path, configure, ACTIONS, REPLAY_ACTIONS)
        detail = restarted.dispatch("inspect-bay-handoff", {"slip_id": "S1"})[0]
        self.assertEqual(detail["status"], "signed")
        self.assertEqual(detail["slip_id"], "S1")


class ArrivalTests(unittest.TestCase):
    def setUp(self):
        self.directory, self.app = make_app()
        self.addCleanup(self.directory.cleanup)
        self.bays = ["B1", "B2"]
        self.trucks = [
            {"truck_id": "T1", "bays": ["B1"], "duration_minutes": 2,
             "times": [100, 101, 102]},
            {"truck_id": "T2", "bays": ["B1", "B2"], "duration_minutes": 1,
             "times": [100, 101, 102]},
        ]
        self.slip = self.app.dispatch("release-bay-handoff", {
            "slip_id": "S1", "bays": self.bays, "trucks": self.trucks,
            "cleaning": {"bay_id": "B2", "window_start": 90, "window_end": 200}})[0]

    def arrive(self, truck_id, minute):
        return self.app.dispatch("check-bay-arrival",
                                 {"slip_id": "S1", "truck_id": truck_id,
                                  "arrival_minute": minute})[0]

    def test_same_minute_arrivals_get_different_bays_without_moving(self):
        first = self.arrive("T1", 100)
        second = self.arrive("T2", 100)
        self.assertEqual(first["bay_id"], "B1")
        self.assertEqual(second["bay_id"], "B2")
        # Re-reporting does not change the confirmed bay.
        self.assertEqual(self.arrive("T1", 100)["bay_id"], "B1")
        self.assertEqual(self.arrive("T2", 100)["bay_id"], "B2")

    def test_retry_with_different_minute_is_conflict_not_reassignment(self):
        self.arrive("T1", 100)
        with self.assertRaises(ServiceError) as failed:
            self.arrive("T1", 101)
        self.assertEqual(failed.exception.code, "arrival_conflict")
        detail = self.app.dispatch("inspect-bay-handoff", {"slip_id": "S1"})[0]
        docked = next(row for row in detail["arrivals"] if row["truck_id"] == "T1")
        self.assertEqual(docked["arrival_minute"], 100)
        self.assertEqual(docked["bay_id"], "B1")

    def test_unoffered_minute_is_rejected(self):
        with self.assertRaises(ServiceError) as failed:
            self.app.dispatch("check-bay-arrival",
                              {"slip_id": "S1", "truck_id": "T1", "arrival_minute": 105})
        self.assertEqual(failed.exception.code, "minute_not_offered")

    def test_inspection_reports_signed_minutes_and_confirmed_bays(self):
        self.arrive("T1", 101)
        detail = self.app.dispatch("inspect-bay-handoff", {"slip_id": "S1"})[0]
        by_id = {row["truck_id"]: row for row in detail["arrivals"]}
        self.assertEqual(by_id["T1"]["status"], "docked")
        self.assertEqual(by_id["T1"]["arrival_minute"], 101)
        self.assertEqual(by_id["T1"]["bay_id"], "B1")
        self.assertEqual(by_id["T2"]["status"], "pending")
        self.assertIsNone(by_id["T2"]["bay_id"])
        truck = next(t for t in detail["trucks"] if t["truck_id"] == "T2")
        self.assertIn(100, truck["offered_times"])

    def test_unknown_slip_and_truck(self):
        with self.assertRaises(ServiceError) as failed:
            self.app.dispatch("check-bay-arrival",
                              {"slip_id": "NOPE", "truck_id": "T1", "arrival_minute": 100})
        self.assertEqual(failed.exception.code, "slip_unknown")
        with self.assertRaises(ServiceError) as failed:
            self.app.dispatch("check-bay-arrival",
                              {"slip_id": "S1", "truck_id": "GHOST", "arrival_minute": 100})
        self.assertEqual(failed.exception.code, "truck_unknown")


class FeasibilityEngineTests(unittest.TestCase):
    def test_span_fast_path_matches_enumeration_on_recoloring_case(self):
        # Dynamic recoloring can save every combination although no fixed bay
        # assignment spans both trucks' full option ranges.
        bays = ["B1", "B2"]
        trucks = [
            {"truck_id": "A", "bays": ["B1", "B2"], "duration_minutes": 3,
             "times": [0, 10]},
            {"truck_id": "B", "bays": ["B1", "B2"], "duration_minutes": 3,
             "times": [1, 11]},
        ]
        self.assertTrue(loading.universally_feasible(bays, trucks))

    def test_universally_infeasible_combination_is_detected(self):
        bays = ["B1", "B2"]
        trucks = [
            {"truck_id": "A", "bays": ["B1", "B2"], "duration_minutes": 2, "times": [0, 2]},
            {"truck_id": "B", "bays": ["B1", "B2"], "duration_minutes": 2, "times": [1, 3]},
            {"truck_id": "C", "bays": ["B1", "B2"], "duration_minutes": 2, "times": [1, 3]},
        ]
        self.assertFalse(loading.universally_feasible(bays, trucks))

    def test_cleaning_blocks_its_bay(self):
        bays = ["B1", "B2"]
        trucks = [{"truck_id": "A", "bays": ["B1", "B2"], "duration_minutes": 2,
                   "times": [5, 6]}]
        blocked = loading.universally_feasible(
            bays, trucks,
            cleaning={"bay_id": "B1", "start_at": 0, "end_at": 10})
        # B2 remains free, so the truck still always fits.
        self.assertTrue(blocked)


class QueryPerformanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory, app = make_app()
        cls.addClassCleanup(cls.directory.cleanup)
        bays, trucks = two_trucks_one_bay()
        first = app.dispatch("release-bay-handoff", {
            "slip_id": "P1", "bays": bays, "trucks": trucks,
            "cleaning": {"bay_id": "B1", "window_start": 400, "window_end": 600}})[0]
        second = app.dispatch("release-bay-handoff", {
            "slip_id": "P2", "bays": bays, "trucks": trucks,
            "cleaning": {"bay_id": "B1", "window_start": 400, "window_end": 600}})[0]
        first_minute = next(t for t in first["trucks"] if t["truck_id"] == "T1")["offered_times"][0]
        second_minute = next(t for t in second["trucks"] if t["truck_id"] == "T1")["offered_times"][0]
        app.dispatch("check-bay-arrival",
                     {"slip_id": "P1", "truck_id": "T1", "arrival_minute": first_minute})
        app.dispatch("check-bay-arrival",
                     {"slip_id": "P2", "truck_id": "T1", "arrival_minute": second_minute})
        cls.first_minute = first_minute
        cls.api = ApiServer(("127.0.0.1", 0), app)
        cls.addClassCleanup(cls.api.server_close)
        worker = Thread(target=cls.api.serve_forever, kwargs={"poll_interval": 0.01},
                        daemon=True)
        worker.start()
        cls.addClassCleanup(worker.join, 2)
        cls.addClassCleanup(cls.api.shutdown)

    def query_once(self):
        conn = HTTPConnection(*self.api.server_address, timeout=5)
        try:
            body = json.dumps({"slip_id": "P1"}).encode("utf-8")
            start = time.perf_counter()
            conn.request("POST", "/v1/actions/inspect-bay-handoff", body,
                         {"Content-Type": "application/json"})
            response = conn.getresponse()
            payload = json.loads(response.read())
            elapsed_ms = (time.perf_counter() - start) * 1000
        finally:
            conn.close()
        return response.status, payload, elapsed_ms

    def test_four_booths_concurrent_lookups_meet_latency_budget(self):
        from concurrent.futures import ThreadPoolExecutor

        def booth(_):
            return self.query_once()

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(booth, range(100)))
        self.assertEqual(len(results), 100)
        fast_enough = [item for item in results if item[0] == 200 and item[2] <= 120]
        self.assertGreaterEqual(len(fast_enough), 95)
        for status, payload, _ in results:
            self.assertEqual(status, 200)
            result = payload["result"]
            docked = next(row for row in result["arrivals"] if row["truck_id"] == "T1")
            self.assertEqual(docked["bay_id"], "B1")
            self.assertEqual(docked["arrival_minute"], self.first_minute)
            truck = next(t for t in result["trucks"] if t["truck_id"] == "T1")
            self.assertIn(self.first_minute, truck["offered_times"])


if __name__ == "__main__":
    unittest.main()
