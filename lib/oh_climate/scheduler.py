"""Pure DST-safe climate preset, schedule, calendar event, and precedence engine.

Reuses oh_room_policy.schedule.local_instant for exact IANA timezone fold/gap
handling so weekly schedules never double-fire on fall-back or drop a rule on
spring-forward. No Django or network imports live in the pure evaluation layer;
ClimateSchedulerWorker connects to the store and transport when run in the
supervised worker process.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import logging
import math
import re
from typing import Any, Callable
from zoneinfo import ZoneInfo

from oh_room_policy.schedule import local_instant, utc

LOG = logging.getLogger(__name__)

UTC = timezone.utc
SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
RULE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
CLOCK_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
SENSITIVE_RE = re.compile(
    r"\b(?:authorization|bearer|cookie|credential|passwd|password|pin|pincode|psk|secret|token)\b",
    re.I,
)

PARTICIPATIONS = ("normal", "independent", "locked")
SCHEDULE_OWNERS = ("observe_only", "native", "thermite")
HOLD_KINDS = ("none", "timed", "until_next_change", "permanent")
VALID_MODES = ("off", "heat", "cool", "auto", "vent", "emerg", "Off", "Heat", "Cool", "Auto", "Vent", "Hold", "Manual")

MAX_PRESETS = 32
MAX_RULES = 48
MAX_EVENTS = 64
MAX_PREHEAT_HOURS = 48
MAX_PREHEAT_MINUTES = 720
MAX_HOLD_MINUTES = 7 * 24 * 60
GRACE = timedelta(minutes=15)

# Safe physical sanity bounds in F and C before per-zone hard limits are applied.
TEMP_BOUNDS = {"F": (35.0, 120.0), "C": (2.0, 50.0)}
WOOD_FLOOR_ADVISORY = {"F": 82.0, "C": 27.8}
HYDRONIC_SETBACK_ADVISORY = {"F": 4.0, "C": 2.2}


class ClimateValidationError(ValueError):
    """Raised when a preset, schedule, event or zone policy fails validation."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.detail_message = message or code


def _clean_text(value: Any, *, field: str, code: str, max_len: int = 80) -> str:
    if not isinstance(value, str):
        raise ClimateValidationError(code, f"{field} must be text")
    text = value.strip()
    if not text or len(text) > max_len or not text.isprintable() or SENSITIVE_RE.search(text):
        raise ClimateValidationError(code, f"{field} must be printable text up to {max_len} characters")
    return text


