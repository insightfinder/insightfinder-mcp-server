"""
Narrow evidence tools for checking an incident's root cause (II-26508).

An agent verifying an RCA, or looking for a cause the RCA missed, asks small questions: what
happened on this pod, on this component, which pods restarted, which changes were made, did this
incident happen before. Each tool answers one of them from UIE's /api/external/v1/rca-evidence,
which filters the system's timeline by instance or component before answering, so a large
system never sends its whole timeline.

Times are the owner's wall clock, as in the other tools. Every tool looks back from `end_time`
(normally the incident time) for `lookback_minutes`, which defaults to the RCA verification
window (settings.RCA_EVIDENCE_LOOKBACK_MINUTES). Events at end_time itself are left out: they are
the incident, not its cause.
"""

import logging
import re
from collections import Counter
from typing import Any, Dict, List, Optional, Union

from ..server import mcp_server
from ...api_client.client_factory import get_current_api_client, get_current_request
from ...config.settings import settings
from .get_time import (
    convert_to_ms,
    format_timestamp_in_user_timezone,
    resolve_system_timezone,
)

logger = logging.getLogger(__name__)

MINUTE_MS = 60 * 1000
DAY_MS = 24 * 60 * MINUTE_MS
# UIE answers at most 7 days per call.
MAX_LOOKBACK_MINUTES = 7 * 24 * 60
# Restart signals of one instance less than this apart are one restart.
RESTART_BURST_GAP_MS = 10 * MINUTE_MS
# get_past_incidents: incidents within this many minutes of the same clock time count as "same
# time of day" (a scheduled job, or a baseline effect).
SAME_CLOCK_TIME_MINUTES = 15
EVENT_TYPES = ("incident", "metricanomaly", "loganomaly", "deployment")


def _get_api_client():
    api_client = get_current_api_client()
    if not api_client:
        raise ValueError(
            "InsightFinder API client not available. "
            "This tool requires InsightFinder credentials in HTTP headers: "
            "X-InsightFinder-License-Key and X-InsightFinder-User-Name"
        )
    return api_client


def _restart_pattern() -> re.Pattern:
    items = [s.strip() for s in settings.RCA_RESTART_SIGNALS.split(",") if s.strip()]
    return re.compile("|".join(f"(?:{s})" for s in items), re.IGNORECASE)


def _end_ms(end_time: Optional[str], tz_name: str) -> int:
    """
    end_time as epoch ms. Only a date-time string is taken: a bare number is refused, because a
    model asked for "the incident time" sometimes invents an epoch (one was 2021 for a 2026 incident).
    """
    if end_time is None or not str(end_time).strip():
        raise ValueError("end_time is required: normally the incident time")
    if str(end_time).strip().lstrip("-").isdigit():
        raise ValueError(f"end_time must be a date-time such as 2026-12-20T13:42:00, not a number ({end_time})")
    return convert_to_ms(str(end_time), "end_time", tz_name)


def _pinned_system() -> Optional[tuple]:
    """
    (timezone, system id) when the caller sent both the X-IF-Timezone and X-IF-System-Id headers,
    as GenAI's RCA agent does; else None. Then no tool searches the user's whole system list
    (about 9 s for a user with 439 systems) on every call.
    """
    request = get_current_request()
    if request is None:
        return None
    tz_name = (request.headers.get("X-IF-Timezone") or "").strip()
    system_id = (request.headers.get("X-IF-System-Id") or "").strip()
    return (tz_name, system_id) if tz_name and system_id else None


async def _timezone(system_name: str) -> tuple:
    """(tz_name, system display name): from the pinned headers, else by searching the systems."""
    pinned = _pinned_system()
    if pinned:
        return pinned[0], system_name
    return await resolve_system_timezone(system_name)


async def _window(system_name: str, end_time: Optional[str],
                  lookback_minutes: Optional[int]):
    """(tz_name, system display name, start_ms, end_ms), or raises ValueError."""
    tz_name, system_name = await _timezone(system_name)
    # One point in time: parse_time_parameters would widen a single date to the whole day
    end_ms = _end_ms(end_time, tz_name)
    minutes = settings.RCA_EVIDENCE_LOOKBACK_MINUTES if lookback_minutes is None else lookback_minutes
    if minutes <= 0 or minutes > MAX_LOOKBACK_MINUTES:
        raise ValueError(f"lookback_minutes must be between 1 and {MAX_LOOKBACK_MINUTES}")
    return tz_name, system_name, end_ms - minutes * MINUTE_MS, end_ms


