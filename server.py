"""Loki MCP server — read-only v1.

Exposes Loki / Thor (1mg logistics & operations) prod data as MCP tools.

All traffic goes through the same gateway the Thor admin UI uses:
  https://thor.1mg.com/1mg_api  -> proxies to loki (groot / bifrost / hubs).

Surfaces (read-only):
  - Orders : groot/v1/orders/*   (search, detail, timelines, reference enums)
  - Tasks  : groot/v1/tasks/*    (search, detail, reference enums)
  - Riders : bifrost/v1/riders/* (search, detail, hub_riders)
  - Hubs   : v1/hubs/*           (search, detail) -- needed to resolve hub_id

Auth:
  The Thor UI authenticates with the `authTokenThor` JWT (cookie). It is also
  accepted as the `Authorization` header. We send it both ways. The JWT is
  short-lived, so it is read fresh on every call -- refreshing never needs a
  restart. Resolution order:
    1. file at $LOKI_TOKEN_FILE (default: ~/.loki_token)
    2. env var LOKI_TOKEN (fallback)
  To refresh: copy the latest authTokenThor value from the browser (DevTools ->
  Application -> Cookies on thor.1mg.com) into ~/.loki_token.

Env vars:
  LOKI_TOKEN_FILE  path to token file (default ~/.loki_token)
  LOKI_TOKEN       authTokenThor JWT (fallback if no file)
  LOKI_BASE_URL    gateway base (default https://thor.1mg.com/1mg_api)
"""

import os
from typing import Any, Optional

import httpx
from fastmcp import FastMCP

mcp = FastMCP("loki")

BASE_URL = os.environ.get("LOKI_BASE_URL", "https://thor.1mg.com/1mg_api").rstrip("/")
TOKEN_FILE = os.path.expanduser(os.environ.get("LOKI_TOKEN_FILE", "~/.loki_token"))

# Static headers the Thor UI always sends. Without x-api-key the gateway 403s.
STATIC_HEADERS = {
    "accept": "application/json",
    "content-type": "application/json",
    "x-api-key": "1mg_client_access_key",
    "x-access-key": "1mg_client_access_key",
    "x-service-name": "1mg_reference_app",
    "x-service-version": "1.0.0",
    "x-platform": "Desktop-0.0.1",
    "hkp-platform": "Healthkartplus-0.0.1-Desktop",
    "origin": "https://thor.1mg.com",
    "user-agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36"
    ),
}

TIME_FMT_HINT = "Format: DD-MM-YYYY HH:mm:ss (e.g. 26-06-2026 09:00:00)."


def _token() -> str:
    """Read the authTokenThor JWT fresh on every call. File first, then env."""
    if os.path.isfile(TOKEN_FILE):
        tok = open(TOKEN_FILE, encoding="utf-8").read().strip()
        if tok:
            return tok
    tok = os.environ.get("LOKI_TOKEN", "").strip()
    if tok:
        return tok
    raise RuntimeError(
        f"No Loki token found. Copy the `authTokenThor` cookie value from thor.1mg.com "
        f"into {TOKEN_FILE}, or set the LOKI_TOKEN env var. "
        "It is a short-lived JWT; refresh it when calls start returning 401/403."
    )


def _request(method: str, path: str, *, json_body: Optional[dict] = None,
             params: Optional[dict] = None) -> Any:
    """Call the Loki gateway and unwrap the standard response envelope.

    Envelope: {"data": ..., "is_success": bool, "status_code": int, "meta": {...},
               "error": {"message": ...}}. On failure we raise with the server's
    own message so the agent gets an actionable error.
    """
    token = _token()
    headers = {**STATIC_HEADERS, "Authorization": token}
    cookies = {"authTokenThor": token}
    url = f"{BASE_URL}/{path.lstrip('/')}"

    try:
        resp = httpx.request(
            method, url, headers=headers, cookies=cookies,
            json=json_body, params=params, timeout=30.0,
        )
    except httpx.RequestError as e:
        raise RuntimeError(f"Network error calling Loki ({url}): {e}") from e

    if resp.status_code in (401, 403):
        raise RuntimeError(
            f"Auth failed ({resp.status_code}). The authTokenThor JWT is likely expired. "
            f"Refresh it in {TOKEN_FILE} (copy a fresh value from thor.1mg.com cookies)."
        )

    try:
        body = resp.json()
    except ValueError:
        raise RuntimeError(f"Non-JSON response ({resp.status_code}) from {url}: {resp.text[:300]}")

    if isinstance(body, dict) and body.get("is_success") is False:
        err = body.get("error") or {}
        msg = err.get("message") if isinstance(err, dict) else err
        raise RuntimeError(f"Loki returned an error ({resp.status_code}): {msg}")

    if resp.status_code >= 400:
        raise RuntimeError(f"Loki HTTP {resp.status_code} from {url}: {str(body)[:300]}")

    # Return data + meta (meta carries pagination totals) when present.
    if isinstance(body, dict) and "data" in body:
        out = {"data": body["data"]}
        if body.get("meta") is not None:
            out["meta"] = body["meta"]
        return out
    return body


