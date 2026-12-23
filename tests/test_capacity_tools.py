"""Capacity tools (II-26470): statistics, the system guard and how IC's result is presented."""
import asyncio
import json

from insightfinder_mcp_server.server.tools import capacity_tools
from insightfinder_mcp_server.server.tools.capacity_tools import (
    build_overview, build_rightsizing, series_stats, system_guard, systems_of)

FRAMEWORK = {
    "status": "success",
    "ownSystemArr": [json.dumps({
        "systemDisplayName": "IF Prod System",
        "systemKey": {"systemName": "sys-prod", "userName": "user"},
        "timezone": "US/Eastern",
        "projectDetailsList": json.dumps([
            {"projectName": "prod-k8s-metrics-6", "projectDisplayName": "Prod Pods"},
            {"projectName": "prod-k8s-nodes-3"}]),
    })],
    "shareSystemArr": [json.dumps({
        "systemDisplayName": "EU-System",
        "systemKey": {"systemName": "sys-eu", "userName": "other"},
        "projectDetailsList": [{"projectName": "eu-node-metrics"}],
    })],
}


def _row(component, label, request, peak, proposed, reclaimable, **extra):
    row = {"component": component, "container": component + "-app", "replicas": 4.0,
           "instanceCount": 4, "instancesRead": 4,
           "usage": {"memoryRequestMiB": request, "memoryLimitMiB": request,
                     "memoryPeakMiB": peak, "cpuP95Cores": 1.26, "cpuP95Percent": 63.16},
           "recommendation": {"tier": "A", "label": label, "action": "x",
                              "memoryProposedMiB": proposed, "memoryReclaimableMiB": reclaimable,
                              "memoryAtRisk": False, "cpuAtLimit": False}}
    row["usage"].update(extra.pop("usage", {}))
    row["recommendation"].update(extra.pop("recommendation", {}))
    row.update(extra)
    return row


IC_RESULT = {
    "systemName": "IF Prod System", "startTime": 1796774400000, "endTime": 1797292799999,
    "windowClamped": True, "maxWindowDays": 30, "partial": True, "instancesScanned": 9,
    "instancesTotal": 12, "daysScanned": 6,
    "totals": {"memoryRequestedGiB": 1986.98, "memoryPeakUsedGiB": 1299.16,
               "memoryReclaimableGiB": 467.45, "workloads": 3,
               "workloadsWithReclaimableMemory": 1, "memoryAtRisk": 0, "cpuAtLimit": 1},
    "notAssessable": [{"projectName": "prod-k8s-replicas", "reason": "No CPU or memory usage "
                                                                    "metric was found."}],
    "projects": [{
        "projectName": "prod-k8s-metrics-6", "tier": "A", "roles": {"MEMORY_USED": "Memory"},
        "ambiguousRoles": {}, "assumedUnits": {"Memory": "read as an absolute amount"},
        "instancesScanned": 9, "instancesTotal": 12, "labelCounts": {"OK": 1, "Scale down": 1,
                                                                     "Scale up": 1},
        "kubernetes": True,
        "totals": {"memoryRequestedGiB": 1986.98, "memoryReclaimableGiB": 43.04},
        "workloads": [
            _row("causalworker", "Scale down", 28672.0, 15435.76, 19295.0, 44071.9),
            _row("predictiontimelineworker", "Scale up", 28672.0, 24550.7, 30689.0, 0.0,
                 usage={"cpuP95Cores": 7.0, "cpuP95Percent": 100.0},
                 recommendation={"cpuAtLimit": True, "cpuLimitCores": 7.0,
                                 "cpuProposedCores": 8.8},
                 instancesRead=2),
            _row("cron", "OK", 256.0, 90.7, 114.0, 0.0,
                 usage={"cpuP95Percent": 4.0},
                 recommendation={"cpuIdle": True, "replicasProposed": 2.0}),
        ],
    }, {
        "projectName": "prod-k8s-nodes-3", "tier": "B", "kubernetes": True,
        "totals": {}, "labelCounts": {"OK": 1},
        "workloads": [{
            "component": "k8s Hosts", "replicas": 65.4, "instanceCount": 92, "instancesRead": 92,
            "usage": {"memoryAvgPercent": 23.9, "cpuAvgPercent": 12.3, "hotInstances": 35},
            "recommendation": {"tier": "B", "label": "OK", "action": "x",
                               "memoryReclaimableMiB": 0.0, "memoryCapacityMiB": 49152.0}}],
    }],
}