def _types(event_types: Optional[Union[str, List[str]]]) -> List[str]:
    """A list, or one comma-separated string ("incident,deployment"): small models send either."""
    if not event_types:
        return list(EVENT_TYPES)
    if isinstance(event_types, str):
        event_types = event_types.split(",")
    types = [t.strip().lower() for t in event_types if t and t.strip()]
    bad = [t for t in types if t not in EVENT_TYPES]
    if bad:
        raise ValueError(f"unknown event_types {bad}; use {list(EVENT_TYPES)}")
    return types


def _event(e: Dict[str, Any], tz_name: str, end_ms: int) -> Dict[str, Any]:
    """One compact event for the model."""
    t = int(e.get("time") or 0)
    out = {
        "time": format_timestamp_in_user_timezone(t, tz_name),
        "minutes_before_end": round((end_ms - t) / MINUTE_MS),
        "type": e.get("eventType"),
        "project": e.get("project"),
        "instance": e.get("instance"),
        "component": e.get("component"),
        "pattern": e.get("pattern"),
    }
    # as UIE shows the instance in an RCA's details, only when it differs
    if e.get("instanceDisplayName") and e.get("instanceDisplayName") != e.get("instance"):
        out["instance_display_name"] = e["instanceDisplayName"]
    if e.get("isIncident"):
        out["is_incident"] = True
    if e.get("score"):
        out["score"] = round(float(e["score"]), 2)
    if e.get("content"):
        out["content"] = e["content"]
    return out


async def _fetch(system_name: str, start_ms: int, end_ms: int, types: List[str],
                 instance_name: Optional[str], component_name: Optional[str], limit: int):
    client = _get_api_client()
    pinned = _pinned_system()
    # Strictly before end_time: the incident's own events (an OOMKilled at the incident time)
    # are not evidence of what caused it.
    return await client.get_rca_evidence(system_name=system_name, start_time_ms=start_ms,
                                         end_time_ms=end_ms - 1, event_types=types,
                                         instance_name=instance_name,
                                         component_name=component_name, limit=limit,
                                         system_id=pinned[1] if pinned else None)


def _range(tz_name: str, start_ms: int, end_ms: int) -> Dict[str, str]:
    return {"start": format_timestamp_in_user_timezone(start_ms, tz_name),
            "end": format_timestamp_in_user_timezone(end_ms, tz_name)}


@mcp_server.tool()
async def get_instance_events(
    system_name: str,
    instance_name: str,
    end_time: str,
    lookback_minutes: Optional[int] = None,
    event_types: Optional[Union[str, List[str]]] = None,
    limit: int = 50,
) -> Dict[str, Any]:
    """
    Everything that happened on one instance (a pod, host or device) before a time: its metric
    and log anomalies, incidents and change events. Containers of a pod are included (an
    instance "x-app_my-pod-0" matches instance_name "my-pod-0").

    Use it to check the incident's own instance for an earlier restart, OOM kill or incident.

    Args:
        system_name: The system's name.
        instance_name: The instance, e.g. "insightfinder-logtrainworker-0".
        end_time: The end of the look-back, normally the incident time ("2026-12-20T13:42:00"
            or milliseconds).
        lookback_minutes: How far back from end_time (default: the RCA verification window,
            240 minutes; at most 7 days).
        event_types: Any of incident, metricanomaly, loganomaly, deployment, as a list or a
            comma-separated string (default: all).
        limit: At most this many events, the latest kept (default 50).
    """
    try:
        tz_name, system_name, start_ms, end_ms = await _window(system_name, end_time,
                                                              lookback_minutes)
        result = await _fetch(system_name, start_ms, end_ms, _types(event_types), instance_name,
                              None, limit)
        if result["status"] != "success":
            return result
        return {"status": "success", "system": system_name, "instance": instance_name,
                "range": _range(tz_name, start_ms, end_ms),
                "total_matched": result["total_matched"], "truncated": result["truncated"],
                "events": [_event(e, tz_name, end_ms) for e in result["events"]]}
    except ValueError as e:
        return {"status": "error", "message": str(e)}
    except Exception as e:
        logger.warning(f"get_instance_events failed: {e!r}")
        return {"status": "error", "message": f"Failed to get instance events: {e}"}