def _time_range(start: Optional[str], end: Optional[str]) -> Optional[dict]:
    if start or end:
        return {"start": start, "end": end}
    return None


def _clean(d: dict) -> dict:
    """Drop None / empty-list values so we only send filters the caller set."""
    return {k: v for k, v in d.items() if v not in (None, [], "")}


def _compact_hub(h: dict) -> dict:
    """Reduce a full hub object to the fields needed to identify/select it."""
    addr = h.get("address") or {}
    return {
        "id": h.get("id"),
        "name": h.get("name"),
        "code": h.get("code"),
        "type": h.get("type"),
        "status": h.get("status"),
        "business_client": h.get("business_client"),
        "city": addr.get("city"),
        "pincode": addr.get("pincode"),
        "latitude": addr.get("latitude"),
        "longitude": addr.get("longitude"),
    }


# --------------------------------------------------------------------------- #
# Reference / enumeration data
# --------------------------------------------------------------------------- #

_REFERENCE_PATHS = {
    "order_statuses": "groot/v1/orders/order_statuses",
    "order_types": "groot/v1/orders/types",
    "order_categories": "groot/v1/orders/category",
    "order_fulfilled_by": "groot/v1/orders/fulfilled_by",
    "order_business_types": "groot/v1/orders/business_types",
    "task_statuses": "groot/v1/tasks/task_statuses",
    "rider_statuses": "bifrost/v1/riders/statuses",
    "rider_types": "bifrost/v1/riders/rider_types",
}


@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_reference_data(kind: str) -> Any:
    """Fetch valid enumeration values used as filters across Loki.

    Use this to discover the allowed values for status/type/category/fulfilled_by
    filters before calling the search tools.

    Args:
        kind: One of: order_statuses, order_types, order_categories,
            order_fulfilled_by, order_business_types, task_statuses,
            rider_statuses, rider_types.
    """
    path = _REFERENCE_PATHS.get(kind)
    if not path:
        raise RuntimeError(
            f"Unknown kind '{kind}'. Valid options: {', '.join(sorted(_REFERENCE_PATHS))}."
        )
    return _request("GET", path)


# --------------------------------------------------------------------------- #
# Hubs  (resolve hub names/codes -> hub_id, which order/task search require)
# --------------------------------------------------------------------------- #

@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_search_hubs(
    query: Optional[str] = None,
    hub_type: Optional[str] = None,
    business_client: Optional[str] = None,
    status: Optional[str] = None,
    page: int = 1,
    per_page: int = 20,
    compact: bool = True,
    extra_filters: Optional[dict] = None,
) -> Any:
    """Search logistics hubs. Use this first to find a hub's id (a Mongo ObjectId
    string) when you only know its name/code -- order and task search require hub_id.

    Note on hub kinds: pharmacy delivery hubs are business_client="pharmacy"
    (types like RETAIL); diagnostics phlebo centers (PACs) are
    business_client="droplet", type="PAC". A "Sec-14 Gurgaon PAC" is therefore a
    droplet/PAC hub, not the same as the "sec_14_ggn_retail" pharmacy hub.

    IMPORTANT: the server DEFAULTS business_client to "pharmacy" when it is
    omitted, so a search for a diagnostics/phlebo hub returns nothing unless you
    pass business_client="droplet". `query` is a substring match over both name
    AND code, so short numeric queries (e.g. "14") also match hub codes.

    Args:
        query: Substring match on hub name OR code (sent as `name_code_query`).
        hub_type: Hub type filter, e.g. "PAC", "RETAIL".
        business_client: e.g. "pharmacy", "droplet".
        status: e.g. "active".
        page: 1-based page number.
        per_page: Page size (default 20).
        compact: If True (default) return only key fields per hub
            (id, name, code, type, status, business_client, city, lat/long).
            Set False for the full hub objects (large -- may overflow on big pages).
        extra_filters: Any additional raw filter fields to merge into the payload
            (e.g. {"name": "...", "code": "...", "vendor_code": "..."}).
    """
    payload = _clean({
        "name_code_query": query,
        "type": hub_type,
        "business_client": business_client,
        "status": status,
        "page": page,
        "per_page": per_page,
    })
    if extra_filters:
        payload.update(extra_filters)
    result = _request("POST", "v1/hubs/search", json_body=payload)
    if compact and isinstance(result.get("data"), dict):
        hubs = result["data"].get("hubs", [])
        result["data"]["hubs"] = [_compact_hub(h) for h in hubs]
    return result


