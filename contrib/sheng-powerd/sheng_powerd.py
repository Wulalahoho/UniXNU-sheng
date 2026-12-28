#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""User-space policy prototype for the sheng macOS charging hooks.

The kernel owns actuation and hard safety limits. This process owns policy:
it reads a JSON profile, samples kern.unixnu_charger_diag, selects a bounded
FCC/input setpoint, and writes the existing root-only sysctls. Manual mode uses
a heartbeat lease so a stopped controller falls back to the stock closed loop.

Default invocation is dry-run. Pass --apply as root to change kernel state.
Only Python's standard library is used; it is intended for macOS 27.3 on sheng
and is also importable by host unit tests.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import pathlib
import signal
import subprocess
import sys
import time
from typing import Callable, Dict, List, Mapping, Optional, Tuple

SCHEMA = "sheng-power-config/v1"
THERMAL_POLICY = {"stock": 0, "relax": 1, "perf": 2, "manual": 3}
SYSCTL_KNOBS = {
    "thermal_policy": "kern.unixnu_thermal_policy",
    "charge_speed": "kern.unixnu_charge_speed",
    "input_limit": "kern.unixnu_input_limit",
    "heartbeat": "kern.unixnu_charge_heartbeat",
    "compute_budget": "kern.unixnu_compute_budget_pct",
    "diag": "kern.unixnu_charger_diag",
}
FCC_MIN_MA = 1000
FCC_MAX_MA = 22000
INPUT_MIN_MA = 500
INPUT_MAX_MA = 5000
MAX_HEARTBEAT = 0x7FFFFFFF


class ConfigError(ValueError):
    """The JSON file or one of its profiles is invalid."""


class BackendError(RuntimeError):
    """A sysctl read/write failed."""


@dataclasses.dataclass(frozen=True)
class Tier:
    up_to_mc: int
    limit_ma: int


@dataclasses.dataclass(frozen=True)
class Profile:
    name: str
    mode: str  # "kernel" or "manual"
    thermal_policy: int = 0
    charge_speed_ma: int = 0
    input_limit_ma: int = 0
    max_fcc_ma: int = FCC_MAX_MA
    hysteresis_mc: int = 500
    skin_limit: Tuple[Tier, ...] = ()
    battery_limit: Tuple[Tier, ...] = ()
    compute_budget_pct: Optional[int] = None


@dataclasses.dataclass(frozen=True)
class Config:
    schema: str
    poll_ms: int
    active_profile: str
    profiles: Mapping[str, Profile]


@dataclasses.dataclass(frozen=True)
class Telemetry:
    skin_temp_mc: Optional[int]
    battery_temp_mc: Optional[int]
    soc_pct: Optional[int]
    policy_mode: Optional[int]
    manual_timed_out: bool
    applied_fcc_ma: Optional[int]


def _only_keys(obj: Mapping[str, object], allowed: set, where: str) -> None:
    extra = sorted(set(obj) - allowed)
    if extra:
        raise ConfigError(f"{where}: unknown field(s): {', '.join(extra)}")


