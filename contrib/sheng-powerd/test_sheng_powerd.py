#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Host unit tests for the sheng-powerd policy/config prototype. No sysctl writes."""
import copy
import json
import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import sheng_powerd as sp


def diag_text(skin=30000, battery_mc=29000, pct=68, policy=0, timed_out=False, fcc=0):
    flags = ((policy & 3) << 28) | ((1 << 6) if timed_out else 0) | 1
    return (
        f"battery: st=2 pct={pct} mv=4190 ma=-550 temp={battery_mc // 10} fl=3 cyc=10 ans=0 to=0 ntf=0 usb=0 full=9364000 design=9364000 cycles=10 drop=0 refuse=0\n"
        f"charger-thermal: fl={flags:x} v={skin} q=30000 c=31000 w=32000 chg=33000 usb=29000 lvl=0 fcc={fcc}/{fcc} sets=1/1 res=0/0 fault=0 ticks=100\n"
    )


class FakeBackend:
    def __init__(self, fail_on=None):
        self.writes = []
        self.fail_on = fail_on

    def write(self, knob, value):
        if self.fail_on == knob:
            raise sp.BackendError("injected write failure")
        self.writes.append((knob, value))


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.raw = json.loads((HERE / "config.example.json").read_text(encoding="utf-8"))

    def test_example_is_valid_and_stock_is_default(self):
        cfg = sp.parse_config(self.raw)
        self.assertEqual(cfg.schema, "sheng-power-config/v1")
        self.assertEqual(cfg.poll_ms, 2000)
        self.assertEqual(cfg.active_profile, "stock")
        self.assertEqual(cfg.profiles["stock"].mode, "kernel")
        manual = cfg.profiles["custom-cool"]
        self.assertEqual(manual.mode, "manual")
        self.assertEqual(manual.max_fcc_ma, 20000)
        self.assertEqual(manual.compute_budget_pct, 80)
        self.assertEqual(len(manual.skin_limit), 7)
        self.assertEqual(manual.skin_limit[-1].limit_ma, 1000)

    def test_rejects_bad_schema_and_unknown_fields(self):
        raw = copy.deepcopy(self.raw)
        raw["schema"] = "wrong"
        with self.assertRaises(sp.ConfigError):
            sp.parse_config(raw)
        raw = copy.deepcopy(self.raw)
        raw["profiles"]["stock"]["typo"] = 1
        with self.assertRaises(sp.ConfigError):
            sp.parse_config(raw)

    def test_rejects_dangerous_ranges_and_non_monotonic_curves(self):
        raw = copy.deepcopy(self.raw)
        raw["profiles"]["custom-cool"]["max_fcc_ma"] = 30000
        with self.assertRaises(sp.ConfigError):
            sp.parse_config(raw)
        raw = copy.deepcopy(self.raw)
        raw["profiles"]["custom-cool"]["skin_limit"][1]["limit_ma"] = 21000
        with self.assertRaises(sp.ConfigError):
            sp.parse_config(raw)
        raw = copy.deepcopy(self.raw)
        raw["profiles"]["custom-cool"]["skin_limit"][1]["up_to_mc"] = 32000
        with self.assertRaises(sp.ConfigError):
            sp.parse_config(raw)
        raw = copy.deepcopy(self.raw)
        raw["profiles"]["custom-cool"]["skin_limit"][0]["limit_ma"] = 999
        with self.assertRaises(sp.ConfigError):
            sp.parse_config(raw)

    def test_requires_curve_for_manual_and_known_active(self):
        raw = copy.deepcopy(self.raw)
        del raw["profiles"]["custom-cool"]["skin_limit"]
        del raw["profiles"]["custom-cool"]["battery_limit"]
        with self.assertRaises(sp.ConfigError):
            sp.parse_config(raw)
        raw = copy.deepcopy(self.raw)
        raw["active_profile"] = "missing"
        with self.assertRaises(sp.ConfigError):
            sp.parse_config(raw)
        raw = copy.deepcopy(self.raw)
        raw["poll_ms"] = 10000
        with self.assertRaises(sp.ConfigError):
            sp.parse_config(raw)
        for invalid in (49, 101, True):
            raw = copy.deepcopy(self.raw)
            raw["profiles"]["custom-cool"]["compute_budget_pct"] = invalid
            with self.assertRaises(sp.ConfigError):
                sp.parse_config(raw)

    def test_rejects_bad_kernel_profile(self):
        raw = copy.deepcopy(self.raw)
        raw["profiles"]["stock"]["thermal_policy"] = "manual"
        with self.assertRaises(sp.ConfigError):
            sp.parse_config(raw)
        raw = copy.deepcopy(self.raw)
        raw["profiles"]["stock"]["charge_speed_ma"] = 500
        with self.assertRaises(sp.ConfigError):
            sp.parse_config(raw)