@mcp_server.tool()
async def get_component_events(
    system_name: str,
    component_name: str,
    end_time: str,
    lookback_minutes: Optional[int] = None,
    event_types: Optional[Union[str, List[str]]] = None,
    limit: int = 50,
) -> Dict[str, Any]:
    """
    What happened across all instances of one component before a time: per instance, how many
    events and when the first and last were, plus the latest events.

    Use it to see whether a problem hit one pod or the whole component (a rollout, a restart
    wave, a shared dependency).

    Args:
        system_name: The system's name.
        component_name: The component, e.g. "logtrainworker".
        end_time: The end of the look-back: the incident time as written, e.g. "2026-12-20T13:42:00".
        lookback_minutes: How far back from end_time (default 240; at most 7 days).
        event_types: Any of incident, metricanomaly, loganomaly, deployment, as a list or a
            comma-separated string (default: all).
        limit: At most this many of the latest events listed (default 50). The per-instance
            counts cover every event UIE returned (up to 1000).
    """
    try:
        tz_name, system_name, start_ms, end_ms = await _window(system_name, end_time,
                                                              lookback_minutes)
        result = await _fetch(system_name, start_ms, end_ms, _types(event_types), None,
                              component_name, 1000)
        if result["status"] != "success":
            return result
        events = result["events"]
        by_instance: Dict[str, Dict[str, Any]] = {}
        for e in events:
            row = by_instance.setdefault(e.get("instance") or "", {"count": 0, "first": None,
                                                                   "last": None})
            row["count"] += 1
            t = int(e.get("time") or 0)
            row["first"] = t if row["first"] is None else min(row["first"], t)
            row["last"] = t if row["last"] is None else max(row["last"], t)
        instances = [{"instance": name, "events": row["count"],
                      "first": format_timestamp_in_user_timezone(row["first"], tz_name),
                      "last": format_timestamp_in_user_timezone(row["last"], tz_name)}
                     for name, row in sorted(by_instance.items(), key=lambda kv: kv[1]["first"])]
        return {"status": "success", "system": system_name, "component": component_name,
                "range": _range(tz_name, start_ms, end_ms),
                "total_matched": result["total_matched"], "truncated": result["truncated"],
                "instances": instances,
                "latest_events": [_event(e, tz_name, end_ms) for e in events[-limit:]]}
    except ValueError as e:
        return {"status": "error", "message": str(e)}
    except Exception as e:
        logger.warning(f"get_component_events failed: {e!r}")
        return {"status": "error", "message": f"Failed to get component events: {e}"}


def restarts_from_events(events: List[Dict[str, Any]], pattern: re.Pattern,
                         gap_ms: int = RESTART_BURST_GAP_MS) -> List[Dict[str, Any]]:
    """
    Restarts per instance: the events whose text or pattern matches a restart signal, those of
    one instance less than `gap_ms` apart taken as one restart (a pod logs several start lines).
    Each restart: instance, start (first signal), end (last signal), signals (distinct matches).
    """
    hits: Dict[str, List[tuple]] = {}
    for e in events:
        text = f"{e.get('pattern') or ''} {e.get('content') or ''}"
        m = pattern.search(text)
        if m:
            hits.setdefault(e.get("instance") or "", []).append((int(e.get("time") or 0),
                                                                  m.group(0)))
    restarts = []
    for instance, signals in hits.items():
        signals.sort()
        current = None
        for t, signal in signals:
            if current and t - current["end"] < gap_ms:
                current["end"] = t
                current["signals"].add(signal)
            else:
                current = {"instance": instance, "start": t, "end": t, "signals": {signal}}
                restarts.append(current)
    restarts.sort(key=lambda r: r["start"])
    return restarts