def test_series_stats_skips_missing_points():
    stats = series_stats([None, 4, 2, float("nan"), 6, "x"])
    assert stats == {"avg": 4.0, "p50": 4.0, "p95": 6.0, "max": 6.0, "min": 2.0, "n": 3}
    assert series_stats([None]) is None
    assert series_stats(list(range(1, 101)))["p95"] == 96.0


def test_guard_accepts_name_or_display_name_and_returns_real_names():
    guard = system_guard(systems_of(FRAMEWORK), "if prod system", ["Prod Pods"])
    assert guard["system"]["id"] == "sys-prod"
    assert guard["system"]["owner"] == "user"
    assert guard["projects"] == ["prod-k8s-metrics-6"]


def test_guard_rejects_a_project_of_another_system_and_names_it():
    error = system_guard(systems_of(FRAMEWORK), "IF Prod System", ["eu-node-metrics"])["error"]
    assert error["status"] == "error"
    assert error["actualSystem"] == "EU-System"
    assert "EU-System" in error["message"] and "IF Prod System" in error["message"]


def test_guard_unknown_system_and_unknown_project():
    assert "not found" in system_guard(systems_of(FRAMEWORK), "Nope", [])["error"]["message"]
    error = system_guard(systems_of(FRAMEWORK), "sys-prod", ["ghost"])["error"]
    assert error["actualSystem"] is None


def test_overview_keeps_ic_numbers_and_reports_scope():
    out = build_overview(IC_RESULT, "US/Eastern", top_n=5)
    assert out["scope"]["partial"] is True
    assert out["scope"]["window_clamped_to_days"] == 30
    assert out["scope"]["instances_scanned"] == 9 and out["scope"]["instances_total"] == 12
    assert out["scope"]["not_assessable"][0]["project"] == "prod-k8s-replicas"
    assert out["totals"]["memory_reclaimable_gib"] == 467.4 or out["totals"][
        "memory_reclaimable_gib"] == 467.5
    # Every sized row that needs a change, scale-ups first; OK rows and host pools stay out.
    assert [r["workload"] for r in out["workloads"]] == ["predictiontimelineworker",
                                                         "causalworker"]
    needs = out["workloads"]
    assert needs[0]["cpu_at_limit"] is True and needs[0]["cpu_proposed_cores"] == 8.8
    assert needs[0]["sampled"] == "sized from 2 of 4 instances"
    # CPU-bound with memory in use: no memory change is proposed.
    assert "memory_proposed_gib" not in needs[0]
    assert out["by_label"]["Scale down"] == {"workloads": 1, "memory_reclaimable_gib": 43.04}
    assert out["by_label"]["OK"]["workloads"] == 2
    assert [r["workload"] for r in out["cpu"]["at_limit"]] == ["predictiontimelineworker"]
    assert [r["workload"] for r in out["cpu"]["idle"]] == ["cron"]
    assert out["fewer_replicas_candidates"][0]["replicas_proposed"] == 2.0
    pool = out["host_pools"][0]
    assert pool["workload"] == "k8s Hosts" and pool["memory_capacity_gib"] == 48.0
    assert pool["reclaimable_workload_memory_in_hosts"] == 0.9
    assert out["exact_values"][0]["by_label"] == out["by_label"]
    assert out["exact_values"][0]["capacity_totals"] == out["totals"]
    assert out["projects"][0]["units_assumed"] == {"Memory": "read as an absolute amount"}
    assert out["projects"][0]["ambiguous_metrics"] is None
    assert "$" not in json.dumps(out)