@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_get_hub(hub_id: str) -> Any:
    """Get full detail for a single hub by its id (Mongo ObjectId string).

    Args:
        hub_id: The hub's id, e.g. "681100d59b423d7bd63adc4d".
    """
    return _request("GET", f"v1/hubs/{hub_id}")


# --------------------------------------------------------------------------- #
# Orders
# --------------------------------------------------------------------------- #

@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_search_orders(
    hub_id: list[str],
    order_id: Optional[str] = None,
    order_ids: Optional[list[str]] = None,
    status: Optional[list[str]] = None,
    sub_status: Optional[list[str]] = None,
    category: Optional[list[str]] = None,
    fulfilled_by: Optional[list[str]] = None,
    order_type: Optional[list[str]] = None,
    city: Optional[list[str]] = None,
    pincode: Optional[str] = None,
    rider_name: Optional[str] = None,
    rider_phone_number: Optional[str] = None,
    created_at_start: Optional[str] = None,
    created_at_end: Optional[str] = None,
    slot_start_from: Optional[str] = None,
    slot_start_to: Optional[str] = None,
    page: int = 1,
    per_page: int = 20,
    extra_filters: Optional[dict] = None,
) -> Any:
    """Search orders within one or more hubs. `hub_id` is REQUIRED by Loki -- use
    loki_search_hubs first if you only have a hub name. Returns a page of orders
    plus `meta.total_count`. Each row has both `id` (internal numeric id -- pass
    this to loki_get_order / loki_get_order_timelines) and `order_id` (the PO…
    display string).

    Use loki_reference_data for valid status/category/fulfilled_by values.
    Time filters use {start,end}. """ + TIME_FMT_HINT + """

    Args:
        hub_id: List of hub ids to search within (required, non-empty).
        order_id: Single order id substring/exact match.
        order_ids: Explicit list of order ids.
        status: Order statuses (see reference order_statuses).
        sub_status: Order sub-statuses.
        category: Order categories.
        fulfilled_by: e.g. ["inhouse"].
        order_type: Order types.
        city: City names.
        pincode: Drop pincode.
        rider_name / rider_phone_number: Assigned-rider filters.
        created_at_start / created_at_end: Order creation time window.
        slot_start_from / slot_start_to: Delivery slot start window.
        page / per_page: Pagination.
        extra_filters: Any additional raw filter fields to merge in.
    """
    if not hub_id:
        raise RuntimeError(
            "hub_id is required and must be non-empty. Use loki_search_hubs to find a hub id."
        )
    payload = _clean({
        "hub_id": hub_id,
        "order_id": order_id,
        "order_ids": order_ids,
        "status": status,
        "sub_status": sub_status,
        "category": category,
        "fulfilled_by": fulfilled_by,
        "type": order_type,
        "city": city,
        "pincode": pincode,
        "rider_name": rider_name,
        "rider_phone_number": rider_phone_number,
        "created_at": _time_range(created_at_start, created_at_end),
        "slot_start_time": _time_range(slot_start_from, slot_start_to),
        "page": page,
        "per_page": per_page,
    })
    if extra_filters:
        payload.update(extra_filters)
    return _request("POST", "groot/v1/orders/search", json_body=payload)


@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_get_order(order_id: str) -> Any:
    """Get full detail for a single order.

    IMPORTANT: this takes the order's *internal numeric id* (the `id` field
    returned by loki_search_orders, e.g. "29879321"), NOT the human-facing
    `order_id` / PO string (e.g. "PO17026268570467"). If you only have a PO
    string, run loki_search_orders (order_id=<PO>) first and read its `id`.

    Args:
        order_id: The internal numeric order id, as a string.
    """
    return _request("GET", f"groot/v1/orders/{order_id}")


@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_get_order_timelines(order_id: int) -> Any:
    """Get the status/event timeline for an order -- the chronological history of
    state changes. Useful for debugging "why is this order stuck/late".

    IMPORTANT: takes the order's *internal numeric id* (the `id` field from
    loki_search_orders, e.g. 29879321), NOT the PO… `order_id` string.

    Args:
        order_id: The internal numeric order id.
    """
    return _request("GET", f"groot/v1/orders/order_timelines/{order_id}")


