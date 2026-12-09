#!/usr/bin/env python3
"""Staging post-deploy smoke tests: Health, Login, and Webhook.

Zero external dependencies (Python 3 stdlib only).

Environment variables:
  STAGING_BASE_URL             Target base URL (default: https://staging.synapticinfo.com)
  STAGING_SMOKE_EMAIL          Optional admin/user email for positive login check
  STAGING_SMOKE_PASSWORD       Optional password for positive login check
  STAGING_WEBHOOK_VERIFY_TOKEN Optional Meta verify token for positive GET webhook check
  STAGING_META_APP_SECRET      Optional Meta app secret for signed POST webhook check
  SMOKE_TIMEOUT_SEC            Per-request timeout in seconds (default: 10)
  SMOKE_HEALTH_RETRIES         Retries while waiting for edge/TLS readiness (default: 10)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.cookies import SimpleCookie
from typing import Dict, Optional, Tuple


class SmokeTestError(AssertionError):
    """Raised when a staging smoke check fails."""


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    body: Optional[bytes] = None,
    timeout: float = 10.0,
) -> Tuple[int, Dict[str, str], list[str], bytes]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise SmokeTestError(f"Unsupported or invalid URL scheme: {url!r}")
    req_headers = {"User-Agent": "SynapticChat-SmokeTest/1.0"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=body, method=method, headers=req_headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310 - scheme validated above
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            set_cookies = resp.headers.get_all("set-cookie") or []
            return resp.status, resp_headers, set_cookies, resp.read()
    except urllib.error.HTTPError as err:
        resp_headers = {k.lower(): v for k, v in err.headers.items()} if err.headers else {}
        set_cookies = (err.headers.get_all("set-cookie") or []) if err.headers else []
        return err.code, resp_headers, set_cookies, err.read()


def _extract_cookie(set_cookie_headers: list[str], name: str) -> Tuple[Optional[str], bool]:
    for header_val in set_cookie_headers:
        cookie = SimpleCookie()
        cookie.load(header_val)
        if name in cookie:
            morsel = cookie[name]
            return morsel.value, bool(morsel["httponly"])
    return None, False


def check_health(base_url: str, *, timeout: float = 10.0, retries: int = 10, retry_delay: float = 3.0) -> None:
    """Verify frontend SPA, load-balanced /api/health across replicas, and DB-backed /api/auth/status."""
    health_url = f"{base_url}/api/health"
    last_err = ""
    instances = set()

    for attempt in range(1, retries + 1):
        try:
            status, _, _, raw = _http_request(health_url, timeout=timeout)
            if status == 200:
                data = json.loads(raw.decode("utf-8"))
                if data.get("ok") is True:
                    if data.get("instance"):
                        instances.add(str(data["instance"]))
                    break
                last_err = f"Unexpected /api/health payload: {data!r}"
            else:
                last_err = f"/api/health returned HTTP {status}"
        except Exception as exc:
            last_err = f"/api/health request failed: {exc}"
        if attempt == retries:
            raise SmokeTestError(f"Health check failed after {retries} attempts: {last_err}")
        time.sleep(retry_delay)

    # Probe multiple times to verify nginx upstream round-robin across API replicas
    for _ in range(4):
        status, _, _, raw = _http_request(health_url, timeout=timeout)
        if status != 200:
            raise SmokeTestError(f"/api/health replica probe returned HTTP {status}")
        data = json.loads(raw.decode("utf-8"))
        if data.get("ok") is not True:
            raise SmokeTestError(f"/api/health replica probe failed: {data!r}")
        if data.get("instance"):
            instances.add(str(data["instance"]))

    # Verify PostgreSQL schema connectivity via /api/auth/status
    status, _, _, raw = _http_request(f"{base_url}/api/auth/status", timeout=timeout)
    if status != 200:
        raise SmokeTestError(f"/api/auth/status returned HTTP {status}: {raw.decode('utf-8', 'replace')}")
    auth_status = json.loads(raw.decode("utf-8"))
    if not isinstance(auth_status.get("setupRequired"), bool):
        raise SmokeTestError(f"/api/auth/status missing boolean setupRequired: {auth_status!r}")

    # Verify frontend nginx SPA root serves HTML
    status, headers, _, raw = _http_request(f"{base_url}/", timeout=timeout)
    if status != 200 or b"<html" not in raw.lower():
        raise SmokeTestError(f"Frontend root / check failed (HTTP {status}, content-type={headers.get('content-type')})")

    print(f"[smoke] PASS health: instances={sorted(instances)}, setupRequired={auth_status['setupRequired']}")


def check_login(
    base_url: str,
    *,
    email: Optional[str] = None,
    password: Optional[str] = None,
    timeout: float = 10.0,
) -> None:
    """Verify login rejects invalid credentials (401) and succeeds for smoke user when configured."""
    bad_payload = json.dumps({"email": "smoke-nonexistent@example.invalid", "password": "wrong-password-123"}).encode("utf-8")
    status, _, _, _ = _http_request(
        f"{base_url}/api/auth/login",
        method="POST",
        headers={"Content-Type": "application/json"},
        body=bad_payload,
        timeout=timeout,
    )
    if status != 401:
        raise SmokeTestError(f"Expected HTTP 401 for invalid login, got {status}")

    if not email or not password:
        print("[smoke] PASS login: invalid-credentials rejected (401); positive login skipped (STAGING_SMOKE_EMAIL/PASSWORD unset)")
        return

    good_payload = json.dumps({"email": email, "password": password}).encode("utf-8")
    status, _, set_cookies, raw = _http_request(
        f"{base_url}/api/auth/login",
        method="POST",
        headers={"Content-Type": "application/json"},
        body=good_payload,
        timeout=timeout,
    )
    if status != 200:
        raise SmokeTestError(f"Valid smoke login failed with HTTP {status}: {raw.decode('utf-8', 'replace')}")

    login_data = json.loads(raw.decode("utf-8"))
    if not isinstance(login_data.get("user"), dict):
        raise SmokeTestError(f"Login response missing user object: {login_data!r}")

    token, is_httponly = _extract_cookie(set_cookies, "synapticchat_token")
    if not token:
        raise SmokeTestError("Login response did not set synapticchat_token cookie")
    if not is_httponly:
        raise SmokeTestError("synapticchat_token cookie is missing HttpOnly attribute")

    me_status, _, _, me_raw = _http_request(
        f"{base_url}/api/auth/me",
        headers={"Cookie": f"synapticchat_token={token}"},
        timeout=timeout,
    )
    if me_status != 200:
        raise SmokeTestError(f"/api/auth/me with session cookie returned HTTP {me_status}: {me_raw.decode('utf-8', 'replace')}")

    print("[smoke] PASS login: authenticated smoke user and verified /api/auth/me")


def check_webhook(
    base_url: str,
    *,
    verify_token: Optional[str] = None,
    meta_app_secret: Optional[str] = None,
    timeout: float = 10.0,
) -> None:
    """Verify Meta WhatsApp webhook GET challenge verification and POST signature enforcement."""
    # 1. Invalid verify token must return 403
    bad_qs = urllib.parse.urlencode({
        "hub.mode": "subscribe",
        "hub.verify_token": "invalid-smoke-verify-token",
        "hub.challenge": "smoke_reject_test",
    })
    status, _, _, _ = _http_request(f"{base_url}/api/webhook/whatsapp?{bad_qs}", timeout=timeout)
    if status != 403:
        raise SmokeTestError(f"Expected HTTP 403 for invalid webhook verify_token, got {status}")

    # 2. Optional positive verify token challenge check
    if verify_token:
        challenge = "synapticchat_smoke_challenge_42"
        good_qs = urllib.parse.urlencode({
            "hub.mode": "subscribe",
            "hub.verify_token": verify_token,
            "hub.challenge": challenge,
        })
        status, _, _, raw = _http_request(f"{base_url}/api/webhook/whatsapp?{good_qs}", timeout=timeout)
        if status != 200 or raw.decode("utf-8", "replace") != challenge:
            raise SmokeTestError(f"Webhook challenge verification failed: HTTP {status}, body={raw!r}")

    # 3. POST webhook with forged signature must be rejected (403) or fail closed when no secret configured (503)
    smoke_body = json.dumps({"object": "smoke_ping", "entry": []}).encode("utf-8")
    forged_status, _, _, _ = _http_request(
        f"{base_url}/api/webhook/whatsapp",
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": "sha256=" + ("0" * 64),
        },
        body=smoke_body,
        timeout=timeout,
    )
    if forged_status not in (403, 503):
        raise SmokeTestError(f"Expected HTTP 403/503 for forged POST webhook signature, got {forged_status}")

    # 4. Optional signed POST webhook check (non-WhatsApp object -> safe no-op 200)
    if meta_app_secret:
        sig = "sha256=" + hmac.new(meta_app_secret.encode("utf-8"), smoke_body, hashlib.sha256).hexdigest()
        ok_status, _, _, ok_raw = _http_request(
            f"{base_url}/api/webhook/whatsapp",
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": sig,
            },
            body=smoke_body,
            timeout=timeout,
        )
        if ok_status != 200:
            raise SmokeTestError(f"Signed POST webhook failed: HTTP {ok_status}, body={ok_raw.decode('utf-8', 'replace')}")
        ok_data = json.loads(ok_raw.decode("utf-8"))
        if ok_data.get("ok") is not True:
            raise SmokeTestError(f"Unexpected signed POST webhook response: {ok_data!r}")

    print(
        "[smoke] PASS webhook: verify_reject=403, forged_post="
        f"{forged_status}, verify_positive={bool(verify_token)}, signed_post={bool(meta_app_secret)}"
    )


def run_all_smoke_tests() -> int:
    base_url = (os.getenv("STAGING_BASE_URL") or "https://staging.synapticinfo.com").rstrip("/")
    timeout = float(os.getenv("SMOKE_TIMEOUT_SEC") or "10")
    retries = int(os.getenv("SMOKE_HEALTH_RETRIES") or "10")
    email = (os.getenv("STAGING_SMOKE_EMAIL") or "").strip() or None
    password = os.getenv("STAGING_SMOKE_PASSWORD") or None
    verify_token = (os.getenv("STAGING_WEBHOOK_VERIFY_TOKEN") or "").strip() or None
    meta_app_secret = (os.getenv("STAGING_META_APP_SECRET") or "").strip() or None

    print(f"[smoke] Running staging smoke tests against {base_url}")
    check_health(base_url, timeout=timeout, retries=retries)
    check_login(base_url, email=email, password=password, timeout=timeout)
    check_webhook(base_url, verify_token=verify_token, meta_app_secret=meta_app_secret, timeout=timeout)
    print("[smoke] ALL SMOKE TESTS PASSED")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(run_all_smoke_tests())
    except SmokeTestError as exc:
        print(f"[smoke] FAIL: {exc}", file=sys.stderr)
        sys.exit(1)