class TelemetryTests(unittest.TestCase):
    def test_parse_diag(self):
        t = sp.parse_diag(diag_text(skin=33725, battery_mc=28600, pct=58, policy=3,
                                    timed_out=True, fcc=15000))
        self.assertEqual(t.skin_temp_mc, 33725)
        self.assertEqual(t.battery_temp_mc, 28600)
        self.assertEqual(t.soc_pct, 58)
        self.assertEqual(t.policy_mode, 3)
        self.assertTrue(t.manual_timed_out)
        self.assertEqual(t.applied_fcc_ma, 15000)

    def test_parse_missing_or_malformed_is_unknown(self):
        t = sp.parse_diag("battery: pct=oops\ncharger-thermal: v=-999999 fl=zz\n")
        self.assertIsNone(t.battery_temp_mc)
        self.assertEqual(t.skin_temp_mc, -999999)
        self.assertIsNone(t.policy_mode)
        self.assertIsNone(t.applied_fcc_ma)


class CurveTests(unittest.TestCase):
    TIERS = (sp.Tier(33000, 20000), sp.Tier(35000, 15000), sp.Tier(38000, 10000))

    def test_hotter_tier_applies_at_threshold(self):
        self.assertEqual(sp.choose_tier(self.TIERS, 33000, None, 500), (20000, 0))
        self.assertEqual(sp.choose_tier(self.TIERS, 33001, None, 500), (15000, 1))
        self.assertEqual(sp.choose_tier(self.TIERS, 37999, 1, 500), (10000, 2))
        self.assertEqual(sp.choose_tier(self.TIERS, 38001, 2, 500), (None, None))

    def test_cooling_requires_hysteresis_margin(self):
        self.assertEqual(sp.choose_tier(self.TIERS, 34000, 1, 500), (15000, 1))
        self.assertEqual(sp.choose_tier(self.TIERS, 32501, 1, 500), (15000, 1))
        self.assertEqual(sp.choose_tier(self.TIERS, 32500, 1, 500), (20000, 0))
        self.assertEqual(sp.choose_tier(self.TIERS, None, None, 500), (None, None))


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.cfg = sp.load_config(HERE / "config.example.json")

    def test_kernel_stock_exits_manual_before_releasing_fcc(self):
        backend = FakeBackend()
        events = []
        ctl = sp.PowerController(backend, logger=events.append)
        ctl.manual = True
        t = sp.parse_diag(diag_text(policy=3, fcc=15000))
        ctl.apply(self.cfg.profiles["stock"], t)
        self.assertEqual(backend.writes[0], ("compute_budget", 100))
        self.assertEqual(backend.writes[1], ("thermal_policy", 0))
        self.assertEqual(backend.writes[-1], ("thermal_policy", 0))
        self.assertIn(("charge_speed", 0), backend.writes)
        self.assertIn(("input_limit", 0), backend.writes)
        self.assertFalse(ctl.manual)
        self.assertIn('"state": "kernel"', events[-1])

    def test_manual_writes_heartbeat_and_tracks_hysteresis(self):
        backend = FakeBackend()
        ctl = sp.PowerController(backend, logger=lambda _: None)
        profile = self.cfg.profiles["custom-cool"]
        ctl.apply(profile, sp.parse_diag(diag_text(skin=30000, battery_mc=30000)))
        self.assertEqual(backend.writes[:5], [("compute_budget", 80), ("charge_speed", 20000),
                                               ("input_limit", 0), ("heartbeat", 1), ("thermal_policy", 3)])
        self.assertTrue(ctl.manual)
        ctl.apply(profile, sp.parse_diag(diag_text(skin=35000, battery_mc=30000, policy=3)))
        self.assertEqual(backend.writes[-4], ("charge_speed", 15000))
        self.assertEqual(backend.writes[-2], ("heartbeat", 2))
        self.assertEqual(ctl.tier_state["skin"], 1)
        # Cooling slightly does not immediately restore 20 A.
        ctl.apply(profile, sp.parse_diag(diag_text(skin=33000, battery_mc=30000, policy=3)))
        self.assertEqual(backend.writes[-4], ("charge_speed", 15000))
        # Crossing 35000-500 restores the cooler tier.
        ctl.apply(profile, sp.parse_diag(diag_text(skin=32500, battery_mc=30000, policy=3)))
        self.assertEqual(backend.writes[-4], ("charge_speed", 20000))

    def test_manual_effective_current_is_minimum_of_all_caps(self):
        backend = FakeBackend()
        ctl = sp.PowerController(backend, logger=lambda _: None)
        profile = self.cfg.profiles["custom-cool"]
        ctl.apply(profile, sp.parse_diag(diag_text(skin=42000, battery_mc=44000)))
        # skin 4 A, battery 5 A, configured max 20 A -> 4 A
        self.assertEqual(backend.writes[0], ("compute_budget", 80))
        self.assertEqual(backend.writes[1], ("charge_speed", 4000))
        self.assertEqual(ctl.tier_state, {"skin": 4, "battery": 3})

    def test_invalid_sensor_falls_back_to_stock_and_releases_manual(self):
        backend = FakeBackend()
        events = []
        ctl = sp.PowerController(backend, logger=events.append)
        profile = self.cfg.profiles["custom-cool"]
        ctl.manual = True
        ctl.apply(profile, sp.parse_diag(diag_text(skin=-999999, policy=3)))
        self.assertEqual(backend.writes, [("compute_budget", 80), ("thermal_policy", 0),
                                           ("charge_speed", 0), ("input_limit", 0),
                                           ("compute_budget", 100)])
        self.assertFalse(ctl.manual)
        self.assertIn('"reason": "skin_sensor_or_curve_unavailable"', events[-1])

    def test_thermal_lease_timeout_from_kernel_reports_fallback(self):
        backend = FakeBackend()
        events = []
        ctl = sp.PowerController(backend, logger=events.append)
        t = sp.parse_diag(diag_text(skin=30000, policy=0, timed_out=True, fcc=20000))
        self.assertTrue(t.manual_timed_out)
        self.assertEqual(t.policy_mode, 0)
        # Policy can be re-armed by the next valid manual cycle.
        ctl.apply(self.cfg.profiles["custom-cool"], t)
        self.assertTrue(ctl.manual)
        self.assertEqual(backend.writes[-1], ("thermal_policy", 3))

    def test_backend_failure_surfaces_for_supervisor(self):
        backend = FakeBackend(fail_on="heartbeat")
        ctl = sp.PowerController(backend, logger=lambda _: None)
        with self.assertRaises(sp.BackendError):
            ctl.apply(self.cfg.profiles["custom-cool"], sp.parse_diag(diag_text()))

    def test_compute_budget_is_reset_when_returning_to_stock(self):
        backend = FakeBackend()
        ctl = sp.PowerController(backend, logger=lambda _: None)
        ctl.apply(self.cfg.profiles["custom-cool"], sp.parse_diag(diag_text()))
        self.assertEqual(ctl.compute_budget_pct, 80)
        backend.writes.clear()
        ctl.apply(self.cfg.profiles["stock"], sp.parse_diag(diag_text(policy=3)))
        self.assertEqual(backend.writes[0], ("compute_budget", 100))
        self.assertEqual(backend.writes[1], ("thermal_policy", 0))
        self.assertEqual(ctl.compute_budget_pct, 100)


if __name__ == "__main__":
    unittest.main(verbosity=2)
