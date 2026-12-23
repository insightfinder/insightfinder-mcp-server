"""Narrow RCA evidence tools (II-26508)."""
import asyncio

from insightfinder_mcp_server.server.tools import rca_evidence_tools as t

MIN = 60 * 1000
END = 1797795000000  # 2026-12-20 19:30 owner wall clock
END_TEXT = "2026-12-20T19:30:00"  # the same time as the tools take it


class _Client:
    def __init__(self, events, truncated=False):
        self.events = events
        self.truncated = truncated
        self.calls = []

    async def get_rca_evidence(self, **kwargs):
        self.calls.append(kwargs)
        return {"status": "success", "total_matched": len(self.events),
                "truncated": self.truncated, "events": self.events}


def _patch(monkeypatch, events, truncated=False):
    client = _Client(events, truncated)
    monkeypatch.setattr(t, "_get_api_client", lambda: client)

    async def tz(name):
        return "UTC", name
    monkeypatch.setattr(t, "resolve_system_timezone", tz)
    return client


def _ev(minutes_before, instance="logtrainworker-app_insightfinder-logtrainworker-0",
        kind="loganomaly", pattern="p", content=None, component="logtrainworker"):
    return {"eventType": kind, "time": END - minutes_before * MIN, "endTime": END,
            "project": "PROD Pod Logs", "instance": instance, "component": component,
            "pattern": pattern, "score": 1.0, "isIncident": kind == "incident",
            "content": content}


def test_instance_events_default_window_and_types(monkeypatch):
    client = _patch(monkeypatch, [_ev(30, content="hello")])
    r = asyncio.run(t.get_instance_events("IF Prod", "insightfinder-logtrainworker-0", END_TEXT))
    call = client.calls[0]
    # strictly before end_time: the incident's own events are not its cause
    assert call["start_time_ms"] == END - 240 * MIN and call["end_time_ms"] == END - 1
    assert call["event_types"] == list(t.EVENT_TYPES)
    assert call["instance_name"] == "insightfinder-logtrainworker-0"
    assert r["events"][0]["minutes_before_end"] == 30
    assert r["events"][0]["content"] == "hello"


def test_bad_inputs(monkeypatch):
    _patch(monkeypatch, [])
    assert asyncio.run(t.get_instance_events("s", "i", END_TEXT, lookback_minutes=0))["status"] == "error"
    assert asyncio.run(t.get_instance_events("s", "i", END_TEXT, event_types=["trace"]))["status"] == "error"
    assert asyncio.run(t.get_restart_events("s", END_TEXT))["status"] == "error"
    assert asyncio.run(t.get_past_incidents("s", END_TEXT, days=8))["status"] == "error"


def test_component_events_summarised_per_instance(monkeypatch):
    _patch(monkeypatch, [_ev(50, instance="a"), _ev(40, instance="b"), _ev(10, instance="a")])
    r = asyncio.run(t.get_component_events("s", "logtrainworker", END_TEXT, limit=2))
    assert [(i["instance"], i["events"]) for i in r["instances"]] == [("a", 2), ("b", 1)]
    assert [e["minutes_before_end"] for e in r["latest_events"]] == [40, 10]


def test_restarts_grouped_into_bursts(monkeypatch):
    events = [
        _ev(120, instance="pod-a", content='{"reason":"Killing","note":"Stopping container"}'),
        _ev(117, instance="pod-a", content="INFO io.opentelemetry.javaagent - opentelemetry-javaagent - version 2"),
        _ev(60, instance="pod-a", content="Startup probe failed: context deadline exceeded"),
        _ev(118, instance="pod-b", content="[workerdrain] worker=pod-b draining"),
        _ev(30, instance="pod-b", content="ordinary log line"),
    ]
    client = _patch(monkeypatch, events)
    r = asyncio.run(t.get_restart_events("s", END_TEXT, component_name="logtrainworker"))
    assert client.calls[0]["event_types"] == ["loganomaly", "incident"]
    got = [(x["instance"], x["minutes_before_end"]) for x in r["restarts"]]
    assert got == [("pod-a", 120), ("pod-b", 118), ("pod-a", 60)]
    assert r["restarts"][0]["signals"] == ["Killing", "opentelemetry-javaagent"]


def test_oomkilled_incident_pattern_is_a_restart(monkeypatch):
    _patch(monkeypatch, [_ev(5, kind="incident", pattern="OOMKilled")])
    r = asyncio.run(t.get_restart_events("s", END_TEXT, instance_name="insightfinder-logtrainworker-0"))
    assert r["restarts"][0]["signals"] == ["OOMKilled"]


def test_change_events_only_deployments(monkeypatch):
    client = _patch(monkeypatch, [_ev(45, kind="deployment", instance="build-server", pattern="CORE")])
    r = asyncio.run(t.get_change_events("s", END_TEXT, lookback_minutes=60))
    assert client.calls[0]["event_types"] == ["deployment"]
    assert client.calls[0]["component_name"] is None  # changes are system-wide
    assert client.calls[0]["start_time_ms"] == END - 60 * MIN
    assert r["changes"][0]["minutes_before_end"] == 45


