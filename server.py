"""Loki MCP server — read-only, DIAGNOSTICS (Droplet) focus.

Exposes 1mg *diagnostics* logistics (phlebo sample-collection ops) from Loki /
Thor as MCP tools. This is NOT the pharmacy delivery surface -- every order/task
tool targets the `diagno` endpoints. Diagnostics hubs are PACs (Phlebo Activity
Centers, business_client="droplet", type="PAC") and riders are phlebos.

All traffic goes through the same gateway the Thor admin UI uses:
  https://thor.1mg.com/1mg_api  -> proxies to loki (groot / bifrost / hubs).

Surfaces (read-only):
  - Orders   : groot/v1/diagno/orders/*    (search, count, detail, timelines)
  - Batches  : groot/v1/diagno/batches/*   (consignments: search, metrics, detail)
  - Phlebos  : bifrost/v1/diagno/* + groot/v1/diagno/riders/* (day-tracking, routes)
  - Riders   : bifrost/v1/riders/*         (search, detail -- shared infra)
  - Hubs     : v1/hubs/*                    (search/detail -- resolve PAC hub_id)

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


def _compact_order(o: dict) -> dict:
    """Reduce a full diagno order to key ops fields, dropping bulky line-item
    blobs and customer PII (name/email/phone/street are omitted on purpose)."""
    addr = o.get("address") or {}
    items = o.get("line_items") or []
    return {
        "id": o.get("id"),                       # numeric id -> get_order / timelines
        "order_id": o.get("order_id"),
        "external_order_id": o.get("external_order_id"),
        "status": o.get("status"),
        "sub_status": o.get("sub_status"),
        "amount_payable": o.get("amount_payable"),
        "slot_start": (o.get("slot") or {}).get("start"),
        "slot_end": (o.get("slot") or {}).get("end"),
        "tests": len(items),
        "test_names": [i.get("name", "").strip().split("||")[0].strip()
                       for i in items][:3],
        "city": addr.get("city"),
        "pincode": addr.get("pincode"),
        "rider_id": o.get("rider_id"),
        "rider_name": o.get("rider_name"),
    }


# --------------------------------------------------------------------------- #
# Reference / enumeration data (diagnostics)
# --------------------------------------------------------------------------- #

# Diagnostics order-status filter values used by diagno_status_query. These are a
# fixed UI vocabulary (not an API enum); "stagnant"/"delayed" are overlay flags.
_DIAGNO_ORDER_STATUSES = [
    "all", "placed", "ongoing", "completed",
    "rescheduled", "cancelled", "stagnant", "delayed",
]

_REFERENCE_PATHS = {
    "task_statuses": "groot/v1/diagno/tasks/task_statuses/",
    "rider_statuses": "bifrost/v1/riders/statuses",
    "rider_types": "bifrost/v1/riders/rider_types",
}


@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_reference_data(kind: str) -> Any:
    """Fetch valid enumeration values used as diagnostics filters.

    Use this to discover allowed status/type values before calling search tools.

    Args:
        kind: One of:
            order_statuses  -> diagno_status_query values for loki_search_orders
            task_statuses   -> phlebo task statuses
            rider_statuses  -> rider/phlebo statuses
            rider_types     -> rider types (e.g. phlebo, diagno_runner)
    """
    if kind == "order_statuses":
        return {"data": _DIAGNO_ORDER_STATUSES}
    path = _REFERENCE_PATHS.get(kind)
    if not path:
        valid = ["order_statuses", *sorted(_REFERENCE_PATHS)]
        raise RuntimeError(f"Unknown kind '{kind}'. Valid options: {', '.join(valid)}.")
    return _request("GET", path)


# --------------------------------------------------------------------------- #
# Hubs  (resolve PAC names/codes -> hub_id, which the diagno tools require)
# --------------------------------------------------------------------------- #

@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_search_hubs(
    query: Optional[str] = None,
    hub_type: Optional[str] = None,
    business_client: str = "droplet",
    status: Optional[str] = None,
    page: int = 1,
    per_page: int = 20,
    compact: bool = True,
    extra_filters: Optional[dict] = None,
) -> Any:
    """Find a diagnostics PAC's hub id (a Mongo ObjectId string) from its name/code.
    Order/batch/phlebo tools need this hub_id.

    This server defaults business_client to "droplet" (diagnostics PACs, type=
    "PAC"). A "Sec-14 Gurgaon PAC" is a droplet/PAC hub -- distinct from the
    pharmacy "sec_14_ggn_retail" hub. Pass business_client="pharmacy" only if you
    deliberately want pharmacy hubs.

    `query` is a substring match over both name AND code, so short numeric queries
    (e.g. "14") also match hub codes.

    Args:
        query: Substring match on hub name OR code (sent as `name_code_query`).
        hub_type: Hub type filter, e.g. "PAC".
        business_client: Defaults to "droplet" (diagnostics). Use "pharmacy" for
            pharmacy hubs.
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
    day_query: str,
    status: str = "all",
    rider_id: Optional[int] = None,
    order_ids: Optional[list[str]] = None,
    sub_status: Optional[list[str]] = None,
    slot_range_query: Optional[list[str]] = None,
    sort_keys: str = "-created_at",
    page: int = 1,
    per_page: int = 20,
    compact: bool = True,
    extra_filters: Optional[dict] = None,
) -> Any:
    """Search DIAGNOSTICS (phlebo sample-collection) orders for a PAC on a day.
    `hub_id` and `day_query` are REQUIRED -- resolve the PAC hub id with
    loki_search_hubs first. Returns a page of orders plus `meta.total_count`.

    Each row has `id` (numeric -> pass to loki_get_order / loki_get_order_timelines)
    and `order_id` (the NNN-NNN display id). Use loki_reference_data('order_statuses')
    for valid `status` values; loki_count_orders_by_status for the full breakdown.

    Args:
        hub_id: List of PAC hub ids (required, non-empty).
        day_query: The day, formatted DD/MM/YYYY (e.g. "24/06/2026").
        status: diagno_status_query -- one of all, placed, ongoing, completed,
            rescheduled, cancelled, stagnant, delayed (default "all").
        rider_id: Filter to one phlebo's orders.
        order_ids: Explicit diagno order ids (sent as diagno_order_ids).
        sub_status: Order sub-statuses.
        slot_range_query: Slot range filter (list of slot identifiers/times).
        sort_keys: Sort, default "-created_at".
        page / per_page: Pagination.
        compact: If True (default) return trimmed rows (no bulky line-items or
            customer PII). Set False for full raw orders.
        extra_filters: Additional raw filter fields to merge in.
    """
    if not hub_id:
        raise RuntimeError(
            "hub_id is required and must be non-empty. Use loki_search_hubs to find a PAC hub id."
        )
    payload = _clean({
        "hub_id": hub_id,
        "day_query": day_query,
        "diagno_status_query": status,
        "rider_id": rider_id,
        "diagno_order_ids": order_ids,
        "sub_status": sub_status,
        "slot_range_query": slot_range_query,
        "sort_keys": sort_keys,
        "page": page,
        "per_page": per_page,
    })
    if extra_filters:
        payload.update(extra_filters)
    result = _request("POST", "groot/v1/diagno/orders/search", json_body=payload)
    if compact and isinstance(result.get("data"), list):
        result["data"] = [_compact_order(o) for o in result["data"]]
    return result