def _finite_number(value: Any, *, code: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ClimateValidationError(code, "numeric setpoint required")
    val = float(value)
    if not (low <= val <= high):
        raise ClimateValidationError(code, f"temperature {val} outside bounds [{low}, {high}]")
    return round(val, 2)


def validate_preset(
    slug: Any,
    name: Any,
    scope: Any,
    targets: Any,
    *,
    known_buildings: set[str] | frozenset[str] | None = None,
    known_zones: set[str] | frozenset[str] | None = None,
    units: str = "F",
) -> dict[str, Any]:
    """Validate and normalize a Named Preset definition."""
    if not isinstance(slug, str) or not SLUG_RE.fullmatch(slug):
        raise ClimateValidationError("invalid_preset", "preset slug must be lowercase snake/kebab case")
    clean_name = _clean_text(name, field="name", code="invalid_preset", max_len=80)
    if scope == "estate":
        scope = "all"
    if not isinstance(scope, str) or not (scope == "all" or SLUG_RE.fullmatch(scope)):
        raise ClimateValidationError("invalid_preset", "preset scope must be 'all' or a building id")
    if known_buildings is not None and scope != "all" and scope not in known_buildings:
        raise ClimateValidationError("invalid_preset", f"unknown building scope {scope}")
    if not isinstance(targets, dict):
        raise ClimateValidationError("invalid_preset", "targets must be a mapping of zone id to target")
    low, high = TEMP_BOUNDS.get(units.upper(), TEMP_BOUNDS["F"])
    valid_modes_low = {m.lower(): m for m in VALID_MODES}
    normalized_targets: dict[str, dict[str, Any]] = {}
    for zone_id, spec in targets.items():
        if not isinstance(zone_id, str) or not SLUG_RE.fullmatch(zone_id):
            raise ClimateValidationError("invalid_preset", "invalid zone id in preset targets")
        if known_zones is not None and zone_id not in known_zones:
            raise ClimateValidationError("invalid_preset", f"unknown zone {zone_id}")
        if not isinstance(spec, dict):
            raise ClimateValidationError("invalid_preset", f"target for {zone_id} must be an object")
        unknown_keys = set(spec) - {"heat", "cool", "floor", "mode", "fan", "include"}
        if unknown_keys:
            raise ClimateValidationError("invalid_preset", f"unknown target keys: {sorted(unknown_keys)}")
        entry: dict[str, Any] = {}
        include = spec.get("include", True)
        if not isinstance(include, bool):
            raise ClimateValidationError("invalid_preset", "include must be boolean")
        entry["include"] = include
        for field in ("heat", "cool", "floor"):
            if field in spec and spec[field] is not None:
                entry[field] = _finite_number(spec[field], code="invalid_preset", low=low, high=high)
        if "heat" in entry and "cool" in entry and entry["heat"] > entry["cool"]:
            raise ClimateValidationError("invalid_preset", f"heat setpoint exceeds cool setpoint for {zone_id}")
        if "mode" in spec and spec["mode"] is not None:
            if not isinstance(spec["mode"], str):
                raise ClimateValidationError("invalid_preset", f"invalid mode for {zone_id}")
            cleaned_mode = spec["mode"].strip()
            if cleaned_mode in VALID_MODES:
                entry["mode"] = cleaned_mode
            elif cleaned_mode.lower() in valid_modes_low:
                entry["mode"] = valid_modes_low[cleaned_mode.lower()]
            else:
                raise ClimateValidationError("invalid_preset", f"invalid mode for {zone_id}")
        if "fan" in spec and spec["fan"] is not None:
            entry["fan"] = _clean_text(spec["fan"], field="fan", code="invalid_preset", max_len=24)
        normalized_targets[zone_id] = entry
    return {"slug": slug, "name": clean_name, "scope": scope, "targets": normalized_targets}


def validate_schedule(
    building: Any,
    enabled: Any,
    rules: Any,
    *,
    known_presets: set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    """Validate and normalize a per-building 7-day weekly schedule."""
    if not isinstance(building, str) or not SLUG_RE.fullmatch(building):
        raise ClimateValidationError("invalid_schedule", "invalid building id")
    if not isinstance(enabled, bool):
        raise ClimateValidationError("invalid_schedule", "enabled must be boolean")
    if not isinstance(rules, list) or len(rules) > MAX_RULES:
        raise ClimateValidationError("invalid_schedule", f"rules must be a list of at most {MAX_RULES} items")
    seen_ids: set[str] = set()
    normalized_rules: list[dict[str, Any]] = []
    for index, raw in enumerate(rules):
        if not isinstance(raw, dict):
            raise ClimateValidationError("invalid_schedule", "each rule must be an object")
        if set(raw) - {"id", "days", "time", "preset", "preheat_minutes"}:
            raise ClimateValidationError("invalid_schedule", "unknown field in schedule rule")
        rule_id = raw.get("id") or f"rule_{index + 1}"
        if not isinstance(rule_id, str) or not RULE_ID_RE.fullmatch(rule_id) or rule_id in seen_ids:
            raise ClimateValidationError("invalid_schedule", "rule id must be unique alphanumeric/underscore")
        seen_ids.add(rule_id)
        days = raw.get("days")
        if (not isinstance(days, list) or not days
                or any(isinstance(d, bool) or not isinstance(d, int) or not 0 <= d <= 6 for d in days)):
            raise ClimateValidationError("invalid_schedule", "days must be a non-empty list of integers 0..6")
        clock = raw.get("time")
        if not isinstance(clock, str) or not CLOCK_RE.fullmatch(clock):
            raise ClimateValidationError("invalid_schedule", "time must be HH:MM (00:00..23:59)")
        preset = raw.get("preset")
        if not isinstance(preset, str) or not SLUG_RE.fullmatch(preset):
            raise ClimateValidationError("invalid_schedule", "preset must be a valid preset slug")
        if known_presets is not None and preset not in known_presets:
            raise ClimateValidationError("invalid_schedule", f"unknown preset {preset}")
        preheat = raw.get("preheat_minutes", 0)
        if isinstance(preheat, bool) or not isinstance(preheat, int) or not 0 <= preheat <= MAX_PREHEAT_MINUTES:
            raise ClimateValidationError("invalid_schedule", f"preheat_minutes must be 0..{MAX_PREHEAT_MINUTES}")
        normalized_rules.append({
            "id": rule_id,
            "days": sorted(set(days)),
            "time": clock,
            "preset": preset,
            "preheat_minutes": preheat,
        })
    normalized_rules.sort(key=lambda item: (item["time"], item["days"][0], item["id"]))
    return {"building": building, "enabled": enabled, "rules": normalized_rules}


def parse_aware_datetime(value: Any, *, code: str) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ClimateValidationError(code, "timezone-aware datetime required")
        return value.astimezone(UTC)
    if not isinstance(value, str) or len(value) > 64:
        raise ClimateValidationError(code, "ISO-8601 datetime string required")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ClimateValidationError(code, "invalid ISO-8601 datetime") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ClimateValidationError(code, "datetime must include timezone offset")
    return parsed.astimezone(UTC)


def validate_event(
    building: Any,
    name: Any,
    preset: Any,
    starts_at: Any,
    ends_at: Any,
    *,
    preheat_hours: Any = 0,
    preheat_preset: Any = "",
    known_buildings: set[str] | frozenset[str] | None = None,
    known_presets: set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    """Validate and normalize a dated calendar event (Vacation, Guest Arrival)."""
    if not isinstance(building, str) or not (building == "all" or SLUG_RE.fullmatch(building)):
        raise ClimateValidationError("invalid_event", "building must be 'all' or a valid building id")
    if known_buildings is not None and building != "all" and building not in known_buildings:
        raise ClimateValidationError("invalid_event", f"unknown building {building}")
    clean_name = _clean_text(name, field="name", code="invalid_event", max_len=80)
    if not isinstance(preset, str) or not SLUG_RE.fullmatch(preset):
        raise ClimateValidationError("invalid_event", "invalid preset slug")
    if known_presets is not None and preset not in known_presets:
        raise ClimateValidationError("invalid_event", f"unknown preset {preset}")
    start_dt = parse_aware_datetime(starts_at, code="invalid_event")
    end_dt = parse_aware_datetime(ends_at, code="invalid_event")
    if end_dt <= start_dt:
        raise ClimateValidationError("invalid_event", "ends_at must be after starts_at")
    if end_dt - start_dt > timedelta(days=366):
        raise ClimateValidationError("invalid_event", "event duration cannot exceed 366 days")
    if isinstance(preheat_hours, bool) or not isinstance(preheat_hours, int) or not 0 <= preheat_hours <= MAX_PREHEAT_HOURS:
        raise ClimateValidationError("invalid_event", f"preheat_hours must be 0..{MAX_PREHEAT_HOURS}")
    clean_preheat_preset = ""
    if preheat_preset is not None and preheat_preset != "":
        if not isinstance(preheat_preset, str) or not SLUG_RE.fullmatch(preheat_preset):
            raise ClimateValidationError("invalid_event", "invalid preheat_preset slug")
        if known_presets is not None and preheat_preset not in known_presets:
            raise ClimateValidationError("invalid_event", f"unknown preheat_preset {preheat_preset}")
        clean_preheat_preset = preheat_preset
    return {
        "building": building,
        "name": clean_name,
        "preset": preset,
        "starts_at": start_dt,
        "ends_at": end_dt,
        "preheat_hours": preheat_hours,
        "preheat_preset": clean_preheat_preset,
    }


def clamp_target_to_zone(target: dict[str, Any], zone: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Clamp heat/cool/floor targets against the zone's hard safety limits.
    Returns (clamped_target, was_clamped)."""
    clamped = dict(target)
    was_clamped = False
    hard_min = zone.get("hard_min")
    hard_max = zone.get("hard_max")
    hard_floor_max = zone.get("hard_floor_max")
    for field in ("heat", "cool"):
        val = clamped.get(field)
        if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
            continue
        new_val = float(val)
        if isinstance(hard_min, (int, float)) and new_val < float(hard_min):
            new_val = float(hard_min)
            was_clamped = True
        if isinstance(hard_max, (int, float)) and new_val > float(hard_max):
            new_val = float(hard_max)
            was_clamped = True
        clamped[field] = round(new_val, 2)
    floor_val = clamped.get("floor")
    if floor_val is not None and not isinstance(floor_val, bool) and isinstance(floor_val, (int, float)):
        new_floor = float(floor_val)
        if isinstance(hard_min, (int, float)) and new_floor < float(hard_min):
            new_floor = float(hard_min)
            was_clamped = True
        if isinstance(hard_floor_max, (int, float)) and new_floor > float(hard_floor_max):
            new_floor = float(hard_floor_max)
            was_clamped = True
        clamped["floor"] = round(new_floor, 2)
    return clamped, was_clamped


def hydronic_advisories(
    targets: dict[str, dict[str, Any]],
    zones_by_id: dict[str, dict[str, Any]],
    *,
    units: str = "F",
) -> list[dict[str, str]]:
    """Non-blocking hydronic radiant-floor advisories plus hard floor-max warnings."""
    advisories: list[dict[str, str]] = []
    unit_key = "C" if str(units).upper() == "C" else "F"
    wood_limit = WOOD_FLOOR_ADVISORY[unit_key]
    for zone_id, target in targets.items():
        if target.get("include") is False:
            continue
        zone = zones_by_id.get(zone_id)
        if not zone:
            continue
        floor_target = target.get("floor")
        hard_floor_max = zone.get("hard_floor_max")
        if isinstance(floor_target, (int, float)):
            if isinstance(hard_floor_max, (int, float)) and float(floor_target) > float(hard_floor_max):
                advisories.append({
                    "zone": zone_id,
                    "code": "floor_above_hard_max",
                    "severity": "warning",
                    "message": f"Floor target {floor_target}°{unit_key} exceeds hard limit {hard_floor_max}°{unit_key} and will be clamped.",
                })
            elif zone.get("flooring") in ("wood", "hardwood") and float(floor_target) > wood_limit:
                advisories.append({
                    "zone": zone_id,
                    "code": "wood_floor_warm",
                    "severity": "info",
                    "message": f"Floor target {floor_target}°{unit_key} is above typical hardwood comfort limit ({wood_limit}°{unit_key}).",
                })
    return advisories


def schedule_hydronic_advisories(
    rules: list[dict[str, Any]],
    presets_by_slug: dict[str, dict[str, Any]],
    zones_by_id: dict[str, dict[str, Any]],
    *,
    units: str = "F",
) -> list[dict[str, str]]:
    """Warn if a weekly schedule applies a large setback swing (>4°F / 2.2°C) to a radiant slab."""
    unit_key = "C" if str(units).upper() == "C" else "F"
    swing_limit = HYDRONIC_SETBACK_ADVISORY[unit_key]
    advisories: list[dict[str, str]] = []
    used_presets = [presets_by_slug[r["preset"]] for r in rules if r.get("preset") in presets_by_slug]
    if len(used_presets) < 2:
        return advisories
    for zone_id, zone in zones_by_id.items():
        if zone.get("emitter") not in ("radiant_floor", "slab", "hydronic_slab", "heavy_slab", "light_radiant"):
            continue
        heats = [
            float(preset["targets"][zone_id]["heat"])
            for preset in used_presets
            if zone_id in (preset.get("targets") or {})
            and preset["targets"][zone_id].get("include", True) is not False
            and isinstance(preset["targets"][zone_id].get("heat"), (int, float))
        ]
        if len(heats) >= 2 and (max(heats) - min(heats)) > swing_limit:
            advisories.append({
                "zone": zone_id,
                "code": "hydronic_deep_setback",
                "severity": "info",
                "message": (
                    f"Hydronic slab swing of {max(heats) - min(heats):.1f}°{unit_key} exceeds "
                    f"{swing_limit}°{unit_key}; high-mass floors recover slowly after deep daily setbacks."
                ),
            })
    return advisories


def _event_windows(event: dict[str, Any]) -> list[tuple[datetime, datetime, str, str]]:
    """Return ordered (start, end, preset, phase) intervals for one calendar event."""
    start = parse_aware_datetime(event["starts_at"], code="invalid_event")
    end = parse_aware_datetime(event["ends_at"], code="invalid_event")
    preset = str(event["preset"])
    preheat_hours = int(event.get("preheat_hours") or 0)
    preheat_preset = str(event.get("preheat_preset") or "")
    intervals: list[tuple[datetime, datetime, str, str]] = []
    if preheat_hours > 0:
        delta = timedelta(hours=preheat_hours)
        if preheat_preset and preheat_preset != preset:
            # Return-recovery pre-heat before ends_at (e.g. Vacation -> Home Day).
            split = max(start, end - delta)
            if split > start:
                intervals.append((start, split, preset, "event"))
            intervals.append((split, end, preheat_preset, "recovery_preheat"))
            return intervals
        # Arrival pre-heat before starts_at (e.g. Guest Arrival warm-up).
        intervals.append((start - delta, start, preset, "arrival_preheat"))
    intervals.append((start, end, preset, "event"))
    return intervals


def active_event(now_utc: datetime, building: str, events: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Resolve the winning dated calendar event (or its pre-heat window) at now_utc."""
    now = utc(now_utc)
    matches: list[tuple[int, datetime, dict[str, Any]]] = []
    for event in events:
        event_building = event.get("building") or "all"
        if event_building not in (building, "all"):
            continue
        specificity = 1 if event_building == building else 0
        for start, end, preset, phase in _event_windows(event):
            if start <= now < end:
                matches.append((
                    specificity,
                    start,
                    {
                        "event_id": str(event.get("id", "")),
                        "name": str(event.get("name", "")),
                        "preset": preset,
                        "phase": phase,
                        "starts_at": start,
                        "ends_at": end,
                        "boundary_key": f"event:{building}:{event.get('id', '')}:{phase}:{start.isoformat()}",
                    },
                ))
    if not matches:
        return None
    matches.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return matches[0][2]


def active_schedule_rule(now_utc: datetime, schedule: dict[str, Any] | None, tz_name: str) -> dict[str, Any] | None:
    """Resolve the active weekly schedule rule at now_utc using DST-safe local_instant."""
    if not schedule or not schedule.get("enabled"):
        return None
    rules = schedule.get("rules") or []
    if not rules:
        return None
    now = utc(now_utc)
    tz = ZoneInfo(tz_name)
    today = now.astimezone(tz).date()
    building = str(schedule.get("building") or "house")
    revision = int(schedule.get("revision") or 1)
    best: tuple[datetime, str, dict[str, Any]] | None = None
    for offset in range(0, -8, -1):
        day: date = today + timedelta(days=offset)
        weekday = day.weekday()
        for rule in rules:
            if weekday not in rule.get("days", ()):
                continue
            nominal = local_instant(day, rule["time"], tz_name)
            preheat = timedelta(minutes=int(rule.get("preheat_minutes") or 0))
            trigger = nominal - preheat
            if trigger <= now:
                candidate = {
                    "rule_id": rule["id"],
                    "day": day.isoformat(),
                    "time": rule["time"],
                    "preset": rule["preset"],
                    "triggered_at": trigger,
                    "nominal_at": nominal,
                    "revision": revision,
                    "boundary_key": f"sched:{building}:{revision}:{rule['id']}:{day.isoformat()}",
                }
                key = (trigger, rule["id"])
                if best is None or key > (best[0], best[1]):
                    best = (trigger, rule["id"], candidate)
    return best[2] if best is not None else None


def evaluate_building_target(
    now_utc: datetime,
    building: str,
    schedule: dict[str, Any] | None,
    events: list[dict[str, Any]],
    tz_name: str,
) -> dict[str, Any] | None:
    """Precedence: dated Calendar Event (incl. pre-heat) > enabled Weekly Schedule."""
    evt = active_event(now_utc, building, events)
    if evt is not None:
        return {
            "source": evt["phase"],
            "preset": evt["preset"],
            "boundary_key": evt["boundary_key"],
            "at": evt["starts_at"],
            "revision": 1,
            "event_name": evt["name"],
        }
    rule = active_schedule_rule(now_utc, schedule, tz_name)
    if rule is not None:
        return {
            "source": "schedule",
            "preset": rule["preset"],
            "boundary_key": rule["boundary_key"],
            "at": rule["triggered_at"],
            "revision": rule["revision"],
            "rule_id": rule["rule_id"],
        }
    return None


def next_transition(
    now_utc: datetime,
    building: str,
    schedule: dict[str, Any] | None,
    events: list[dict[str, Any]],
    presets_by_slug: dict[str, dict[str, Any]],
    tz_name: str,
) -> dict[str, Any] | None:
    """Earliest future schedule or calendar event transition after now_utc (within 8 days)."""
    now = utc(now_utc)
    horizon = now + timedelta(days=8)
    tz = ZoneInfo(tz_name)
    today = now.astimezone(tz).date()
    candidates: list[tuple[datetime, str, str]] = []

    if schedule and schedule.get("enabled"):
        for offset in range(-1, 9):
            day = today + timedelta(days=offset)
            weekday = day.weekday()
            for rule in schedule.get("rules") or ():
                if weekday not in rule.get("days", ()):
                    continue
                nominal = local_instant(day, rule["time"], tz_name)
                trigger = nominal - timedelta(minutes=int(rule.get("preheat_minutes") or 0))
                if now < trigger <= horizon:
                    candidates.append((trigger, rule["preset"], "schedule"))

    for event in events:
        if (event.get("building") or "all") not in (building, "all"):
            continue
        intervals = _event_windows(event)
        for start, _end, preset, phase in intervals:
            if now < start <= horizon:
                candidates.append((start, preset, phase))
        end_dt = parse_aware_datetime(event["ends_at"], code="invalid_event")
        if now < end_dt <= horizon:
            after = active_schedule_rule(end_dt + timedelta(seconds=1), schedule, tz_name)
            resume_preset = after["preset"] if after else ""
            candidates.append((end_dt, resume_preset, "event_end"))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    at, preset_slug, source = candidates[0]
    local_dt = at.astimezone(tz)
    preset_info = presets_by_slug.get(preset_slug) if preset_slug else None
    return {
        "at": at.isoformat().replace("+00:00", "Z"),
        "local_time": local_dt.strftime("%H:%M"),
        "preset": preset_slug or None,
        "preset_label": preset_info["name"] if preset_info else (preset_slug or "Schedule"),
        "source": source,
    }


@dataclass(frozen=True)
class ZoneDecision:
    action: str  # "dispatch" | "unchanged" | "skip"
    reason: str
    target: dict[str, Any] | None = None
    preset: str | None = None
    clamped: bool = False
    clear_expired_hold: bool = False


def evaluate_zone_decision(
    now_utc: datetime,
    zone: dict[str, Any],
    policy: dict[str, Any] | None,
    building_target: dict[str, Any] | None,
    presets_by_slug: dict[str, dict[str, Any]],
) -> ZoneDecision:
    """Evaluate the complete precedence stack for one zone."""
    now = utc(now_utc)
    pol = policy or {}
    owner = pol.get("schedule_owner", "observe_only")
    if owner != "thermite":
        return ZoneDecision("skip", f"owner_{owner}")
    participation = pol.get("participation", "normal")
    if participation == "locked":
        return ZoneDecision("skip", "zone_locked")
    if participation == "independent":
        return ZoneDecision("skip", "zone_independent")

    hold_kind = pol.get("hold_kind", "none")
    hold_until_raw = pol.get("hold_until")
    clear_expired = False
    if hold_kind == "permanent":
        return ZoneDecision("skip", "hold_permanent")
    if hold_kind in ("timed", "until_next_change"):
        if hold_until_raw is not None:
            hold_until = parse_aware_datetime(hold_until_raw, code="invalid_schedule")
            if now < hold_until:
                return ZoneDecision("skip", f"hold_{hold_kind}")
            clear_expired = True
        else:
            # No expiry timestamp on timed/next-change hold: treat conservatively as expired.
            clear_expired = True

    if building_target is None:
        return ZoneDecision("skip", "no_active_target", clear_expired_hold=clear_expired)

    preset_slug = building_target["preset"]
    preset = presets_by_slug.get(preset_slug)
    if preset is None:
        return ZoneDecision("skip", "unknown_preset", clear_expired_hold=clear_expired)
    raw_target = (preset.get("targets") or {}).get(zone["id"])
    if not raw_target or raw_target.get("include") is False:
        return ZoneDecision("skip", "excluded", preset=preset_slug, clear_expired_hold=clear_expired)

    clamped_target, was_clamped = clamp_target_to_zone(raw_target, zone)
    if _zone_matches_target(zone, clamped_target):
        return ZoneDecision(
            "unchanged",
            "already_current",
            target=clamped_target,
            preset=preset_slug,
            clamped=was_clamped,
            clear_expired_hold=clear_expired,
        )
    return ZoneDecision(
        "dispatch",
        "due",
        target=clamped_target,
        preset=preset_slug,
        clamped=was_clamped,
        clear_expired_hold=clear_expired,
    )


def _zone_matches_target(zone: dict[str, Any], target: dict[str, Any], tolerance: float = 0.25) -> bool:
    """Whether a zone's live readings already match the requested preset target."""
    if "mode" in target and target["mode"] is not None:
        cur_mode = zone.get("mode")
        if cur_mode is None or str(cur_mode).lower() != str(target["mode"]).lower():
            return False
    if "fan" in target and target["fan"] is not None:
        cur_fan = zone.get("fan_mode")
        if cur_fan is None or str(cur_fan).lower() != str(target["fan"]).lower():
            return False
    for target_key, zone_key in (("heat", "heat_setpoint"), ("cool", "cool_setpoint"), ("floor", "floor_setpoint")):
        desired = target.get(target_key)
        if desired is None:
            continue
        actual = zone.get(zone_key)
        if actual is None or abs(float(actual) - float(desired)) > tolerance:
            return False
    return True


class ClimateSchedulerWorker:
    """Bounded periodic scheduler step for the supervised worker process.

    Claims each schedule/event boundary at most once via ClimateBoundaryReceipt,
    expires timed / until-next-change holds, and dispatches commands only to
    zones whose `schedule_owner == "thermite"` and `participation == "normal"`.
    """

    def __init__(
        self,
        adapter: Any,
        *,
        tz_name: str,
        wall_clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.adapter = adapter
        self.tz_name = tz_name
        self.wall_clock = wall_clock or (lambda: datetime.now(UTC))

    def step(self) -> dict[str, Any]:
        """Run one bounded climate scheduling pass without holding DB txns across HTTP."""
        from django.db import IntegrityError, close_old_connections, connection  # type: ignore[import-untyped]
        from oh_identity import climate_api
        from oh_identity.models import (
            ClimateBoundaryReceipt,
            ClimateCalendarEvent,
            ClimatePreset,
            ClimateSchedule,
            ClimateZonePolicy,
        )

        if not connection.in_atomic_block:
            close_old_connections()
        now = utc(self.wall_clock())
        summary: dict[str, Any] = {"dispatched": 0, "expired_holds": 0, "skipped": 0, "errors": 0}

        try:
            overview = climate_api.build_overview(self.adapter, user=None, now=now)
        except Exception as error:
            LOG.warning("Climate scheduler overview failed (%s).", type(error).__name__)
            summary["errors"] += 1
            return summary

        presets_by_slug = {
            row.slug: {"slug": row.slug, "name": row.name, "scope": row.scope, "targets": dict(row.targets or {})}
            for row in ClimatePreset.objects.all()
        }
        schedules_by_building = {
            row.building: {
                "building": row.building,
                "enabled": row.enabled,
                "rules": list(row.rules or []),
                "revision": row.revision,
            }
            for row in ClimateSchedule.objects.all()
        }
        events = [
            {
                "id": str(row.id),
                "building": row.building,
                "name": row.name,
                "preset": row.preset,
                "starts_at": row.starts_at,
                "ends_at": row.ends_at,
                "preheat_hours": row.preheat_hours,
                "preheat_preset": row.preheat_preset,
            }
            for row in ClimateCalendarEvent.objects.filter(ends_at__gt=now - timedelta(hours=1))
        ]
        policies_by_zone = {
            row.zone_id: {
                "participation": row.participation,
                "schedule_owner": row.schedule_owner,
                "hold_kind": row.hold_kind,
                "hold_until": row.hold_until,
                "hold_target": dict(row.hold_target or {}),
            }
            for row in ClimateZonePolicy.objects.all()
        }

        zones_by_building: dict[str, list[dict[str, Any]]] = {}
        for zone in overview.get("zones") or ():
            zones_by_building.setdefault(zone.get("building") or "house", []).append(zone)

        for building_id, b_zones in zones_by_building.items():
            schedule = schedules_by_building.get(building_id)
            target = evaluate_building_target(now, building_id, schedule, events, self.tz_name)
            boundary_claimed = False
            if target is not None:
                # Only claim if within GRACE (or catch-up on expired hold below).
                age = now - target["at"]
                if timedelta(0) <= age <= GRACE:
                    try:
                        ClimateBoundaryReceipt.objects.create(
                            key=target["boundary_key"],
                            building=building_id,
                            revision=int(target.get("revision") or 1),
                            status="claimed",
                        )
                        boundary_claimed = True
                    except IntegrityError:
                        boundary_claimed = False

            dispatched_building = 0
            for zone in b_zones:
                zone_id = zone["id"]
                pol = policies_by_zone.get(zone_id)
                decision = evaluate_zone_decision(now, zone, pol, target, presets_by_slug)
                if decision.clear_expired_hold:
                    ClimateZonePolicy.objects.filter(zone_id=zone_id).update(
                        hold_kind="none", hold_until=None, hold_target={}
                    )
                    summary["expired_holds"] += 1
                # Act only when this pass claimed a new boundary OR just expired a hold.
                if not (boundary_claimed or decision.clear_expired_hold):
                    continue
                if decision.action != "dispatch" or not decision.target:
                    summary["skipped"] += 1
                    continue
                try:
                    climate_api.dispatch_zone_target(self.adapter, zone, decision.target, origin_kind="schedule")
                    summary["dispatched"] += 1
                    dispatched_building += 1
                except Exception as error:
                    LOG.warning("Climate scheduler dispatch failed for %s (%s).", zone_id, type(error).__name__)
                    summary["errors"] += 1

            if boundary_claimed and target is not None:
                ClimateBoundaryReceipt.objects.filter(key=target["boundary_key"]).update(
                    status="done",
                    reason="dispatched" if dispatched_building else "already_current",
                )
                ClimateSchedule.objects.filter(building=building_id).update(
                    active_preset=target["preset"],
                    active_preset_at=now,
                )
        return summary
