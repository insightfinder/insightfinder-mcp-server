import asyncio
import httpx

from ..server.progress import report_progress
import json
import logging
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional
from urllib.parse import urlparse

from ..config.settings import settings

# Disable httpx info logging to reduce console output
logging.getLogger("httpx").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)



_SYSFRAME_TIMEOUT_S = 90.0  # systemframework is slow on large accounts
_CAPACITY_TIMEOUT_S = 240.0  # above InfrastructureCore's own 180 s budget


class InsightFinderAPIClient:
    """
    A client for interacting with the InsightFinder API.
    """
    def __init__(self, system_name: str, user_name: str, license_key: str, api_url: str = "https://app.insightfinder.com"):
        self.base_url = api_url.rstrip("/") if api_url else "https://app.insightfinder.com"
        self.system_name = system_name
        self.user_name = user_name
        self.license_key = license_key
        self.headers = {
            "X-User-Name": self.user_name,
            "X-License-Key": self.license_key
        }

    async def fetch_root_cause_analysis(
        self,
        root_cause_info_key: Dict[str, Any],
        customer_name: str
    ) -> Dict[str, Any]:
        """
        Fetch root cause analysis data for a specific incident.
        
        Args:
            root_cause_info_key: The rootCauseInfoKey object from the incident response
            customer_name: The customer/user name
            
        Returns:
            A dictionary containing the RCA chain data
        """
        api_path = "/api/v2/timeline-detail"
        url = f"{self.base_url}{api_path}"
        
        params = {
            "operation": "RCA",
            "customerName": customer_name,
            "queryString": json.dumps(root_cause_info_key)
        }
        
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    url,
                    params=params,
                    headers=self.headers
                )
                response.raise_for_status()
                return response.json()
        except Exception as e:
            logger.error(f"Error fetching root cause analysis: {str(e)}")
            raise

    async def fetch_incident_llm_summary(
        self,
        user_name: str,
        project_name: str,
        instance_name: str,
        timestamp: int,
        pattern_id: int,
        system_name: str,
        type_: int = 1
    ) -> Optional[str]:
        """The Root Cause Analysis section of the incident's LLM summary, or None.
        See fetch_incident_llm_result for the arguments."""
        result = await self.fetch_incident_llm_result(
            user_name, project_name, instance_name, timestamp, pattern_id, system_name, type_)
        return result.get("rca") if result else None

    async def fetch_incident_llm_result(
        self,
        user_name: str,
        project_name: str,
        instance_name: str,
        timestamp: int,
        pattern_id: int,
        system_name: str,
        type_: int = 1
    ) -> Optional[Dict[str, Any]]:
        """
        Fetch the pre-built LLM-generated incident summary from the open API endpoint.

        The same response carries the incident's on-call ARI report: when the incident has one,
        the backend puts it in `recommendation` with recommendationType "actionReport" (otherwise
        `recommendation` is the LLM's next steps, "nextSteps").

        Args:
            user_name: The incident owner's username
            project_name: The project name from incidentLLMKey
            instance_name: The instance name from incidentLLMKey
            timestamp: The incident timestamp (ms) from incidentLLMKey
            pattern_id: The pattern ID from incidentLLMKey
            system_name: The system ID (systemKey.systemName hash)
            type_: Always 1

        Returns:
            {"rca": Root Cause Analysis section (or the whole summary) | None,
             "ari_report": the on-call ARI report markdown | None,
             "next_steps": the LLM's next steps | None},
            or None if the endpoint returned nothing
        """
        api_path = "/api/v1/incident-llm-summary"
        url = f"{self.base_url}{api_path}"

        params = {
            "userName": user_name,
            "projectName": project_name,
            "instanceName": instance_name,
            "timestamp": timestamp,
            "systemName": system_name,
            "patternId": pattern_id,
            "type": type_
        }

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.get(url, params=params)
                response.raise_for_status()
                if not response.text or not response.text.strip():
                    return None
                try:
                    data = response.json()
                except Exception:
                    return None
                if not isinstance(data, dict):
                    return None
                response_text = (data.get("summary") or {}).get("response", "")
                rca = None
                if response_text:
                    # Extract only the Root Cause Analysis section
                    import re
                    rca_match = re.search(
                        r'\*\*Root Cause Analysis:\*\*\s*(.*?)(?=\n\*\*|\Z)',
                        response_text,
                        re.DOTALL
                    )
                    rca = rca_match.group(1).strip() if rca_match else response_text
                recommendation = data.get("recommendation") or {}
                rec_text = (recommendation.get("response") or "").strip() or None
                is_report = recommendation.get("recommendationType") == "actionReport"
                result = {
                    "rca": rca,
                    "ari_report": rec_text if is_report else None,
                    "next_steps": None if is_report else rec_text,
                }
                return result if any(result.values()) else None
        except Exception as e:
            logger.warning(f"Error fetching incident LLM summary: {str(e)}")
            return None

    async def fetch_recommendation(
        self,
        incident_llm_key: Dict[str, Any],
        customer_name: str
    ) -> Optional[Dict[str, Any]]:
        """
        Fetch recommendations for a specific incident.
        
        Args:
            incident_llm_key: The incidentLLMKey object from the incident response
            customer_name: The customer/user name
            
        Returns:
            A dictionary containing the recommendation data or None if not available
        """
        api_path = "/api/v2/timeline-detail"
        url = f"{self.base_url}{api_path}"
        
        params = {
            "operation": "Recommendation",
            "customerName": customer_name,
            "queryString": json.dumps(incident_llm_key)
        }
        
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    url,
                    params=params,
                    headers=self.headers
                )
                response.raise_for_status()
                # Defensive: check if response is empty or not JSON
                if not response.text or not response.text.strip():
                    logger.warning(f"Empty response when fetching recommendations for incidentLLMKey: {incident_llm_key}")
                    return None
                try:
                    data = response.json()
                except Exception as json_err:
                    logger.warning(f"Non-JSON response when fetching recommendations: {response.text[:200]}")
                    return None
                # print(f"[DEBUG] Recommendations fetched: {data.get('recommendation', {}).get('response')}")
                return data.get("recommendation", {}).get("response")
        except Exception as e:
            logger.warning(f"Error fetching recommendations: {str(e)}")
            return None

    async def _fetch_timeline_data(
        self,
        timeline_event_type: str,
        system_name: str,
        start_time_ms: int,
        end_time_ms: int
    ) -> Dict[str, Any]:
        """
        Generic method to fetch timeline data from the InsightFinder API.
        
        Args:
            timeline_event_type: The type of timeline event (incident, trace, loganomaly, metricanomaly, deployment)
            system_name: The name of the system to query
            start_time_ms: The start of the time window in milliseconds since epoch
            end_time_ms: The end of the time window in milliseconds since epoch
            
        Returns:
            A dictionary containing the API response data
        """
        api_path = "/api/v2/timeline"
        url = f"{self.base_url}{api_path}"
        
        params = {
            "systemName": system_name,
            "startTime": start_time_ms,
            "endTime": end_time_ms,
            "timelineEventType": timeline_event_type
        }
        if timeline_event_type == "incident":
            # Each incident's on-call ARI status (actionReportStatus) and, once Completed, its
            # report digest (actionReportDigest). Ignored by backends that predate it.
            params["includeAriReport"] = "true"

        print(f"Fetching {timeline_event_type} data for {system_name} from {self.base_url} with params: {params}")
        
        # Debug: Display human-readable time range (timestamps are wall-clock in owner timezone)
        start_time_readable = datetime.fromtimestamp(start_time_ms / 1000, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        end_time_readable = datetime.fromtimestamp(end_time_ms / 1000, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        print(f"DEBUG: Time range - Start: {start_time_readable}, End: {end_time_readable} (Owner Timezone)")

        # Basic input validation
        if not system_name or len(system_name) > 100:
            return {"status": "error", "message": "Invalid system_name"}
        
        if end_time_ms - start_time_ms > 365 * 24 * 60 * 60 * 1000:  # Max 1 year
            return {"status": "error", "message": "Time range too large (max 1 year)"}

        print(f"Fetching {timeline_event_type} data for {system_name} from {self.base_url} with params: {params}")

        async with httpx.AsyncClient(timeout=60.0) as client:  # Increased timeout to 60 seconds
            try:
                response = await client.get(url, params=params, headers=self.headers)
                response.raise_for_status()
                
                # Check response size (prevent large payloads)
                content_length = response.headers.get('content-length')
                if content_length and int(content_length) > 10 * 1024 * 1024:  # 10MB limit
                    return {"status": "error", "message": "Response too large"}
                
                # Parse JSON with error handling
                try:
                    raw_data = response.json()
                except (json.JSONDecodeError, ValueError) as json_err:
                    response_text = response.text[:200] if response.text else "Empty response"
                    logger.error(f"JSON parse error for {timeline_event_type}: {json_err}. Response: {response_text}")
                    return {"status": "error", "message": f"Invalid JSON response: {response_text}"}
                    
                timeline_list = raw_data.get("timelineList", [])
                consolidated_list = raw_data.get("consolidatedTimelineList", [])

                # Limit number of items to prevent memory issues
                if len(timeline_list) > 5000:
                    timeline_list = timeline_list[:5000]
                if len(consolidated_list) > 5000:
                    consolidated_list = consolidated_list[:5000]

                print(f"Successfully fetched {len(timeline_list)} {timeline_event_type} records for {system_name} ({len(consolidated_list)} consolidated)")

                return {
                    "status": "success",
                    "data": timeline_list,
                    "consolidated_data": consolidated_list,
                    "total_count": len(timeline_list),
                    "event_type": timeline_event_type
                }
            except httpx.HTTPStatusError as e:
                error_msg = f"API error {e.response.status_code} for {timeline_event_type}: {str(e)}"
                logger.error(error_msg)
                print(f"ERROR: {error_msg}")
                return {"status": "error", "message": f"API request failed: {e.response.status_code}"}
            except httpx.TimeoutException as e:
                error_msg = f"Timeout error for {timeline_event_type}: {str(e)}"
                logger.error(error_msg)
                print(f"ERROR: {error_msg}")
                return {"status": "error", "message": "Request timeout - API took too long to respond"}
            except httpx.RequestError as e:
                error_msg = f"Network error for {timeline_event_type}: {str(e)}"
                logger.error(error_msg)
                print(f"ERROR: {error_msg}")
                return {"status": "error", "message": f"Network error: {str(e)}"}
            except Exception as e:
                error_msg = f"Unexpected error in {timeline_event_type}: {str(e)}"
                logger.error(error_msg)
                print(f"ERROR: {error_msg}")
                return {"status": "error", "message": f"Internal error: {str(e)}"}

    # ------------------------------------------------------------------
    # Paged timeline API (license-key external endpoints)
    # ------------------------------------------------------------------

    TIMELINE_PAGE_SIZE = 1000

    @staticmethod
    def _progress_unit(timeline_event_type: str) -> str:
        return {"loganomaly": "log anomalies", "metricanomaly": "metric anomalies",
                "incident": "incidents", "trace": "traces", "deployment": "change events"
                }.get(timeline_event_type, "records")

    def _external_timeline_zone(self, system_id: str, zone_name: Optional[str]) -> str:
        return zone_name if zone_name else f"zone_{system_id}"

    async def get_timeline_index(
        self,
        customer_name: str,
        system_id: str,
        start_time_ms: int,
        end_time_ms: int,
        timeline_event_type: str,
        zone_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Fetch the per-day timeline index for a system from the external paged timeline API.

        Calls GET /api/external/v1/timeline/index. The response lists, for every day in the range
        that has data, the id chunks stored for that day. Use it to discover which days to page
        through with get_timeline_page.

        Returns:
            {"status": "success", "by_day": {day_ms: {...}}, "signatures": {...}}
            {"status": "empty"} when no day in the range has data (HTTP 404)
            {"status": "error", "message": ...} otherwise
        """
        url = f"{self.base_url}/api/external/v1/timeline/index"
        params = {
            "customerName": customer_name,
            "systemId": system_id,
            "startTime": start_time_ms,
            "endTime": end_time_ms,
            "eventType": timeline_event_type,
            "zoneName": self._external_timeline_zone(system_id, zone_name),
        }
        async with httpx.AsyncClient(timeout=60.0) as client:
            try:
                response = await client.get(url, params=params, headers=self.headers)
                # The backend answers 204 (ContentNotFound) when no day in the range has data.
                if response.status_code in (204, 404) or not response.content.strip():
                    return {"status": "empty", "by_day": {}, "signatures": {}}
                response.raise_for_status()
                raw = response.json()
                return {
                    "status": "success",
                    "by_day": raw.get("byDay", {}) or {},
                    "signatures": raw.get("signatures", {}) or {},
                }
            except httpx.HTTPStatusError as e:
                logger.error(f"timeline index API error {e.response.status_code}: {e}")
                return {"status": "error", "message": f"API request failed: {e.response.status_code}"}
            except httpx.RequestError as e:
                logger.error(f"timeline index network error: {e}")
                return {"status": "error", "message": f"Network error: {str(e)}"}
            except Exception as e:
                logger.error(f"timeline index unexpected error: {e}")
                return {"status": "error", "message": f"Internal error: {str(e)}"}

    async def get_timeline_page(
        self,
        customer_name: str,
        system_id: str,
        day_time_ms: int,
        timeline_event_type: str,
        page_number: int = 0,
        page_size: int = TIMELINE_PAGE_SIZE,
        zone_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Fetch one page of timelines for a single day from GET /api/external/v1/timeline/paged.

        Pages are ordered by timeline id (write order), not by time. page_size is clamped
        server-side to 1000.

        Returns:
            {"status": "success", "timelines": [...], "total_count": n, "page_number": p,
             "page_size": s, "page_numbers": [0, 1, ...]}
            {"status": "empty", "timelines": [], "total_count": 0, ...} when the day has no data
            {"status": "error", "message": ...} otherwise
        """
        url = f"{self.base_url}/api/external/v1/timeline/paged"
        params = {
            "customerName": customer_name,
            "systemId": system_id,
            "dayTimeMillis": day_time_ms,
            "eventType": timeline_event_type,
            "zoneName": self._external_timeline_zone(system_id, zone_name),
            "pageNumber": page_number,
            "pageSize": page_size,
        }
        async with httpx.AsyncClient(timeout=120.0) as client:
            try:
                response = await client.get(url, params=params, headers=self.headers)
                # 204 (ContentNotFound) when the day has no records for this event type.
                if response.status_code in (204, 404) or not response.content.strip():
                    return {"status": "empty", "timelines": [], "total_count": 0,
                            "page_number": page_number, "page_size": page_size, "page_numbers": []}
                response.raise_for_status()
                raw = response.json()
                return {
                    "status": "success",
                    "timelines": raw.get("timelines", []) or [],
                    "total_count": int(raw.get("totalCount", 0) or 0),
                    "page_number": int(raw.get("pageNumber", page_number)),
                    "page_size": int(raw.get("pageSize", page_size)),
                    "page_numbers": raw.get("pageNumbers", []) or [],
                }
            except httpx.HTTPStatusError as e:
                logger.error(f"timeline page API error {e.response.status_code}: {e}")
                return {"status": "error", "message": f"API request failed: {e.response.status_code}"}
            except httpx.TimeoutException:
                return {"status": "error", "message": "Request timeout - API took too long to respond"}
            except httpx.RequestError as e:
                logger.error(f"timeline page network error: {e}")
                return {"status": "error", "message": f"Network error: {str(e)}"}
            except Exception as e:
                logger.error(f"timeline page unexpected error: {e}")
                return {"status": "error", "message": f"Internal error: {str(e)}"}

    @staticmethod
    def _normalize_paged_timeline(record: Dict[str, Any], day_time_ms: int) -> Dict[str, Any]:
        """
        Map an AnomalyTimeLine record from the paged API onto the field names the unpaged
        /api/v2/timeline (TimelineBase) records use, so downstream tool code can treat both
        sources the same. Original fields are preserved; only missing aliases are added.
        """
        out = dict(record)
        if "timestamp" not in out and out.get("startTimestamp") is not None:
            out["timestamp"] = out["startTimestamp"]
        if "endTime" not in out and out.get("endTimestamp") is not None:
            out["endTime"] = out["endTimestamp"]
        if not out.get("instanceName"):
            out["instanceName"] = (out.get("realInstanceName") or out.get("anomalyLogInstance")
                                   or out.get("projectInstanceName") or "")
        if "zoneName" not in out and out.get("zone") is not None:
            out["zoneName"] = out["zone"]
        if "anomalyScore" not in out and out.get("averageAnomalyScore") is not None:
            out["anomalyScore"] = out["averageAnomalyScore"]
        if "projectDisplayName" not in out and out.get("projectName"):
            # The paged store only carries the internal project name.
            out["projectDisplayName"] = out["projectName"]
        if "isIncident" not in out:
            out["isIncident"] = str(out.get("timeLineType", "")).lower() == "incident"
        out["_dayTimeMillis"] = day_time_ms
        return out

    # The backend serializes page loads (4 concurrent pages took 22-78 s each vs 8-14 s alone),
    # so pages are fetched one at a time by default; this also keeps progress reports in order.
    TIMELINE_PAGE_CONCURRENCY = 1

    async def get_timeline_all_paged(
        self,
        timeline_event_type: str,
        customer_name: str,
        system_id: str,
        start_time_ms: int,
        end_time_ms: int,
        zone_name: Optional[str] = None,
        max_pages: int = 200,
        concurrency: int = TIMELINE_PAGE_CONCURRENCY,
    ) -> Dict[str, Any]:
        """
        Fetch every timeline of one event type for a system over a range, using the external
        paged API: one index call, then a page loop per populated day. Page 0 of each day is
        fetched first (it carries the page list); the remaining pages of all days are fetched
        concurrently, `concurrency` at a time. Records are merged and de-duplicated by
        (day, id). There is no record-count or byte-size cap on this path.

        Returns the same shape as _fetch_timeline_data plus:
            "source": "paged", "days": [day_ms...], "pages_fetched": n,
            "total_count_by_day": {day_ms: totalCount}
        """
        if end_time_ms - start_time_ms > 365 * 24 * 60 * 60 * 1000:
            return {"status": "error", "message": "Time range too large (max 1 year)"}

        index = await self.get_timeline_index(customer_name, system_id, start_time_ms,
                                              end_time_ms, timeline_event_type, zone_name)
        if index["status"] == "error":
            return index
        if index["status"] == "empty":
            return {"status": "success", "data": [], "consolidated_data": [], "total_count": 0,
                    "event_type": timeline_event_type, "source": "paged", "days": [],
                    "pages_fetched": 0, "total_count_by_day": {}}

        days = sorted(int(d) for d in index["by_day"].keys())
        merged: Dict[Any, Dict[str, Any]] = {}
        total_by_day: Dict[int, int] = {}
        pages_fetched = 0
        sem = asyncio.Semaphore(max(1, concurrency))

        async def fetch(day_ms: int, page_number: int) -> Dict[str, Any]:
            async with sem:
                page = await self.get_timeline_page(customer_name, system_id, day_ms,
                                                    timeline_event_type, page_number,
                                                    self.TIMELINE_PAGE_SIZE, zone_name)
            page["_day"] = day_ms
            page["_page"] = page_number
            return page

        def absorb(page: Dict[str, Any]) -> None:
            day_ms = page["_day"]
            total_by_day[day_ms] = max(total_by_day.get(day_ms, 0), page.get("total_count", 0))
            for rec in page.get("timelines", []):
                rec_id = rec.get("id")
                key = (day_ms, rec_id) if rec_id is not None else (day_ms, id(rec))
                merged[key] = self._normalize_paged_timeline(rec, day_ms)

        unit = self._progress_unit(timeline_event_type)
        report_progress(f"Found {len(days)} day(s) with {unit}; fetching the first page of each",
                        stage="index", days=len(days))

        # Round 1: page 0 of every day (concurrent) — tells us how many pages each day has.
        first_pages = await asyncio.gather(*(fetch(d, 0) for d in days))
        remaining: List[tuple] = []
        for page in first_pages:
            if page["status"] == "error":
                page["partial_data"] = list(merged.values())
                page["pages_fetched"] = pages_fetched
                return page
            pages_fetched += 1
            absorb(page)
            page_numbers = page.get("page_numbers") or []
            last_page = min(max(page_numbers) if page_numbers else 0, max_pages - 1)
            remaining.extend((page["_day"], n) for n in range(1, last_page + 1))
        expected_total = sum(total_by_day.values())
        total_pages = pages_fetched + len(remaining)
        report_progress(f"Fetching {unit}: page {pages_fetched} of {total_pages}",
                        current=len(merged), total=expected_total, stage="fetch",
                        page=pages_fetched, pages=total_pages)

        # Round 2: every other page of every day, `concurrency` at a time, reporting per page.
        if remaining:
            async def fetch_and_report(d: int, n: int) -> Dict[str, Any]:
                page = await fetch(d, n)
                if page["status"] != "error":
                    absorb(page)
                    nonlocal pages_fetched
                    pages_fetched += 1
                    report_progress(f"Fetching {unit}: page {pages_fetched} of {total_pages}",
                                    current=len(merged), total=expected_total, stage="fetch",
                                    page=pages_fetched, pages=total_pages)
                return page
            rest = await asyncio.gather(*(fetch_and_report(d, n) for d, n in remaining))
            for page in rest:
                if page["status"] == "error":
                    page["partial_data"] = list(merged.values())
                    page["pages_fetched"] = pages_fetched
                    return page

        data = list(merged.values())
        # Keep only records that overlap the requested range: the index is day-granular, so a
        # day at either edge can hold records outside a sub-day request.
        data = [r for r in data
                if r.get("timestamp") is None
                or (r.get("endTime") or r.get("timestamp")) >= start_time_ms
                and r.get("timestamp") <= end_time_ms]
        print(f"Paged fetch: {len(data)} {timeline_event_type} records for {system_id} "
              f"over {len(days)} day(s), {pages_fetched} page(s), concurrency {concurrency}")
        return {
            "status": "success",
            "data": data,
            "consolidated_data": [],
            "total_count": len(data),
            "event_type": timeline_event_type,
            "source": "paged",
            "days": days,
            "pages_fetched": pages_fetched,
            "total_count_by_day": total_by_day,
        }

    async def get_loganomaly_all(
        self,
        customer_name: str,
        system_id: str,
        start_time_ms: int,
        end_time_ms: int,
        zone_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Fetch every log anomaly for a system over a range via the paged API (no caps)."""
        return await self.get_timeline_all_paged("loganomaly", customer_name, system_id,
                                                 start_time_ms, end_time_ms, zone_name)

    async def get_incidents(
        self,
        system_name: str,
        start_time_ms: int,
        end_time_ms: int
    ) -> Dict[str, Any]:
        """
        Fetch incident timeline data from the InsightFinder API.
        
        Args:
            system_name: The name of the system to query
            start_time_ms: The start of the time window in milliseconds since epoch
            end_time_ms: The end of the time window in milliseconds since epoch
            
        Returns:
            A dictionary containing incident timeline data
        """
        return await self._fetch_timeline_data("incident", system_name, start_time_ms, end_time_ms)

    async def get_traces(
        self,
        system_name: str,
        start_time_ms: int,
        end_time_ms: int
    ) -> Dict[str, Any]:
        """
        Fetch trace timeline data from the InsightFinder API.
        
        Args:
            system_name: The name of the system to query
            start_time_ms: The start of the time window in milliseconds since epoch
            end_time_ms: The end of the time window in milliseconds since epoch
            
        Returns:
            A dictionary containing trace timeline data
        """
        return await self._fetch_timeline_data("trace", system_name, start_time_ms, end_time_ms)

    async def get_loganomaly(
        self,
        system_name: str,
        start_time_ms: int,
        end_time_ms: int
    ) -> Dict[str, Any]:
        """
        Fetch log anomaly timeline data from the InsightFinder API.
        
        Args:
            system_name: The name of the system to query
            start_time_ms: The start of the time window in milliseconds since epoch
            end_time_ms: The end of the time window in milliseconds since epoch
            
        Returns:
            A dictionary containing log anomaly timeline data
        """
        return await self._fetch_timeline_data("loganomaly", system_name, start_time_ms, end_time_ms)

    async def get_metricanomaly(
        self,
        system_name: str,
        start_time_ms: int,
        end_time_ms: int
    ) -> Dict[str, Any]:
        """
        Fetch metric anomaly timeline data from the InsightFinder API.
        
        Args:
            system_name: The name of the system to query
            start_time_ms: The start of the time window in milliseconds since epoch
            end_time_ms: The end of the time window in milliseconds since epoch
            
        Returns:
            A dictionary containing metric anomaly timeline data
        """
        result = await self._fetch_timeline_data("metricanomaly", system_name, start_time_ms, end_time_ms)
        return result

    async def get_deployment(
        self,
        system_name: str,
        start_time_ms: int,
        end_time_ms: int
    ) -> Dict[str, Any]:
        """
        Fetch deployment timeline data from the InsightFinder API.
        
        Args:
            system_name: The name of the system to query
            start_time_ms: The start of the time window in milliseconds since epoch
            end_time_ms: The end of the time window in milliseconds since epoch
            
        Returns:
            A dictionary containing deployment timeline data
        """
        return await self._fetch_timeline_data("deployment", system_name, start_time_ms, end_time_ms)
    
    async def get_servicenow_ticket_timeline(
        self,
        customer_name: str,
        system_name: str,
        ticket_number: str,
        start_time_ms: int,
        end_time_ms: int,
    ) -> Dict[str, Any]:
        """
        Find the change, problem or incident events of one ServiceNow ticket number, e.g.
        CHG0829429 or INC0012345.

        Calls GET /api/external/v1/servicenow-ticket-timeline (II-25447), which searches the days
        from `start_time_ms` to `end_time_ms` for the ticket. The backend has no default window.

        Returns:
            {"status": "success", "ticketNumber", "systemId", "timelines": [...]}, each timeline
                with dayTimeMillis, eventType, ticketNumber, hyperLink, projectName, instanceName,
                componentName, patternName, startTimestamp, endTimestamp, rawData (the content),
                source (servicenow / insightfinder) and, for incidents, incidentStatus
            {"status": "not_found"} when the ticket is not in the window (HTTP 204/404)
            {"status": "error", "message": ...} otherwise
        """
        url = f"{self.base_url}/api/external/v1/servicenow-ticket-timeline"
        params: Dict[str, Any] = {
            "customerName": customer_name,
            "systemName": system_name,
            "ticketNumber": ticket_number,
            "startTime": start_time_ms,
            "endTime": end_time_ms,
        }
        async with httpx.AsyncClient(timeout=60.0) as client:
            try:
                response = await client.get(url, params=params, headers=self.headers)
                if response.status_code in (204, 404) or not response.content.strip():
                    return {"status": "not_found", "ticketNumber": ticket_number}
                response.raise_for_status()
                raw = response.json()
                return {
                    "status": "success",
                    "ticketNumber": raw.get("ticketNumber", ticket_number),
                    "systemId": raw.get("systemId"),
                    "timelines": raw.get("timelines", []) or [],
                }
            except httpx.HTTPStatusError as e:
                detail = (e.response.text or "").strip()[:300]
                logger.error(f"servicenow ticket timeline API error {e.response.status_code}: {detail}")
                message = f"API request failed: {e.response.status_code}"
                return {"status": "error", "message": f"{message}: {detail}" if detail else message}
            except httpx.RequestError as e:
                logger.error(f"servicenow ticket timeline network error: {e}")
                return {"status": "error", "message": f"Network error: {str(e)}"}
            except Exception as e:
                logger.error(f"servicenow ticket timeline unexpected error: {e}")
                return {"status": "error", "message": f"Internal error: {str(e)}"}

    RCA_EVIDENCE_EVENT_TYPES = ("incident", "metricanomaly", "loganomaly", "deployment")

    async def get_rca_evidence(
        self,
        system_name: str,
        start_time_ms: int,
        end_time_ms: int,
        event_types: Optional[List[str]] = None,
        instance_name: Optional[str] = None,
        component_name: Optional[str] = None,
        limit: int = 200,
        system_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        The events of one instance or component in a range, filtered by UIE (II-26508).
        With `system_id`, UIE finds the system by its id (owned by this client's user) instead
        of searching display names.

        Calls GET /api/external/v1/rca-evidence. The range is at most 7 days; `instance_name`
        also matches the instance's containers (`<container>_<instance>`); `component_name` is
        exact. When more than `limit` events match (capped at 1000 by UIE), the latest are kept.

        Returns:
            {"status": "success", "total_matched": n, "truncated": bool, "events": [...]}, each
                event with eventType, time, endTime, project, instance, component, pattern,
                score, isIncident and, for log events, content (the first 300 characters)
            {"status": "error", "message": ...} otherwise
        """
        url = f"{self.base_url}/api/external/v1/rca-evidence"
        params: Dict[str, Any] = {"startTime": start_time_ms, "endTime": end_time_ms, "limit": limit}
        if system_id:
            params["systemId"] = system_id
        else:
            params["systemName"] = system_name
        if event_types:
            params["eventTypes"] = ",".join(event_types)
        if instance_name:
            params["instanceName"] = instance_name
        if component_name:
            params["componentName"] = component_name
        async with httpx.AsyncClient(timeout=120.0) as client:
            try:
                response = await client.get(url, params=params, headers=self.headers)
                response.raise_for_status()
                raw = response.json() if response.content.strip() else {}
                return {
                    "status": "success",
                    "total_matched": int(raw.get("totalMatched", 0) or 0),
                    "truncated": bool(raw.get("truncated", False)),
                    "events": raw.get("events", []) or [],
                }
            except httpx.HTTPStatusError as e:
                detail = (e.response.text or "").strip()[:300]
                logger.error(f"rca evidence API error {e.response.status_code}: {detail}")
                message = f"API request failed: {e.response.status_code}"
                return {"status": "error", "message": f"{message}: {detail}" if detail else message}
            except httpx.TimeoutException:
                return {"status": "error", "message": "Request timeout - API took too long to respond"}
            except httpx.RequestError as e:
                logger.error(f"rca evidence network error: {e}")
                return {"status": "error", "message": f"Network error: {str(e)}"}
            except Exception as e:
                logger.error(f"rca evidence unexpected error: {e}")
                return {"status": "error", "message": f"Internal error: {str(e)}"}

    async def predict_incidents(
        self,
        system_name: str,
        start_time_ms: int,
        end_time_ms: int
    ) -> dict:
        """
        Predict future incidents for a system in a given time window using the InsightFinder prediction API.
        Args:
            system_name (str): The name of the system to predict incidents for.
            start_time_ms (int): Start of the prediction window (owner timezone ms).
            end_time_ms (int): End of the prediction window (owner timezone ms).
        Returns:
            dict: API response containing predicted incidents (timelineList).
        """
        import httpx
        url = f"{self.base_url}/api/v2/timeline"
        params = {
            "systemName": system_name,
            "startTime": start_time_ms,
            "endTime": end_time_ms,
            "timelineEventType": "incident",
            "predict": "true"
        }
        
        start_time_readable = datetime.fromtimestamp(start_time_ms / 1000, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        end_time_readable = datetime.fromtimestamp(end_time_ms / 1000, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        print(f"DEBUG: Time range - Start: {start_time_readable}, End: {end_time_readable} (Owner Timezone)")

        # Basic input validation
        if not system_name or len(system_name) > 100:
            return {"status": "error", "message": "Invalid system_name"}
        
        if end_time_ms - start_time_ms > 365 * 24 * 60 * 60 * 1000:  # Max 1 year
            return {"status": "error", "message": "Time range too large (max 1 year)"}

        async with httpx.AsyncClient(timeout=30.0) as client:  # Shorter timeout
            try:
                response = await client.get(url, params=params, headers=self.headers)
                response.raise_for_status()
                
                # Check response size (prevent large payloads)
                content_length = response.headers.get('content-length')
                if content_length and int(content_length) > 10 * 1024 * 1024:  # 10MB limit
                    return {"status": "error", "message": "Response too large"}
                
                # Parse JSON with error handling
                try:
                    raw_data = response.json()
                except (json.JSONDecodeError, ValueError) as json_err:
                    response_text = response.text[:200] if response.text else "Empty response"
                    logger.error(f"JSON parse error for prediction api: {json_err}. Response: {response_text}")
                    return {"status": "error", "message": f"Invalid JSON response: {response_text}"}
                    
                timeline_list = raw_data.get("timelineList", [])
                
                # Limit number of items to prevent memory issues
                if len(timeline_list) > 5000:
                    timeline_list = timeline_list[:5000]
                
                return {
                    "status": "success", 
                    "data": timeline_list,
                    "total_count": len(timeline_list),
                    "event_type": "prediction"
                }
            except httpx.HTTPStatusError as e:
                logger.error(f"API error {e.response.status_code} for prediction api")
                return {"status": "error", "message": "API request failed"}
            except httpx.RequestError as e:
                logger.error(f"Network error for prediction api: {str(e)}")
                return {"status": "error", "message": "Network error"}
            except Exception as e:
                logger.error(f"Unexpected error: {str(e)}")
                return {"status": "error", "message": "Internal error"}

    async def resolve_system_key(self, system_name: str) -> Optional[str]:
        """
        Resolve a human-readable system display name to its internal system key hash.

        Searches both owned and shared systems. Returns the hash string used as
        systemKey/systemName in the addNewProject API, or None if not found.
        """
        url = f"{self.base_url}/api/external/v1/systemframework"
        params = {"customerName": self.user_name, "needDetail": "false", "tzOffset": "-18000000"}
        headers = {"X-User-Name": self.user_name, "X-API-Key": self.license_key}
        try:
            data = await self._fetch_system_framework(need_detail=False)
        except Exception as e:
            logger.error(f"resolve_system_key fetch error: {e}")
            return None

        def _search(arr: list) -> Optional[str]:
            for system_json in arr:
                try:
                    system_data = json.loads(system_json) if isinstance(system_json, str) else system_json
                    display_name = system_data.get("systemDisplayName", "")
                    systemKey_raw = system_data.get("systemKey", "{}")
                    if isinstance(systemKey_raw, str):
                        systemKey_data = json.loads(systemKey_raw)
                    else:
                        systemKey_data = systemKey_raw
                    key_hash = systemKey_data.get("systemName", "")
                    if (display_name.lower() == system_name.lower()
                            or key_hash.lower() == system_name.lower()):
                        return key_hash
                except Exception:
                    continue
            return None

        result = _search(data.get("ownSystemArr", []))
        if result:
            return result
        return _search(data.get("shareSystemArr", []))

    async def add_project_to_system(
        self,
        project_name: str,
        customer_name: str,
        system_key: str,
    ) -> Dict[str, Any]:
        """
        Move/assign a project to a system after it has been created via addproject.

        Must be POST form-data — GET silently no-ops on this endpoint.
        Both systemKey and systemName params are the same internal hash.
        """
        url = f"{self.base_url}/api/external/v1/systemframework"
        body = {
            "operation": "addNewProject",
            "projectName": project_name,
            "customerName": customer_name,
            "systemKey": system_key,
            "systemName": system_key,
        }
        headers = {"X-User-Name": self.user_name, "X-API-Key": self.license_key}
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(url, data=body, headers=headers)
                response.raise_for_status()
                data = response.json()
                self._forget_system_framework()
                return {"success": data.get("success", True), "data": data}
        except httpx.HTTPStatusError as e:
            logger.error(f"add_project_to_system HTTP error {e.response.status_code}")
            return {"success": False, "message": f"HTTP error {e.response.status_code}"}
        except Exception as e:
            logger.error(f"add_project_to_system error: {e}")
            return {"success": False, "message": str(e)}

    async def _fetch_system_framework(self, need_detail: bool) -> Dict[str, Any]:
        """The raw /api/external/v1/systemframework response, fetched at most once per client.

        A client is built per mcp-server request (create_api_client_from_request), so this is
        request-scoped: it removes the repeat fetches inside one tool call (timezone, project
        lookup, UI link; get_system_summary's five concurrent sub-calls) and never shares data
        across requests, users or tenants. Concurrent callers wait on the same fetch. The call
        is slow on large accounts (needDetail=true: ~23 s / 4 MB; false: ~10 s). Raises httpx
        errors like a direct request would; a failure is not kept."""
        import time as _time
        pending = getattr(self, "_sysframe_fetches", None)
        if pending is None:
            pending = self._sysframe_fetches = {}
        if need_detail not in pending:
            async def fetch() -> Dict[str, Any]:
                t0 = _time.monotonic()
                async with httpx.AsyncClient(timeout=_SYSFRAME_TIMEOUT_S) as client:
                    response = await client.get(
                        f"{self.base_url}/api/external/v1/systemframework",
                        params={"customerName": self.user_name,
                                "needDetail": "true" if need_detail else "false",
                                "tzOffset": "-18000000"},
                        headers={"X-User-Name": self.user_name, "X-API-Key": self.license_key})
                    response.raise_for_status()
                    # 204 (ContentNotFoundException) means the user has no systems at all.
                    data = {} if response.status_code == 204 else response.json()
                logger.info(f"systemframework needDetail={need_detail} fetched in "
                            f"{_time.monotonic() - t0:.1f}s")
                return data
            pending[need_detail] = asyncio.ensure_future(fetch())
        task = pending[need_detail]
        try:
            return await asyncio.shield(task)
        except BaseException:
            if task.done():
                pending.pop(need_detail, None)  # do not keep a failure
            raise

    def _forget_system_framework(self) -> None:
        """Drop this request's fetched framework (after a write that changes it)."""
        self._sysframe_fetches = {}

    async def get_project_system(self, project_name: str,
                                 owner: str) -> Optional[tuple[str, str, str, str]]:
        """(owner, raw projectName, projectDisplayName, system id) of ONE project, from
        /api/external/v1/loadProjectsMetaDataInfo (~0.2 s). Needs the raw project name and its
        owner, as timeline records and incidentLLMKey carry them; callers that only have a
        display name use get_customer_name_for_project (a scan of every system). None when the
        project is not found or not visible to this user."""
        if not project_name or not owner:
            return None
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.get(
                    f"{self.base_url}/api/external/v1/loadProjectsMetaDataInfo",
                    params={"projectList": json.dumps([{"projectName": project_name,
                                                        "customerName": owner}])},
                    headers={"X-User-Name": self.user_name, "X-API-Key": self.license_key})
                response.raise_for_status()
                data = response.json()
        except Exception as e:
            logger.warning(f"loadProjectsMetaDataInfo failed for {project_name}/{owner}: {e}")
            return None
        for meta in (data.get("data") or []) if isinstance(data, dict) else []:
            if isinstance(meta, dict) and meta.get("systemName"):
                return (meta.get("customerName") or owner, meta.get("projectName") or project_name,
                        meta.get("projectDisplayName") or "", meta["systemName"])
        return None

    async def get_system_framework(self) -> Dict[str, Any]:
        """
        Get the complete system framework data including all owned and shared systems.
        
        Returns:
            A dictionary containing:
            - status: "success" or "error"
            - ownSystemArr: Array of owned system JSON strings
            - shareSystemArr: Array of shared system JSON strings
        """
        api_path = "/api/external/v1/systemframework"
        url = f"{self.base_url}{api_path}"
        
        params = {
            "customerName": self.user_name,
            "needDetail": "false",
            "tzOffset": "-18000000"  # Default timezone offset
        }
        
        # Note: This API uses X-API-Key instead of X-License-Key
        framework_headers = {
            "X-User-Name": self.user_name,
            "X-API-Key": self.license_key
        }
        
        try:
            if True:  # shared, cached fetch (see _fetch_system_framework)
                data = await self._fetch_system_framework(need_detail=False)

                return {
                    "status": "success",
                    "ownSystemArr": data.get("ownSystemArr", []),
                    "shareSystemArr": data.get("shareSystemArr", [])
                }
                
        except httpx.HTTPStatusError as e:
            logger.error(f"API error {e.response.status_code} when fetching system framework")
            return {"status": "error", "message": f"API request failed with status {e.response.status_code}"}
        except httpx.RequestError as e:
            logger.error(f"Network error when fetching system framework: {str(e)}")
            return {"status": "error", "message": "Network error"}
        except Exception as e:
            logger.error(f"Unexpected error fetching system framework: {str(e)}")
            return {"status": "error", "message": f"Internal error: {str(e)}"}

    async def _get_external(self, path: str, params: Dict[str, Any], what: str) -> Dict[str, Any]:
        """GET an /api/external/v1 endpoint (X-API-Key auth). Returns {"status": "success",
        "data": <json>} or {"status": "error", "message", "http_status"?}."""
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                response = await client.get(
                    f"{self.base_url}{path}", params=params,
                    headers={"X-User-Name": self.user_name, "X-API-Key": self.license_key})
                response.raise_for_status()
                return {"status": "success",
                        "data": {} if response.status_code == 204 else response.json()}
        except httpx.HTTPStatusError as e:
            logger.error(f"API error {e.response.status_code} when fetching {what}")
            return {"status": "error", "http_status": e.response.status_code,
                    "message": f"API request failed with status {e.response.status_code}"}
        except httpx.RequestError as e:
            logger.error(f"Network error when fetching {what}: {str(e)}")
            return {"status": "error", "message": "Network error"}
        except Exception as e:
            logger.error(f"Unexpected error fetching {what}: {str(e)}")
            return {"status": "error", "message": f"Internal error: {str(e)}"}

    async def get_causal_group_candidates(self, owner: str, system_id: str) -> Dict[str, Any]:
        """Causal groups the dependency graph of one system can come from, as the UI's Service
        Map lists them: /api/external/v1/causalgroup?operation=candidates. data carries
        configuredCausalKey (the system's analysis group, may be null) and candidates
        [{causalKey, userName, causalName, correlationGroup, ...}]."""
        return await self._get_external(
            "/api/external/v1/causalgroup",
            {"operation": "candidates", "customerName": owner, "systemId": system_id},
            "causal group candidates")

    async def get_dependency_relation(self, causal_key: str, owner: str,
                                      zone: str = "ALL_ZONE") -> Dict[str, Any]:
        """Dependency edges of one causal group, as the UI's Dependency Graph tab reads them:
        /api/external/v1/dependencyrelation with hierarchical=true. data carries dependencyMap
        (one entry per zone: componentDependencyData, instanceDependencyData) and metaData."""
        return await self._get_external(
            "/api/external/v1/dependencyrelation",
            {"causalKey": causal_key, "customerName": owner, "causalZoneName": zone,
             "hierarchical": "true"},
            "dependency relations")

    async def fetch_instance_display_names(
        self,
        project_name: str,
        customer_name: str
    ) -> tuple[Dict[str, str], Dict[str, str]]:
        """
        Fetch instance display names for a project.

        Returns:
            Tuple of (display_to_real, real_to_display) where:
            - display_to_real: maps display name -> first real instance name in its instanceSet
            - real_to_display: maps each real instance name -> its display name
        """
        api_path = "/api/external/v1/instance-display-name"
        url = f"{self.base_url}{api_path}"

        request_list = json.dumps([{"projectName": project_name, "customerName": customer_name}])
        params = {
            "instanceDisplayNameRequestList": request_list,
            "tzOffset": "-14400000"
        }
        headers = {
            "X-User-Name": self.user_name,
            "X-API-Key": self.license_key
        }

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.get(url, params=params, headers=headers)
                response.raise_for_status()
                data = response.json()

            display_to_real: Dict[str, str] = {}
            real_to_display: Dict[str, str] = {}

            for entry in data:
                if not isinstance(entry, list) or len(entry) < 2:
                    continue
                display_name_entries = entry[1]
                if not isinstance(display_name_entries, list):
                    continue
                for item in display_name_entries:
                    display_name = item.get("instanceDisplayName", "")
                    instance_set = item.get("instanceSet", [])
                    if not display_name or not instance_set:
                        continue
                    if display_name not in display_to_real:
                        display_to_real[display_name] = instance_set[0]
                    for real_name in instance_set:
                        real_to_display[real_name] = display_name

            return display_to_real, real_to_display

        except Exception as e:
            logger.warning(f"Could not fetch instance display names for '{project_name}': {e}")
            return {}, {}

    async def get_customer_name_for_project(
        self,
        project_name: str
    ) -> Optional[tuple[str, str, str, List[str], str, Dict[str, str]]]:
        """
        Get the customer/user name, actual project name, and instance list for a specific project by querying the system framework.
        
        This is necessary because projects can be owned by different users or shared across users.
        The method searches through both owned and shared systems to find the project by matching
        against either projectName or projectDisplayName, and returns the correct userName, projectName, and available instances.
        
        Args:
            project_name: Name or display name of the project to find (matches projectName or projectDisplayName)
            
        Returns:
            Tuple of (customer_name, actual_project_name, instance_list) if found, or None if not found
            - customer_name: The userName that owns the project
            - actual_project_name: The actual projectName (not display name) to use in API calls
            - instance_list: List of available instance names for this project
            - system_id: The system id that contains this project
        """
        api_path = "/api/external/v1/systemframework"
        url = f"{self.base_url}{api_path}"
        
        params = {
            "customerName": self.user_name,
            "needDetail": "true",
            "tzOffset": "-18000000"  # Default timezone offset
        }
        
        # Note: This API uses X-API-Key instead of X-License-Key
        framework_headers = {
            "X-User-Name": self.user_name,
            "X-API-Key": self.license_key
        }
        
        print(f"DEBUG: Fetching system framework for project '{project_name}'")
        print(f"DEBUG: System framework URL: {url}")
        print(f"DEBUG: System framework params: {params}")
        
        try:
            if True:  # shared, cached fetch (see _fetch_system_framework)
                data = await self._fetch_system_framework(need_detail=True)

                # Search through owned systems
                for system_json in data.get("ownSystemArr", []):
                    try:
                        system_data = json.loads(system_json)
                        project_list_str = system_data.get("projectDetailsList", "[]")
                        project_list = json.loads(project_list_str)

                        systemKey_json = system_data.get("systemKey", "{}")
                        # Handle both dict and JSON string formats
                        if isinstance(systemKey_json, dict):
                            systemKey_data = systemKey_json
                        else:
                            systemKey_data = json.loads(systemKey_json)
                        system_id = systemKey_data.get("systemName", "")
                        
                        # Check each project in this system
                        for project in project_list:
                            # Match against both projectName and projectDisplayName (case-insensitive)
                            proj_name = project.get("projectName", "")
                            proj_display_name = project.get("projectDisplayName", "")
                            instance_list = project.get("instanceList", [])
                            
                            if (proj_name.lower() == project_name.lower() or
                                proj_display_name.lower() == project_name.lower()):
                                customer_name: str = str(project.get("userName", ""))
                                actual_project_name = proj_name  # Always use the actual projectName, not display name
                                display_to_real, real_to_display = await self.fetch_instance_display_names(actual_project_name, customer_name)
                                display_instance_list: List[str] = [real_to_display.get(str(inst), str(inst)) for inst in instance_list if inst is not None]
                                logger.info(f"Found project '{project_name}' (actual: '{actual_project_name}') owned by customer '{customer_name}' with {len(instance_list)} instances")
                                return (customer_name, actual_project_name, proj_display_name, display_instance_list, system_id, display_to_real)
                    except (json.JSONDecodeError, KeyError) as e:
                        logger.warning(f"Error parsing owned system data: {e}")
                        continue
                
                # Search through shared systems
                for system_json in data.get("shareSystemArr", []):
                    try:
                        system_data = json.loads(system_json)
                        project_list_str = system_data.get("projectDetailsList", "[]")
                        project_list = json.loads(project_list_str)

                        systemKey_json = system_data.get("systemKey", "{}")
                        # Handle both dict and JSON string formats
                        if isinstance(systemKey_json, dict):
                            systemKey_data = systemKey_json
                        else:
                            systemKey_data = json.loads(systemKey_json)
                        system_id = systemKey_data.get("systemName", "")

                        # Check each project in this system
                        for project in project_list:
                            # Match against both projectName and projectDisplayName (case-insensitive)
                            proj_name = project.get("projectName", "")
                            proj_display_name = project.get("projectDisplayName", "")
                            instance_list = project.get("instanceList", [])
                            
                            if (proj_name.lower() == project_name.lower() or
                                proj_display_name.lower() == project_name.lower()):
                                customer_name = str(project.get("userName", ""))
                                actual_project_name = proj_name  # Always use the actual projectName, not display name
                                display_to_real, real_to_display = await self.fetch_instance_display_names(actual_project_name, customer_name)
                                display_instance_list = [real_to_display.get(str(inst), str(inst)) for inst in instance_list if inst is not None]
                                logger.info(f"Found project '{project_name}' (actual: '{actual_project_name}') shared from customer '{customer_name}' with {len(instance_list)} instances")
                                return (customer_name, actual_project_name, proj_display_name, display_instance_list, system_id, display_to_real)
                    except (json.JSONDecodeError, KeyError) as e:
                        logger.warning(f"Error parsing shared system data: {e}")
                        continue
                
                logger.warning(f"Project '{project_name}' not found in system framework")
                return None
                
        except httpx.HTTPStatusError as e:
            logger.error(f"API error {e.response.status_code} when fetching system framework")
            return None
        except httpx.RequestError as e:
            logger.error(f"Network error when fetching system framework: {str(e)}")
            return None
        except Exception as e:
            logger.error(f"Unexpected error fetching system framework: {str(e)}")
            return None

    async def get_capacity_stats(
        self,
        owner: str,
        system_id: str,
        project_names: Optional[List[str]] = None,
        start_time_ms: Optional[int] = None,
        end_time_ms: Optional[int] = None,
        component_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Capacity statistics and right-sizing rows of a system's metric projects, computed by
        InfrastructureCore on demand (/api/v1/metric-stats-external). {"status", "data"}."""
        params: Dict[str, Any] = {"customerName": owner, "systemName": system_id}
        if project_names:
            params["projectNameList"] = json.dumps(project_names)
        if start_time_ms is not None and end_time_ms is not None:
            params["startTime"] = int(start_time_ms)
            params["endTime"] = int(end_time_ms)
        if component_name:
            params["componentName"] = component_name
        try:
            # InfrastructureCore gives itself a 180 s budget and answers partial past it.
            async with httpx.AsyncClient(timeout=_CAPACITY_TIMEOUT_S) as client:
                base_url = settings.INSIGHTFINDER_INTERNAL_API_URL or self.base_url
                response = await client.get(f"{base_url}/api/v1/metric-stats-external",
                                            params=params, headers=self.headers)
                response.raise_for_status()
                data = response.json()
        except httpx.HTTPStatusError as e:
            logger.error(f"metric-stats-external failed with status {e.response.status_code}")
            return {"status": "error",
                    "message": f"Capacity statistics request failed with status "
                               f"{e.response.status_code}: {e.response.text[:200]}"}
        except (httpx.RequestError, ValueError) as e:
            logger.error(f"metric-stats-external error: {e}")
            return {"status": "error", "message": "Capacity statistics request failed"}
        if not isinstance(data, dict):
            return {"status": "error", "message": "Unexpected capacity statistics response"}
        return {"status": "success", "data": data}

    async def get_metric_data(
        self,
        project_name: str,
        instance_name: str,
        metric_list: List[str],
        start_time_ms: int,
        end_time_ms: int,
        customer_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Fetch metric time-series data for specified metrics and instance.

        With `customer_name` (the project's owner), project_name and instance_name are taken as
        the real names and the project is not searched for in the system list (30 s for a user
        with hundreds of systems).
        
        Args:
            project_name: Name of the project to query
            instance_name: Name of the instance/host to query
            metric_list: List of metric names to fetch
            start_time_ms: Start timestamp in milliseconds
            end_time_ms: End timestamp in milliseconds
            
        Returns:
            A dictionary containing the API response with metric data
        """
        # Ensure timestamps are integers (they might come in as strings from JSON)
        start_time_ms = int(start_time_ms) if isinstance(start_time_ms, str) else start_time_ms
        end_time_ms = int(end_time_ms) if isinstance(end_time_ms, str) else end_time_ms
        
        api_path = "/api/v1/metricdataquery-external"
        url = f"{self.base_url}{api_path}"
        
        # Get the correct customer name and actual project name for this project
        project_info = None if customer_name else await self.get_customer_name_for_project(project_name)
        if customer_name:
            instance_list = []
            display_to_real_map = {}
        elif project_info:
            customer_name, actual_project_name, display_project_name, instance_list, system_id, display_to_real_map = project_info
            # Use the actual project name returned from the API (not the display name)
            project_name = actual_project_name
        else:
            logger.warning(f"Could not find owner for project '{project_name}', falling back to self.user_name")
            customer_name = self.user_name
            instance_list = []
            display_to_real_map = {}
            # Keep the provided project_name as fallback

        # Resolve display name -> real instance name for the API call
        real_instance_name = display_to_real_map.get(instance_name, instance_name)

        # Format metric list as JSON array string for URL parameter
        metric_list_json = json.dumps(metric_list)

        params = {
            "customerName": customer_name,
            "projectName": project_name,
            "instanceName": real_instance_name,
            "metricList": metric_list_json,
            "startTime": start_time_ms,
            "endTime": end_time_ms
        }
        
        logger.info(f"Fetching metric data for project={project_name}, instance={instance_name}, "
                   f"metrics={metric_list}, customer={customer_name}")
        
        # Debug: Display human-readable time range (timestamps are wall-clock in owner timezone)
        start_time_readable = datetime.fromtimestamp(start_time_ms / 1000, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        end_time_readable = datetime.fromtimestamp(end_time_ms / 1000, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        print(f"DEBUG: Metric data time range - Start: {start_time_readable}, End: {end_time_readable} (Owner Timezone)")
        # print(f"DEBUG: Metric data customer: {customer_name} (logged-in user: {self.user_name})")
        # print(f"DEBUG: Metric data API URL: {url}")
        # print(f"DEBUG: Metric data params: {params}")
        
        # Basic input validation
        if not project_name or not instance_name:
            return {"status": "error", "message": "project_name and instance_name are required"}
        
        if not metric_list or len(metric_list) == 0:
            return {"status": "error", "message": "metric_list must contain at least one metric"}
        
        # Validate instance name if we have the instance list (accepts display name or real name)
        real_names_set = set(display_to_real_map.values())
        if instance_list and instance_name not in instance_list and instance_name not in real_names_set:
            return {
                "status": "error",
                "message": f"Invalid instance_name '{instance_name}'. This instance is not available in project '{project_name}'.",
                "invalidInstance": instance_name,
                "availableInstances": instance_list[:50],  # Show first 50 available instances
                "totalAvailableInstances": len(instance_list),
                "hint": f"Use list_available_instances_for_project tool to see all {len(instance_list)} available instances for this project."
            }
        
        if end_time_ms - start_time_ms > 365 * 24 * 60 * 60 * 1000:  # Max 1 year
            return {"status": "error", "message": "Time range too large (max 1 year)"}
        
        try:
            # Build the full URL with query parameters
            from urllib.parse import urlencode
            query_string = urlencode(params)
            full_url = f"{url}?{query_string}"
            
            async with httpx.AsyncClient(timeout=60.0) as client:  # Longer timeout for potentially large data
                response = await client.get(
                    url,
                    params=params,
                    headers=self.headers
                )
                response.raise_for_status()
                
                # Check response size
                content_length = response.headers.get('content-length')
                if content_length and int(content_length) > 50 * 1024 * 1024:  # 50MB limit
                    return {"status": "error", "message": "Response too large (>50MB)"}
                
                # Parse JSON
                try:
                    raw_data = response.json()
                except (json.JSONDecodeError, ValueError) as json_err:
                    response_text = response.text[:200] if response.text else "Empty response"
                    logger.error(f"JSON parse error for metric data: {json_err}. Response: {response_text}")
                    return {"status": "error", "message": f"Invalid JSON response: {response_text}"}
                
                # Validate response structure
                if not isinstance(raw_data, list):
                    return {"status": "error", "message": "Unexpected response format (expected list)"}
                
                return {
                    "status": "success",
                    "data": raw_data,
                    "total_metrics": len(raw_data),
                    "url": full_url
                }
                
        except httpx.HTTPStatusError as e:
            logger.error(f"API error {e.response.status_code} for metric data query")
            return {"status": "error", "message": f"API request failed with status {e.response.status_code}"}
        except httpx.RequestError as e:
            logger.error(f"Network error for metric data query: {str(e)}")
            return {"status": "error", "message": "Network error"}
        except Exception as e:
            logger.error(f"Unexpected error fetching metric data: {str(e)}")
            return {"status": "error", "message": f"Internal error: {str(e)}"}

    async def get_metric_metadata(
        self,
        project_name: str
    ) -> Dict[str, Any]:
        """
        Fetch available metrics metadata for a project.
        
        Args:
            project_name: Name of the project to query
            
        Returns:
            A dictionary containing the API response with available metric list
        """
        api_path = "/api/v1/metricmetadata-external"
        url = f"{self.base_url}{api_path}"
        
        # Get the correct customer name and actual project name for this project
        project_info = await self.get_customer_name_for_project(project_name)
        if project_info:
            customer_name, actual_project_name, _, _, _, _ = project_info
            # Use the actual project name returned from the API (not the display name)
            project_name = actual_project_name
        else:
            logger.warning(f"Could not find owner for project '{project_name}', falling back to self.user_name")
            customer_name = self.user_name
            # Keep the provided project_name as fallback
        
        params = {
            "customerName": customer_name,
            "projectName": project_name
        }
        
        logger.info(f"Fetching metric metadata for project={project_name}, customer={customer_name}")
        
        # print(f"DEBUG: Metric metadata customer: {customer_name} (logged-in user: {self.user_name})")
        # print(f"DEBUG: Metric metadata API URL: {url}")
        # print(f"DEBUG: Metric metadata params: {params}")
        
        # Basic input validation
        if not project_name:
            return {"status": "error", "message": "project_name is required"}
        
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.get(
                    url,
                    params=params,
                    headers=self.headers
                )
                response.raise_for_status()
                
                # Parse JSON
                try:
                    raw_data = response.json()
                except (json.JSONDecodeError, ValueError) as json_err:
                    response_text = response.text[:200] if response.text else "Empty response"
                    logger.error(f"JSON parse error for metric metadata: {json_err}. Response: {response_text}")
                    return {"status": "error", "message": f"Invalid JSON response: {response_text}"}
                
                # Validate response structure
                if not isinstance(raw_data, dict):
                    return {"status": "error", "message": "Unexpected response format (expected dict)"}
                
                return {
                    "status": "success",
                    "data": raw_data
                }
                
        except httpx.HTTPStatusError as e:
            logger.error(f"API error {e.response.status_code} for metric metadata query")
            return {"status": "error", "message": f"API request failed with status {e.response.status_code}"}
        except httpx.RequestError as e:
            logger.error(f"Network error for metric metadata query: {str(e)}")
            return {"status": "error", "message": "Network error"}
        except Exception as e:
            logger.error(f"Unexpected error fetching metric metadata: {str(e)}")
            return {"status": "error", "message": f"Internal error: {str(e)}"}

    async def verify_cloudwatch_credentials(
        self,
        access_key: str,
        secret_key: str,
        region: str,
        instance_type: str,
        data_type: str,
        project_creation_type: str,
    ) -> Dict[str, Any]:
        url = f"{self.base_url}/api/external/v1/keyverify"
        params = {
            "accessKey": access_key,
            "secretKey": secret_key,
            "region": region,
            "instanceType": instance_type,
            "projectCreationType": project_creation_type,
            "dataType": data_type,
        }
        headers = {"X-User-Name": self.user_name, "X-API-Key": self.license_key}
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                response = await client.get(url, params=params, headers=headers)
                response.raise_for_status()
                return response.json()
        except httpx.HTTPStatusError as e:
            logger.error(f"keyverify HTTP error {e.response.status_code}")
            return {"success": False, "message": f"HTTP error {e.response.status_code}"}
        except Exception as e:
            logger.error(f"keyverify error: {e}")
            return {"success": False, "message": str(e)}

    async def create_cloudwatch_project(
        self,
        access_key: str,
        secret_key: str,
        region: str,
        project_name: str,
        data_type: str,
        project_creation_type: str,
        instance_type: str,
        new_instances: list,
        metrics: list,
        log_groups: list,
        system_name: str,
        sampling_interval: int,
        collection_interval: int,
        start_time_ms: Optional[int],
        end_time_ms: Optional[int],
    ) -> Dict[str, Any]:
        url = f"{self.base_url}/api/external/v1/addproject"
        body: Dict[str, str] = {
            "region": region,
            "newInstances": json.dumps(new_instances),
            "metrics": json.dumps(metrics),
            "kpiMetrics": "[]",
            "autoScalingGroup": "[]",
            "extraNamespace": "[]",
            "processPauseFlag": "true" if data_type in ("Log", "Alert") else "false",
            "logGroups": json.dumps(log_groups),
            "dataSource": "AWS CloudWatch",
            "operation": "register",
            "projectName": project_name,
            "dataType": data_type,
            "projectCreationType": project_creation_type,
            "instanceType": instance_type,
            "email": "",
            "accessKey": access_key,
            "secretKey": secret_key,
            "hasAgentData": "false",
            "samplingInterval": str(sampling_interval),
            "samplingIntervalInSeconds": str(sampling_interval),
            "collectionInterval": str(collection_interval),
            "collectionIntervalInSeconds": str(sampling_interval),
            "systemName": system_name,
        }
        if start_time_ms is not None:
            body["startTime"] = str(start_time_ms)
        if end_time_ms is not None:
            body["endTime"] = str(end_time_ms)

        headers = {"X-User-Name": self.user_name, "X-API-Key": self.license_key}
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                response = await client.post(url, data=body, headers=headers)
                response.raise_for_status()
                return response.json()
        except httpx.HTTPStatusError as e:
            logger.error(f"addproject HTTP error {e.response.status_code}")
            return {"success": False, "message": f"HTTP error {e.response.status_code}"}
        except Exception as e:
            logger.error(f"addproject error: {e}")
            return {"success": False, "message": str(e)}

    async def verify_datadog_credentials(
        self,
        app_key: str,
        api_key: str,
        site: str,
        data_type: str,
        project_creation_type: str,
    ) -> Dict[str, Any]:
        url = f"{self.base_url}/api/external/v1/keyverify"
        params = {
            "appkey": app_key,
            "apikey": api_key,
            "site": site,
            "projectCreationType": project_creation_type,
            "dataType": data_type,
        }
        headers = {"X-User-Name": self.user_name, "X-API-Key": self.license_key}
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                response = await client.get(url, params=params, headers=headers)
                response.raise_for_status()
                return response.json()
        except httpx.HTTPStatusError as e:
            logger.error(f"Datadog keyverify HTTP error {e.response.status_code}")
            return {"success": False, "message": f"HTTP error {e.response.status_code}"}
        except Exception as e:
            logger.error(f"Datadog keyverify error: {e}")
            return {"success": False, "message": str(e)}

    async def list_datadog_metrics(
        self,
        api_key: str,
        app_key: str,
        site: str,
        page: int,
        page_size: int,
        keyword_search: str,
        tz_offset: int,
    ) -> Dict[str, Any]:
        url = f"{self.base_url}/api/external/v1/datadogmetriclist"
        params = {
            "apiKey": api_key,
            "appKey": app_key,
            "site": site,
            "page": page,
            "pageSize": page_size,
            "keywordSearch": keyword_search,
            "tzOffset": tz_offset,
        }
        headers = {"X-User-Name": self.user_name, "X-API-Key": self.license_key}
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                response = await client.get(url, params=params, headers=headers)
                response.raise_for_status()
                return response.json()
        except httpx.HTTPStatusError as e:
            logger.error(f"Datadog metric list HTTP error {e.response.status_code}")
            return {"success": False, "message": f"HTTP error {e.response.status_code}"}
        except Exception as e:
            logger.error(f"Datadog metric list error: {e}")
            return {"success": False, "message": str(e)}

    async def create_datadog_project(
        self,
        app_key: str,
        api_key: str,
        site: str,
        project_name: str,
        data_type: str,
        project_creation_type: str,
        system_name: str,
        sampling_interval: int,
        start_time_ms: Optional[int],
        end_time_ms: Optional[int],
        # Metric-specific
        component_name: str = "",
        tags_expression: str = "",
        selected_metrics: Optional[list] = None,
        # Log-specific
        selected_fields: Optional[list] = None,
        component_fields: Optional[list] = None,
        instance_key: str = "",
        additional_query: str = "",
        additional_filter: Optional[list] = None,
        use_host_name: bool = False,
    ) -> Dict[str, Any]:
        url = f"{self.base_url}/api/external/v1/addproject"
        body: Dict[str, str] = {
            "site": site,
            "dataSource": "DataDog",
            "projectName": project_name,
            "dataType": data_type,
            "projectCreationType": project_creation_type,
            "appkey": app_key,
            "apikey": api_key,
            "operation": "register",
            "kpiMetrics": "[]",
            "metrics": json.dumps(selected_metrics or []),
            "samplingInterval": str(sampling_interval),
            "samplingIntervalInSeconds": str(sampling_interval),
            "systemName": system_name,
            "useHostName": str(use_host_name).lower(),
        }
        if start_time_ms is not None:
            body["startTime"] = str(start_time_ms)
        if end_time_ms is not None:
            body["endTime"] = str(end_time_ms)

        if data_type.lower() == "metric":
            body["componentName"] = component_name
            body["tagsExp"] = tags_expression
            body["fields"] = "[]"
            body["instanceKey"] = ""
            body["processPauseFlag"] = ""
            body["additionalFilter"] = "[]"
        else:
            body["fields"] = json.dumps(selected_fields or [])
            body["componentFields"] = json.dumps(component_fields or [])
            body["instanceKey"] = instance_key
            body["processPauseFlag"] = "true"
            body["additionalQuery"] = additional_query
            body["additionalFilter"] = json.dumps(additional_filter or [])

        headers = {"X-User-Name": self.user_name, "X-API-Key": self.license_key}
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                response = await client.post(url, data=body, headers=headers)
                response.raise_for_status()
                return response.json()
        except httpx.HTTPStatusError as e:
            logger.error(f"Datadog addproject HTTP error {e.response.status_code}")
            return {"success": False, "message": f"HTTP error {e.response.status_code}"}
        except Exception as e:
            logger.error(f"Datadog addproject error: {e}")
            return {"success": False, "message": str(e)}

    async def create_jira_ticket(
        self,
        customer_name: str,
        project_key: str,
        jira_assignee_id: str,
        jira_reporter_id: str,
        summary: str,
        project_name: str = "jira ticket created by mcp server",
        pattern_id: int = 0,
        anomaly_score: int = 0,
    raw_data: str = "",
    jira_issue_fields: str | Dict[str, Any] = '{"fixVersions":"10019"}'
    ) -> Dict[str, Any]:
        """Create a Jira ticket via InsightFinder jiraPostEvent endpoint.

        Args:
            customer_name: InsightFinder customer/user name (maps to customerName)
            project_key: Jira project key (projectKey)
            jira_assignee_id: Jira account id for assignee (jiraAssigneeId)
            jira_reporter_id: Jira account id for reporter (jiraReporterId)
            summary: Ticket summary/title (summary)
            project_name: InsightFinder projectName (default fixed string)
            pattern_id: Pattern identifier (patternId) default 0
            anomaly_score: Anomaly score (anomalyScore) default 0
            raw_data: Description/body text (rawData)

        Returns:
            Dict with status and response content.
        """
        api_path = "/api/v1/jiraPostEvent"
        url = f"{self.base_url}{api_path}"

        # Allow caller to pass jira_issue_fields either as JSON string or dict
        if isinstance(jira_issue_fields, dict):
            try:
                jira_issue_fields_str = json.dumps(jira_issue_fields, separators=(",", ":"))
            except Exception:
                jira_issue_fields_str = '{}'
        else:
            jira_issue_fields_str = jira_issue_fields

        params = {
            "projectKey": project_key,
            "jiraAssigneeId": jira_assignee_id,
            "jiraReporterId": jira_reporter_id,
            "jiraIssueFields": jira_issue_fields_str,
            "summary": summary,
            "customerName": customer_name,
            "projectName": project_name,
            "patternId": str(pattern_id),  # ensure string per API examples
            "anomalyScore": str(anomaly_score),
            "rawData": raw_data
        }

        # Allow optional issue fields extension through future parameter but keep simple now
        try:
            # Manual URL encoding to satisfy requirement of building full URL with query string
            from urllib.parse import urlencode
            query_string = urlencode(params, safe="")
            full_url = f"{url}?{query_string}"
            async with httpx.AsyncClient(timeout=30.0) as client:
                # Send as POST with all parameters in URL (no body) matching provided pattern
                response = await client.post(full_url, headers=self.headers)
                # Some older endpoints may return 200 even on logical failure; capture body
                text = response.text
                http_status_ok = True
                try:
                    response.raise_for_status()
                except Exception:
                    # We still attempt to parse body even if HTTP error
                    http_status_ok = False
                # Attempt JSON parse but fallback to raw text
                try:
                    body = response.json()
                except Exception:
                    body = {"raw": text}

                # Determine success strictly from the API's SUCCESS flag if present
                success_flag = None
                if isinstance(body, dict) and "SUCCESS" in body:
                    success_flag = bool(body.get("SUCCESS"))

                # Status precedence: use SUCCESS flag when available; otherwise fall back to HTTP status
                if success_flag is not None:
                    status = "success" if success_flag else "error"
                else:
                    status = "success" if http_status_ok else "error"

                return {
                    "status": status,
                    "success": success_flag if success_flag is not None else (True if status == "success" else False),
                    "response": body,
                    "http_status": response.status_code,
                }
        except Exception as e:
            logger.error(f"Error creating Jira ticket: {e}")
            return {"status": "error", "message": str(e)}

# Factory function to create API client instances with provided credentials
def create_api_client(license_key: str, user_name: str, system_name: Optional[str] = None, api_url: Optional[str] = None) -> InsightFinderAPIClient:
    """
    Create an InsightFinder API client instance with the provided credentials.
    
    Args:
        license_key: The InsightFinder license key (from HTTP header)
        user_name: The InsightFinder username (from HTTP header)  
        system_name: Optional system name (from HTTP header, not required)
        api_url: Optional API URL (defaults to settings.INSIGHTFINDER_API_URL)
    
    Returns:
        InsightFinderAPIClient instance configured with the provided credentials
    """
    return InsightFinderAPIClient(
        system_name=system_name or "",  # Not required for now
        user_name=user_name,
        license_key=license_key,
        api_url=api_url or settings.INSIGHTFINDER_API_URL
    )

# Legacy singleton instance - deprecated, tools should use create_api_client instead
# This is kept for backwards compatibility but will be removed
api_client = None  # No longer creating a singleton instance