@mcp_server.tool()
async def get_restart_events(
    system_name: str,
    end_time: str,
    lookback_minutes: Optional[int] = None,
    component_name: Optional[str] = None,
    instance_name: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Restarts of a component's instances (or of one instance) before a time, found from the
    events' text: Kubernetes reasons (Killing, OOMKilled, BackOff, probe failures, volume
    mounts) and service start lines. Signals of one instance within 10 minutes are one restart.

    Use it to find a restart, rollout or restart wave before the incident. Several instances of
    one component restarting within minutes is a rollout or a wave. Restarts only show when the
    instance's logs or Kubernetes events are collected.

    Args:
        system_name: The system's name.
        end_time: The end of the look-back: the incident time as written, e.g. "2026-12-20T13:42:00".
        lookback_minutes: How far back from end_time (default 240; at most 7 days).
        component_name: The component whose instances to check.
        instance_name: Or one instance (its containers included). One of the two is required.
    """
    try:
        if not component_name and not instance_name:
            return {"status": "error", "message": "give component_name or instance_name"}
        tz_name, system_name, start_ms, end_ms = await _window(system_name, end_time,
                                                              lookback_minutes)
        result = await _fetch(system_name, start_ms, end_ms, ["loganomaly", "incident"],
                              instance_name, component_name, 1000)
        if result["status"] != "success":
            return result
        restarts = restarts_from_events(result["events"], _restart_pattern())
        return {"status": "success", "system": system_name, "component": component_name,
                "instance": instance_name, "range": _range(tz_name, start_ms, end_ms),
                "events_checked": len(result["events"]), "truncated": result["truncated"],
                "restarts": [{"instance": r["instance"],
                              "start": format_timestamp_in_user_timezone(r["start"], tz_name),
                              "end": format_timestamp_in_user_timezone(r["end"], tz_name),
                              "minutes_before_end": round((end_ms - r["start"]) / MINUTE_MS),
                              "signals": sorted(r["signals"])} for r in restarts]}
    except ValueError as e:
        return {"status": "error", "message": str(e)}
    except Exception as e:
        logger.warning(f"get_restart_events failed: {e!r}")
        return {"status": "error", "message": f"Failed to get restart events: {e}"}


@mcp_server.tool()
async def get_change_events(
    system_name: str,
    end_time: str,
    lookback_minutes: Optional[int] = None,
    limit: int = 50,
) -> Dict[str, Any]:
    """
    Change events (deployments, builds, change tickets) before a time, newest last, each with
    how many minutes before end_time it happened.

    Use it to find a change that may have started the incident, for example a build followed by
    restarts of the incident's component. Changes are listed for the whole system: a build is
    usually recorded on its own component (e.g. build-server), not on the services it restarts,
    so compare its time with the restarts instead.

    Args:
        system_name: The system's name.
        end_time: The end of the look-back: the incident time as written, e.g. "2026-12-20T13:42:00".
        lookback_minutes: How far back from end_time (default 240; at most 7 days).
        limit: At most this many, the latest kept (default 50).
    """
    try:
        tz_name, system_name, start_ms, end_ms = await _window(system_name, end_time,
                                                              lookback_minutes)
        result = await _fetch(system_name, start_ms, end_ms, ["deployment"], None, None, limit)
        if result["status"] != "success":
            return result
        return {"status": "success", "system": system_name,
                "range": _range(tz_name, start_ms, end_ms),
                "total_matched": result["total_matched"], "truncated": result["truncated"],
                "changes": [_event(e, tz_name, end_ms) for e in result["events"]]}
    except ValueError as e:
        return {"status": "error", "message": str(e)}
    except Exception as e:
        logger.warning(f"get_change_events failed: {e!r}")
        return {"status": "error", "message": f"Failed to get change events: {e}"}


def repeat_stats(incidents: List[Dict[str, Any]], end_ms: int,
                 same_clock_minutes: int = SAME_CLOCK_TIME_MINUTES) -> Dict[str, Any]:
    """How often each pattern recurred, and how many incidents were at end_time's clock time."""
    def minute_of_day(ms: int) -> int:
        return (ms % DAY_MS) // MINUTE_MS
    end_minute = minute_of_day(end_ms)
    same_clock = 0
    for e in incidents:
        diff = abs(minute_of_day(int(e.get("time") or 0)) - end_minute)
        if min(diff, 24 * 60 - diff) <= same_clock_minutes:
            same_clock += 1
    patterns = Counter(e.get("pattern") or "" for e in incidents)
    return {"count": len(incidents), "by_pattern": dict(patterns.most_common(10)),
            "at_same_clock_time": same_clock}