# --------------------------------------------------------------------------- #
# Tasks (delivery/pickup tasks attached to orders)
# --------------------------------------------------------------------------- #

@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_search_tasks(
    hub_id: list[str],
    order_id: Optional[str] = None,
    status: Optional[list[str]] = None,
    fulfilled_by: Optional[list[str]] = None,
    sla_status: Optional[str] = None,
    name_query: Optional[str] = None,
    created_at_start: Optional[str] = None,
    created_at_end: Optional[str] = None,
    slot_start_from: Optional[str] = None,
    slot_start_to: Optional[str] = None,
    page: int = 1,
    per_page: int = 20,
    extra_filters: Optional[dict] = None,
) -> Any:
    """Search delivery/pickup tasks within one or more hubs. `hub_id` is REQUIRED.
    Tasks carry rider assignment, slot times, ETA and SLA status -- use this to
    track fulfilment of an order.

    Use loki_reference_data('task_statuses') for valid status values. """ + TIME_FMT_HINT + """

    Args:
        hub_id: List of hub ids (required, non-empty).
        order_id: Filter to a specific order.
        status: Task statuses.
        fulfilled_by: e.g. ["inhouse"].
        sla_status: SLA breach status filter.
        name_query: Free-text rider/customer name search.
        created_at_start / created_at_end: Task creation window.
        slot_start_from / slot_start_to: Slot start window.
        page / per_page: Pagination.
        extra_filters: Additional raw filter fields.
    """
    if not hub_id:
        raise RuntimeError(
            "hub_id is required and must be non-empty. Use loki_search_hubs to find a hub id."
        )
    payload = _clean({
        "hub_id": hub_id,
        "order_id": order_id,
        "status": status,
        "fulfilled_by": fulfilled_by,
        "sla_status": sla_status,
        "name_query": name_query,
        "created_at": _time_range(created_at_start, created_at_end),
        "slot_start_time": _time_range(slot_start_from, slot_start_to),
        "page": page,
        "per_page": per_page,
    })
    if extra_filters:
        payload.update(extra_filters)
    return _request("POST", "groot/v1/tasks/search", json_body=payload)


@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_get_task(task_id: str) -> Any:
    """Get full detail for a single task by its id.

    Args:
        task_id: The task id (string).
    """
    return _request("GET", f"groot/v1/tasks/{task_id}")


# --------------------------------------------------------------------------- #
# Riders
# --------------------------------------------------------------------------- #

@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_search_riders(
    query: Optional[str] = None,
    status: Optional[list[str]] = None,
    rider_type: Optional[list[str]] = None,
    page: int = 1,
    per_page: int = 20,
    extra_filters: Optional[dict] = None,
) -> Any:
    """Search riders (delivery agents / phlebos).

    Use loki_reference_data('rider_statuses' | 'rider_types') for valid values.

    Args:
        query: Free-text name/phone/code match (sent as `search_string`).
        status: Rider statuses.
        rider_type: Rider types, e.g. ["phlebo"].
        page / per_page: Pagination.
        extra_filters: Additional raw filter fields.
    """
    payload = _clean({
        "search_string": query,
        "status": status,
        "rider_type": rider_type,
        "page": page,
        "per_page": per_page,
    })
    if extra_filters:
        payload.update(extra_filters)
    return _request("POST", "bifrost/v1/riders/search", json_body=payload)


@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_get_rider(rider_id: int) -> Any:
    """Get full detail for a single rider by numeric id.

    Args:
        rider_id: The numeric rider id.
    """
    return _request("GET", f"bifrost/v1/riders/{rider_id}")


@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_get_hub_riders(hub_ids: list[str], rider_type: Optional[str] = None) -> Any:
    """List the riders attached to one or more hubs (optionally filtered by type).
    Useful to see who is available to fulfil orders at a hub.

    Args:
        hub_ids: List of hub ids (Mongo ObjectId strings).
        rider_type: Optional rider type filter, e.g. "phlebo".
    """
    payload = _clean({"hub_ids": hub_ids, "rider_type": rider_type})
    return _request("POST", "bifrost/v1/diagno/riders/hub_riders", json_body=payload)


# --------------------------------------------------------------------------- #
# Phlebo / rider day tracking & attendance
#   phlebo_id / rider_id here is the numeric rider id (e.g. 14037).
#   `date` is YYYY-MM-DD (e.g. "2026-06-24").
# --------------------------------------------------------------------------- #

