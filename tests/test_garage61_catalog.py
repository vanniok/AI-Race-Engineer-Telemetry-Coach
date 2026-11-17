# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Content identities, stale metadata, and public catalog caching without network."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock

from app_controller import SessionController
from game_profiles import PROJECT_DIR
from garage61_catalog import Garage61Catalog, match_catalog, read_iracing_content_ids


CATALOG = {
    "cars": [{"id": 121, "platform": "iracing", "platform_id": "143", "name": "Porsche Cup 992.1"},
             {"id": 194, "platform": "iracing", "platform_id": "208", "name": "Porsche 911 Cup (992.2)"}],
    "tracks": [{"id": 36, "platform": "iracing", "platform_id": "145", "name": "Brands Hatch", "variant": "Grand Prix"},
               {"id": 153, "platform": "iracing", "platform_id": "146", "name": "Brands Hatch", "variant": "Indy"}]}
IDENTITY = {"game_id": "iracing", "session_id": "fixture", "car_model": "porsche9922cup",
            "track_name": "brandshatch indy / Indy", "iracing_car_id": 208, "iracing_track_id": 146}


class SDK(dict):
    session_info_update = 1


class CatalogTests(unittest.TestCase):
    def gateway(self):
        gateway = Mock()
        gateway.find_cars.return_value = deepcopy(CATALOG["cars"])
        gateway.find_tracks.return_value = deepcopy(CATALOG["tracks"])
        return gateway

    def test_exact_native_ids_select_correct_vehicle_generation_and_layout(self):
        result = match_catalog(CATALOG, IDENTITY)
        self.assertEqual((result["car_id"], result["track_id"]), (194, 153))
        self.assertIn("992.2", result["car_label"])
        self.assertIn("Indy", result["track_label"])
        other = match_catalog(CATALOG, {**IDENTITY, "iracing_car_id": "143", "iracing_track_id": 145})
        self.assertEqual((other["car_id"], other["track_id"]), (121, 36))

    def test_verified_legacy_alias_looks_up_native_id_instead_of_hardcoding_garage_id(self):
        catalog = deepcopy(CATALOG)
        catalog["cars"][1]["id"] = 900
        catalog["tracks"][1]["id"] = 901
        result = match_catalog(catalog, {"car_model": IDENTITY["car_model"], "track_name": IDENTITY["track_name"]})
        self.assertEqual((result["car_id"], result["track_id"]), (900, 901))
        unknown = match_catalog(CATALOG, {"car_model": "Porsche Cup 992", "track_name": "Brands Hatch"})
        self.assertIsNone(unknown["car_id"])
        self.assertIsNone(unknown["track_id"])

    def test_ambiguous_platform_id_and_invalid_ids_are_not_guessed(self):
        catalog = deepcopy(CATALOG)
        catalog["tracks"].append({**catalog["tracks"][1], "id": 999})
        self.assertIsNone(match_catalog(catalog, IDENTITY)["track_id"])
        for invalid in (True, False, 0, -1, 208.0, "208.5", "208x"):
            selected = match_catalog(CATALOG, {"iracing_car_id": invalid})
            self.assertIsNone(selected["car_id"])

    def metadata(self):
        return SDK(WeekendInfo={"TrackID": 146, "TrackName": "brandshatch indy", "TrackConfigName": "Indy"},
                   DriverInfo={"DriverCarIdx": 7, "Drivers": [
                       {"CarIdx": 0, "CarID": 143, "CarPath": "other"},
                       {"CarIdx": 7, "CarID": 208, "CarPath": "porsche9922cup"}]})

    def test_session_metadata_uses_player_not_first_driver_and_verifies_local_layout(self):
        sdk = self.metadata()
        sample = SimpleNamespace(**IDENTITY)
        result = read_iracing_content_ids(SimpleNamespace(ir=sdk), sample)
        self.assertEqual(result, {"iracing_car_id": 208, "iracing_track_id": 146})
        sdk["WeekendInfo"]["TrackConfigName"] = "Grand Prix"
        self.assertIsNone(read_iracing_content_ids(SimpleNamespace(ir=sdk), sample)["iracing_track_id"])
        sdk["DriverInfo"]["Drivers"][1]["CarPath"] = "another_generation"
        self.assertIsNone(read_iracing_content_ids(SimpleNamespace(ir=sdk), sample)["iracing_car_id"])

    def test_ac_missing_or_changing_metadata_cannot_leak_native_ids(self):
        sample = SimpleNamespace(**{**IDENTITY, "game_id": "ac"})
        self.assertEqual(read_iracing_content_ids(SimpleNamespace(ir=self.metadata()), sample),
                         {"iracing_car_id": None, "iracing_track_id": None})
        sample.game_id = "iracing"
        self.assertIsNone(read_iracing_content_ids(object(), sample)["iracing_car_id"])
        class ChangingSDK(SDK):
            def __getitem__(self, key):
                self.session_info_update += 1
                return super().__getitem__(key)
        changing = ChangingSDK(self.metadata())
        self.assertIsNone(read_iracing_content_ids(SimpleNamespace(ir=changing), sample)["iracing_track_id"])

    def test_cached_catalog_reopens_offline_and_omits_unused_private_fields(self):
        with tempfile.TemporaryDirectory(dir=PROJECT_DIR / "work") as temporary:
            path = Path(temporary) / "catalog.json"
            gateway = self.gateway()
            gateway.find_cars.return_value[0]["unused_account_field"] = "must-not-be-cached"
            first = Garage61Catalog(gateway, cache_path=path).get()
            self.assertEqual(first["catalog_source"], "api")
            self.assertNotIn("must-not-be-cached", path.read_text(encoding="utf-8"))
            offline = Mock()
            offline.find_cars.side_effect = RuntimeError("network unavailable")
            cached = Garage61Catalog(offline, cache_path=path, ttl=0).get()
            self.assertEqual(cached["catalog_source"], "cache")
            self.assertEqual(match_catalog(cached, IDENTITY)["track_id"], 153)
            first["cars"].clear()
            self.assertEqual(len(cached["cars"]), 2)

    def test_empty_catalog_is_an_error_not_empty_success_and_failed_reads_can_retry(self):
        gateway = self.gateway()
        gateway.find_cars.return_value = []
        service = Garage61Catalog(gateway)
        with self.assertRaisesRegex(ValueError, "未返回"):
            service.get()
        gateway.find_cars.return_value = deepcopy(CATALOG["cars"])
        self.assertEqual(len(service.get()["cars"]), 2)

    def test_controller_matches_latest_context_after_catalog_returns_and_clears_disconnected_ids(self):
        gateway = self.gateway()
        controller = SessionController(garage61=gateway, process_probe=lambda _: False)
        controller.select_game("iracing")
        self.addCleanup(controller.close)
        controller._event({"kind": "telemetry", "connected": True, **IDENTITY})
        def tracks():
            controller._event({"kind": "telemetry", **IDENTITY, "iracing_car_id": 143, "iracing_track_id": 145})
            return deepcopy(CATALOG["tracks"])
        gateway.find_tracks.side_effect = tracks
        result = controller.garage61_catalog()
        self.assertEqual((result["selection"]["car_id"], result["selection"]["track_id"]), (121, 36))
        self.assertEqual(result["identity"]["iracing_track_id"], 145)
        controller._event({"game_id": "iracing", "kind": "status", "phase": "waiting_game", "connected": False})
        self.assertIsNone(controller.snapshot()["iracing_car_id"])
        self.assertIsNone(controller.snapshot()["iracing_track_id"])


if __name__ == "__main__":
    unittest.main()
