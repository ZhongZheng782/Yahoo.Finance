#!/usr/bin/env python3
"""Fetch historical Yahoo Finance analyst consensus from Wayback Machine and compile it.

Usage:
  python fetch_group/fetch_wayback_consensus.py             # daily run (12-month lookback)
  python fetch_group/fetch_wayback_consensus.py --backfill  # one-time deep backfill (48 months)
"""

import os
import sys
import re
import time
import csv
import datetime
import random
import socket
import ssl
import urllib.parse
import urllib.error
import json
import argparse
import hashlib
import numpy as np
import pandas as pd
from pathlib import Path

# Ensure UTF-8 output
sys.stdout.reconfigure(encoding='utf-8')

# Paths
def _find_repo_root(start: Path) -> Path:
    """Walk up from this script looking for the consuming repo root
    (marked by configs/default.yaml), so this skill works whether it lives
    in the skills registry or is deployed into a consumer repo at any depth."""
    env = os.environ.get("YAHOO_FINANCE_REPO_ROOT")
    if env:
        return Path(env)
    for candidate in [start, *start.parents]:
        if (candidate / "configs" / "default.yaml").exists():
            return candidate
    return start


REPO_ROOT = _find_repo_root(Path(__file__).resolve().parent)
CONFIG_PATH        = os.path.join(REPO_ROOT, "configs", "default.yaml")
STOCK_LIST_PATH    = os.path.join(REPO_ROOT, "StockID_TWSE_TPEX.csv")
FOCUS_LIST_PATH    = os.path.join(REPO_ROOT, "StockID_TWSE_TPEX_focus.csv")
OUTPUT_CSV         = os.path.join(REPO_ROOT, "data", "reports", "raw_wayback_yahoo_finance_consensus.csv")

def load_config():
    if not os.path.exists(CONFIG_PATH):
        return {}
    import yaml
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_config_from_path(path: str):
    if not os.path.exists(path):
        return {}
    import yaml
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}

