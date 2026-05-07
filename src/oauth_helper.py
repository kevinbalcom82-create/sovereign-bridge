#!/usr/bin/env python3
"""
oauth_helper.py — Microsoft Graph OAuth2 token manager

Client credentials flow for app-only access to Microsoft 365.
In-memory token caching with safety margin before expiry — avoids
fetching a fresh token on every Graph API call (faster + reduces
risk of throttling at the token endpoint).

Usage:
    from oauth_helper import get_token, graph_request

    r = graph_request("GET", f"/users/{PRIMARY_EMAIL}/messages")
    r.raise_for_status()
    messages = r.json()["value"]
"""

import os
import time
import logging
from pathlib import Path
from typing import Optional, Dict, Any

import requests
from dotenv import load_dotenv

load_dotenv(Path("/opt/sovereign/config/.env"))

log = logging.getLogger("sovereign.oauth")

# ───────────────────────── Configuration ──────────────────────────

TENANT_ID     = os.getenv("MS_TENANT_ID")
CLIENT_ID     = os.getenv("MS_CLIENT_ID")
CLIENT_SECRET = os.getenv("MS_CLIENT_SECRET")
PRIMARY_EMAIL = os.getenv("MS_PRIMARY_EMAIL")

GRAPH_BASE    = "https://graph.microsoft.com/v1.0"
TOKEN_URL     = f"https://login.microsoftonline.com/{TENANT_ID}/oauth2/v2.0/token"
SCOPE         = "https://graph.microsoft.com/.default"

# Refresh token this many seconds BEFORE actual expiry, to avoid
# race conditions where a token expires mid-request.
REFRESH_MARGIN_SEC = 60

# ─────────────────────── Token Cache (Module Singleton) ───────────

_token_cache: Dict[str, Any] = {
    "access_token": None,
    "expires_at": 0.0,
}


def _validate_config() -> None:
    """Check that all required env vars are present. Raise on missing.

    Done lazily (at first get_token() call) so import-time failures
    don't crash the whole bridge before logging is configured.
    """
    missing = [
        name for name, val in [
            ("MS_TENANT_ID", TENANT_ID),
            ("MS_CLIENT_ID", CLIENT_ID),
            ("MS_CLIENT_SECRET", CLIENT_SECRET),
            ("MS_PRIMARY_EMAIL", PRIMARY_EMAIL),
        ]
        if not val
    ]
    if missing:
        raise RuntimeError(
            f"Missing required env vars in /opt/sovereign/config/.env: "
            f"{', '.join(missing)}"
        )


def _fetch_fresh_token() -> Dict[str, Any]:
    """Hit Microsoft's token endpoint with client credentials.

    Returns dict with 'access_token' and 'expires_at' (absolute unix ts).
    Raises on any failure — caller must handle.
    """
    _validate_config()
    log.info("Fetching fresh access token from Microsoft...")

    r = requests.post(
        TOKEN_URL,
        data={
            "grant_type":    "client_credentials",
            "client_id":     CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "scope":         SCOPE,
        },
        timeout=30,
    )

    if r.status_code != 200:
        # Microsoft token endpoint returns rich error JSON — log it.
        log.error(f"Token request failed: {r.status_code} — {r.text[:500]}")
        r.raise_for_status()

    payload = r.json()
    expires_in = int(payload.get("expires_in", 3600))
    access_token = payload["access_token"]

    # Subtract margin so we refresh slightly before actual expiry
    expires_at = time.time() + expires_in - REFRESH_MARGIN_SEC

    log.info(
        f"Token acquired (valid {expires_in}s, "
        f"will refresh after {expires_in - REFRESH_MARGIN_SEC}s)"
    )

    return {"access_token": access_token, "expires_at": expires_at}


def get_token(force_refresh: bool = False) -> str:
    """Return a valid access token, fetching a fresh one if needed.

    Cache hit: returns the existing token (no network call).
    Cache miss/expired: fetches fresh, updates cache, returns it.

    Set force_refresh=True to bypass cache (e.g. on 401 retry).
    """
    now = time.time()

    if (
        not force_refresh
        and _token_cache["access_token"]
        and _token_cache["expires_at"] > now
    ):
        return _token_cache["access_token"]

    fresh = _fetch_fresh_token()
    _token_cache.update(fresh)
    return fresh["access_token"]

