"""GA4 MCP Server — Google Analytics Data API for Lane SENSE layer.

Exposes GA4 reporting tools via MCP stdio transport. Auth via service account
(Phase 1) or OAuth refresh token (Phase 2). Includes rate limiting (token bucket)
and exponential backoff retry on 429/5xx errors.

Usage:
    python ga4_server.py                           # stdio MCP server
    GA4_CREDENTIALS_PATH=/path/to/sa.json python ga4_server.py
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import sentry_sdk
from mcp.server.fastmcp import FastMCP

# The heavy Google client libraries — especially `google.analytics.data_v1beta`
# (the generated gRPC/proto client) — are imported LAZILY via
# _ensure_google_imports(). At module top level they delayed the MCP stdio
# `initialize` handshake by tens of seconds under cold-start contention (≈10 sense
# MCP servers spawning at once on a 4-vCPU box), burning the sense agent's
# wall-clock budget before its first tool call (#2063). Deferring them lets
# FastMCP answer the handshake immediately; the cost moves to the first auth call,
# overlapping the agent's reasoning. Every tool calls `_get_credentials()` (the
# universal chokepoint) before constructing any GA4 type, so the loader there
# populates all names below in time.
BetaAnalyticsDataClient = None  # type: ignore[assignment]
DateRange = Dimension = Metric = MetricType = OrderBy = None  # type: ignore[assignment]
RunRealtimeReportRequest = RunReportRequest = RunReportResponse = None  # type: ignore[assignment]
DeadlineExceeded = GoogleAPICallError = InternalServerError = None  # type: ignore[assignment]
ResourceExhausted = ServiceUnavailable = TooManyRequests = None  # type: ignore[assignment]
service_account = None  # type: ignore[assignment]
_RETRYABLE: tuple = ()  # populated by _ensure_google_imports()
_GOOGLE_IMPORTS_READY: bool = False


def _ensure_google_imports() -> None:
    """Import the heavy Google client libraries on first use (idempotent).

    Called by `_get_credentials()` — which every tool path hits before building
    any GA4 request type or entering the retry wrapper — so all names below
    (including `_RETRYABLE`) are populated by the time they're referenced.
    """
    global BetaAnalyticsDataClient, DateRange, Dimension, Metric, MetricType, OrderBy
    global RunRealtimeReportRequest, RunReportRequest, RunReportResponse
    global DeadlineExceeded, GoogleAPICallError, InternalServerError
    global ResourceExhausted, ServiceUnavailable, TooManyRequests
    global service_account, _RETRYABLE, _GOOGLE_IMPORTS_READY
    if _GOOGLE_IMPORTS_READY:
        return
    from google.analytics.data_v1beta import BetaAnalyticsDataClient as _Client
    from google.analytics.data_v1beta import types as _types
    from google.api_core import exceptions as _exceptions
    from google.oauth2 import service_account as _service_account

    _DateRange = _types.DateRange
    _Dimension = _types.Dimension
    _Metric = _types.Metric
    _MetricType = _types.MetricType
    _OrderBy = _types.OrderBy
    _RunRealtimeReportRequest = _types.RunRealtimeReportRequest
    _RunReportRequest = _types.RunReportRequest
    _RunReportResponse = _types.RunReportResponse
    _DeadlineExceeded = _exceptions.DeadlineExceeded
    _GoogleAPICallError = _exceptions.GoogleAPICallError
    _InternalServerError = _exceptions.InternalServerError
    _ResourceExhausted = _exceptions.ResourceExhausted
    _ServiceUnavailable = _exceptions.ServiceUnavailable
    _TooManyRequests = _exceptions.TooManyRequests

    BetaAnalyticsDataClient = _Client
    DateRange, Dimension, Metric, MetricType, OrderBy = (
        _DateRange,
        _Dimension,
        _Metric,
        _MetricType,
        _OrderBy,
    )
    RunRealtimeReportRequest, RunReportRequest, RunReportResponse = (
        _RunRealtimeReportRequest,
        _RunReportRequest,
        _RunReportResponse,
    )
    DeadlineExceeded, GoogleAPICallError, InternalServerError = (
        _DeadlineExceeded,
        _GoogleAPICallError,
        _InternalServerError,
    )
    ResourceExhausted, ServiceUnavailable, TooManyRequests = (
        _ResourceExhausted,
        _ServiceUnavailable,
        _TooManyRequests,
    )
    service_account = _service_account
    _RETRYABLE = (
        TooManyRequests,
        ResourceExhausted,
        ServiceUnavailable,
        InternalServerError,
        DeadlineExceeded,
    )
    _GOOGLE_IMPORTS_READY = True


# Suppress noisy google client logs — some MCP hosts treat stderr as fatal.
logging.getLogger("google.auth").setLevel(logging.WARNING)
logging.getLogger("google.analytics").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

_SENTRY_TRACES_SAMPLE_RATE = float(os.getenv("SENTRY_TRACES_SAMPLE_RATE", "0.05"))

sentry_sdk.init(
    dsn=os.getenv("SENTRY_DSN") or None,
    environment=os.getenv("APP_ENV", "development"),
    release=os.getenv("GIT_SHA", "development"),
    traces_sample_rate=_SENTRY_TRACES_SAMPLE_RATE,
    send_default_pii=False,
)
# Constant `service` tag → attributable origin in the shared Sentry project
# (all services share one DSN). Global scope applies it to every event.
sentry_sdk.get_global_scope().set_tag("service", "ga4-mcp")

mcp = FastMCP("ga4-server")

# ── Configuration ────────────────────────────────────────────

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
GA4_CREDENTIALS_PATH = os.environ.get("GA4_CREDENTIALS_PATH")
POSSIBLE_CREDENTIAL_PATHS = [
    GA4_CREDENTIALS_PATH,
    os.environ.get("GSC_CREDENTIALS_PATH"),  # reuse GSC service account
    os.path.join(SCRIPT_DIR, "service_account_credentials.json"),
    os.path.join(os.getcwd(), "service_account_credentials.json"),
]

GA4_PROPERTY_ID = os.environ.get("GA4_PROPERTY_ID", "")

SCOPES = ["https://www.googleapis.com/auth/analytics.readonly"]


# ── Auth ─────────────────────────────────────────────────────


_cached_credentials: service_account.Credentials | None = None
_cached_client: BetaAnalyticsDataClient | None = None


def _get_credentials() -> service_account.Credentials:
    """Resolve and cache service account credentials from known paths."""
    global _cached_credentials
    _ensure_google_imports()
    if _cached_credentials is not None:
        return _cached_credentials
    for cred_path in POSSIBLE_CREDENTIAL_PATHS:
        if cred_path and os.path.exists(cred_path):
            try:
                _cached_credentials = (
                    service_account.Credentials.from_service_account_file(
                        cred_path, scopes=SCOPES
                    )
                )
                return _cached_credentials
            except Exception as e:  # noqa: BLE001 - try every configured credential path
                logger.warning("Failed to load credentials from %s: %s", cred_path, e)
                continue
    raise FileNotFoundError(
        "GA4 authentication failed. Please either:\n"
        "1. Set GA4_CREDENTIALS_PATH to your service account JSON, or\n"
        "2. Place service_account_credentials.json in the ga4-mcp directory.\n"
        "3. The same JSON used for GSC works — just set GSC_CREDENTIALS_PATH."
    )


def _get_client() -> BetaAnalyticsDataClient:
    """Get or create a cached GA4 Data API client."""
    global _cached_client
    _ensure_google_imports()
    if _cached_client is not None:
        return _cached_client
    _cached_client = BetaAnalyticsDataClient(credentials=_get_credentials())
    return _cached_client


# ── Rate Limiter (token bucket) ──────────────────────────────

_MAX_CONCURRENT = 10  # GA4 Data API concurrent request limit
_TOKENS = _MAX_CONCURRENT
_LAST_REFILL = time.monotonic()
_REFILL_RATE = _MAX_CONCURRENT / 60.0  # refill 10 tokens per 60s
_LOCK = asyncio.Lock()


async def _acquire_token() -> None:
    """Wait until a rate-limit token is available."""
    global _TOKENS, _LAST_REFILL
    while True:
        async with _LOCK:
            now = time.monotonic()
            _TOKENS = min(
                _MAX_CONCURRENT, _TOKENS + (now - _LAST_REFILL) * _REFILL_RATE
            )
            _LAST_REFILL = now
            if _TOKENS >= 1:
                _TOKENS -= 1
                return
            wait_s = (1 - _TOKENS) / _REFILL_RATE
        await asyncio.sleep(min(wait_s, 10.0))


# ── Retry with exponential backoff ───────────────────────────

_MAX_RETRIES = 3


# _RETRYABLE is populated by _ensure_google_imports() (lazy import — see top of
# file). It is always set before _with_retry runs, since tools call
# _get_credentials() (which runs the loader) before any API call.


async def _with_retry(fn: Any) -> Any:
    """Execute a GA4 API call with retry on 429/5xx errors.

    Retries up to 3 times with exponential backoff (2s, 4s, 8s).
    Only retries transient errors — auth and bad-request errors propagate immediately.
    Token is acquired once before the first attempt; retries rely on backoff only.
    """
    await _acquire_token()
    last_exc: Exception | None = None
    for attempt in range(_MAX_RETRIES + 1):
        try:
            return await asyncio.get_running_loop().run_in_executor(None, fn)
        except _RETRYABLE as e:
            last_exc = e
            if attempt == _MAX_RETRIES:
                break
            backoff_s = 2.0 * (2**attempt)
            logger.warning(
                "GA4 %s — backing off %.1fs (attempt %d/%d)",
                type(e).__name__,
                backoff_s,
                attempt + 1,
                _MAX_RETRIES,
            )
            await asyncio.sleep(backoff_s)
        except GoogleAPICallError:
            raise  # auth errors, bad requests — don't retry
    raise last_exc  # type: ignore[misc]


# ── Response formatting ──────────────────────────────────────


def _format_value(value: str, metric_type: MetricType) -> str:
    """Format a metric value based on its type for human-readable output."""
    if metric_type == MetricType.TYPE_FLOAT or metric_type == MetricType.TYPE_SECONDS:
        try:
            return f"{float(value):.2f}"
        except ValueError:
            return value
    if metric_type == MetricType.TYPE_INTEGER:
        try:
            return f"{int(value):,}"
        except ValueError:
            return value
    return value


def _format_report(response: RunReportResponse, title: str) -> str:
    """Format a GA4 RunReportResponse as human-readable text."""
    if not response.rows:
        return f"{title}\n\nNo data found for the specified criteria."

    metric_types: dict[str, MetricType] = {}
    for header in response.metric_headers:
        metric_types[header.name] = header.type_

    dim_names = [h.name for h in response.dimension_headers]
    metric_names = [h.name for h in response.metric_headers]

    lines = [title, "=" * len(title), ""]

    col_data: list[list[str]] = []
    for row in response.rows:
        cols = [dv.value for dv in row.dimension_values]
        cols.extend(
            _format_value(
                mv.value, metric_types.get(metric_names[i], MetricType.TYPE_INTEGER)
            )
            for i, mv in enumerate(row.metric_values)
        )
        col_data.append(cols)

    all_headers = dim_names + metric_names
    widths = [len(h) for h in all_headers]
    for row_cols in col_data:
        for i, val in enumerate(row_cols):
            if i < len(widths):
                widths[i] = max(widths[i], len(val))

    header_line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(all_headers))
    lines.append(header_line)
    lines.append("-" * len(header_line))

    for row_cols in col_data:
        line = "  ".join(
            val.ljust(widths[i]) if i < len(dim_names) else val.rjust(widths[i])
            for i, val in enumerate(row_cols)
        )
        lines.append(line)

    lines.append("")
    lines.append(f"Rows: {len(response.rows)}")
    if response.row_count and response.row_count > len(response.rows):
        lines.append(
            f"Total matching rows: {response.row_count:,} (showing top {len(response.rows)})"
        )

    return "\n".join(lines)


def _error_response(error: Exception) -> str:
    """Format an error for the agent with actionable guidance."""
    msg = str(error)

    if "403" in msg or "PERMISSION_DENIED" in msg:
        return (
            f"Error: Permission denied for GA4 property.\n\n"
            f"The service account does not have access to this GA4 property.\n"
            f"Fix: Go to GA4 Admin → Property Access Management → "
            f"Add the service account email as a Viewer.\n\n"
            f"Detail: {msg}"
        )
    if "404" in msg or "NOT_FOUND" in msg:
        return (
            f"Error: GA4 property not found.\n\n"
            f"The property ID may be incorrect. Property IDs are numeric "
            f"(e.g., '123456789'), not the measurement ID (G-XXXXXXX).\n"
            f"Use ga4_list_properties to find valid property IDs.\n\n"
            f"Detail: {msg}"
        )
    if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
        return (
            f"Error: GA4 API rate limit exceeded after {_MAX_RETRIES} retries.\n\n"
            f"The API allows 10 concurrent requests. Try again in 60 seconds.\n\n"
            f"Detail: {msg}"
        )
    if "INVALID_ARGUMENT" in msg or "400" in msg:
        return (
            f"Error: Invalid request to GA4 API.\n\n"
            f"A dimension or metric name may be incorrect. Check the GA4 "
            f"Dimensions & Metrics Explorer for valid names.\n"
            f"Common mistakes: 'sessions' is correct, 'session' is not; "
            f"'sessionSource' not 'source'; 'pagePath' not 'page'.\n\n"
            f"Detail: {msg}"
        )
    if "UNAUTHENTICATED" in msg or "401" in msg:
        return (
            f"Error: GA4 authentication failed.\n\n"
            f"The service account credentials may be expired or invalid.\n"
            f"Check GA4_CREDENTIALS_PATH points to a valid JSON key file.\n\n"
            f"Detail: {msg}"
        )
    return f"Error querying GA4: {msg}"


# ── Helpers ──────────────────────────────────────────────────


def _resolve_property_id(property_id: str = "") -> str:
    """Resolve property ID from argument or environment."""
    pid = property_id.strip() or GA4_PROPERTY_ID
    if not pid:
        raise ValueError(
            "No GA4 property ID provided. Either:\n"
            "1. Pass property_id as a tool argument, or\n"
            "2. Set the GA4_PROPERTY_ID environment variable.\n"
            "Use ga4_list_properties to find your property IDs."
        )
    # Strip 'properties/' prefix if someone passes the full resource name
    return pid.removeprefix("properties/")


def _parse_date_range(days: int = 28) -> DateRange:
    """Create a DateRange for the last N days."""
    end = datetime.now(UTC).date()
    start = end - timedelta(days=days)
    return DateRange(
        start_date=start.strftime("%Y-%m-%d"), end_date=end.strftime("%Y-%m-%d")
    )


# ── MCP Tools ────────────────────────────────────────────────


@mcp.tool()
async def ga4_list_properties() -> str:
    """
    List all GA4 properties accessible by the service account.
    Returns property IDs and display names.
    """
    try:
        from google.analytics.admin_v1beta import AnalyticsAdminServiceClient
        from google.analytics.admin_v1beta.types import ListPropertiesRequest

        creds = _get_credentials()
        admin_client = AnalyticsAdminServiceClient(credentials=creds)

        accounts = list(admin_client.list_accounts())

        if not accounts:
            return (
                "No GA4 accounts found for this service account.\n\n"
                "Ensure the service account email has been added as a Viewer "
                "in GA4 Admin → Account Access Management."
            )

        lines = ["GA4 Properties accessible by this service account:", ""]
        for account in accounts:
            lines.append(f"Account: {account.display_name} ({account.name})")
            req = ListPropertiesRequest(filter=f"parent:{account.name}")
            for prop in admin_client.list_properties(request=req):
                pid = prop.name.removeprefix("properties/")
                lines.append(f"  - {prop.display_name} (property_id: {pid})")
            lines.append("")

        return "\n".join(lines)
    except FileNotFoundError as e:
        return str(e)
    except Exception as e:  # noqa: BLE001 - MCP tool boundary returns safe API errors
        return _error_response(e)


@mcp.tool()
async def ga4_get_report(
    property_id: str = "",
    dimensions: str = "date",
    metrics: str = "sessions,totalUsers,screenPageViews",
    days: int = 28,
    row_limit: int = 20,
) -> str:
    """
    Run a custom GA4 report with any combination of dimensions and metrics.

    Args:
        property_id: GA4 property ID (numeric). Leave empty to use GA4_PROPERTY_ID env var.
        dimensions: Comma-separated dimension names (e.g., "date", "sessionSource,sessionMedium",
                    "pagePath", "country", "deviceCategory"). Default: "date".
        metrics: Comma-separated metric names (e.g., "sessions,totalUsers,screenPageViews",
                 "bounceRate,averageSessionDuration,conversions"). Default: "sessions,totalUsers,screenPageViews".
        days: Lookback period in days (default: 28).
        row_limit: Max rows to return (default: 20, max: 100).
    """
    try:
        pid = _resolve_property_id(property_id)
        client = _get_client()

        dim_list = [
            Dimension(name=d.strip()) for d in dimensions.split(",") if d.strip()
        ]
        metric_list = [Metric(name=m.strip()) for m in metrics.split(",") if m.strip()]

        request = RunReportRequest(
            property=f"properties/{pid}",
            dimensions=dim_list,
            metrics=metric_list,
            date_ranges=[_parse_date_range(days)],
            limit=min(max(1, row_limit), 100),
            order_bys=[
                OrderBy(
                    metric=OrderBy.MetricOrderBy(metric_name=metric_list[0].name),
                    desc=True,
                )
            ]
            if metric_list
            else [],
        )

        response = await _with_retry(lambda: client.run_report(request))
        title = f"GA4 Report — last {days} days (property: {pid})"
        return _format_report(response, title)
    except (FileNotFoundError, ValueError) as e:
        return str(e)
    except Exception as e:  # noqa: BLE001 - MCP tool boundary returns safe API errors
        return _error_response(e)


@mcp.tool()
async def ga4_get_top_pages(
    property_id: str = "",
    days: int = 28,
    row_limit: int = 20,
) -> str:
    """
    Get top pages by sessions. Shows page path, sessions, users, pageviews,
    bounce rate, and average session duration.

    Args:
        property_id: GA4 property ID (numeric). Leave empty to use GA4_PROPERTY_ID env var.
        days: Lookback period in days (default: 28).
        row_limit: Max rows to return (default: 20).
    """
    try:
        pid = _resolve_property_id(property_id)
        client = _get_client()

        request = RunReportRequest(
            property=f"properties/{pid}",
            dimensions=[Dimension(name="pagePath")],
            metrics=[
                Metric(name="sessions"),
                Metric(name="totalUsers"),
                Metric(name="screenPageViews"),
                Metric(name="bounceRate"),
                Metric(name="averageSessionDuration"),
            ],
            date_ranges=[_parse_date_range(days)],
            limit=min(max(1, row_limit), 100),
            order_bys=[
                OrderBy(metric=OrderBy.MetricOrderBy(metric_name="sessions"), desc=True)
            ],
        )

        response = await _with_retry(lambda: client.run_report(request))
        title = f"Top Pages by Sessions — last {days} days (property: {pid})"
        return _format_report(response, title)
    except (FileNotFoundError, ValueError) as e:
        return str(e)
    except Exception as e:  # noqa: BLE001 - MCP tool boundary returns safe API errors
        return _error_response(e)


@mcp.tool()
async def ga4_get_traffic_sources(
    property_id: str = "",
    days: int = 28,
    row_limit: int = 20,
) -> str:
    """
    Get traffic sources breakdown by source/medium. Shows sessions, users,
    bounce rate, and conversions per traffic source.

    Args:
        property_id: GA4 property ID (numeric). Leave empty to use GA4_PROPERTY_ID env var.
        days: Lookback period in days (default: 28).
        row_limit: Max rows to return (default: 20).
    """
    try:
        pid = _resolve_property_id(property_id)
        client = _get_client()

        request = RunReportRequest(
            property=f"properties/{pid}",
            dimensions=[
                Dimension(name="sessionSource"),
                Dimension(name="sessionMedium"),
            ],
            metrics=[
                Metric(name="sessions"),
                Metric(name="totalUsers"),
                Metric(name="bounceRate"),
                Metric(name="conversions"),
            ],
            date_ranges=[_parse_date_range(days)],
            limit=min(max(1, row_limit), 100),
            order_bys=[
                OrderBy(metric=OrderBy.MetricOrderBy(metric_name="sessions"), desc=True)
            ],
        )

        response = await _with_retry(lambda: client.run_report(request))
        title = f"Traffic Sources — last {days} days (property: {pid})"
        return _format_report(response, title)
    except (FileNotFoundError, ValueError) as e:
        return str(e)
    except Exception as e:  # noqa: BLE001 - MCP tool boundary returns safe API errors
        return _error_response(e)


@mcp.tool()
async def ga4_get_conversions(
    property_id: str = "",
    days: int = 28,
    row_limit: int = 20,
) -> str:
    """
    Get conversion events and their counts. Shows which events are firing
    and how often, broken down by event name.

    Args:
        property_id: GA4 property ID (numeric). Leave empty to use GA4_PROPERTY_ID env var.
        days: Lookback period in days (default: 28).
        row_limit: Max rows to return (default: 20).
    """
    try:
        pid = _resolve_property_id(property_id)
        client = _get_client()

        request = RunReportRequest(
            property=f"properties/{pid}",
            dimensions=[Dimension(name="eventName")],
            metrics=[
                Metric(name="eventCount"),
                Metric(name="totalUsers"),
                Metric(name="conversions"),
            ],
            date_ranges=[_parse_date_range(days)],
            limit=min(max(1, row_limit), 100),
            order_bys=[
                OrderBy(
                    metric=OrderBy.MetricOrderBy(metric_name="eventCount"), desc=True
                )
            ],
        )

        response = await _with_retry(lambda: client.run_report(request))
        title = f"Events & Conversions — last {days} days (property: {pid})"
        return _format_report(response, title)
    except (FileNotFoundError, ValueError) as e:
        return str(e)
    except Exception as e:  # noqa: BLE001 - MCP tool boundary returns safe API errors
        return _error_response(e)


@mcp.tool()
async def ga4_get_realtime(
    property_id: str = "",
) -> str:
    """
    Get realtime active users and current events on the site.
    Shows what's happening RIGHT NOW — active users, top pages, traffic sources.

    Args:
        property_id: GA4 property ID (numeric). Leave empty to use GA4_PROPERTY_ID env var.
    """
    try:
        pid = _resolve_property_id(property_id)
        client = _get_client()

        request = RunRealtimeReportRequest(
            property=f"properties/{pid}",
            dimensions=[Dimension(name="unifiedScreenName")],
            metrics=[Metric(name="activeUsers")],
            limit=10,
        )

        response = await _with_retry(lambda: client.run_realtime_report(request))

        if not response.rows:
            return f"Realtime Report (property: {pid})\n\nNo active users right now."

        total_active = sum(int(row.metric_values[0].value) for row in response.rows)
        lines = [
            f"Realtime Report (property: {pid})",
            "=" * 40,
            "",
            f"Active users right now: {total_active:,}",
            "",
            "Top active pages:",
        ]

        for row in response.rows:
            page = row.dimension_values[0].value
            users = int(row.metric_values[0].value)
            lines.append(f"  {users:>4} users  {page}")

        return "\n".join(lines)
    except (FileNotFoundError, ValueError) as e:
        return str(e)
    except Exception as e:  # noqa: BLE001 - MCP tool boundary returns safe API errors
        return _error_response(e)


@mcp.tool()
async def ga4_compare_periods(
    property_id: str = "",
    metrics: str = "sessions,totalUsers,screenPageViews,bounceRate,averageSessionDuration,conversions",
    days: int = 28,
) -> str:
    """
    Compare current period vs previous period for key metrics.
    Shows absolute values and percentage change for each metric.

    Args:
        property_id: GA4 property ID (numeric). Leave empty to use GA4_PROPERTY_ID env var.
        metrics: Comma-separated metrics to compare (default: sessions, users, pageviews,
                 bounce rate, avg session duration, conversions).
        days: Period length in days (default: 28). Compares last N days vs the N days before that.
    """
    try:
        pid = _resolve_property_id(property_id)
        client = _get_client()

        end = datetime.now(UTC).date()
        mid = end - timedelta(days=days)
        start = mid - timedelta(days=days)

        metric_list = [Metric(name=m.strip()) for m in metrics.split(",") if m.strip()]

        request = RunReportRequest(
            property=f"properties/{pid}",
            metrics=metric_list,
            date_ranges=[
                DateRange(
                    start_date=mid.strftime("%Y-%m-%d"),
                    end_date=end.strftime("%Y-%m-%d"),
                ),
                DateRange(
                    start_date=start.strftime("%Y-%m-%d"),
                    end_date=mid.strftime("%Y-%m-%d"),
                ),
            ],
        )

        response = await _with_retry(lambda: client.run_report(request))

        if not response.rows or len(response.rows) < 2:
            return f"Period Comparison (property: {pid})\n\nInsufficient data for comparison."

        current_row = response.rows[0]
        previous_row = response.rows[1]
        metric_names = [h.name for h in response.metric_headers]
        metric_types = {h.name: h.type_ for h in response.metric_headers}

        lines = [
            f"Period Comparison — {days}-day periods (property: {pid})",
            f"Current:  {mid.strftime('%b %d')} – {end.strftime('%b %d, %Y')}",
            f"Previous: {start.strftime('%b %d')} – {mid.strftime('%b %d, %Y')}",
            "=" * 60,
            "",
        ]

        for i, name in enumerate(metric_names):
            cur_raw = current_row.metric_values[i].value
            prev_raw = previous_row.metric_values[i].value
            mt = metric_types.get(name, MetricType.TYPE_INTEGER)

            try:
                cur_f = float(cur_raw)
                prev_f = float(prev_raw)
            except ValueError:
                lines.append(f"  {name}: {cur_raw} (was {prev_raw})")
                continue

            cur_str = _format_value(cur_raw, mt)
            prev_str = _format_value(prev_raw, mt)

            if prev_f == 0:
                change = "N/A (no previous data)"
            else:
                pct = ((cur_f - prev_f) / prev_f) * 100
                arrow = "▲" if pct > 0 else "▼" if pct < 0 else "─"
                change = f"{arrow} {abs(pct):.1f}%"

            lines.append(f"  {name}: {cur_str} (was {prev_str}) {change}")

        return "\n".join(lines)
    except (FileNotFoundError, ValueError) as e:
        return str(e)
    except Exception as e:  # noqa: BLE001 - MCP tool boundary returns safe API errors
        return _error_response(e)


def main() -> None:
    """Start the MCP server using its stdio transport."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