@mcp_server.tool()
async def get_past_incidents(
    system_name: str,
    end_time: str,
    days: int = 7,
    component_name: Optional[str] = None,
    instance_name: Optional[str] = None,
    pattern: Optional[str] = None,
    limit: int = 50,
) -> Dict[str, Any]:
    """
    Earlier incidents of a component or instance, with how often each pattern recurred and how
    many happened at the same time of day as end_time (within 15 minutes).

    Use it to tell a one-off from a recurring incident: the same pattern many times, or at the
    same clock time every day, points to capacity, a schedule or a threshold rather than a new
    cause.

    Args:
        system_name: The system's name.
        end_time: The end of the look-back, normally the incident time (that incident itself
            is not listed).
        days: How many days back (default 7, at most 7).
        component_name: The component, or
        instance_name: one instance (its containers included).
        pattern: Only incidents of this pattern (exact, case ignored).
        limit: At most this many incidents listed, the latest kept (default 50).
    """
    try:
        if days <= 0 or days > 7:
            return {"status": "error", "message": "days must be between 1 and 7"}
        tz_name, system_name, start_ms, end_ms = await _window(system_name, end_time,
                                                              days * 24 * 60)
        result = await _fetch(system_name, start_ms, end_ms, ["incident"], instance_name,
                              component_name, 1000)
        if result["status"] != "success":
            return result
        incidents = result["events"]
        if pattern:
            incidents = [e for e in incidents if (e.get("pattern") or "").lower() == pattern.lower()]
        return {"status": "success", "system": system_name, "component": component_name,
                "instance": instance_name, "pattern": pattern,
                "range": _range(tz_name, start_ms, end_ms), "truncated": result["truncated"],
                "repeats": repeat_stats(incidents, end_ms),
                "incidents": [_event(e, tz_name, end_ms) for e in incidents[-limit:]]}
    except ValueError as e:
        return {"status": "error", "message": str(e)}
    except Exception as e:
        logger.warning(f"get_past_incidents failed: {e!r}")
        return {"status": "error", "message": f"Failed to get past incidents: {e}"}


# ---------------------------------------------------------------------------
# The incident's own metric: when did it start to change?
# ---------------------------------------------------------------------------

BUCKET_MS = 10 * MINUTE_MS


MAX_CHANGE_PCT = 1000.0  # as UIE: GlobalConstant.MAX_ANOMALY_RATIO caps a % from normal at +/-1000


def change_pct(before: float, after: float) -> float:
    """% change from before, capped at +/-1000 like UIE; from a level of 0, any move is +/-1000."""
    if before == 0:
        return 0.0 if after == 0 else (MAX_CHANGE_PCT if after > 0 else -MAX_CHANGE_PCT)
    pct = (after - before) / abs(before) * 100
    return round(max(-MAX_CHANGE_PCT, min(MAX_CHANGE_PCT, pct)), 1)


def exact_shift_minute(points: List[tuple], from_ms: int, to_ms: int, mid: float, below: bool) -> int:
    """
    The minute the metric crossed to its new level, inside the 10-minute bucket where the change shows
    and the one before it: the first point of the last run of points on the new side of mid.
    """
    inside = sorted((t, float(v)) for t, v in points if from_ms <= t < to_ms and v is not None)
    first = to_ms - BUCKET_MS
    for t, v in reversed(inside):
        if (v < mid) != below:
            break
        first = t
    return first