def test_past_incidents_repeats(monkeypatch):
    day = 24 * 60
    events = [_ev(day * k, kind="incident", pattern="MemoryUsage") for k in (1, 2, 3)]
    events.append(_ev(day + 300, kind="incident", pattern="OOMKilled"))
    _patch(monkeypatch, events)
    r = asyncio.run(t.get_past_incidents("s", END_TEXT, component_name="mcp-server"))
    assert r["repeats"]["count"] == 4
    assert r["repeats"]["by_pattern"] == {"MemoryUsage": 3, "OOMKilled": 1}
    assert r["repeats"]["at_same_clock_time"] == 3
    only = asyncio.run(t.get_past_incidents("s", END_TEXT, component_name="mcp-server", pattern="oomkilled"))
    assert only["repeats"]["count"] == 1


def test_api_error_passed_through(monkeypatch):
    client = _patch(monkeypatch, [])

    async def fail(**kwargs):
        return {"status": "error", "message": "API request failed: 400"}
    client.get_rca_evidence = fail
    assert asyncio.run(t.get_change_events("s", END_TEXT))["status"] == "error"


def test_event_types_as_string(monkeypatch):
    client = _patch(monkeypatch, [])
    asyncio.run(t.get_instance_events("s", "i", END_TEXT, event_types="incident, Deployment"))
    assert client.calls[0]["event_types"] == ["incident", "deployment"]


def _series(levels, start=END - 240 * MIN):
    """One point per minute, `levels` = one value per 10 minutes."""
    return [(start + (i * 10 + j) * MIN, v) for i, v in enumerate(levels) for j in range(10)]


def test_shift_start_found():
    levels = [30] * 12 + [12] * 12  # drop half way
    shape = t.describe_series(_series(levels), END - 240 * MIN, END)
    assert shape["level_before"] == 30 and shape["level_at_end"] == 12
    assert shape["shift_start"] == END - 120 * MIN
    assert shape["change_pct"] == -60.0


def test_no_shift_when_level_is_old():
    levels = [27, 28, 26, 29, 27, 28, 27, 26, 27, 28, 27, 26, 27, 28, 27, 26, 27, 28, 27, 26, 27, 28, 26, 21]
    shape = t.describe_series(_series(levels), END - 240 * MIN, END)
    # only the last 10 minutes dip: the shift starts there, not at an earlier restart
    assert shape["shift_start"] == END - 10 * MIN


def test_metric_shift_uses_container_when_pod_has_no_data(monkeypatch):
    class C:
        async def get_metric_data(self, project, instance, metrics, s, e, customer_name=None):
            if instance != "app_pod-0":
                return {"status": "success", "data": []}
            return {"status": "success", "data": [{"metricName": "MemoryUsage", "metricData": [
                {"timestmap": ts, "metricValue": v} for ts, v in _series([30] * 12 + [12] * 12, s)]}]}

        async def get_customer_name_for_project(self, project):
            return ("owner", project, project, ["other_pod-1", "app_pod-0"], "sys", {})
    monkeypatch.setattr(t, "_get_api_client", lambda: C())

    async def tz(name):
        return "UTC", name
    monkeypatch.setattr(t, "resolve_system_timezone", tz)
    r = asyncio.run(t.get_metric_shift("IF Prod System", "PROD Pod Metrics", "pod-0", "MemoryUsage", END_TEXT))
    assert r["status"] == "success" and r["instance"] == "app_pod-0"
    assert r["shift_minutes_before_end"] == 120 and r["same_hours_day_before"] == 12


def test_end_time_number_refused(monkeypatch):
    """A bare epoch is refused: a model once invented 1637533200 (2021) for a 2026 incident."""
    _patch(monkeypatch, [])
    r = asyncio.run(t.get_instance_events("s", "i", "1637533200"))
    assert r["status"] == "error" and "not a number" in r["message"]


def test_change_pct_from_zero_and_cap():
    """Like UIE (BaseLineDetectionChecker): a normal of 0 gives +/-1000, and +/-1000 is the cap."""
    assert t.change_pct(0, 209.5) == 1000.0 and t.change_pct(0, 0) == 0.0
    assert t.change_pct(1, 50) == 1000.0 and t.change_pct(30, 12) == -60.0


def test_shift_start_is_the_exact_minute():
    """A drop at minute 5 of a 10-minute bucket is reported at that minute, not at the bucket start."""
    start = END - 240 * MIN
    points = [(start + m * MIN, 28.3 if m < 125 else 10.2) for m in range(240)]
    shape = t.describe_series(points, start, END)
    assert shape["shift_start"] == start + 125 * MIN


def test_pinned_system_skips_the_system_search(monkeypatch):
    """GenAI's agent sends X-IF-System-Id and X-IF-Timezone: no search of the system list."""
    client = _Client([_ev(30)])
    monkeypatch.setattr(t, "_get_api_client", lambda: client)

    async def no_search(name):
        raise AssertionError("searched the system list")
    monkeypatch.setattr(t, "resolve_system_timezone", no_search)

    class _Req:
        headers = {"X-IF-System-Id": "e07f", "X-IF-Timezone": "UTC"}
    monkeypatch.setattr(t, "get_current_request", lambda: _Req())
    r = asyncio.run(t.get_instance_events("IF Prod", "insightfinder-logtrainworker-0", END_TEXT))
    assert r["status"] == "success"
    assert client.calls[0]["system_id"] == "e07f"
    assert client.calls[0]["start_time_ms"] == END - 240 * MIN