# ──────────────────────── Graph API Helper ────────────────────────

def graph_request(method: str,
                  path: str,
                  *,
                  params: Optional[dict] = None,
                  json_body: Optional[dict] = None,
                  timeout: int = 30,
                  _retry_on_401: bool = True) -> requests.Response:
    """Make an authenticated Graph API call with auto-retry on 401.

    Args:
        method:    "GET", "POST", "PATCH", "DELETE", etc.
        path:      Path AFTER the v1.0 prefix, e.g. "/users/foo/messages"
        params:    Querystring params dict
        json_body: JSON body dict (for POST/PATCH)
        timeout:   Request timeout seconds
        _retry_on_401: Internal — recursion guard for token refresh

    Returns the raw requests.Response (caller decides what to do with
    status codes, JSON parsing, etc.). Does NOT auto-raise — that's
    intentional, so callers can distinguish 404/429/etc. cleanly.

    Auto-handles ONE class of error: 401 Unauthorized triggers a
    forced token refresh and one retry. Any other error is returned
    as-is for the caller to handle.
    """
    url = f"{GRAPH_BASE}{path}"
    headers = {
        "Authorization": f"Bearer {get_token()}",
        "Accept":        "application/json",
    }
    if json_body is not None:
        headers["Content-Type"] = "application/json"

    r = requests.request(
        method=method,
        url=url,
        headers=headers,
        params=params,
        json=json_body,
        timeout=timeout,
    )

    # 401 → token may have been revoked or clock-skewed. Refresh once.
    if r.status_code == 401 and _retry_on_401:
        log.warning("Got 401 from Graph — forcing token refresh and retrying once")
        get_token(force_refresh=True)
        return graph_request(
            method, path,
            params=params, json_body=json_body, timeout=timeout,
            _retry_on_401=False,
        )

    return r

# ──────────────────────────── Self-test ───────────────────────────

if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    log.info("=" * 60)
    log.info("oauth_helper.py self-test")
    log.info(f"Tenant ID:     {TENANT_ID[:8]}...{TENANT_ID[-4:] if TENANT_ID else 'MISSING'}")
    log.info(f"Client ID:     {CLIENT_ID[:8]}...{CLIENT_ID[-4:] if CLIENT_ID else 'MISSING'}")
    log.info(f"Primary email: {PRIMARY_EMAIL}")
    log.info("=" * 60)

    # Test 1: Token acquisition
    log.info("Test 1: Acquiring access token...")
    t1 = get_token()
    assert t1 and len(t1) > 50, "Token looks invalid"
    log.info(f"✅ Test 1 PASS: token acquired (len={len(t1)})")

    # Test 2: Cache hit (should be instant, no log line about fetching)
    log.info("Test 2: Verifying cache hit on second call...")
    t0 = time.time()
    t2 = get_token()
    elapsed = time.time() - t0
    assert t1 == t2, "Cached token should match first token"
    assert elapsed < 0.1, f"Cache hit should be instant, took {elapsed:.3f}s"
    log.info(f"✅ Test 2 PASS: cache hit in {elapsed*1000:.1f}ms")

    # Test 3: Authenticated Graph call (list mail folders)
    log.info(f"Test 3: GET /users/{PRIMARY_EMAIL}/mailFolders ...")
    r = graph_request("GET", f"/users/{PRIMARY_EMAIL}/mailFolders")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}: {r.text[:200]}"
    folders = r.json().get("value", [])
    log.info(f"✅ Test 3 PASS: found {len(folders)} mail folders")
    for f in folders[:5]:
        log.info(
            f"   📁 {f['displayName']:30s}  "
            f"total={f['totalItemCount']:>4}  "
            f"unread={f['unreadItemCount']}"
        )

    # Test 4: Forced refresh (verify we can bypass cache)
    log.info("Test 4: Forced refresh...")
    t3 = get_token(force_refresh=True)
    assert t3 and len(t3) > 50, "Refreshed token looks invalid"
    log.info(f"✅ Test 4 PASS: forced refresh succeeded (len={len(t3)})")

    log.info("🎉 All oauth_helper.py self-tests passed.")
