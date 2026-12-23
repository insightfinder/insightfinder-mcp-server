"""
Capacity planning tools (II-26470).

- get_capacity_overview: one read of a system: totals, every workload that needs a change, CPU,
  replicas and host pools
- get_rightsizing_recommendations: drill-down into one project or one workload

Every number comes from InfrastructureCore's /api/v1/metric-stats-external, which reads the usage
metrics of the window and classifies each workload. Nothing is recomputed here: these tools only
choose what to show, and repeat the key numbers under `exact_values` so they survive the
multi-agent hand-off unchanged.
"""

import logging
from typing import Any, Dict, List, Optional, Union

from ..server import mcp_server
from ...api_client.client_factory import get_current_api_client
from ..progress import report_progress
from .get_time import (
    format_timestamp_in_user_timezone,
    get_time_range_ms,
    parse_time_parameters,
)
from .system_info_tools import _framework_key, parse_system_json

logger = logging.getLogger(__name__)

DEFAULT_WINDOW_DAYS = 7
# Most workload rows one overview returns; the rest are counted.
_MAX_ROWS = 50
# Most rows each shorter list holds, so the largest result stays under the chat's size limit.
_MAX_TOP_N = 20
# Rows come in this order; within a label, the most reclaimable memory first.
_LABEL_ORDER = ("Scale up", "Right-size", "Investigate", "Scale down", "Scale down candidate")
_MIB_PER_GIB = 1024.0


# ============================================================================
# Pure helpers
# ============================================================================
def series_stats(values: List[Any]) -> Optional[Dict[str, Any]]:
    """avg / p50 / p95 / max / min / n of a series, skipping missing points; None if empty."""
    valid = sorted(float(v) for v in values
                   if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v)
    if not valid:
        return None
    n = len(valid)

    def rank(q: float) -> float:
        return valid[min(n - 1, int(q * n))]

    return {"avg": round(sum(valid) / n, 4), "p50": rank(0.5), "p95": rank(0.95),
            "max": valid[-1], "min": valid[0], "n": n}