@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_get_phlebo_day_metrics(phlebo_id: int, date: str) -> Any:
    """Daily summary KPIs for one phlebo/rider on a given date: Total Assigned,
    Completed, Cancelled, Total Distance (planned/actual), SLA Breach, Time, and
    Sequence edits. The fast "how did this rider's day go" snapshot.

    Args:
        phlebo_id: Numeric rider id (e.g. 14037).
        date: Day to report on, YYYY-MM-DD (e.g. "2026-06-24").
    """
    return _request(
        "POST", f"bifrost/v1/diagno/rider_daily_metrics/{phlebo_id}/metrics",
        json_body={"date": date},
    )


@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_get_phlebo_day_tasks(phlebo_id: int, date: str) -> Any:
    """The chronological day timeline for one phlebo/rider: shift start, login,
    and each task in expected sequence with status, group, SLA status and order
    timestamps. Use to debug a rider's route/sequence on a specific day.

    Args:
        phlebo_id: Numeric rider id (e.g. 14037).
        date: Day, YYYY-MM-DD.
    """
    return _request(
        "POST", f"groot/v1/diagno/riders/{phlebo_id}/tasks/search",
        json_body={"date": date},
    )


@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_get_phlebo_planned_route(phlebo_id: int, date: str) -> Any:
    """The planned route for a phlebo/rider on a date: ordered [lng,lat] waypoints
    plus order/home/hub locations. Compare with loki_get_phlebo_actual_route to
    spot route deviations.

    Args:
        phlebo_id: Numeric rider id.
        date: Day, YYYY-MM-DD.
    """
    return _request(
        "POST", f"bifrost/v1/diagno/riders/{phlebo_id}/planned_route",
        json_body={"date": date},
    )


@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_get_phlebo_actual_route(phlebo_id: int, date: str) -> Any:
    """The actual GPS location history for a phlebo/rider on a date: timestamped
    lat/long pings with speed, battery % and coolbox temperature. Use to verify
    where a rider actually went and device/coolbox health.

    Args:
        phlebo_id: Numeric rider id.
        date: Day, YYYY-MM-DD.
    """
    return _request(
        "POST", f"bifrost/v1/diagno/riders/{phlebo_id}/actual_route",
        json_body={"date": date},
    )


@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_search_phlebo_daily_metrics(
    hub_ids: list[str],
    date: str,
    page: int = 1,
    per_page: int = 20,
    extra_filters: Optional[dict] = None,
) -> Any:
    """List all phlebos/riders working a hub on a date with their live day-tracking
    row: status, availability, battery, lat/long, last_seen, tasks_assigned,
    orders_completed, attendance_status, coolbox temperature, idle/offline time.
    This is the "Track Phlebos" board for a hub+day.

    Args:
        hub_ids: Hub ids to list phlebos for (required, non-empty).
        date: Day, YYYY-MM-DD.
        page / per_page: Pagination.
        extra_filters: Additional raw filter fields (e.g. status, availability).
    """
    if not hub_ids:
        raise RuntimeError(
            "hub_ids is required and must be non-empty. Use loki_search_hubs to find hub ids."
        )
    payload = _clean({
        "hub_ids": hub_ids,
        "date": date,
        "page": page,
        "per_page": per_page,
    })
    if extra_filters:
        payload.update(extra_filters)
    return _request("POST", "bifrost/v1/diagno/rider_daily_metrics/search", json_body=payload)


@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_get_hub_attendance_metrics(hub_ids: list[str], date: str) -> Any:
    """Attendance roll-up for one or more hubs on a date: total_present / total_absent.

    Args:
        hub_ids: Hub ids (required, non-empty).
        date: Day, YYYY-MM-DD.
    """
    if not hub_ids:
        raise RuntimeError("hub_ids is required and must be non-empty.")
    return _request(
        "POST", "bifrost/v1/rider_daily_metrics/attendance_metrics",
        json_body={"hub_ids": hub_ids, "date": date},
    )


@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_get_rider_monthly_attendance(rider_id: int, month: int, year: int) -> Any:
    """A rider's day-by-day attendance for a month: per-date attendance_status
    (present/absent) and hours worked.

    Args:
        rider_id: Numeric rider id.
        month: Month number 1-12.
        year: Four-digit year, e.g. 2026.
    """
    return _request(
        "GET", f"bifrost/v1/riders/{rider_id}/monthly_attendance_metrics",
        params={"month": month, "year": year},
    )


if __name__ == "__main__":
    mcp.run()