def _integer(obj: Mapping[str, object], key: str, lo: int, hi: int, where: str) -> int:
    if key not in obj:
        raise ConfigError(f"{where}: missing {key}")
    value = obj[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{where}.{key}: integer required")
    if value < lo or value > hi:
        raise ConfigError(f"{where}.{key}: {value} outside {lo}..{hi}")
    return value


def _optional_integer(obj: Mapping[str, object], key: str, default: int,
                      lo: int, hi: int, where: str) -> int:
    if key not in obj:
        return default
    return _integer(obj, key, lo, hi, where)


def _parse_tiers(obj: Mapping[str, object], key: str, where: str) -> Tuple[Tier, ...]:
    if key not in obj:
        return ()
    raw = obj[key]
    if not isinstance(raw, list) or not raw:
        raise ConfigError(f"{where}.{key}: non-empty list required")
    tiers: List[Tier] = []
    for index, item in enumerate(raw):
        here = f"{where}.{key}[{index}]"
        if not isinstance(item, dict):
            raise ConfigError(f"{here}: object required")
        _only_keys(item, {"up_to_mc", "limit_ma"}, here)
        up_to = _integer(item, "up_to_mc", -40000, 150000, here)
        limit = _integer(item, "limit_ma", FCC_MIN_MA, FCC_MAX_MA, here)
        if tiers:
            if up_to <= tiers[-1].up_to_mc:
                raise ConfigError(f"{here}: up_to_mc must be strictly increasing")
            if limit > tiers[-1].limit_ma:
                raise ConfigError(f"{here}: limit_ma must not increase with temperature")
        tiers.append(Tier(up_to, limit))
    return tuple(tiers)


def parse_config(raw: object) -> Config:
    if not isinstance(raw, dict):
        raise ConfigError("top level: object required")
    _only_keys(raw, {"schema", "poll_ms", "active_profile", "profiles"}, "top level")
    if raw.get("schema") != SCHEMA:
        raise ConfigError(f"schema must be {SCHEMA!r}")
    poll_ms = _integer(raw, "poll_ms", 500, 4000, "top level")
    active = raw.get("active_profile")
    if not isinstance(active, str) or not active:
        raise ConfigError("active_profile: non-empty string required")
    raw_profiles = raw.get("profiles")
    if not isinstance(raw_profiles, dict) or not raw_profiles:
        raise ConfigError("profiles: non-empty object required")
    profiles: Dict[str, Profile] = {}
    for name, item in raw_profiles.items():
        where = f"profiles.{name}"
        if not isinstance(name, str) or not name or not isinstance(item, dict):
            raise ConfigError(f"{where}: named object required")
        mode = item.get("mode")
        compute_budget = item.get("compute_budget_pct")
        if compute_budget is not None:
            if isinstance(compute_budget, bool) or not isinstance(compute_budget, int):
                raise ConfigError(f"{where}.compute_budget_pct: integer required")
            if compute_budget < 50 or compute_budget > 100:
                raise ConfigError(f"{where}.compute_budget_pct: 50..100 required")
        if mode == "kernel":
            _only_keys(item, {"mode", "thermal_policy", "charge_speed_ma", "input_limit_ma",
                              "compute_budget_pct"}, where)
            policy_name = item.get("thermal_policy")
            if policy_name not in ("stock", "relax", "perf"):
                raise ConfigError(f"{where}.thermal_policy: stock, relax or perf required")
            speed = _optional_integer(item, "charge_speed_ma", 0, 0, FCC_MAX_MA, where)
            if speed and speed < FCC_MIN_MA:
                raise ConfigError(f"{where}.charge_speed_ma: 0 or {FCC_MIN_MA}..{FCC_MAX_MA}")
            input_limit = _optional_integer(item, "input_limit_ma", 0, 0, INPUT_MAX_MA, where)
            if input_limit and input_limit < INPUT_MIN_MA:
                raise ConfigError(f"{where}.input_limit_ma: 0 or {INPUT_MIN_MA}..{INPUT_MAX_MA}")
            profiles[name] = Profile(name, "kernel", THERMAL_POLICY[policy_name],
                                     speed, input_limit, compute_budget_pct=compute_budget)
        elif mode == "manual":
            _only_keys(item, {"mode", "max_fcc_ma", "input_limit_ma", "hysteresis_mc",
                              "skin_limit", "battery_limit", "compute_budget_pct"}, where)
            max_fcc = _optional_integer(item, "max_fcc_ma", FCC_MAX_MA, FCC_MIN_MA, FCC_MAX_MA, where)
            input_limit = _optional_integer(item, "input_limit_ma", 0, 0, INPUT_MAX_MA, where)
            if input_limit and input_limit < INPUT_MIN_MA:
                raise ConfigError(f"{where}.input_limit_ma: 0 or {INPUT_MIN_MA}..{INPUT_MAX_MA}")
            hysteresis = _optional_integer(item, "hysteresis_mc", 500, 0, 5000, where)
            skin = _parse_tiers(item, "skin_limit", where)
            battery = _parse_tiers(item, "battery_limit", where)
            if not skin and not battery:
                raise ConfigError(f"{where}: manual mode needs skin_limit or battery_limit")
            profiles[name] = Profile(name, "manual", THERMAL_POLICY["manual"],
                                     0, input_limit, max_fcc, hysteresis, skin, battery,
                                     compute_budget)
        else:
            raise ConfigError(f"{where}.mode: kernel or manual required")
    if active not in profiles:
        raise ConfigError(f"active_profile {active!r} is not defined")
    return Config(SCHEMA, poll_ms, active, profiles)


def load_config(path: pathlib.Path) -> Config:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ConfigError(f"cannot read {path}: {error}") from error
    except json.JSONDecodeError as error:
        raise ConfigError(f"invalid JSON in {path}: {error}") from error
    return parse_config(raw)


def _tokens(line: str) -> Dict[str, str]:
    values: Dict[str, str] = {}
    for token in line.split():
        if "=" in token:
            key, value = token.split("=", 1)
            values[key] = value
    return values


def parse_diag(text: str) -> Telemetry:
    """Parse the stable key=value subset of kern.unixnu_charger_diag."""
    lines: Dict[str, str] = {}
    for line in text.splitlines():
        if ":" in line:
            key, rest = line.split(":", 1)
            lines[key.strip()] = rest.strip()
    battery = _tokens(lines.get("battery", ""))
    thermal = _tokens(lines.get("charger-thermal", ""))

    def dec(data: Mapping[str, str], key: str) -> Optional[int]:
        try:
            return int(data[key], 10)
        except (KeyError, ValueError):
            return None

    battery_deci = dec(battery, "temp")
    battery_mc = battery_deci * 10 if battery_deci is not None else None
    try:
        flags = int(thermal["fl"], 16)
    except (KeyError, ValueError):
        flags = None
    fcc = thermal.get("fcc", "")
    applied: Optional[int] = None
    try:
        applied = int(fcc.split("/", 1)[0], 10)
    except ValueError:
        pass
    return Telemetry(
        skin_temp_mc=dec(thermal, "v"),
        battery_temp_mc=battery_mc,
        soc_pct=dec(battery, "pct"),
        policy_mode=((flags >> 28) & 3) if flags is not None else None,
        manual_timed_out=bool(flags is not None and flags & (1 << 6)),
        applied_fcc_ma=applied,
    )


def choose_tier(tiers: Tuple[Tier, ...], temp_mc: Optional[int], current_index: Optional[int],
                hysteresis_mc: int) -> Tuple[Optional[int], Optional[int]]:
    """Pick the first allowed tier; cooling must cross hysteresis before upsizing."""
    if not tiers or temp_mc is None:
        return None, None
    if not (-40000 <= temp_mc <= 150000):
        return None, None
    current_valid = current_index is not None and 0 <= current_index < len(tiers)
    for index, tier in enumerate(tiers):
        # Moving to a cooler/higher-current tier needs extra cooling headroom.
        margin = hysteresis_mc if current_valid and current_index > index else 0
        if temp_mc <= tier.up_to_mc - margin:
            return tier.limit_ma, index
    return None, None


class SysctlBackend:
    def __init__(self, sysctl: str, apply: bool = False):
        self.sysctl = sysctl
        self.apply = apply

    def _run(self, *args: str) -> str:
        try:
            result = subprocess.run([self.sysctl, *args], check=True, capture_output=True, text=True,
                                    timeout=5)
        except (OSError, subprocess.SubprocessError) as error:
            raise BackendError(f"sysctl {' '.join(args[:2])}: {error}") from error
        return result.stdout

    def read_diag(self) -> str:
        return self._run("-n", SYSCTL_KNOBS["diag"])

    def write(self, knob: str, value: int) -> None:
        if knob not in SYSCTL_KNOBS or knob == "diag":
            raise BackendError(f"unknown knob {knob}")
        if not self.apply:
            return
        self._run("-w", f"{SYSCTL_KNOBS[knob]}={int(value)}")


class PowerController:
    """Stateful policy application on top of a sysctl-like backend."""

    def __init__(self, backend, logger: Optional[Callable[[str], None]] = None):
        self.backend = backend
        self.logger = logger or (lambda message: print(message, flush=True))
        self.heartbeat = 0
        self.tier_state: Dict[str, Optional[int]] = {"skin": None, "battery": None}
        self.last_profile: Optional[str] = None
        self.manual = False
        self.last_reason = "init"
        self.compute_budget_pct = 100
        self.compute_budget_known = False

    def _emit(self, **fields) -> None:
        self.logger(json.dumps({"event": "sheng-powerd", **fields}, sort_keys=True))

    def _write(self, knob: str, value: int) -> None:
        self.backend.write(knob, int(value))

    def _next_heartbeat(self) -> int:
        self.heartbeat = 1 if self.heartbeat <= 0 or self.heartbeat >= MAX_HEARTBEAT else self.heartbeat + 1
        return self.heartbeat

    def _leave_manual(self) -> None:
        # Exit the leased kernel mode before reducing other limits.
        if self.manual:
            self._write("thermal_policy", THERMAL_POLICY["stock"])
            self.manual = False

    def apply_safe_stock(self, reason: str) -> None:
        try:
            self._write("thermal_policy", THERMAL_POLICY["stock"])
            self._write("charge_speed", 0)
            self._write("input_limit", 0)
            self._write("compute_budget", 100)
        except BackendError as error:
            self._emit(state="backend_error", reason=reason, error=str(error))
            raise
        self.manual = False
        self.tier_state = {"skin": None, "battery": None}
        self.last_profile = None
        self.last_reason = reason
        self.compute_budget_pct = 100
        self.compute_budget_known = True
        self._emit(state="stock", reason=reason)

    def apply(self, profile: Profile, telemetry: Telemetry) -> None:
        if profile.name != self.last_profile:
            self.tier_state = {"skin": None, "battery": None}
            self.last_profile = profile.name
        desired_budget = profile.compute_budget_pct if profile.compute_budget_pct is not None else 100
        try:
            if not self.compute_budget_known or desired_budget != self.compute_budget_pct:
                self._write("compute_budget", desired_budget)
                self.compute_budget_pct = desired_budget
                self.compute_budget_known = True
        except BackendError as error:
            self._emit(state="backend_error", profile=profile.name, error=str(error))
            raise

        if profile.mode == "kernel":
            try:
                if self.manual or telemetry.policy_mode == THERMAL_POLICY["manual"]:
                    self._write("thermal_policy", THERMAL_POLICY["stock"])
                    self.manual = False
                self._write("charge_speed", profile.charge_speed_ma)
                self._write("input_limit", profile.input_limit_ma)
                self._write("thermal_policy", profile.thermal_policy)
            except BackendError as error:
                self._emit(state="backend_error", profile=profile.name, error=str(error))
                raise
            self.manual = False
            self.last_reason = "kernel_profile"
            self._emit(state="kernel", profile=profile.name, policy=profile.thermal_policy,
                       speed_ma=profile.charge_speed_ma, input_ma=profile.input_limit_ma,
                       compute_budget_pct=self.compute_budget_pct)
            return

        limits: List[int] = []
        updates: Dict[str, Optional[int]] = {}
        if profile.skin_limit:
            value, index = choose_tier(profile.skin_limit, telemetry.skin_temp_mc,
                                       self.tier_state.get("skin"), profile.hysteresis_mc)
            if value is None:
                self.apply_safe_stock("skin_sensor_or_curve_unavailable")
                return
            limits.append(value)
            updates["skin"] = index
        if profile.battery_limit:
            value, index = choose_tier(profile.battery_limit, telemetry.battery_temp_mc,
                                       self.tier_state.get("battery"), profile.hysteresis_mc)
            if value is None:
                self.apply_safe_stock("battery_sensor_or_curve_unavailable")
                return
            limits.append(value)
            updates["battery"] = index

        target = min([profile.max_fcc_ma, *limits])
        if not (FCC_MIN_MA <= target <= FCC_MAX_MA):
            self.apply_safe_stock("invalid_target")
            return
        try:
            # The FCC ceiling is installed before entering/refreshing manual.
            self._write("charge_speed", target)
            self._write("input_limit", profile.input_limit_ma)
            token = self._next_heartbeat()
            self._write("heartbeat", token)
            self._write("thermal_policy", THERMAL_POLICY["manual"])
        except BackendError as error:
            self._emit(state="backend_error", profile=profile.name, error=str(error))
            raise
        self.tier_state.update(updates)
        self.manual = True
        self.last_reason = "manual"
        self._emit(state="manual", profile=profile.name, fcc_ma=target,
                   input_ma=profile.input_limit_ma, heartbeat=token,
                   compute_budget_pct=self.compute_budget_pct,
                   skin_temp_mc=telemetry.skin_temp_mc,
                   battery_temp_mc=telemetry.battery_temp_mc,
                   soc_pct=telemetry.soc_pct)


def _run_daemon(config_path: pathlib.Path, backend: SysctlBackend, once: bool) -> int:
    controller = PowerController(backend)
    stop = [False]

    def request_stop(_signum, _frame):
        stop[0] = True

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    config: Optional[Config] = None
    last_stat: Optional[Tuple[int, int]] = None
    try:
        while not stop[0]:
            try:
                st = config_path.stat()
                marker = (st.st_mtime_ns, st.st_size)
                if marker != last_stat:
                    config = load_config(config_path)
                    last_stat = marker
                    controller.last_profile = None
                    controller._emit(state="config_loaded", path=str(config_path),
                                     active_profile=config.active_profile, schema=config.schema)
            except ConfigError as error:
                config = None
                controller._emit(state="config_error", path=str(config_path), error=str(error))
            except OSError as error:
                config = None
                last_stat = None
                controller._emit(state="config_error", path=str(config_path), error=str(error))

            try:
                if config is None:
                    controller.apply_safe_stock("no_valid_config")
                else:
                    telemetry = parse_diag(backend.read_diag())
                    controller.apply(config.profiles[config.active_profile], telemetry)
            except BackendError as error:
                controller._emit(state="backend_error", error=str(error))
                if once:
                    return 3
            if once:
                return 0 if config is not None else 2
            time.sleep((config.poll_ms if config else 1000) / 1000.0)
    finally:
        # The kernel lease independently expires after missed heartbeats even on
        # SIGKILL; this restore is the clean-exit path.
        try:
            if backend.apply and controller.manual:
                controller.apply_safe_stock("daemon_exit")
        except BackendError as error:
            controller._emit(state="restore_error", error=str(error))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=pathlib.Path,
                        default=pathlib.Path("/Library/Application Support/ShengPower/power.json"))
    parser.add_argument("--sysctl", default="/usr/sbin/sysctl")
    parser.add_argument("--apply", action="store_true", help="write sysctls (root required); otherwise dry-run")
    parser.add_argument("--once", action="store_true", help="run one policy cycle then exit")
    parser.add_argument("--status", action="store_true", help="print parsed charger telemetry and exit")
    args = parser.parse_args(argv)
    backend = SysctlBackend(args.sysctl, apply=args.apply)
    if args.apply and hasattr(os, "geteuid") and os.geteuid() != 0:
        parser.error("--apply requires root")
    if args.status:
        try:
            print(json.dumps(dataclasses.asdict(parse_diag(backend.read_diag())), indent=2, sort_keys=True))
            return 0
        except BackendError as error:
            print(str(error), file=sys.stderr)
            return 3
    if args.apply and not args.once:
        # Launchd owns daemon lifetime; no double-fork is needed.
        pass
    try:
        return _run_daemon(args.config, backend, args.once)
    except BackendError as error:
        print(str(error), file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