def test_without_both_headers_the_system_is_searched(monkeypatch):
    client = _patch(monkeypatch, [])

    class _Req:
        headers = {"X-IF-System-Id": "e07f"}
    monkeypatch.setattr(t, "get_current_request", lambda: _Req())
    asyncio.run(t.get_instance_events("IF Prod", "i", END_TEXT))
    assert client.calls[0]["system_id"] is None


def test_metric_data_with_an_owner_skips_the_project_search(monkeypatch):
    """The real client: with customer_name it queries at once, without the system-list search."""
    import httpx
    from insightfinder_mcp_server.api_client import insightfinder_client as ic
    client = ic.create_api_client(license_key="k", user_name="user", api_url="http://uie")

    async def no_search(name):
        raise AssertionError("searched the system list")
    monkeypatch.setattr(client, "get_customer_name_for_project", no_search)
    seen = {}

    async def get(self, url, params=None, headers=None, **kw):
        seen.update(params)
        return httpx.Response(200, json=[], request=httpx.Request("GET", url))
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    r = asyncio.run(client.get_metric_data("prod-k8s-metrics-6", "pod-2", ["MemoryUsage"], 1, 2,
                                           customer_name="user"))
    assert r["status"] == "success", r
    assert seen["customerName"] == "user" and seen["projectName"] == "prod-k8s-metrics-6"


def test_abnormal_since_uses_uie_normal_not_the_window():
    """#48: memory 18.8-19.9 for 4 h, UIE normal 26.9, incident value 13.0: beyond the midpoint
    (20.0) for the whole window, so the change is older than the window."""
    levels = [18.8] * 12 + [19.9] * 12
    r = t.abnormal_since(_series(levels), END - 240 * MIN, END, normal=26.9, value=13.0)
    assert r["since"] is None


def test_abnormal_since_finds_when_it_left_normal():
    levels = [30] * 12 + [12] * 12  # normal 30, incident value 10: left normal 2 h before
    r = t.abnormal_since(_series(levels), END - 240 * MIN, END, normal=30, value=10)
    assert r["since"] == END - 120 * MIN


def test_abnormal_since_at_the_incident_itself():
    levels = [30] * 24  # still normal until the end: it moved at the incident
    r = t.abnormal_since(_series(levels), END - 240 * MIN, END, normal=30, value=10)
    assert r["since"] == END


def test_metric_shift_judges_the_move_by_the_incident_record(monkeypatch):
    class C:
        async def get_metric_data(self, project, instance, metrics, s, e, customer_name=None):
            return {"status": "success", "data": [{"metricName": "MemoryUsage", "metricData": [
                {"timestmap": ts, "metricValue": v} for ts, v in _series([18.8] * 12 + [19.9] * 12, s)]}]}

        async def get_rca_evidence(self, **kw):
            assert kw["event_types"] == ["incident"] and kw["start_time_ms"] == END
            return {"status": "success", "events": [
                {"pattern": "MemoryUsage", "value": 13.03, "percentage": -51.6}]}
    monkeypatch.setattr(t, "_get_api_client", lambda: C())

    async def tz(name):
        return "UTC", name
    monkeypatch.setattr(t, "resolve_system_timezone", tz)
    r = asyncio.run(t.get_metric_shift("IF Prod System", "p", "pod-0", "MemoryUsage", END_TEXT))
    assert r["shift_basis"] == "uie_normal" and r["shift_start"] is None
    assert r["uie_normal"] == 26.92 and "whole window" in r["shift_note"]


def test_metric_metadata_still_finds_the_project_owner(monkeypatch):
    """get_metric_metadata has no owner argument: it must still search for the project."""
    import httpx
    from insightfinder_mcp_server.api_client import insightfinder_client as ic
    client = ic.create_api_client(license_key="k", user_name="user", api_url="http://uie")

    async def found(name):
        return ("owner", "real-p", "p", [], "sys", {})
    monkeypatch.setattr(client, "get_customer_name_for_project", found)
    seen = {}

    async def get(self, url, params=None, headers=None, **kw):
        seen.update(params)
        return httpx.Response(200, json=[], request=httpx.Request("GET", url))
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    asyncio.run(client.get_metric_metadata("p"))
    assert seen["customerName"] == "owner" and seen["projectName"] == "real-p"


def test_an_event_carries_the_instance_display_name_only_when_it_differs():
    e = {"time": 0, "instance": "kafka-controller-0", "instanceDisplayName": "kafka_kafka-controller-0"}
    assert t._event(e, "UTC", 0)["instance_display_name"] == "kafka_kafka-controller-0"
    assert "instance_display_name" not in t._event({**e, "instanceDisplayName": "kafka-controller-0"}, "UTC", 0)
    assert "instance_display_name" not in t._event({"time": 0, "instance": "x"}, "UTC", 0)