def systems_of(framework_data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every system the user can see, with its id, display name, owner and project names."""
    systems = []
    for system_json in ((framework_data.get("ownSystemArr") or [])
                        + (framework_data.get("shareSystemArr") or [])):
        system = system_json if isinstance(system_json, dict) else parse_system_json(system_json)
        key = _framework_key(system) if system else {}
        if not key.get("systemName"):
            continue
        projects = system.get("projectDetailsList") or []
        systems.append({
            "id": key["systemName"],
            "name": system.get("systemDisplayName") or key["systemName"],
            "owner": key.get("userName") or "",
            "timezone": system.get("timezone") or "UTC",
            # (project name, display name) pairs
            "projects": [(p.get("projectName") or "", p.get("projectDisplayName") or "")
                         for p in projects if isinstance(p, dict)],
        })
    return systems


def find_system(systems: List[Dict[str, Any]], system_name: str) -> Optional[Dict[str, Any]]:
    """The system with this display name or id; exact case first, as names can differ by case."""
    for exact in (True, False):
        for system in systems:
            names = (system["name"], system["id"])
            if system_name in names if exact else system_name.lower() in (
                    n.lower() for n in names):
                return system
    return None


def project_in_system(system: Dict[str, Any], project_name: str) -> Optional[str]:
    """The project's real name when it belongs to the system (by name or display name)."""
    wanted = project_name.lower()
    for name, display in system["projects"]:
        if wanted in (name.lower(), display.lower()):
            return name
    return None


def system_guard(systems: List[Dict[str, Any]], system_name: str,
                 project_names: List[str]) -> Dict[str, Any]:
    """{"system", "projects"} with real project names, or {"error"} naming the right system when
    a project is not in the named system. Answers must never cite another system's project."""
    system = find_system(systems, system_name)
    if system is None:
        return {"error": {
            "status": "error",
            "message": f"System '{system_name}' not found. Use find_system_by_name first.",
            "availableSystems": sorted(s["name"] for s in systems)[:50]}}
    resolved = []
    for project_name in project_names:
        real_name = project_in_system(system, project_name)
        if real_name is None:
            owners = [s["name"] for s in systems if project_in_system(s, project_name)]
            where = (f"It belongs to system '{owners[0]}'" if owners
                     else "It was not found in any system")
            return {"error": {
                "status": "error",
                "message": (f"Project '{project_name}' is not in system '{system['name']}'. "
                            f"{where}. Do not use it to answer about '{system['name']}'."),
                "project": project_name,
                "requestedSystem": system["name"],
                "actualSystem": owners[0] if owners else None}}
        resolved.append(real_name)
    return {"system": system, "projects": resolved}


def _gib(mib: Optional[float]) -> Optional[float]:
    return None if mib is None else round(mib / _MIB_PER_GIB, 2)


def _round(value: Optional[float], digits: int = 2) -> Optional[float]:
    return None if value is None else round(value, digits)


def workload_row(project_name: str, row: Dict[str, Any]) -> Dict[str, Any]:
    """One right-sizing row, as InfrastructureCore classified it (memory shown in GiB)."""
    usage = row.get("usage") or {}
    rec = row.get("recommendation") or {}
    out = {
        "project": project_name,
        "workload": row.get("component"),
        "container": row.get("container"),
        # Average number running at once; pods replaced or scaled in and out are not added up.
        "replicas": row.get("replicas"),
        "pods_seen": (row.get("instanceCount")
                      if row.get("instanceCount") != row.get("replicas") else None),
        "label": rec.get("label"),
        "action": rec.get("action"),
        "memory_request_gib": _gib(usage.get("memoryRequestMiB")),
        "memory_limit_gib": _gib(usage.get("memoryLimitMiB")),
        "memory_peak_gib": _gib(usage.get("memoryPeakMiB")),
        # A proposal is only a change when memory can be given back or is at risk; otherwise the
        # request stays as it is (peak plus headroom may sit above a request that is fine).
        "memory_proposed_gib": (_gib(rec.get("memoryProposedMiB"))
                                if rec.get("memoryReclaimableMiB") or rec.get("memoryAtRisk")
                                else None),
        "memory_reclaimable_gib": _gib(rec.get("memoryReclaimableMiB")) or 0,
        "memory_avg_percent": _round(usage.get("memoryAvgPercent"), 1),
        "memory_p95_percent": _round(usage.get("memoryP95Percent"), 1),
        "memory_peak_percent": _round(usage.get("memoryPeakPercent"), 1),
        "cpu_avg_cores": _round(usage.get("cpuAvgCores")),
        "cpu_p95_cores": _round(usage.get("cpuP95Cores")),
        "cpu_limit_cores": rec.get("cpuLimitCores"),
        "cpu_proposed_cores": rec.get("cpuProposedCores") if rec.get("cpuAtLimit") else None,
        "cpu_avg_percent": _round(usage.get("cpuAvgPercent"), 1),
        "cpu_p95_percent": _round(usage.get("cpuP95Percent"), 1),
        "cpu_peak_percent": _round(usage.get("cpuPeakPercent"), 1),
        "memory_at_risk": bool(rec.get("memoryAtRisk")),
        "cpu_at_limit": bool(rec.get("cpuAtLimit")),
        "cpu_idle": bool(rec.get("cpuIdle")),
        # Every replica is idle: this many would carry the load (never fewer than 2).
        "replicas_proposed": rec.get("replicasProposed"),
        # Hosts known by percent only: the memory of one host.
        "memory_capacity_gib": _gib(rec.get("memoryCapacityMiB")),
        "tier": rec.get("tier"),
    }
    read, total = row.get("instancesRead"), row.get("instanceCount")
    if read is not None and total and read < total:
        out["sampled"] = f"sized from {read} of {total} instances"
    if usage.get("hotInstances"):
        out["hot_instances"] = usage["hotInstances"]
    return {k: v for k, v in out.items() if v is not None and v is not False}


def scope_of(data: Dict[str, Any], tz_name: str) -> Dict[str, Any]:
    """What was read: system, projects, window, coverage and what could not be assessed."""
    return {
        "system": data.get("systemName"),
        "projects_read": [p.get("projectName") for p in data.get("projects") or []],
        "window_start": format_timestamp_in_user_timezone(data.get("startTime", 0), tz_name),
        "window_end": format_timestamp_in_user_timezone(data.get("endTime", 0), tz_name),
        "time_zone": tz_name,
        "window_clamped_to_days": data.get("maxWindowDays") if data.get("windowClamped") else None,
        "partial": bool(data.get("partial")),
        "instances_scanned": data.get("instancesScanned"),
        "instances_total": data.get("instancesTotal"),
        "days_scanned": data.get("daysScanned"),
        "not_assessable": [{"project": n.get("projectName"), "reason": n.get("reason")}
                           for n in data.get("notAssessable") or []],
        "cost": "Pricing is not connected: savings are in GiB, cores, replicas and nodes only.",
        "namespace": "Not known to InsightFinder: rows are per component (workload).",
    }


def _totals(totals: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "memory_requested_gib": _round(totals.get("memoryRequestedGiB"), 1),
        "memory_peak_used_gib": _round(totals.get("memoryPeakUsedGiB"), 1),
        "memory_reclaimable_gib": _round(totals.get("memoryReclaimableGiB"), 1),
        "workloads": totals.get("workloads"),
        "workloads_with_reclaimable_memory": totals.get("workloadsWithReclaimableMemory"),
        "workloads_memory_at_risk": totals.get("memoryAtRisk"),
        "workloads_at_cpu_limit": totals.get("cpuAtLimit"),
        # Sum over workloads with a known CPU limit: the limit and the average used, per replica.
        "cpu_limit_cores": _round(totals.get("cpuLimitCores"), 1),
        "cpu_avg_used_cores": _round(totals.get("cpuAvgUsedCores"), 1),
        "workloads_cpu_idle": totals.get("cpuIdle"),
        "fewer_replica_candidates": totals.get("fewerReplicaCandidates"),
    }


def _pick(row: Dict[str, Any], keys: tuple) -> Dict[str, Any]:
    return {k: row[k] for k in keys if k in row}


_CPU_KEYS = ("project", "workload", "container", "replicas", "label", "cpu_limit_cores",
             "cpu_avg_cores", "cpu_p95_cores", "cpu_avg_percent", "cpu_p95_percent",
             "cpu_proposed_cores")
_REPLICA_KEYS = ("project", "workload", "container", "replicas", "replicas_proposed", "label",
                 "cpu_p95_percent", "cpu_peak_percent", "memory_p95_percent")


def build_overview(data: Dict[str, Any], tz_name: str, top_n: int) -> Dict[str, Any]:
    """The whole answer from one read: totals, sums per label, every workload that needs a
    change, the CPU picture, fewer-replica candidates and host pools."""
    projects = data.get("projects") or []
    rows = [workload_row(p.get("projectName"), w) for p in projects for w in p.get("workloads") or []]
    # Sums per label, so the answer never adds rows up itself.
    by_label: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        entry = by_label.setdefault(row.get("label") or "Unknown",
                                    {"workloads": 0, "memory_reclaimable_gib": 0.0})
        entry["workloads"] += 1
        entry["memory_reclaimable_gib"] = round(
            entry["memory_reclaimable_gib"] + row["memory_reclaimable_gib"], 2)
    # Sized workloads that need a change; hosts known by percent only are listed apart.
    changes = sorted((r for r in rows if r.get("tier") == "A" and r.get("label") in _LABEL_ORDER),
                     key=lambda r: (_LABEL_ORDER.index(r["label"]), -r["memory_reclaimable_gib"]))
    shown = changes[:_MAX_ROWS]
    idle = sorted((r for r in rows if r.get("cpu_idle")), key=lambda r: r["cpu_p95_percent"])
    fewer = sorted((r for r in rows if r.get("replicas_proposed") is not None),
                   key=lambda r: r["replicas_proposed"] - r["replicas"])
    # Memory the Kubernetes workloads can give back, as a number of hosts of each Kubernetes pool.
    kubernetes = {p.get("projectName") for p in projects if p.get("kubernetes")}
    reclaimable = sum((p.get("totals") or {}).get("memoryReclaimableGiB") or 0
                      for p in projects if p.get("projectName") in kubernetes)
    pools = []
    for row in rows:
        if row.get("tier") != "B":
            continue
        pool = dict(row)
        if row["project"] in kubernetes and row.get("memory_capacity_gib") and reclaimable:
            pool["reclaimable_workload_memory_in_hosts"] = round(
                reclaimable / row["memory_capacity_gib"], 1)
        pools.append(pool)
    # Fullest pools first; the lists below are capped so the result stays under the chat's limit.
    pools.sort(key=lambda r: -max(r.get("cpu_p95_percent") or 0, r.get("memory_p95_percent") or 0))
    at_limit = [r for r in rows if r.get("cpu_at_limit")]
    totals = _totals(data.get("totals") or {})
    return {
        "status": "success",
        "scope": scope_of(data, tz_name),
        "tiers": ("A = usage, request and limit known (sizes in GiB/cores); B = percent usage "
                  "only (headroom, no sizes); C = cannot be assessed."),
        "totals": totals,
        "by_label": by_label,
        "projects": [{
            "project": p.get("projectName"),
            "tier": p.get("tier"),
            "roles": p.get("roles"),
            # Caveats: a role several metrics could fill, and units taken from values, not names.
            "ambiguous_metrics": p.get("ambiguousRoles") or None,
            "units_assumed": p.get("assumedUnits") or None,
            "instances_scanned": p.get("instancesScanned"),
            "instances_total": p.get("instancesTotal"),
            "label_counts": p.get("labelCounts"),
            "totals": _totals(p.get("totals") or {}),
        } for p in projects],
        "workloads": shown,
        "workloads_not_shown": len(changes) - len(shown),
        "cpu": {
            "note": ("No CPU request is collected, so CPU is compared with its limit and no "
                     "reclaimable-cores total exists. Idle = p95 of the busiest replica under "
                     "10% of the limit."),
            "at_limit": [_pick(r, _CPU_KEYS) for r in at_limit[:top_n]],
            "at_limit_not_shown": max(0, len(at_limit) - top_n),
            "idle": [_pick(r, _CPU_KEYS) for r in idle[:top_n]],
            "idle_not_shown": max(0, len(idle) - top_n),
        },
        "fewer_replicas_candidates": [_pick(r, _REPLICA_KEYS) for r in fewer[:top_n]],
        "fewer_replicas_not_shown": max(0, len(fewer) - top_n),
        "host_pools": pools[:top_n],
        "host_pools_not_shown": max(0, len(pools) - top_n),
        "caveats": [
            "A peak over this window misses spikes that come less often (monthly batch jobs).",
            "Where the memory request equals the limit, lowering the request lowers the limit too.",
            "A workload at its CPU limit hides its real demand: its proposed CPU is a lower bound.",
            "Hosts are scheduled by requests: fewer hosts are possible only after requests are "
            "lowered.",
        ],
        "exact_values": [{"capacity_totals": totals, "by_label": by_label,
                          "system": data.get("systemName"), "partial": bool(data.get("partial"))}]
                        + [_exact(r) for r in shown],
    }


_EXACT_KEYS = ("project", "workload", "container", "replicas", "label", "memory_request_gib",
               "memory_limit_gib", "memory_peak_gib", "memory_proposed_gib",
               "memory_reclaimable_gib", "cpu_p95_cores", "cpu_limit_cores", "cpu_p95_percent",
               "cpu_proposed_cores", "replicas_proposed", "sampled")


def _exact(row: Dict[str, Any]) -> Dict[str, Any]:
    return {k: row[k] for k in _EXACT_KEYS if k in row}


def build_rightsizing(data: Dict[str, Any], tz_name: str, include_ok: bool) -> Dict[str, Any]:
    """One row per workload; rows labelled OK are only counted unless asked for."""
    rows = [workload_row(p.get("projectName"), w)
            for p in data.get("projects") or [] for w in p.get("workloads") or []]
    shown = [r for r in rows if include_ok or r.get("label") != "OK"]
    label_counts: Dict[str, int] = {}
    for row in rows:
        label_counts[row.get("label") or "Unknown"] = label_counts.get(
            row.get("label") or "Unknown", 0) + 1
    return {
        "status": "success",
        "scope": scope_of(data, tz_name),
        "totals": _totals(data.get("totals") or {}),
        "label_counts": label_counts,
        "rows_omitted_as_ok": len(rows) - len(shown),
        "workloads": shown,
        "exact_values": [_exact(r) for r in shown],
    }


# ============================================================================
# Shared plumbing
# ============================================================================
async def _fetch(system_name: str, project_names: List[str],
                 start_time: Optional[Union[str, int]], end_time: Optional[Union[str, int]],
                 component_name: Optional[str] = None) -> Dict[str, Any]:
    """{"data", "tz"} from InfrastructureCore for a guarded system/project scope, or {"error"}."""
    api_client = get_current_api_client()
    if not api_client:
        return {"error": {"status": "error", "message": "No API client configured. Please "
                                                         "configure your InsightFinder credentials."}}
    framework = await api_client.get_system_framework()
    if framework.get("status") == "error":
        return {"error": framework}
    guard = system_guard(systems_of(framework), system_name, project_names)
    if "error" in guard:
        return guard
    system = guard["system"]
    tz_name = system["timezone"]
    try:
        start_ms, end_ms = parse_time_parameters(start_time, end_time, tz_name)
    except ValueError as e:
        return {"error": {"status": "error", "message": str(e)}}
    default_start, default_end = get_time_range_ms(tz_name, DEFAULT_WINDOW_DAYS)
    end_ms = default_end if end_ms is None else end_ms
    start_ms = default_start if start_ms is None else start_ms
    report_progress(f"Reading CPU and memory usage of {system['name']}", stage="capacity")
    result = await api_client.get_capacity_stats(
        owner=system["owner"], system_id=system["id"], project_names=guard["projects"],
        start_time_ms=start_ms, end_time_ms=end_ms, component_name=component_name)
    if result.get("status") != "success":
        return {"error": result}
    return {"data": result["data"], "tz": tz_name}


# ============================================================================
# Tools
# ============================================================================
@mcp_server.tool()
async def get_capacity_overview(
    system_name: str,
    project_names: Optional[List[str]] = None,
    start_time: Optional[Union[str, int]] = None,
    end_time: Optional[Union[str, int]] = None,
    top_n: int = 10,
) -> Dict[str, Any]:
    """
    Capacity and cost picture of a system from its real CPU and memory usage, in ONE read: what
    is requested, what is used at peak, what can be given back, which workloads need more, where
    CPU is idle or at its limit, which workloads could run fewer replicas, and the host pools.

    Use this FIRST, and normally ONLY this, for any question about capacity, cost, savings,
    optimization, right-sizing, scaling up or down, over- or under-provisioning, headroom or
    utilization of a system. It reads every metric project of the system and already returns one
    row per workload that needs a change, at most 50: do not call another tool per project or per
    instance. Rows counted in `workloads_not_shown` come from get_rightsizing_recommendations.

    The numbers are usage statistics over the window (default: last 7 days, at most 30). Load is
    measured by these values only, never by anomaly counts. Savings are in GiB, cores, replicas
    and nodes: no prices are connected, so never state a dollar amount. Quote totals, `by_label`
    sums, labels and proposed values as returned: never add rows up or estimate a number.

    Args:
        system_name: System display name or id (required).
        project_names: Only these projects of the system. A project of another system is rejected.
        start_time / end_time: Window; human-readable or milliseconds. Longer than 30 days is cut.
        top_n: How many rows each CPU, fewer-replica and host-pool list holds (default 10).

    Returns:
        scope (system, projects read, window, time zone, partial / coverage, not assessable),
        totals, by_label (workloads and reclaimable GiB per label), workloads (the sized rows
        that need a change, at most 50), cpu (at limit, idle), fewer_replicas_candidates,
        host_pools (nodes and VMs known by percent) and caveats. `scope.partial` true means the
        time budget cut the
        read: say so and give the coverage.
    """
    fetched = await _fetch(system_name, project_names or [], start_time, end_time)
    if "error" in fetched:
        return fetched["error"]
    return build_overview(fetched["data"], fetched["tz"], max(1, min(top_n, _MAX_TOP_N)))


@mcp_server.tool()
async def get_rightsizing_recommendations(
    system_name: str,
    project_name: str,
    component_name: Optional[str] = None,
    include_ok: bool = False,
    start_time: Optional[Union[str, int]] = None,
    end_time: Optional[Union[str, int]] = None,
) -> Dict[str, Any]:
    """
    Drill-down into one project or one workload (component_name) AFTER get_capacity_overview,
    only when the user asks about that project or workload, or wants the rows that need no
    change or the ones the overview counted as not shown. The overview holds at most 50 rows that
    need a change; this call reads the data again. Each row: memory request and limit, peak and
    p95 usage, the proposed value, what can
    be reclaimed and a label (Scale up, Scale down, Right-size, Investigate, OK).

    Labels and proposed values are computed by InsightFinder from the window's usage: quote them
    as they are, do not recompute or re-label. A workload carries one label only. Memory is sized
    from the window PEAK; CPU from p95. `sampled` on a row means it was sized from some of its
    replicas. `replicas` is the average number running at once over the window; `pods_seen` is
    how many different ones ran (more when pods restart or autoscale). Namespaces are not known
    here: join on the workload (component) name, which may be the Kubernetes workload name
    without a prefix.

    Args:
        system_name: System display name or id (required).
        project_name: A metric project of that system (required).
        component_name: Only this component (workload); then per-instance rows are included.
        include_ok: Also list workloads that need no change (default: only counted).
        start_time / end_time: Window; default last 7 days, at most 30.
    """
    if not project_name:
        return {"status": "error", "message": "project_name is required"}
    fetched = await _fetch(system_name, [project_name], start_time, end_time, component_name)
    if "error" in fetched:
        return fetched["error"]
    result = build_rightsizing(fetched["data"], fetched["tz"], include_ok or bool(component_name))
    if component_name:
        result["instances"] = [
            {"workload": w.get("component"), "container": w.get("container"),
             "instances": w.get("instances")}
            for p in fetched["data"].get("projects") or [] for w in p.get("workloads") or []]
    return result