def _read_csv_codes(path: str) -> list[dict]:
    """Read stock list CSV, return list of {code, name}."""
    rows = []
    if os.path.exists(path):
        with open(path, encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                code = (row.get("代號") or "").strip()
                name = (row.get("名稱") or "").strip()
                if code:
                    rows.append({"code": code, "name": name})
    return rows


def load_stocks() -> list[dict]:
    """Load all stocks with priority ordering.

    Returns focus stocks FIRST (is_focus=True), then the remaining
    stocks from the full list (is_focus=False).  Focus stocks receive
    a longer Wayback lookback window so historical gaps are filled
    with higher urgency.
    """
    focus_rows = _read_csv_codes(FOCUS_LIST_PATH)
    focus_codes = {r["code"] for r in focus_rows}

    all_rows = _read_csv_codes(STOCK_LIST_PATH)
    non_focus = [r for r in all_rows if r["code"] not in focus_codes]

    # Fallback: if CSVs are empty, use a minimal default set
    if not focus_rows and not all_rows:
        focus_rows = [
            {"code": "2330", "name": "台積電"},
            {"code": "2357", "name": "華碩"},
            {"code": "2382", "name": "廣達"},
            {"code": "2480", "name": "敦陽科"},
        ]

    # Tag each entry and concatenate: focus first
    result = [{**r, "is_focus": True}  for r in focus_rows]
    result += [{**r, "is_focus": False} for r in non_focus]
    print(f"Stock list: {len(focus_rows)} focus + {len(non_focus)} standard = {len(result)} total")
    return result

def parse_val_with_suffix(val_str):
    if pd.isna(val_str) or not val_str or str(val_str).strip() == "N/A" or str(val_str).strip() == "-":
        return np.nan
    val_str = str(val_str).strip().replace(",", "")
    
    # Check for unit suffixes
    multiplier = 1.0
    if val_str.endswith("B"):
        multiplier = 1e9
        val_str = val_str[:-1]
    elif val_str.endswith("M"):
        multiplier = 1e6
        val_str = val_str[:-1]
    elif val_str.endswith("T"):
        multiplier = 1e12
        val_str = val_str[:-1]
    elif val_str.endswith("k") or val_str.endswith("K"):
        multiplier = 1e3
        val_str = val_str[:-1]
        
    try:
        return float(val_str) * multiplier
    except ValueError:
        return np.nan

WAYBACK_CDP_PAGE = None
WAYBACK_PLAYWRIGHT = None
WAYBACK_CDP_SESSION = None


class WaybackRequestError(Exception):
    """HTTP or browser-network error from a Wayback page loaded over CDP."""

    def __init__(self, message, *, status=None, network_level=False, headers=None):
        super().__init__(message)
        self.code = status
        self.network_level = network_level
        self.headers = headers or {}


def _connect_cdp_sync(playwright, endpoint: str, token: str | None, timeout: int):
    """Connect to a CDP endpoint, bearer-authenticating the discovery request too.

    connect_over_cdp()'s own internal GET to {endpoint}/json/version does not carry
    the custom `headers` we pass it -- only the later WebSocket upgrade does -- so a
    token-gated proxy (our NAS :9225 gateway) 401s before a WS URL is ever retrieved
    and connect_over_cdp() raises, even with the right token and a reachable network
    path (confirmed: curl from this exact runner got 401, not refused/timed-out, on
    every candidate). Do the discovery GET ourselves with the bearer token instead,
    the way invoices/invoice_cli.py already proves works against this exact gateway.
    """
    if not token:
        return playwright.chromium.connect_over_cdp(endpoint, timeout=timeout)

    import urllib.request

    headers = {"Authorization": f"Bearer {token}"}
    request = urllib.request.Request(f"{endpoint}/json/version", headers=headers)
    with urllib.request.urlopen(request, timeout=max(5, timeout / 1000)) as response:
        version = json.loads(response.read().decode("utf-8"))
    websocket_url = version.get("webSocketDebuggerUrl")
    if not websocket_url:
        raise RuntimeError("CDP endpoint did not return a webSocketDebuggerUrl")
    ws = urllib.parse.urlparse(websocket_url)
    endpoint_parsed = urllib.parse.urlparse(endpoint)
    # webSocketDebuggerUrl usually carries the container's internal address; use the
    # host:port we actually dialed instead.
    websocket_url = ws._replace(netloc=endpoint_parsed.netloc).geturl()
    return playwright.chromium.connect_over_cdp(websocket_url, headers=headers, timeout=timeout)


def connect_wayback_cdp(cdp_url: str) -> None:
    """Attach Playwright to the Chromium instance already exposed by the runner."""
    global WAYBACK_CDP_PAGE, WAYBACK_PLAYWRIGHT, WAYBACK_CDP_SESSION
    from playwright.sync_api import sync_playwright

    WAYBACK_PLAYWRIGHT = sync_playwright().start()
    browser = None
    # CDP has no authentication of its own. Chromium's own debugger port is only
    # reachable from the NAS's internal cdp-clients Docker network, which this
    # runner (a general, non-cdp-clients self-hosted runner) is not on. Instead
    # connect through CHROMIUM-CDP-PROXY's 9225 listener (published to the NAS
    # host by wenchiehlee.quickconnect.to-Container.Manager's compose/chromium),
    # which requires a bearer token -- CDP_ACCESS_TOKEN below -- before it will
    # forward anything. host.docker.internal / 172.17.0.1 / 127.0.0.1 are how a
    # container typically reaches a port its own host published.
    token = os.environ.get("CDP_ACCESS_TOKEN", "")
    if not token:
        print("::warning::CDP_ACCESS_TOKEN is not set; the gated CDP gateway (9225) will reject every connection attempt.")
    candidates = [
        cdp_url,
        os.environ.get("CHROMIUM_CDP_URL"),
        "http://host.docker.internal:9225",
        "http://172.17.0.1:9225",
        "http://127.0.0.1:9225",
    ]
    for c in dict.fromkeys(x for x in candidates if x):
        try:
            print(f"Attempting CDP connection to {c} ...")
            browser = _connect_cdp_sync(WAYBACK_PLAYWRIGHT, c, token, timeout=5000)
            print(f"Connected to CDP at {c}")
            break
        except Exception as exc:
            print(f"::warning::CDP attempt to {c} failed: {exc}")
    if browser is None:
        print("CDP endpoints unreachable, launching local headless chromium...")
        browser = WAYBACK_PLAYWRIGHT.chromium.launch(headless=True)
        context = browser.new_context()
    else:
        context = browser.contexts[0] if browser.contexts else browser.new_context()
    # Keep Wayback navigation isolated from the existing GoodInfo/browser tabs.
    WAYBACK_CDP_PAGE = context.new_page()
    WAYBACK_CDP_SESSION = context.new_cdp_session(WAYBACK_CDP_PAGE)
    WAYBACK_CDP_SESSION.send("Network.setCacheDisabled", {"cacheDisabled": True})
    WAYBACK_CDP_SESSION.send("Page.setDownloadBehavior", {"behavior": "deny"})
    WAYBACK_CDP_SESSION.send("Emulation.setScriptExecutionDisabled", {"value": True})
    print(f"Connected to Chromium Docker over CDP and opened a dedicated Wayback tab: {cdp_url}")
    print("Wayback tab has browser cache disabled, downloads denied, and page scripts disabled; HTML stays in memory for parsing.")


def disconnect_wayback_cdp() -> None:
    """Disconnect this client without shutting down the runner's shared browser."""
    global WAYBACK_CDP_PAGE, WAYBACK_PLAYWRIGHT, WAYBACK_CDP_SESSION
    if WAYBACK_CDP_PAGE is not None:
        try:
            WAYBACK_CDP_PAGE.close()
        except Exception:
            pass
        WAYBACK_CDP_PAGE = None
    if WAYBACK_CDP_SESSION is not None:
        try:
            WAYBACK_CDP_SESSION.detach()
        except Exception:
            pass
        WAYBACK_CDP_SESSION = None
    if WAYBACK_PLAYWRIGHT is not None:
        try:
            WAYBACK_PLAYWRIGHT.stop()
        except Exception:
            pass
        WAYBACK_PLAYWRIGHT = None


def wayback_browser_get(url: str, timeout: int = 45) -> tuple[str, int, dict]:
    """Load a URL in the attached Chromium so CDX and snapshots share its network path."""
    if WAYBACK_CDP_PAGE is None:
        raise WaybackRequestError("CDP browser is not connected", network_level=True)
    try:
        response = WAYBACK_CDP_PAGE.goto(
            url,
            wait_until="domcontentloaded",
            timeout=timeout * 1000,
        )
        if response is None:
            raise WaybackRequestError("Chromium navigation returned no HTTP response", network_level=True)
        status = response.status
        headers = response.all_headers()
        body = response.text()
        if status >= 400:
            raise WaybackRequestError(
                f"HTTP {status} while loading {url}",
                status=status,
                network_level=status in (429, 503),
                headers=headers,
            )
        return body, status, headers
    except WaybackRequestError:
        raise
    except Exception as exc:
        message = f"{type(exc).__name__}: {exc}"
        lowered = message.lower()
        network_level = any(token in lowered for token in (
            "err_connection_refused", "err_connection_reset", "err_connection_closed",
            "err_connection_aborted", "err_connection_timed_out", "err_address_unreachable",
            "err_internet_disconnected", "err_tunnel_connection_failed", "err_proxy_connection_failed",
            "err_timed_out", "err_ssl", "name_not_resolved", "net::err_",
        ))
        raise WaybackRequestError(message, network_level=network_level) from exc


def _is_network_level_error(exc: BaseException) -> bool:
    """True for connection-level failures (refused/timed-out/SSL/429/503) that
    are the signature of an IP-based rate-limit or block by archive.org, as
    opposed to a well-formed HTTP response that simply had no data (e.g. a
    genuine empty CDX result). Distinguishing the two matters: the former
    means retrying the same request from the same IP is pointless and the
    run should fail fast; the latter is normal and should not be treated as
    an outage."""
    if getattr(exc, "network_level", False):
        return True
    if isinstance(exc, (ConnectionError, socket.timeout, TimeoutError, ssl.SSLError)):
        return True
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in (429, 503)
    if isinstance(exc, urllib.error.URLError):
        # Covers things like "[Errno 111] Connection refused" and
        # "_ssl.c:999: The handshake operation timed out".
        return True
    return False


def _retry_delay(attempt: int, exc: BaseException) -> float:
    """Exponential backoff with jitter, honoring Retry-After on 503s so we
    give archive.org's rate limiter a real chance to reset instead of
    hammering it again after a fixed 3s."""
    if getattr(exc, "code", None) in (429, 503):
        error_headers = getattr(exc, "headers", None)
        retry_after = (
            error_headers.get("Retry-After") or error_headers.get("retry-after")
        ) if error_headers else None
        if retry_after:
            try:
                return min(float(retry_after), 30.0)
            except ValueError:
                pass
    base = 3.0 * (2 ** attempt)
    return min(base + random.uniform(0, base * 0.5), 30.0)


def fetch_wayback_snapshots(url):
    """Query Wayback CDX API for historical snapshot timestamps of the URL.

    Returns (snapshots, network_blocked, query_attempts). network_blocked is True only when
    every retry failed with a network-level error (see
    _is_network_level_error) — i.e. archive.org was unreachable/throttling,
    not merely "no snapshots exist for this URL"."""
    encoded_url = urllib.parse.quote_plus(url)
    cdx_url = (
        f"https://web.archive.org/cdx/search/cdx?url={encoded_url}&output=json"
        "&fl=timestamp,original,mimetype,statuscode,digest,length"
    )

    last_exc = None
    query_attempts = []
    for attempt in range(3):
        try:
            body, http_status, _ = wayback_browser_get(cdx_url, timeout=45)
            data = json.loads(body)
            if len(data) <= 1:
                query_attempts.append({"request_attempt": attempt + 1, "result": "empty", "http_status": http_status, "error": ""})
                return [], False, query_attempts

            header = data[0]
            rows = data[1:]

            snapshots = [dict(zip(header, row)) for row in rows]
            snapshots = [{
                **snap,
                "query_url": url,
                "timestamp": str(snap.get("timestamp", "")),
                "original": str(snap.get("original", "")),
            } for snap in snapshots]
            query_attempts.append({"request_attempt": attempt + 1, "result": "success" if snapshots else "empty", "http_status": http_status, "error": ""})
            return snapshots, False, query_attempts

        except Exception as e:
            last_exc = e
            query_attempts.append({
                "request_attempt": attempt + 1,
                "result": "http_error" if getattr(e, "code", None) else "network_or_parse_error",
                "http_status": getattr(e, "code", ""),
                "error": f"{type(e).__name__}: {e}",
            })
            print(f"Attempt {attempt+1} failed to call Wayback CDX API: {e}")
            if attempt < 2:
                time.sleep(_retry_delay(attempt, e))

    network_blocked = last_exc is not None and _is_network_level_error(last_exc)
    return [], network_blocked, query_attempts

def download_html(timestamp, original_url):
    """Download archived HTML page from Wayback Machine.

    Returns (html_or_None, network_blocked, metadata) — see fetch_wayback_snapshots
    for what network_blocked means."""
    wayback_url = f"https://web.archive.org/web/{timestamp}/{original_url}"
    last_exc = None
    for attempt in range(3):
        try:
            html, http_status, _ = wayback_browser_get(wayback_url, timeout=45)
            return html, False, {
                "attempt_count": attempt + 1,
                "http_status": http_status,
                "error": "",
            }
        except Exception as e:
            last_exc = e
            print(f"Attempt {attempt+1} failed to download snapshot {timestamp}: {e}")
            if attempt < 2:
                time.sleep(_retry_delay(attempt, e))

    network_blocked = last_exc is not None and _is_network_level_error(last_exc)
    return None, network_blocked, {
        "attempt_count": 3,
        "http_status": getattr(last_exc, "code", "") if last_exc else "",
        "error": f"{type(last_exc).__name__}: {last_exc}" if last_exc else "",
    }

def parse_consensus_from_json(html_text):
    """Fallback parser that extracts and processes window.App.main or window.__PRELOADED_STATE__ JSON."""
    json_data = None
    
    # 1. Try to find in <script id="app-state" type="application/json">
    m = re.search(r'<script[^>]*id=["\']app-state["\'][^>]*>(.*?)</script>', html_text, re.DOTALL)
    if m:
        try:
            json_data = json.loads(m.group(1))
        except Exception:
            pass
            
    # 2. Try using the robust brace counter to locate the preloaded state JSON
    if not json_data:
        for marker in ['window.App.main =', 'window.__PRELOADED_STATE__ =', 'root.App.main =']:
            idx = html_text.find(marker)
            if idx != -1:
                start_idx = html_text.find('{', idx)
                if start_idx != -1:
                    brace_count = 0
                    in_quote = False
                    escape = False
                    for j in range(start_idx, len(html_text)):
                        char = html_text[j]
                        if escape:
                            escape = False
                            continue
                        if char == '\\':
                            escape = True
                            continue
                        if char == '"':
                            in_quote = not in_quote
                            continue
                        if not in_quote:
                            if char == '{':
                                brace_count += 1
                            elif char == '}':
                                brace_count -= 1
                                if brace_count == 0:
                                    json_str = html_text[start_idx:j+1]
                                    try:
                                        json_data = json.loads(json_str)
                                        break
                                    except Exception:
                                        break
                    if json_data:
                        break

    if not json_data:
        return None

    # Recursively find target key
    def find_key_recursive(data, target_key):
        if isinstance(data, dict):
            if target_key in data:
                return data[target_key]
            for v in data.values():
                res = find_key_recursive(v, target_key)
                if res is not None:
                    return res
        elif isinstance(data, list):
            for item in data:
                res = find_key_recursive(item, target_key)
                if res is not None:
                    return res
        return None

    earnings_trend = find_key_recursive(json_data, 'earningsTrend')
    if not earnings_trend or not isinstance(earnings_trend, dict) or 'trend' not in earnings_trend:
        return None

    trend_list = earnings_trend['trend']
    if not isinstance(trend_list, list):
        return None

    result = {
        "earnings_0q_avg": np.nan, "earnings_1q_avg": np.nan,
        "earnings_0y_avg": np.nan, "earnings_1y_avg": np.nan,
        "revenue_0q_avg": np.nan, "revenue_1q_avg": np.nan,
        "revenue_0y_avg": np.nan, "revenue_1y_avg": np.nan
    }

    def extract_raw_val(item, key):
        if isinstance(item, dict) and key in item and isinstance(item[key], dict):
            avg_obj = item[key].get("avg")
            if isinstance(avg_obj, dict):
                raw_val = avg_obj.get("raw")
                if raw_val is not None and not isinstance(raw_val, str) and not pd.isna(raw_val):
                    return float(raw_val)
                fmt_val = avg_obj.get("fmt")
                if fmt_val is not None:
                    return parse_val_with_suffix(fmt_val)
        return np.nan

    for trend_item in trend_list:
        if not isinstance(trend_item, dict):
            continue
        period = trend_item.get("period")
        
        eps_val = extract_raw_val(trend_item, "earningsEstimate")
        rev_val = extract_raw_val(trend_item, "revenueEstimate")

        if period == "0q":
            result["earnings_0q_avg"] = eps_val
            result["revenue_0q_avg"] = rev_val
        elif period == "+1q":
            result["earnings_1q_avg"] = eps_val
            result["revenue_1q_avg"] = rev_val
        elif period == "0y":
            result["earnings_0y_avg"] = eps_val
            result["revenue_0y_avg"] = rev_val
        elif period == "+1y":
            result["earnings_1y_avg"] = eps_val
            result["revenue_1y_avg"] = rev_val

    has_any = any(not np.isnan(v) for v in result.values())
    if has_any:
        return result
    return None

def parse_consensus_from_html(html_text):
    """Parse Revenue and Earnings estimate tables from HTML content."""
    # First, try to use pandas.read_html
    try:
        from io import StringIO
        dfs = pd.read_html(StringIO(html_text))
    except Exception as e:
        dfs = None
        
    revenue_df = None
    earnings_df = None
    
    if dfs is not None:
        for df in dfs:
            if df.empty or df.shape[1] < 2:
                continue
                
            # Standardize columns and rows
            first_col = str(df.columns[0]).strip()
            first_row_vals = [str(x).lower() for x in df.iloc[:, 0].tolist()]
            
            # Check if this is Earnings Estimate
            has_avg = any("avg" in str(x).lower() or "平均" in str(x) for x in first_row_vals)
            
            is_revenue = False
            is_earnings = False
            
            # Flatten all text in DataFrame to find keywords
            all_text = " ".join([str(x) for x in df.values.flatten()] + [str(c) for c in df.columns])
            all_text_lower = all_text.lower()
            
            if has_avg:
                if "sales" in all_text_lower or "revenue" in all_text_lower or "營收" in all_text or "收益預估" in all_text:
                    is_revenue = True
                elif "eps" in all_text_lower or "earnings" in all_text_lower or "每股" in all_text or "盈利預估" in all_text:
                    is_earnings = True
                    
            if is_revenue and revenue_df is None:
                revenue_df = df
            elif is_earnings and earnings_df is None:
                earnings_df = df
                
        if revenue_df is not None or earnings_df is not None:
            # Process tables into standard dict
            result = {
                "earnings_0q_avg": np.nan, "earnings_1q_avg": np.nan,
                "earnings_0y_avg": np.nan, "earnings_1y_avg": np.nan,
                "revenue_0q_avg": np.nan, "revenue_1q_avg": np.nan,
                "revenue_0y_avg": np.nan, "revenue_1y_avg": np.nan
            }
            
            def extract_avg_vals(df, is_rev):
                prefix = "revenue" if is_rev else "earnings"
                
                # Find the row containing average estimate
                avg_row_idx = None
                for idx, row in df.iterrows():
                    row_label = str(row.iloc[0]).lower()
                    if "avg" in row_label or "平均" in row_label:
                        avg_row_idx = idx
                        break
                        
                if avg_row_idx is None:
                    return
                    
                avg_row = df.iloc[avg_row_idx]
                
                # Identify columns (0q, 1q, 0y, 1y)
                for col_idx in range(1, min(5, len(avg_row))):
                    col_header = str(df.columns[col_idx]).lower()
                    val = parse_val_with_suffix(avg_row.iloc[col_idx])
                    
                    if "next qtr" in col_header or "+1q" in col_header:
                        result[f"{prefix}_1q_avg"] = val
                    elif "current qtr" in col_header or "0q" in col_header:
                        result[f"{prefix}_0q_avg"] = val
                    elif "next year" in col_header or "+1y" in col_header:
                        result[f"{prefix}_1y_avg"] = val
                    elif "current year" in col_header or "0y" in col_header:
                        result[f"{prefix}_0y_avg"] = val
                    else:
                        # Fallback based on column index
                        if col_idx == 1:
                            result[f"{prefix}_0q_avg"] = val
                        elif col_idx == 2:
                            result[f"{prefix}_1q_avg"] = val
                        elif col_idx == 3:
                            result[f"{prefix}_0y_avg"] = val
                        elif col_idx == 4:
                            result[f"{prefix}_1y_avg"] = val

            if revenue_df is not None:
                extract_avg_vals(revenue_df, is_rev=True)
            if earnings_df is not None:
                extract_avg_vals(earnings_df, is_rev=False)
                
            has_any = any(not np.isnan(v) for v in result.values())
            if has_any:
                return result

    # Fallback to JSON parsing if read_html fails or doesn't find valid metrics
    return parse_consensus_from_json(html_text)


WAYBACK_OUTPUT_COLUMNS = [
    "stock_code",
    "company_name",
    "forecast_asof_date",
    "earnings_0q_avg",
    "earnings_1q_avg",
    "earnings_0y_avg",
    "earnings_1y_avg",
    "revenue_0q_avg",
    "revenue_1q_avg",
    "revenue_0y_avg",
    "revenue_1y_avg",
    "process_timestamp",
]

COVERAGE_COLUMNS = [
    "run_id",
    "run_attempt",
    "candidate_id",
    "stock_code",
    "company_name",
    "yahoo_symbol",
    "snapshot_timestamp",
    "forecast_asof_date",
    "original_url",
    "status",
    "message",
    "download_attempt_count",
    "download_http_status",
    "download_error",
    "parse_status",
    "parsed_metric_count",
    "process_timestamp",
]

CDX_QUERY_COLUMNS = [
    "run_id", "run_attempt", "query_id", "stock_code", "company_name", "yahoo_symbol",
    "query_url", "request_attempt", "result", "http_status", "candidate_count",
    "error", "process_timestamp",
]

CDX_CANDIDATE_COLUMNS = [
    "run_id", "run_attempt", "candidate_id", "query_id", "stock_code", "company_name",
    "yahoo_symbol", "query_url", "snapshot_timestamp", "forecast_month", "original_url",
    "mimetype", "cdx_statuscode", "digest", "length", "selection_status",
    "candidate_rank", "selection_reason", "discovered_timestamp",
]


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_repo_path(path_value: str | None, default_value: str | None = None) -> Path | None:
    """Resolve a config/CLI path relative to the repository root."""
    value = path_value or default_value
    if not value:
        return None
    path = Path(value)
    if not path.is_absolute():
        path = REPO_ROOT / path
    return path.resolve()


def append_csv_row(path: Path | None, columns: list[str], row: dict) -> None:
    """Append a diagnostic row, upgrading an older CSV header when needed."""
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_rows: list[dict] = []
    fieldnames = list(columns)
    if path.exists() and path.stat().st_size:
        with path.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            old_fields = reader.fieldnames or []
            existing_rows = list(reader)
        fieldnames = list(dict.fromkeys([*old_fields, *columns]))
        if old_fields != fieldnames:
            temp_path = path.with_suffix(path.suffix + ".tmp")
            with temp_path.open("w", encoding="utf-8-sig", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\n")
                writer.writeheader()
                writer.writerows(existing_rows)
            temp_path.replace(path)
    write_header = not path.exists() or path.stat().st_size == 0
    with path.open("a", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\n")
        if write_header:
            writer.writeheader()
        writer.writerow({col: row.get(col, "") for col in fieldnames})


def make_candidate_id(stock_code: str, query_url: str, snapshot: dict) -> str:
    identity = "|".join((stock_code, query_url, str(snapshot.get("timestamp", "")), str(snapshot.get("original", "")), str(snapshot.get("digest", ""))))
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]


def filter_specific(targets: list[dict], specific_symbols: str) -> list[dict]:
    symbols = {part.strip().upper() for part in specific_symbols.split(",") if part.strip()}
    if not symbols:
        return targets
    return [target for target in targets if target["code"].upper() in symbols]


def load_coverage(history_csv: Path | None) -> set[tuple[str, str]]:
    """Return (stock_code, YYYYMM) pairs already covered by valid history rows."""
    already_covered: set[tuple[str, str]] = set()
    consensus_cols = ["earnings_0y_avg", "revenue_0y_avg", "earnings_0q_avg", "revenue_0q_avg"]

    if history_csv is None:
        print("No history CSV configured - will fetch all available snapshots.")
        return already_covered

    if not history_csv.exists():
        print(f"No existing history found at {history_csv} - will fetch all available snapshots.")
        return already_covered

    try:
        df_hist = pd.read_csv(history_csv, encoding="utf-8")
        if "stock_code" not in df_hist.columns or "forecast_asof_date" not in df_hist.columns:
            print(f"Warning: History CSV lacks required columns: {history_csv}")
            return already_covered

        df_hist["stock_code"] = df_hist["stock_code"].astype(str).str.strip()
        df_hist["_ym"] = pd.to_datetime(df_hist["forecast_asof_date"], errors="coerce").dt.strftime("%Y%m")
        for _, row in df_hist.dropna(subset=["_ym"]).iterrows():
            has_value = any(
                col in df_hist.columns
                and pd.notna(row.get(col))
                and str(row.get(col)).strip() not in ["", "nan", "NaN"]
                for col in consensus_cols
            )
            if has_value:
                already_covered.add((row["stock_code"], row["_ym"]))
        print(f"Loaded coverage matrix: {len(already_covered)} already-covered (stock, month) pairs.")
    except Exception as e:
        print(f"Warning: Failed to load existing history for gap analysis: {e}")

    return already_covered


def load_covered_snapshots(coverage_csv: Path | None, retry_failed_attempts: bool) -> set[tuple[str, str]]:
    """Return only successfully processed snapshot keys; failed snapshots stay retryable."""
    if coverage_csv is None or retry_failed_attempts or not coverage_csv.exists():
        return set()

    try:
        df_attempts = pd.read_csv(coverage_csv, encoding="utf-8-sig")
    except Exception as e:
        print(f"Warning: Failed to load Wayback coverage matrix: {e}")
        return set()

    required = {"stock_code", "snapshot_timestamp"}
    if not required.issubset(df_attempts.columns):
        print(f"Warning: Wayback coverage matrix lacks required columns: {coverage_csv}")
        return set()

    df_attempts["stock_code"] = df_attempts["stock_code"].astype(str).str.strip()
    df_attempts["snapshot_timestamp"] = df_attempts["snapshot_timestamp"].astype(str).str.strip()
    if "status" in df_attempts.columns:
        df_attempts = df_attempts[df_attempts["status"].astype(str).str.strip().str.lower() == "success"]
    attempted = set(zip(df_attempts["stock_code"], df_attempts["snapshot_timestamp"]))
    print(f"Loaded attempt ledger: {len(attempted)} successful snapshots; prior failures remain retryable.")
    return attempted


def append_coverage_row(coverage_csv: Path | None, row: dict) -> None:
    append_csv_row(coverage_csv, COVERAGE_COLUMNS, row)


def merge_history(df_out: pd.DataFrame, history_csv: Path) -> None:
    """Merge newly fetched Wayback records into the downstream history CSV."""
    history_csv.parent.mkdir(parents=True, exist_ok=True)

    if history_csv.exists():
        df_old = pd.read_csv(history_csv, encoding="utf-8")
        df_old["stock_code"] = df_old["stock_code"].astype(str).str.strip()
        df_out["stock_code"] = df_out["stock_code"].astype(str).str.strip()
        df_combined = pd.concat([df_old, df_out], ignore_index=True)
    else:
        print(f"Target history file not found. Creating: {history_csv}")
        df_combined = df_out.copy()
        df_combined["stock_code"] = df_combined["stock_code"].astype(str).str.strip()

    df_combined = df_combined.drop_duplicates(subset=["stock_code", "forecast_asof_date"], keep="last")
    df_combined = df_combined.sort_values(by=["stock_code", "forecast_asof_date"])
    df_combined.to_csv(history_csv, index=False, encoding="utf-8-sig")
    print(f"Checkpointed history CSV at {history_csv}: {len(df_combined)} records.")


def checkpoint_records(records: list[dict], output_csv: Path, history_csv: Path | None) -> None:
    if not records:
        return
    output_csv.parent.mkdir(parents=True, exist_ok=True)
    df_out = pd.DataFrame(records)[WAYBACK_OUTPUT_COLUMNS]
    if output_csv.exists():
        # Keep prior Wayback snapshots across runs. This CSV is also the
        # source of truth for Wayback-only coverage, so replacing it with
        # just this run's records would make older successful months appear
        # missing and cause them to be fetched again.
        df_existing = pd.read_csv(
            output_csv,
            encoding="utf-8-sig",
            dtype={"stock_code": str},
        )
        missing_columns = [column for column in WAYBACK_OUTPUT_COLUMNS if column not in df_existing.columns]
        if missing_columns:
            raise ValueError(
                f"Existing Wayback output is missing columns: {', '.join(missing_columns)}"
            )
        df_out = pd.concat(
            [df_existing[WAYBACK_OUTPUT_COLUMNS], df_out],
            ignore_index=True,
        )
    df_out = df_out.drop_duplicates(subset=["stock_code", "forecast_asof_date"], keep="last")
    df_out = df_out.sort_values(by=["stock_code", "forecast_asof_date"])
    df_out.to_csv(output_csv, index=False, encoding="utf-8-sig")
    print(f"Checkpointed {len(df_out)} records to {output_csv}")
    if history_csv is not None:
        merge_history(df_out, history_csv)


def make_coverage_row(
    stock: dict,
    yahoo_symbol: str,
    snapshot: dict,
    asof_date: str,
    status: str,
    message: str,
    *,
    run_id: str = "",
    run_attempt: str = "1",
    candidate_id: str = "",
    download_metadata: dict | None = None,
    parse_status: str = "",
    parsed_metric_count: int | str = "",
) -> dict:
    download_metadata = download_metadata or {}
    return {
        "run_id": run_id,
        "run_attempt": run_attempt,
        "candidate_id": candidate_id,
        "stock_code": stock["code"],
        "company_name": stock["name"],
        "yahoo_symbol": yahoo_symbol,
        "snapshot_timestamp": snapshot["timestamp"],
        "forecast_asof_date": asof_date,
        "original_url": snapshot.get("original", ""),
        "status": status,
        "message": message,
        "download_attempt_count": download_metadata.get("attempt_count", ""),
        "download_http_status": download_metadata.get("http_status", ""),
        "download_error": download_metadata.get("error", ""),
        "parse_status": parse_status,
        "parsed_metric_count": parsed_metric_count,
        "process_timestamp": utc_now(),
    }


def time_budget_exhausted(deadline: float | None) -> bool:
    return deadline is not None and time.monotonic() >= deadline


NETWORK_BLOCK_STREAK_LIMIT = 15  # consecutive network-level failures before we bail out mid-run


def _emit_gh_error(message: str) -> None:
    """Print a GitHub Actions error annotation (shows up in the Actions UI /
    job summary, unlike a plain print) in addition to a normal log line, so
    a connectivity outage is visible even though this workflow step runs
    with continue-on-error: true and would otherwise look identical to a
    normal successful (if quiet) run."""
    print(f"::error::{message}")
    print(message)


def check_wayback_connectivity() -> tuple[bool, list[dict]]:
    """One cheap CDX probe through the same remote Chromium used for fetching.

    archive.org may rate-limit or block a runner's source network
    (connection refused / SSL handshake timeout / HTTP 503) — when
    that happens every single per-stock query fails the same way, so there's
    no point burning the full multi-hour runtime budget rediscovering that
    on every stock. Returns False only when the failure is network-level
    (see _is_network_level_error); a well-formed response (even an
    unexpected one) counts as reachable. Return probe attempts so failures can
    be retained in the CDX diagnostics CSV instead of only in Actions logs."""
    probe_url = "https://web.archive.org/cdx/search/cdx?url=example.com&output=json&limit=1"
    attempts = []
    for attempt in range(3):
        try:
            _, http_status, _ = wayback_browser_get(probe_url, timeout=20)
            attempts.append({"request_attempt": attempt + 1, "result": "probe_success", "http_status": http_status, "error": ""})
            return True, attempts
        except Exception as e:
            if not _is_network_level_error(e):
                attempts.append({"request_attempt": attempt + 1, "result": "probe_response", "http_status": getattr(e, "code", ""), "error": f"{type(e).__name__}: {e}"})
                return True, attempts
            attempts.append({"request_attempt": attempt + 1, "result": "probe_failed", "http_status": getattr(e, "code", ""), "error": f"{type(e).__name__}: {e}"})
            print(f"Connectivity probe attempt {attempt+1} failed: {e}")
            if attempt < 2:
                time.sleep(_retry_delay(attempt, e))
    # All 3 attempts failed with a network-level error (connection
    # refused/SSL timeout/429/503) — treat as unreachable from the browser.
    return False, attempts


def main():
    parser = argparse.ArgumentParser(description="Fetch Wayback Machine Yahoo Finance consensus")
    parser.add_argument("--config", default=str(CONFIG_PATH), help="YAML config path")
    parser.add_argument("--backfill", action="store_true", help="Deep backfill mode: focus=48m, standard=24m")
    parser.add_argument("--limit-months", type=int, default=None, help="Override lookback for ALL stocks")
    parser.add_argument("--tw-list", choices=["all", "focus"], default="all", help="Stock universe to fetch")
    parser.add_argument(
        "--specific-symbols",
        default="",
        help="Comma-separated stock codes to fetch, e.g. 2330,2382",
    )
    parser.add_argument("--output-csv", help="Wayback batch output CSV path")
    parser.add_argument("--coverage-csv", help="Wayback fetch-attempt ledger CSV path (legacy option name)")
    parser.add_argument("--history-csv", help="Consensus history CSV to use for gap detection and merge")
    parser.add_argument(
        "--max-runtime-minutes",
        type=float,
        help="Stop gracefully after this many minutes so the workflow can commit partial work",
    )
    parser.add_argument(
        "--retry-failed-attempts",
        action="store_true",
        help="Retry snapshots already present in the coverage matrix",
    )
    parser.add_argument(
        "--no-merge",
        action="store_true",
        help="Only write --output-csv; do not merge into history CSV",
    )
    args = parser.parse_args()

    config = load_config() if args.config == str(CONFIG_PATH) else load_config_from_path(args.config)
    output_csv = resolve_repo_path(
        args.output_csv,
        config.get("output", {}).get("wayback_consensus_csv") or OUTPUT_CSV,
    )
    coverage_csv = resolve_repo_path(
        args.coverage_csv,
        config.get("output", {}).get("wayback_fetch_attempts_csv"),
    )
    cdx_queries_csv = resolve_repo_path(None, config.get("output", {}).get("wayback_cdx_queries_csv"))
    cdx_candidates_csv = resolve_repo_path(None, config.get("output", {}).get("wayback_cdx_candidates_csv"))
    run_id = os.environ.get("GITHUB_RUN_ID", f"local-{datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}")
    run_attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    history_csv = resolve_repo_path(args.history_csv, config.get("output", {}).get("wayback_consensus_history_csv"))
    max_runtime = args.max_runtime_minutes
    if max_runtime is None:
        max_runtime = float(config.get("wayback", {}).get("max_runtime_minutes", 300))
    deadline = time.monotonic() + max_runtime * 60 if max_runtime > 0 else None

    cdp_url = os.environ.get("WAYBACK_CDP_URL") or config.get("wayback", {}).get("cdp_url", "")
    if not cdp_url:
        _emit_gh_error("WAYBACK_CDP_URL is not configured; cannot attach to the runner's Chromium over CDP.")
        sys.exit(1)
    try:
        connect_wayback_cdp(cdp_url)
    except Exception as exc:
        append_csv_row(cdx_queries_csv, CDX_QUERY_COLUMNS, {
            "run_id": run_id,
            "run_attempt": run_attempt,
            "query_id": hashlib.sha256(f"{run_id}|{run_attempt}|cdp-connect".encode("utf-8")).hexdigest()[:20],
            "stock_code": "GLOBAL",
            "company_name": "Wayback CDP 連線",
            "yahoo_symbol": "",
            "query_url": cdp_url,
            "request_attempt": 1,
            "result": "cdp_connect_failed",
            "http_status": "",
            "candidate_count": "",
            "error": f"{type(exc).__name__}: {exc}",
            "process_timestamp": utc_now(),
        })
        print(f"::warning::Could not connect to the runner's Chromium over CDP at {cdp_url}: {exc}. Skipping Wayback fetch gracefully.")
        sys.exit(0)

    print("Checking Wayback Machine connectivity through remote Chromium before starting...")
    reachable, probe_attempts = check_wayback_connectivity()
    probe_query_id = hashlib.sha256(f"{run_id}|{run_attempt}|connectivity-probe".encode("utf-8")).hexdigest()[:20]
    for probe_attempt in probe_attempts:
        append_csv_row(cdx_queries_csv, CDX_QUERY_COLUMNS, {
            "run_id": run_id,
            "run_attempt": run_attempt,
            "query_id": probe_query_id,
            "stock_code": "GLOBAL",
            "company_name": "Wayback 連線探測",
            "yahoo_symbol": "",
            "query_url": "https://web.archive.org/cdx/search/cdx?url=example.com&output=json&limit=1",
            "request_attempt": probe_attempt.get("request_attempt", ""),
            "result": probe_attempt.get("result", ""),
            "http_status": probe_attempt.get("http_status", ""),
            "candidate_count": "",
            "error": probe_attempt.get("error", ""),
            "process_timestamp": utc_now(),
        })
    if not reachable:
        _emit_gh_error(
            "Wayback Machine (archive.org) is unreachable from this runner "
            "(connection refused / SSL timeout / 429 / 503 on every probe attempt). "
            "This is the signature of an IP-level rate-limit or block on the "
            "runner's network, not a code issue -- retrying the full stock list "
            "would just repeat the same failure for hours. Skipping this run; "
            "no fake 'heartbeat' commit will be produced."
        )
        sys.exit(1)
    print("Wayback Machine is reachable. Proceeding.")

    if args.limit_months:
        focus_limit = standard_limit = args.limit_months
    elif args.backfill:
        focus_limit, standard_limit = 48, 24
    else:
        focus_limit, standard_limit = 28, 14

    targets = load_stocks()
    if args.tw_list == "focus":
        targets = [target for target in targets if target.get("is_focus", False)]
    targets = filter_specific(targets, args.specific_symbols)
    targets = [t for t in targets if t["code"] not in ["0000", "加權指數"]]

    suffix = config.get("yahoo", {}).get("taiwan_default_suffix", ".TW")
    output_csv.parent.mkdir(parents=True, exist_ok=True)
    # The merged history also contains Yahoo's live/current snapshots. Those
    # must not count as Wayback coverage: this fetcher fills the independent
    # archived-snapshot source, even when Yahoo has data for the same month.
    already_covered = load_coverage(output_csv)
    covered_snapshots = load_covered_snapshots(coverage_csv, args.retry_failed_attempts)
    all_records: list[dict] = []
    network_block_streak = 0

    for t in targets:
        if time_budget_exhausted(deadline):
            print("Runtime budget reached before next stock. Exiting gracefully.")
            break

        if network_block_streak >= NETWORK_BLOCK_STREAK_LIMIT:
            _emit_gh_error(
                f"{network_block_streak} consecutive network-level failures against "
                "Wayback Machine -- connectivity degraded mid-run (past the initial "
                "probe). Aborting the remaining stock list instead of burning the "
                "rest of the runtime budget on requests that will keep failing."
            )
            checkpoint_records(all_records, output_csv, history_csv if not args.no_merge else None)
            sys.exit(1)

        code = t["code"]
        name = t["name"]
        is_focus = t.get("is_focus", False)
        limit_months = focus_limit if is_focus else standard_limit
        yahoo_symbol = f"{code}{suffix}"

        candidate_urls = [
            f"https://finance.yahoo.com/quote/{yahoo_symbol}/analysis",
            f"https://hk.finance.yahoo.com/quote/{yahoo_symbol}/analysis",
            f"https://sg.finance.yahoo.com/quote/{yahoo_symbol}/analysis",
        ]

        priority_tag = "FOCUS" if is_focus else "standard"
        print("\n=======================================================")
        print(f"[{priority_tag}] {code} ({name})  symbol={yahoo_symbol}  lookback={limit_months}m")
        print("Querying snapshots on Wayback Machine for multiple domains...")

        all_snapshots = []
        queried_urls = set()
        query_skip_reason = ""
        latest_month_to_fetch = str(config.get("wayback", {}).get("latest_month_to_fetch", "2026-04"))
        cutoff_yyyymm = latest_month_to_fetch.replace("-", "")
        for url in candidate_urls:
            if time_budget_exhausted(deadline):
                print("Runtime budget reached during CDX queries. Exiting gracefully.")
                query_skip_reason = "runtime_budget_exhausted"
                break
            print(f"  Querying: {url}")
            queried_urls.add(url)
            snaps, network_blocked, query_attempts = fetch_wayback_snapshots(url)
            query_id = hashlib.sha256(f"{run_id}|{run_attempt}|{code}|{url}".encode("utf-8")).hexdigest()[:20]
            final_query_result = query_attempts[-1] if query_attempts else {"result": "unknown", "http_status": "", "error": ""}
            for query_attempt in query_attempts:
                append_csv_row(cdx_queries_csv, CDX_QUERY_COLUMNS, {
                    "run_id": run_id,
                    "run_attempt": run_attempt,
                    "query_id": query_id,
                    "stock_code": code,
                    "company_name": name,
                    "yahoo_symbol": yahoo_symbol,
                    "query_url": url,
                    "request_attempt": query_attempt.get("request_attempt", ""),
                    "result": query_attempt.get("result", ""),
                    "http_status": query_attempt.get("http_status", ""),
                    "candidate_count": len(snaps) if query_attempt is query_attempts[-1] else "",
                    "error": query_attempt.get("error", ""),
                    "process_timestamp": utc_now(),
                })
            print(f"    Found {len(snaps)} CDX candidates (final query: {final_query_result.get('result', 'unknown')}).")
            for snap in snaps:
                snap["query_id"] = query_id
            all_snapshots.extend(snaps)
            network_block_streak = network_block_streak + 1 if network_blocked else 0
            if network_block_streak >= NETWORK_BLOCK_STREAK_LIMIT:
                query_skip_reason = "network_block_streak_limit"
                break
            months_so_far = len({
                snap["timestamp"][:6] for snap in all_snapshots
                if snap["timestamp"][:6] <= cutoff_yyyymm
                and str(snap.get("statuscode", "")) == "200"
                and str(snap.get("mimetype", "")).startswith("text/html")
            })
            if months_so_far >= limit_months:
                # Already have enough monthly coverage from earlier mirror
                # domain(s) -- skip querying the rest to cut CDX request
                # volume (this is the traffic pattern most likely to trigger
                # archive.org's rate limiting in the first place).
                query_skip_reason = "historical_month_limit_satisfied"
                break
            time.sleep(1.0)

        for url in candidate_urls:
            if url in queried_urls:
                continue
            query_id = hashlib.sha256(f"{run_id}|{run_attempt}|{code}|{url}".encode("utf-8")).hexdigest()[:20]
            append_csv_row(cdx_queries_csv, CDX_QUERY_COLUMNS, {
                "run_id": run_id, "run_attempt": run_attempt, "query_id": query_id,
                "stock_code": code, "company_name": name, "yahoo_symbol": yahoo_symbol,
                "query_url": url, "request_attempt": 0, "result": "skipped",
                "candidate_count": "", "error": query_skip_reason or "not_queried",
                "process_timestamp": utc_now(),
            })

        valid_snapshots = [
            snap for snap in all_snapshots
            if str(snap.get("statuscode", "")) == "200"
            and str(snap.get("mimetype", "")).startswith("text/html")
            and str(snap.get("timestamp", ""))[:6] <= cutoff_yyyymm
        ]
        monthly_candidates: dict[str, list[dict]] = {}
        for snap in valid_snapshots:
            monthly_candidates.setdefault(snap["timestamp"][:6], []).append(snap)
        selected_months = set(sorted(monthly_candidates)[-limit_months:])
        priority_months = [
            str(month).replace("-", "")
            for month in config.get("wayback", {}).get("focus_priority_months", [])
        ] if is_focus else []
        ordered_months = [month for month in priority_months if month in selected_months]
        ordered_months.extend(sorted(selected_months - set(ordered_months)))
        if priority_months:
            prioritized = [f"{month[:4]}-{month[4:6]}" for month in ordered_months if month in priority_months]
            if prioritized:
                print(f"Focus priority months attempted first: {', '.join(prioritized)}")
        max_candidates_per_month = max(1, int(config.get("wayback", {}).get("max_candidates_per_month", 3)))
        selected_candidate_ranks: dict[str, int] = {}
        snapshots = []
        month_order = {month: index for index, month in enumerate(ordered_months)}
        for month in ordered_months:
            # Try the newest capture first, then fall back to older captures
            # from the same month if download or parsing fails.
            ordered_candidates = sorted(
                monthly_candidates[month], key=lambda item: item["timestamp"], reverse=True
            )
            seen_candidate_ids = set()
            unique_candidates = []
            for candidate in ordered_candidates:
                candidate_key = make_candidate_id(code, candidate.get("query_url", ""), candidate)
                if candidate_key not in seen_candidate_ids:
                    seen_candidate_ids.add(candidate_key)
                    unique_candidates.append(candidate)
            for rank, candidate in enumerate(unique_candidates[:max_candidates_per_month], start=1):
                candidate_id = make_candidate_id(code, candidate.get("query_url", ""), candidate)
                selected_candidate_ranks[candidate_id] = rank
                snapshots.append(candidate)
        for candidate in all_snapshots:
            candidate_id = make_candidate_id(code, candidate.get("query_url", ""), candidate)
            timestamp = str(candidate.get("timestamp", ""))
            month = timestamp[:6]
            if timestamp[:6] > cutoff_yyyymm:
                selection_status, selection_reason = "not_selected", "after_configured_month_cutoff"
            elif str(candidate.get("statuscode", "")) != "200" or not str(candidate.get("mimetype", "")).startswith("text/html"):
                selection_status, selection_reason = "not_selected", "not_http_200_html_capture"
            elif candidate_id in selected_candidate_ranks:
                if (code, month) in already_covered:
                    selection_status, selection_reason = "selected_but_skipped", "month_already_has_consensus_data"
                elif (code, timestamp) in covered_snapshots:
                    selection_status, selection_reason = "selected_but_skipped", "snapshot_already_succeeded_in_prior_run"
                else:
                    rank = selected_candidate_ranks[candidate_id]
                    selection_status = "selected_primary" if rank == 1 else "selected_fallback"
                    selection_reason = "newest_valid_capture_for_month" if rank == 1 else "fallback_capture_for_month"
            elif month not in selected_months:
                selection_status, selection_reason = "not_selected", "outside_lookback_window"
            else:
                selection_status, selection_reason = "not_selected", "per_month_candidate_limit_reached"
            append_csv_row(cdx_candidates_csv, CDX_CANDIDATE_COLUMNS, {
                "run_id": run_id,
                "run_attempt": run_attempt,
                "candidate_id": candidate_id,
                "query_id": candidate.get("query_id", ""),
                "stock_code": code,
                "company_name": name,
                "yahoo_symbol": yahoo_symbol,
                "query_url": candidate.get("query_url", ""),
                "snapshot_timestamp": timestamp,
                "forecast_month": f"{timestamp[:4]}-{timestamp[4:6]}" if len(timestamp) >= 6 else "",
                "original_url": candidate.get("original", ""),
                "mimetype": candidate.get("mimetype", ""),
                "cdx_statuscode": candidate.get("statuscode", ""),
                "digest": candidate.get("digest", ""),
                "length": candidate.get("length", ""),
                "selection_status": selection_status,
                "candidate_rank": selected_candidate_ranks.get(candidate_id, ""),
                "selection_reason": selection_reason,
                "discovered_timestamp": utc_now(),
            })
        print(f"Wayback month cutoff: fetching snapshots through {latest_month_to_fetch} only.")
        print(f"Total unique monthly snapshots after merging: {len(snapshots)}")

        snapshots.sort(key=lambda item: (month_order.get(item["timestamp"][:6], len(month_order)), selected_candidate_ranks[make_candidate_id(code, item.get("query_url", ""), item)]))
        for idx, snap in enumerate(snapshots, 1):
            if time_budget_exhausted(deadline):
                print("Runtime budget reached during snapshot loop. Exiting gracefully.")
                checkpoint_records(all_records, output_csv, history_csv if not args.no_merge else None)
                return

            ts = snap["timestamp"]
            snap_ym = ts[:6]
            asof_date = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}"
            attempt_key = (code, ts)
            candidate_id = make_candidate_id(code, snap.get("query_url", ""), snap)

            if (code, snap_ym) in already_covered:
                print(f"  [{idx}/{len(snapshots)}] {asof_date} already covered - skipping download.")
                continue
            if attempt_key in covered_snapshots:
                print(
                    f"  [{idx}/{len(snapshots)}] {asof_date} already recorded "
                    "in coverage matrix - skipping download."
                )
                continue

            print(f"  [{idx}/{len(snapshots)}] Downloading snapshot as of {asof_date} (gap to fill)...")
            html, network_blocked, download_metadata = download_html(ts, snap["original"])
            network_block_streak = network_block_streak + 1 if network_blocked else 0
            if not html:
                message = "Failed to download HTML"
                print(f"    {message}.")
                append_coverage_row(
                    coverage_csv,
                    make_coverage_row(
                        t, yahoo_symbol, snap, asof_date, "download_failed", message,
                        run_id=run_id, run_attempt=run_attempt, candidate_id=candidate_id,
                        download_metadata=download_metadata, parse_status="not_run",
                    ),
                )
                covered_snapshots.add(attempt_key)
                if network_block_streak >= NETWORK_BLOCK_STREAK_LIMIT:
                    break
                continue

            network_block_streak = 0

            metrics = parse_consensus_from_html(html)
            if not metrics:
                message = "Failed to parse tables from HTML"
                print(f"    {message}.")
                append_coverage_row(
                    coverage_csv,
                    make_coverage_row(
                        t, yahoo_symbol, snap, asof_date, "parse_failed", message,
                        run_id=run_id, run_attempt=run_attempt, candidate_id=candidate_id,
                        download_metadata=download_metadata, parse_status="failed",
                    ),
                )
                covered_snapshots.add(attempt_key)
                continue

            has_data = any(not np.isnan(v) for v in metrics.values())
            if not has_data:
                message = "Parse succeeded but all metrics were NaN"
                print(f"    {message}.")
                append_coverage_row(
                    coverage_csv,
                    make_coverage_row(
                        t, yahoo_symbol, snap, asof_date, "empty_metrics", message,
                        run_id=run_id, run_attempt=run_attempt, candidate_id=candidate_id,
                        download_metadata=download_metadata, parse_status="success_empty_metrics",
                        parsed_metric_count=0,
                    ),
                )
                covered_snapshots.add(attempt_key)
                continue

            record = {
                "stock_code": code,
                "company_name": name,
                "forecast_asof_date": asof_date,
                **metrics,
                "process_timestamp": utc_now(),
            }
            all_records.append(record)
            parsed_metric_count = sum(not np.isnan(value) for value in metrics.values())
            append_coverage_row(
                coverage_csv,
                make_coverage_row(
                    t, yahoo_symbol, snap, asof_date, "success", "",
                    run_id=run_id, run_attempt=run_attempt, candidate_id=candidate_id,
                    download_metadata=download_metadata, parse_status="success",
                    parsed_metric_count=parsed_metric_count,
                ),
            )
            covered_snapshots.add(attempt_key)
            already_covered.add((code, snap_ym))
            print("    Successfully parsed consensus data.")
            checkpoint_records(all_records, output_csv, history_csv if not args.no_merge else None)
            time.sleep(2.0)

    if not all_records:
        print("No historical snapshots successfully processed.")
        if history_csv and history_csv.exists():
            try:
                df_hist = pd.read_csv(history_csv, encoding="utf-8")
                if "process_timestamp" in df_hist.columns and len(df_hist) > 0:
                    df_hist.loc[df_hist.index[-1], "process_timestamp"] = utc_now()
                    df_hist.to_csv(history_csv, index=False, encoding="utf-8-sig")
                    print(f"Updated process_timestamp of the latest row in {history_csv} to signal successful run.")
            except Exception as e:
                print(f"Warning: Failed to update process_timestamp of existing history: {e}")
        return

    checkpoint_records(all_records, output_csv, history_csv if not args.no_merge else None)
    print(f"\nFinished! Wrote {len(all_records)} historical records to {output_csv}")


if __name__ == "__main__":
    try:
        main()
    finally:
        disconnect_wayback_cdp()