@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_count_orders_by_status(hub_id: list[str], day_query: str) -> Any:
    """Diagnostics order counts by status for a PAC on a day -- the totals shown on
    the Track Orders tabs (all/placed/ongoing/completed/rescheduled/cancelled/
    stagnant/delayed). One number per status.

    Args:
        hub_id: List of PAC hub ids (required, non-empty).
        day_query: The day, DD/MM/YYYY (e.g. "24/06/2026").
    """
    if not hub_id:
        raise RuntimeError("hub_id is required and must be non-empty.")
    counts = {}
    for st in _DIAGNO_ORDER_STATUSES:
        res = _request(
            "POST", "groot/v1/diagno/orders/prefetch_order_count",
            json_body={"hub_id": hub_id, "day_query": day_query, "diagno_status_query": st},
        )
        counts[st] = res.get("data")
    return {"data": counts}


@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_get_order(order_id: str) -> Any:
    """Get full detail for a single DIAGNOSTICS order (line items / tests, slot,
    address, status, metadata/ETA).

    IMPORTANT: takes the order's *internal numeric id* (the `id` field from
    loki_search_orders, e.g. "30073686"), NOT the NNN-NNN `order_id` display
    string. If you only have the display id, run loki_search_orders first and
    read its `id`.

    Args:
        order_id: The internal numeric order id, as a string.
    """
    return _request("GET", f"groot/v1/diagno/orders/get_order_details/{order_id}")


@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_get_order_timelines(order_id: int) -> Any:
    """Get the status/event timeline for a DIAGNOSTICS order -- the date-keyed
    chronological history of state changes (placed -> assigned -> reached ->
    transacting -> completed, etc). Useful for debugging "why is this order
    stuck/late".

    IMPORTANT: takes the order's *internal numeric id* (the `id` field from
    loki_search_orders, e.g. 30073686), NOT the NNN-NNN `order_id` string.

    Args:
        order_id: The internal numeric order id.
    """
    return _request("GET", f"groot/v1/diagno/orders/order_timelines/{order_id}")


# --------------------------------------------------------------------------- #
# Batches / consignments (diagnostics)
#   `date` here is YYYY-MM-DD (NOTE: differs from order day_query DD/MM/YYYY).
# --------------------------------------------------------------------------- #

@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_search_batches(
    date: str,
    hub_name_query: Optional[str] = None,
    assignment_partner_query: Optional[str] = None,
    sort_keys: Optional[str] = None,
    page: int = 1,
    per_page: int = 20,
    extra_filters: Optional[dict] = None,
) -> Any:
    """Search diagnostics batches (sample consignments) for a day. Filter by hub
    name and/or assignment partner.

    Args:
        date: The day, YYYY-MM-DD (e.g. "2026-06-24"). NOTE: orders use DD/MM/YYYY
            (day_query) but batches use YYYY-MM-DD here.
        hub_name_query: Substring match on hub name.
        assignment_partner_query: Substring match on assignment partner.
        sort_keys: Optional sort.
        page / per_page: Pagination.
        extra_filters: Additional raw filter fields.
    """
    payload = _clean({
        "date": date,
        "hub_name_query": hub_name_query,
        "assignment_partner_query": assignment_partner_query,
        "sort_keys": sort_keys,
        "page": page,
        "per_page": per_page,
    })
    if extra_filters:
        payload.update(extra_filters)
    return _request("POST", "groot/v1/diagno/batches/search", json_body=payload)


@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_get_batch_metrics(date: str) -> Any:
    """Aggregate diagnostics batch metrics for a day (consignment roll-up).

    Args:
        date: The day, YYYY-MM-DD.
    """
    return _request("POST", "groot/v1/diagno/batches/metrics", json_body={"date": date})


@mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def loki_get_batch(batch_id: str) -> Any:
    """Get full detail for a single diagnostics batch, including its orders and
    each order's assigned_in_batch flag.

    Args:
        batch_id: The batch id.
    """
    return _request("GET", f"groot/v1/diagno/batches/{batch_id}")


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