def test_overview_of_a_large_system_stays_under_the_chat_result_limit():
    hosts = [{"component": f"host-{i}", "replicas": 1.0, "instanceCount": 1, "instancesRead": 1,
              "usage": {"memoryAvgPercent": 20.0, "memoryP95Percent": float(i % 90),
                        "cpuAvgPercent": 10.0, "cpuP95Percent": 30.0},
              "recommendation": {"tier": "B", "label": "OK", "action": "No change needed " * 5,
                                 "memoryReclaimableMiB": 0.0, "memoryCapacityMiB": 49152.0}}
             for i in range(300)]
    pods = [_row(f"workload-with-a-long-name-{i}", "Scale up", 28672.0, 27000.5, 33750.0, 0.0,
                 usage={"cpuP95Cores": 7.0, "cpuP95Percent": 100.0, "memoryP95Percent": 91.2,
                        "memoryAvgPercent": 80.1, "memoryPeakPercent": 94.2},
                 recommendation={"cpuAtLimit": True, "cpuLimitCores": 7.0, "cpuProposedCores": 8.8,
                                 "memoryAtRisk": True, "action": "Raise the memory request " * 5},
                 instancesRead=2)
            for i in range(300)]
    big = dict(IC_RESULT, projects=[dict(IC_RESULT["projects"][0], workloads=pods),
                                    dict(IC_RESULT["projects"][1], workloads=hosts)])
    assert len(json.dumps(build_overview(big, "US/Eastern", capacity_tools._MAX_TOP_N))) < 80000
    out = build_overview(big, "US/Eastern", top_n=10)
    assert len(json.dumps(out)) < 70000
    assert len(out["workloads"]) == 50 and out["workloads_not_shown"] == 250
    assert len(out["cpu"]["at_limit"]) == 10 and out["cpu"]["at_limit_not_shown"] == 290
    assert len(out["host_pools"]) == 10 and out["host_pools_not_shown"] == 290
    assert out["host_pools"][0]["memory_p95_percent"] == 89.0


def test_rightsizing_rows_are_ic_values_with_ok_rows_counted():
    out = build_rightsizing(IC_RESULT, "US/Eastern", include_ok=False)
    assert out["label_counts"] == {"Scale down": 1, "Scale up": 1, "OK": 2}
    assert out["rows_omitted_as_ok"] == 2
    causal = out["workloads"][0]
    assert causal["label"] == "Scale down"
    assert causal["memory_request_gib"] == 28.0
    assert causal["memory_peak_gib"] == 15.07
    assert causal["memory_proposed_gib"] == 18.84
    assert causal["memory_reclaimable_gib"] == 43.04
    assert "cpu_proposed_cores" not in causal
    # 4 replicas on average, 4 pods seen: the second number adds nothing.
    assert causal["replicas"] == 4.0 and "pods_seen" not in causal
    assert out["exact_values"][0]["memory_reclaimable_gib"] == 43.04
    assert len(build_rightsizing(IC_RESULT, "US/Eastern", include_ok=True)["workloads"]) == 4


class _Client:
    def __init__(self):
        self.calls = []

    async def get_system_framework(self):
        return FRAMEWORK

    async def get_capacity_stats(self, **kwargs):
        self.calls.append(kwargs)
        return {"status": "success", "data": IC_RESULT}


def test_tool_passes_system_owner_and_default_window(monkeypatch):
    client = _Client()
    monkeypatch.setattr(capacity_tools, "get_current_api_client", lambda: client)
    out = asyncio.run(capacity_tools.get_rightsizing_recommendations(
        "IF Prod System", "Prod Pods"))
    assert out["status"] == "success"
    call = client.calls[0]
    assert (call["owner"], call["system_id"]) == ("user", "sys-prod")
    assert call["project_names"] == ["prod-k8s-metrics-6"]
    assert call["end_time_ms"] - call["start_time_ms"] >= 6 * 86400000


def test_tool_never_calls_ic_for_a_project_outside_the_system(monkeypatch):
    client = _Client()
    monkeypatch.setattr(capacity_tools, "get_current_api_client", lambda: client)
    out = asyncio.run(capacity_tools.get_capacity_overview(
        "IF Prod System", project_names=["eu-node-metrics"]))
    assert out["status"] == "error" and out["actualSystem"] == "EU-System"
    assert client.calls == []