def describe_series(points: List[tuple], start_ms: int, end_ms: int) -> Optional[Dict[str, Any]]:
    """
    Shape of a metric before end_ms, from (timestamp_ms, value) points, in 10-minute averages:

    - level_before: the median of the first half of the window
    - level_at_end: the average of the last 10 minutes
    - shift_start: the minute the metric moved to where it is now: the last unbroken run of 10-minute
      averages on the end's side of the midpoint between the two levels, then the first minute of
      the new level inside it (1-minute points); None
      when the whole window is already at that level (the change is older than the window)
    """
    buckets: Dict[int, List[float]] = {}
    for t, v in points:
        if start_ms <= t < end_ms and v is not None:
            buckets.setdefault((t - start_ms) // BUCKET_MS, []).append(float(v))
    if len(buckets) < 2:
        return None
    keys = sorted(buckets)
    means = [(start_ms + k * BUCKET_MS, sum(buckets[k]) / len(buckets[k])) for k in keys]
    first_half = sorted(m for _, m in means[: max(1, len(means) // 2)])
    before = first_half[len(first_half) // 2]
    at_end = means[-1][1]
    mid = (before + at_end) / 2
    below = at_end < mid
    i = len(means) - 1
    while i > 0 and ((means[i - 1][1] < mid) == below):
        i -= 1
    shift_start = None if i == 0 else exact_shift_minute(points, means[i - 1][0], means[i][0] + BUCKET_MS, mid, below)
    return {"level_before": before, "level_at_end": at_end, "change_pct": change_pct(before, at_end),
            "shift_start": shift_start, "buckets": means}


def abnormal_since(points: List[tuple], start_ms: int, end_ms: int, normal: float,
                   value: float) -> Optional[Dict[str, Any]]:
    """
    When the metric left UIE's normal toward the incident's value: the start of the last unbroken
    run of 10-minute averages beyond the midpoint of the two (on the incident's side), to the minute.
    "since" is None when the whole window is already beyond it (the change is older than the
    window), and end_ms when even the last 10 minutes are not (it moved at the incident itself).
    No threshold of its own: UIE's normal and the incident's value set the midpoint.
    """
    shape = describe_series(points, start_ms, end_ms)
    if shape is None:
        return None
    means = shape["buckets"]
    mid = (normal + value) / 2
    below = value < mid
    i = len(means) - 1
    if (means[i][1] < mid) != below:
        return {"since": end_ms, "mid": mid}
    while i > 0 and (means[i - 1][1] < mid) == below:
        i -= 1
    since = None if i == 0 else exact_shift_minute(points, means[i - 1][0], means[i][0] + BUCKET_MS, mid, below)
    return {"since": since, "mid": mid}


async def _incident_reference(client, system_name: str, instance: str, metric: str,
                              end_ms: int) -> Optional[Dict[str, float]]:
    """UIE's normal for the incident's metric, from the incident's own record at end_ms (or None)."""
    pinned = _pinned_system()
    try:
        r = await client.get_rca_evidence(system_name=system_name, start_time_ms=end_ms,
                                          end_time_ms=end_ms + MINUTE_MS, event_types=["incident"],
                                          instance_name=instance, limit=20,
                                          system_id=pinned[1] if pinned else None)
    except Exception as e:  # without it the tool still answers, judged on its own window
        logger.warning(f"incident reference for {instance} failed: {e!r}")
        return None
    for e in (r or {}).get("events", []) if (r or {}).get("status") == "success" else []:
        value, pct = e.get("value"), e.get("percentage")
        if e.get("pattern") == metric and value is not None and pct is not None and pct > -100:
            return {"normal": float(value) / (1 + float(pct) / 100), "value": float(value), "pct": float(pct)}
    return None


async def _metric_points(client, project_name: str, instance: str, metric: str, start_ms: int,
                         end_ms: int) -> List[tuple]:
    # A pinned caller (GenAI's agent) sends the real project name, owned by its key's user
    owner = client.user_name if _pinned_system() else None
    r = await client.get_metric_data(project_name, instance, [metric], start_ms, end_ms,
                                     customer_name=owner)
    points = []
    for series in (r.get("data") or []) if r.get("status") == "success" else []:
        if (series.get("metricName") or metric) != metric:
            continue
        for p in series.get("metricData") or []:
            if "metricValue" in p:
                points.append((int(p.get("timestmap") or p.get("timestamp") or 0), p["metricValue"]))
    return points


@mcp_server.tool()
async def get_metric_shift(
    system_name: str,
    project_name: str,
    instance_name: str,
    metric_name: str,
    end_time: str,
    lookback_minutes: Optional[int] = None,
) -> Dict[str, Any]:
    """
    How the incident's own metric moved before a time: its level before, its level at end_time,
    and when it moved to that level (shift_start), with 10-minute averages; plus its level over
    the same hours one day earlier.

    Use it to check a candidate cause by time: a restart or change explains a metric drop only
    if the drop starts at about that time. If the metric was already at this level for the
    whole window, or one day earlier, the change is older (or "normal" is out of date).

    Args:
        system_name: The system's name (its time zone is used for times).
        project_name: The incident's project (display name is fine), e.g. "PROD Pod Metrics".
        instance_name: The incident's instance. A pod name also finds its container
            ("x-app_<pod>").
        metric_name: The incident's metric, e.g. "MemoryUsage".
        end_time: The incident time as written, e.g. "2026-12-20T13:42:00".
        lookback_minutes: How far back from end_time (default 240; at most 7 days).
    """
    try:
        tz_name, display_name = await _timezone(system_name)
        end_ms = _end_ms(end_time, tz_name)
        minutes = settings.RCA_EVIDENCE_LOOKBACK_MINUTES if lookback_minutes is None else lookback_minutes
        if minutes <= 0 or minutes > MAX_LOOKBACK_MINUTES:
            return {"status": "error", "message": f"lookback_minutes must be between 1 and {MAX_LOOKBACK_MINUTES}"}
        start_ms = end_ms - minutes * MINUTE_MS
        client = _get_api_client()
        instance = instance_name
        points = await _metric_points(client, project_name, instance, metric_name, start_ms, end_ms)
        if not points:
            # A pod's metrics are often stored per container: "<container>_<pod>"
            info = await client.get_customer_name_for_project(project_name)
            suffix = "_" + instance_name.lower()
            for candidate in (info[3] if info else []):
                if str(candidate).lower().endswith(suffix):
                    points = await _metric_points(client, project_name, candidate, metric_name,
                                                  start_ms, end_ms)
                    if points:
                        instance = candidate
                        break
        shape = describe_series(points, start_ms, end_ms)
        if shape is None:
            return {"status": "error", "message": f"no {metric_name} data for {instance_name} "
                    f"in {project_name} before {format_timestamp_in_user_timezone(end_ms, tz_name)}"}
        day_before = describe_series(
            await _metric_points(client, project_name, instance, metric_name, start_ms - DAY_MS,
                                 end_ms - DAY_MS), start_ms - DAY_MS, end_ms - DAY_MS)
        shift = shape["shift_start"]
        basis, note = "window", None
        ref = await _incident_reference(client, display_name, instance_name, metric_name, end_ms)
        abnormal = abnormal_since(points, start_ms, end_ms, ref["normal"], ref["value"]) if ref else None
        if abnormal:
            # The move is judged against UIE's normal, the one the incident was detected with
            basis, shift = "uie_normal", abnormal["since"]
            note = None if shift else ("the metric was already beyond UIE's normal for the whole window: "
                                       "it changed before the window (or the normal is out of date)")
        out = {
            "status": "success", "project": project_name, "instance": instance,
            "metric": metric_name, "range": _range(tz_name, start_ms, end_ms),
            "level_before": round(shape["level_before"], 2),
            "level_at_end": round(shape["level_at_end"], 2),
            "change_pct": shape["change_pct"],
            "shift_start": format_timestamp_in_user_timezone(shift, tz_name) if shift else None,
            "shift_minutes_before_end": round((end_ms - shift) / MINUTE_MS) if shift else None,
            "shift_note": note if basis == "uie_normal" else (
                None if shift else "the metric was at this level for the whole window: "
                                   "the change is older than the window"),
            "shift_basis": basis,
            "same_hours_day_before": round(day_before["level_at_end"], 2) if day_before else None,
            "ten_minute_averages": [
                {"time": format_timestamp_in_user_timezone(t, tz_name), "value": round(v, 2)}
                for t, v in shape["buckets"]],
        }
        if ref:
            out.update(uie_normal=round(ref["normal"], 2), incident_value=round(ref["value"], 2),
                       pct_from_normal=round(ref["pct"], 1))
        return out
    except ValueError as e:
        return {"status": "error", "message": str(e)}
    except Exception as e:
        logger.warning(f"get_metric_shift failed: {e!r}")
        return {"status": "error", "message": f"Failed to get the metric shift: {e}"}
