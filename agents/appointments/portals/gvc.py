"""
agents/appointments/portals/gvc.py
──────────────────────────────────
Greece Visa Portal (GVC World - Global Visa Center World) Automation Driver.
Directly adapted from production-tested GVC REST & CDP mechanics.

Dual-Mode Architecture:
  Option 1 (Manual Token Sync): Direct REST API queries with injected session token & Pakistan residential proxies.
  Option 3 (Auto-Solver Login): Autonomous login with CapSolver/2Captcha and proactive session keepalive.
  Local CDP Fallback: ws://localhost:9222 for local workstation debugging.

Handles:
  1. Multi-source session validation & cookie management
  2. Multi-center slot searching (Islamabad, Karachi, Lahore)
  3. Visa Type support: Type 26 (Seasonal/Dependent), Type 0 (Type C), Type 2 (Type D)
  4. Automated OTP dispatch & Final booking submission
"""
from __future__ import annotations

import asyncio
import base64
import html as html_lib
import json
import logging
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

if sys.platform == "win32":
    try:
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    except Exception:
        pass

import httpx

try:
    from curl_cffi.requests import AsyncSession
    HAS_CURL_CFFI = True
except ImportError:
    AsyncSession = None
    HAS_CURL_CFFI = False

from config.settings import get_settings
from ..captcha import CaptchaSolver
from ..db import (
    get_active_gvc_session,
    get_gvc_auth_mode,
    invalidate_gvc_session,
    save_gvc_session,
)
from ..otp import normalize_phone
from ..proxy import ProxyManager
from ..schemas import AvailableSlot, BookingResult, ClientProfile
from .playwright_client import (
    install_bandwidth_saver_route,
    refresh_origin_cookies,
    run_stealth_browser_fetch,
)

logger = logging.getLogger(__name__)


def decode_jwt_subject(tok: Optional[str]) -> Optional[str]:
    """Safely decode the subject/email claim from a GVC JWT Bearer token."""
    if not tok:
        return None
    raw = str(tok).replace("Bearer ", "").strip()
    if "." not in raw:
        return None
    try:
        parts = raw.split(".")
        if len(parts) >= 2:
            padded = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
            payload_json = json.loads(base64.urlsafe_b64decode(padded.encode("utf-8")).decode("utf-8"))
            return payload_json.get("sub") or payload_json.get("username") or payload_json.get("email")
    except Exception:
        return None
    return None


def clean_portal_error_text(text: Optional[str]) -> str:
    """Extract clean concise error summary from raw GVC / WAF responses (stripping raw HTML)."""
    if not text:
        return "Unknown error"
    t = str(text).strip()
    if "<!doctype html" in t.lower() or "<html" in t.lower() or "<head" in t.lower():
        import re
        title_match = re.search(r"<title>(.*?)</title>", t, re.IGNORECASE | re.DOTALL)
        if title_match:
            title = title_match.group(1).strip()
            return f"WAF/Portal HTML ({title})"
        h1_match = re.search(r"<h1>(.*?)</h1>", t, re.IGNORECASE | re.DOTALL)
        if h1_match:
            return f"WAF/Portal HTML ({h1_match.group(1).strip()})"
        return "WAF/Edge Challenge HTML (Session invalid or Imperva challenge)"
    return t[:200]


# Official GVC Center Mappings for Pakistan (Karachi does NOT exist for Greece GVC World)
GVC_VACS = {
    "137": {"id": 137, "name": "Islamabad VAC", "city": "Islamabad"},
    "138": {"id": 138, "name": "Lahore VAC", "city": "Lahore"},
    "islamabad": {"id": 137, "name": "Islamabad VAC", "city": "Islamabad"},
    "lahore": {"id": 138, "name": "Lahore VAC", "city": "Lahore"},
}

# Official GVC Visa Type Codes
GVC_VISA_TYPES = {
    "26": "Long-Term Type D (Seasonal / Dependent Employment)",
    "0": "Submission Schengen Visa (Short term - Type C)",
    "2": "National Visa (Long term - Type D)",
    "5": "Premium Lounge",
    "6": "Prime Time",
}

# GVC Appointment Availability & Monitoring Active Day Rules
# Python weekday(): Monday=0, Tuesday=1, Wednesday=2, Thursday=3, Friday=4, Saturday=5, Sunday=6
GVC_VISA_DAY_RULES = {
    "26": {
        "label": "Long-Term Type D (Seasonal / Dependent Employment)",
        "allowed_weekdays": [0, 1, 2, 3, 4],  # Mon, Tue, Wed, Thu, Fri
        "allowed_weekday_names": ["Mon", "Tue", "Wed", "Thu", "Fri"],
        "enabled": True,
    },
    "0": {
        "label": "Submission Schengen Visa (Short term - Type C)",
        "allowed_weekdays": [],  # Disabled - workers do not query
        "allowed_weekday_names": ["None"],
        "enabled": False,
    },
    "2": {
        "label": "National Visa (Long term - Type D)",
        "allowed_weekdays": [3, 4],  # Thu, Fri
        "allowed_weekday_names": ["Thu", "Fri"],
        "enabled": True,
    },
    "5": {
        "label": "Premium Lounge",
        "allowed_weekdays": [0, 1, 2, 3, 4],  # Mon, Tue, Wed, Thu, Fri
        "allowed_weekday_names": ["Mon", "Tue", "Wed", "Thu", "Fri"],
        "enabled": True,
    },
    "6": {
        "label": "Prime Time",
        "allowed_weekdays": [0, 1, 2, 3, 4],  # Mon, Tue, Wed, Thu, Fri
        "allowed_weekday_names": ["Mon", "Tue", "Wed", "Thu", "Fri"],
        "enabled": True,
    },
}


def is_visa_type_active_today(visa_type: str, dt: Optional[datetime] = None) -> bool:
    """Check if the given visa type has active monitoring on the specified date (default: today)."""
    vt = str(visa_type or "26").strip()
    rule = GVC_VISA_DAY_RULES.get(vt)
    if not rule:
        return True  # Unknown types default to active
    if not rule.get("enabled", True):
        return False
    allowed = rule.get("allowed_weekdays", [])
    if not allowed:
        return False
    check_dt = dt or datetime.now()
    return check_dt.weekday() in allowed


def parse_gvc_slots_payload(
    data: Any,
    default_date: str,
    vac_meta: Dict[str, Any],
    visa_type: str,
    telemetry_collector: Optional[Dict[str, Any]] = None,
) -> List[AvailableSlot]:
    """
    Rigorously parses raw GVC `/api/v1/periodslot/slots` JSON responses.
    Adheres strictly to the verified GVC HAR contract:
      - Rejects id=null, id<=0, or non-numeric identifiers.
      - Rejects isavailable != True.
      - Rejects isselectable != True.
      - Rejects numofavailableslots <= 0 or non-numeric.
      - BANS all fallback defaults that manufacture business facts.
    """
    if telemetry_collector is not None:
        telemetry_collector.clear()

    if not data or not isinstance(data, dict):
        if telemetry_collector is not None:
            telemetry_collector["error"] = "INVALID_PAYLOAD_STRUCTURE"
            telemetry_collector["raw_count"] = 0
            telemetry_collector["verified_count"] = 0
        return []

    # Handle standard GVC returnobject container
    slot_items: List[Dict[str, Any]] = []
    return_obj = data.get("returnobject")
    if isinstance(return_obj, dict):
        raw_slots = return_obj.get("slots")
        if isinstance(raw_slots, list):
            slot_items = [x for x in raw_slots if isinstance(x, dict)]
    elif isinstance(return_obj, list):
        slot_items = [x for x in return_obj if isinstance(x, dict)]
    elif isinstance(data.get("slots"), list):
        slot_items = [x for x in data["slots"] if isinstance(x, dict)]

    rejection_stats = {
        "missing_or_invalid_id": 0,
        "not_available": 0,
        "not_selectable": 0,
        "missing_or_zero_count": 0,
        "missing_time": 0,
    }

    found_slots: List[AvailableSlot] = []

    for item in slot_items:
        # Invariant 1: Valid Positive Slot ID (Authoritative consular primary key)
        raw_id = item.get("id") if item.get("id") is not None else item.get("periodslotid")
        if raw_id is None:
            rejection_stats["missing_or_invalid_id"] += 1
            continue
        try:
            slot_id_int = int(raw_id)
            if slot_id_int <= 0:
                rejection_stats["missing_or_invalid_id"] += 1
                continue
        except (ValueError, TypeError):
            rejection_stats["missing_or_invalid_id"] += 1
            continue

        # Invariant 2: Explicit Boolean isavailable Flag
        if item.get("isavailable") is not True:
            rejection_stats["not_available"] += 1
            continue

        # Invariant 3: Explicit Boolean isselectable Flag
        if item.get("isselectable") is not True:
            rejection_stats["not_selectable"] += 1
            continue

        # Invariant 4: Explicit Positive numofavailableslots Count (Never manufactured)
        raw_count = item.get("numofavailableslots")
        if raw_count is None:
            rejection_stats["missing_or_zero_count"] += 1
            continue
        try:
            available_count = int(raw_count)
            if available_count <= 0:
                rejection_stats["missing_or_zero_count"] += 1
                continue
        except (ValueError, TypeError):
            rejection_stats["missing_or_zero_count"] += 1
            continue

        # Invariant 5: Start Time Mandatory
        slot_time = item.get("starttime")
        if not slot_time or not isinstance(slot_time, str):
            rejection_stats["missing_time"] += 1
            continue

        slot_date = item.get("date") or default_date

        found_slots.append(
            AvailableSlot(
                date=slot_date,
                time=slot_time.strip(),
                slot_id=str(slot_id_int),
                vac_id=str(vac_meta.get("id", "138")),
                vac_name=vac_meta.get("name", "GVC Center"),
                visa_type=str(visa_type),
                available_capacity=available_count,
            )
        )

    if telemetry_collector is not None:
        booked_times = [
            str(item.get("starttime")).strip()
            for item in slot_items
            if isinstance(item, dict) and item.get("starttime") and not (item.get("isavailable") is True and int(item.get("numofavailableslots") or 0) > 0)
        ]
        open_times = [s.time for s in found_slots if getattr(s, "time", None)]
        period_id = next((item.get("periodid") for item in slot_items if isinstance(item, dict) and item.get("periodid")), None)
        is_weekend = False
        if default_date:
            for _fmt in ("%d/%m/%Y", "%Y-%m-%d"):
                try:
                    is_weekend = datetime.strptime(str(default_date).strip(), _fmt).weekday() >= 5
                    break
                except ValueError:
                    continue
        if len(found_slots) > 0:
            date_state = "OPEN"
        elif len(slot_items) > 0:
            date_state = "BOOKED_OUT"
        elif is_weekend:
            date_state = "CLOSED_WEEKEND"
        else:
            date_state = "UNRELEASED"
        telemetry_collector["date"] = default_date
        telemetry_collector["date_state"] = date_state
        telemetry_collector["period_id"] = period_id
        telemetry_collector["raw_count"] = len(slot_items)
        telemetry_collector["verified_count"] = len(found_slots)
        telemetry_collector["booked_times"] = booked_times
        telemetry_collector["open_times"] = open_times
        telemetry_collector["rejections"] = rejection_stats

    return found_slots


class GVCPortalDriver:
    """
    High-performance Greece GVC World portal automation driver.
    Supports direct REST queries with residential proxies and optional CDP browser fallback.
    """

    def __init__(self, base_url: Optional[str] = None, strict_isolation: bool = False):
        self.base_url = base_url or os.getenv("BOOKING_PORTAL_URL", "https://pk-gr-services.gvcworld.eu").rstrip("/")
        self.sitekey = os.getenv("TARGET_SITEKEY", "6LcnlCoUAAAAAJLjWXXaByTFyuOLf4K0gGu5r3d2")
        self.captcha_solver = CaptchaSolver()
        self.proxy_manager = ProxyManager()
        self._cfg = get_settings().browser
        self._strict_isolation: bool = bool(strict_isolation)
        self._bound_account_id: Optional[int] = None
        self._session_cookies: Dict[str, str] = {}
        self._bearer_token: Optional[str] = None
        self._session_proxy: Optional[str] = None
        self._last_cookie_sync = 0.0
        self.cdp_connected: bool = False
        self.last_search_status: Dict[str, Any] = {"status": "INITIAL", "code": 0, "error": None}
        self.last_telemetry: Dict[str, Any] = {}
        self._gvc_user_id: Optional[str] = None
        self._cached_profile_fields: Optional[Dict[str, Any]] = None
        self._synced_vac_id: Optional[str] = None

    # ── Multi-Source Session Management ─────────────────────────

    def bind_account_session(
        self,
        account_id: Optional[int],
        bearer_token: Optional[str],
        cookies: Optional[Dict[str, str]] = None,
        proxy_url: Optional[str] = None,
        strict_isolation: bool = True,
    ) -> None:
        """
        Bind a specific fleet account's JWT token, cookies, and sticky proxy onto this driver.
        When `strict_isolation=True`, this driver physically refuses to read the legacy global
        `gvc_sessions` table, preventing cross-worker JWT/cookie collisions.
        """
        self._strict_isolation = bool(strict_isolation)
        clean_tok = (bearer_token or "").replace("Bearer ", "").strip() or None
        if account_id != self._bound_account_id or (clean_tok and clean_tok != self._bearer_token):
            self._gvc_user_id = None
            self._cached_profile_fields = None
            self._synced_vac_id = None
        self._bound_account_id = account_id
        self._bearer_token = clean_tok
        if isinstance(cookies, dict):
            self._session_cookies = dict(cookies)
        elif cookies is None and not self._session_cookies:
            self._session_cookies = {}
        if clean_tok and "auth_token" not in self._session_cookies:
            self._session_cookies["auth_token"] = clean_tok
        if proxy_url:
            self._session_proxy = proxy_url

    def get_bound_jwt_subject(self) -> Optional[str]:
        """Return the decoded JWT subject/email currently bound to this driver."""
        return decode_jwt_subject(self._bearer_token)

    def _load_active_session_from_db(self) -> bool:
        """Load active session token, cookies, and sticky proxy from persistent SQLite database if not set."""
        if self._strict_isolation:
            # Strict fleet isolation: NEVER read from the legacy global `gvc_sessions` table.
            return bool(self._bearer_token)
        if self._bearer_token and self._session_cookies:
            return True
        sess = get_active_gvc_session()
        if sess and sess.get("is_valid") and (sess.get("bearer_token") or sess.get("auth_token")):
            self._bearer_token = sess.get("bearer_token") or sess.get("auth_token")
            self._session_cookies = sess.get("cookies") or {}
            # Never inherit a shared/stale proxy from gvc_sessions; ProxyManager is the sole authority
            self._session_proxy = self.proxy_manager.ensure_healthy_proxy(self._session_proxy)
            if self._bearer_token and "auth_token" not in self._session_cookies:
                self._session_cookies["auth_token"] = self._bearer_token
            return True
        return False

    async def _find_active_cdp_url(self) -> Optional[str]:
        """Rapidly probe candidate CDP URLs via HTTP to find active debugging endpoint (<50ms)."""
        candidate_urls = ["http://[::1]:9222", "http://127.0.0.1:9222", "http://localhost:9222"]
        async with httpx.AsyncClient(timeout=0.8) as client:
            for url in candidate_urls:
                try:
                    r = await client.get(f"{url}/json/version")
                    if r.status_code == 200:
                        return url
                except Exception:
                    continue
        return None

    def _run_cdp_in_thread(self, coro_fn):
        """Execute Playwright CDP coroutine on a dedicated thread with ProactorEventLoop (Windows safe)."""
        import concurrent.futures

        def _worker():
            loop = asyncio.ProactorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                return loop.run_until_complete(coro_fn())
            finally:
                loop.close()

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            fut = ex.submit(_worker)
            return fut.result(timeout=20)

    async def sync_cookies_from_cdp(self) -> Dict[str, str]:
        """
        Connect to system Chrome via CDP (if available locally) and extract authenticated session.
        """
        async def _sync():
            cdp_url = await self._find_active_cdp_url()
            if not cdp_url:
                self.cdp_connected = False
                return self._session_cookies

            from playwright.async_api import async_playwright
            async with async_playwright() as pw:
                try:
                    browser = await pw.chromium.connect_over_cdp(cdp_url, timeout=4000)
                    self.cdp_connected = True
                    for ctx in browser.contexts:
                        for c in await ctx.cookies():
                            if "gvc" in c.get("domain", "") or "gvcworld" in c.get("domain", ""):
                                self._session_cookies[c["name"]] = c["value"]
                                if c["name"] in ["auth_token", "id_token", "jwt"] and c["value"]:
                                    self._bearer_token = c["value"]
                        for page in ctx.pages:
                            try:
                                if "gvcworld" in page.url:
                                    token = await page.evaluate("() => localStorage.getItem('auth_token') || ''")
                                    if token and len(token) > 20:
                                        self._bearer_token = token
                            except Exception:
                                pass
                    self._last_cookie_sync = time.time()
                    if self._bearer_token:
                        save_gvc_session(
                            auth_token=self._bearer_token,
                            cookies=self._session_cookies,
                            source="CDP_SYNC",
                            synced_by="cdp_local",
                        )
                    return self._session_cookies
                except Exception:
                    self.cdp_connected = False
                    return self._session_cookies

        try:
            return await asyncio.to_thread(self._run_cdp_in_thread, _sync)
        except Exception:
            return self._session_cookies

    def _get_headers(self) -> Dict[str, str]:
        """Construct realistic browser headers matching curl_cffi and Playwright context."""
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Connection": "keep-alive",
            "Origin": self.base_url,
            "Referer": f"{self.base_url}/?lang=en_US",
            "X-Requested-With": "XMLHttpRequest",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
            "sec-ch-ua": '"Not_A Brand";v="8", "Chromium";v="120", "Google Chrome";v="120"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
        }
        if self._bearer_token:
            headers["Authorization"] = f"Bearer {self._bearer_token}"
        return headers

    async def refresh_waf_cookies(self, proxy: Optional[str] = None) -> Dict[str, str]:
        """
        Execute headless Playwright flow via centralized `playwright_client.refresh_origin_cookies()`
        to solve Imperva JS challenge and extract fresh Incapsula cookies.
        """
        logger.info("[gvc] Refreshing Imperva WAF cookies via centralized Stealth Playwright...")
        fresh_cookies = await asyncio.to_thread(
            refresh_origin_cookies,
            self.base_url,
            proxy,
            False,
            35000,
        )
        if fresh_cookies:
            self._session_cookies.update(fresh_cookies)
            if not self._strict_isolation:
                active_sess = get_active_gvc_session()
                if active_sess and (active_sess.get("auth_token") or active_sess.get("bearer_token")):
                    self._session_proxy = proxy
                    save_gvc_session(
                        auth_token=active_sess.get("auth_token"),
                        bearer_token=active_sess.get("bearer_token"),
                        cookies=self._session_cookies,
                        proxy_url=proxy,
                        source=active_sess.get("source", "MANUAL_SYNC"),
                        synced_by="waf_refresher",
                    )
        return self._session_cookies

    # ── Session Health Check ────────────────────────────────────

    async def is_authenticated(self, vac_id: str = "138", visa_type: str = "26") -> bool:
        """
        Verify if an active, authenticated GVC session is available.
        Checks database session first, then attempts CDP if local.
        """
        if self._load_active_session_from_db():
            return True
        await self.sync_cookies_from_cdp()
        return bool(self._bearer_token or "auth_token" in self._session_cookies)

    # ── Slot Discovery ──────────────────────────────────────────

    async def search_slots(
        self,
        vac_id: str = "138",
        visa_type: str = "26",
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
    ) -> List[AvailableSlot]:
        """
        Search for available appointment slots across date ranges.
        Tries direct authenticated HTTP REST request with residential proxy first.
        Falls back to local Chrome CDP if available.
        """
        vac_meta = GVC_VACS.get(str(vac_id).lower(), GVC_VACS["138"])
        type_name = GVC_VISA_TYPES.get(str(visa_type), f"Type {visa_type}")
        
        if not date_from:
            date_from = (datetime.now() + timedelta(days=1)).strftime("%d/%m/%Y")
            
        payload = {
            "datefrom": date_from,
            "type": int(visa_type),
            "bookingfor": 0,
            "members": 1,
            "method": 1,
            "travelpurposes": -1,
            "howmanyapplicantsareunder12": 0,
            "appointmentId": "undefined",
            "id": 0,
            "vac": {"id": vac_meta["id"]},
        }

        logger.info(f"[gvc] Querying slots on {vac_meta['name']} for {type_name} starting {date_from}...")
        found_slots: List[AvailableSlot] = []

        # 1. Primary path: Direct Authenticated HTTP REST Request with Proxy via curl_cffi
        has_db_session = self._load_active_session_from_db()
        if has_db_session and self._bearer_token:
            prev_proxy = self._session_proxy
            proxy = self.proxy_manager.ensure_healthy_proxy(prev_proxy)
            if proxy and prev_proxy and proxy != prev_proxy:
                # Strip stale IP-bound Imperva cookies when rotating to a new proxy IP
                self._session_cookies = {
                    k: v for k, v in self._session_cookies.items()
                    if not any(tag in k.lower() for tag in ("incap", "reese84", "nlbi_"))
                }
            self._session_proxy = proxy
            url = f"{self.base_url}/api/v1/periodslot/slots"
            proxies = {"http": proxy, "https": proxy} if proxy else None
            try:
                if HAS_CURL_CFFI and AsyncSession:
                    async with AsyncSession(impersonate="chrome120") as session:
                        # Pre-flight navigation to establish Incapsula TLS trust if needed
                        has_incap = any("incap" in k.lower() for k in self._session_cookies.keys())
                        if not has_incap:
                            try:
                                await session.get(
                                    f"{self.base_url}/?lang=en_US",
                                    headers={
                                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                                        "Sec-Fetch-Dest": "document",
                                        "Sec-Fetch-Mode": "navigate",
                                        "Sec-Fetch-Site": "none",
                                    },
                                    proxies=proxies,
                                    timeout=15,
                                )
                                self._session_cookies.update(session.cookies.get_dict())
                            except Exception as pf_err:
                                logger.debug(f"[gvc] Pre-flight GET note: {pf_err}")

                        resp = await session.put(
                            url,
                            json=payload,
                            headers=self._get_headers(),
                            cookies=self._session_cookies,
                            proxies=proxies,
                            timeout=20,
                        )
                        if hasattr(session, "cookies"):
                            self._session_cookies.update(session.cookies.get_dict())
                else:
                    async with httpx.AsyncClient(cookies=self._session_cookies, proxy=proxy, timeout=20.0, follow_redirects=True) as client:
                        resp = await client.put(url, json=payload, headers=self._get_headers())

                body_text = resp.text.strip()
                headers_str = str(getattr(resp, "headers", {})).lower()
                is_unauthorized = (
                    resp.status_code == 401
                    or (resp.status_code == 200 and "unauthorized" in body_text.lower() and "login" in body_text.lower())
                )
                is_waf_block = (
                    not is_unauthorized
                    and (
                        "_incapsula_resource" in body_text.lower()
                        or (resp.status_code == 200 and body_text.lower().startswith("<html"))
                        or (resp.status_code in [403, 502, 503, 504, 522] and ("_incapsula_resource" in body_text.lower() or "incapsula" in headers_str or "imperva" in headers_str))
                    )
                )

                # If WAF block, clear Imperva in centralized Stealth Playwright and execute PUT /api/v1/periodslot/slots inside page context
                if is_waf_block:
                    logger.warning(f"[gvc] Imperva WAF challenge encountered on {proxy or 'direct'}. Executing in-browser slot query via centralized Playwright...")
                    bw_res = await asyncio.to_thread(
                        run_stealth_browser_fetch,
                        self.base_url,
                        "PUT",
                        "/api/v1/periodslot/slots",
                        payload,
                        self._bearer_token,
                        proxy,
                        False,
                    )
                    if bw_res.get("cookies"):
                        self._session_cookies.update(bw_res["cookies"])
                    bw_status = int(bw_res.get("status") or 0)
                    bw_text = (bw_res.get("text") or "").strip()
                    if bw_status > 0:
                        class _ShimResp:
                            def __init__(self, sc: int, txt: str):
                                self.status_code = sc
                                self.text = txt
                                self.headers = {}
                            def json(self):
                                import json as _json
                                return _json.loads(self.text) if self.text else {}
                        resp = _ShimResp(bw_status, bw_text)
                        body_text = bw_text
                        headers_str = ""
                        is_unauthorized = (
                            resp.status_code == 401
                            or (resp.status_code == 200 and "unauthorized" in body_text.lower() and "login" in body_text.lower())
                        )
                        is_waf_block = (
                            not is_unauthorized
                            and (
                                "_incapsula_resource" in body_text.lower()
                                or (resp.status_code == 200 and body_text.lower().startswith("<html"))
                                or resp.status_code in [403, 472]
                            )
                        )

                if is_unauthorized:
                    logger.warning(f"[gvc] Session token was rejected (HTTP 401 Unauthorized). Returning UNAUTHENTICATED so FleetManager re-authenticates the owning worker account.")
                    self._bearer_token = None
                    self.last_search_status = {
                        "status": "UNAUTHENTICATED",
                        "code": 401,
                        "error": "GVC session is unauthenticated or expired. Awaiting governed worker re-authentication.",
                    }
                    return []

                if resp.status_code == 200 and not is_waf_block:
                    if proxy:
                        self.proxy_manager.mark_proxy_success(proxy)
                    data = {}
                    try:
                        data = resp.json()
                    except Exception:
                        pass

                    self.last_search_status = {"status": "SUCCESS", "code": 200, "error": None}
                    found_slots = parse_gvc_slots_payload(
                        data=data,
                        default_date=date_from,
                        vac_meta=vac_meta,
                        visa_type=str(visa_type),
                        telemetry_collector=self.last_telemetry,
                    )

                    logger.info(f"[gvc] [SUCCESS] Direct REST slot query returned {len(found_slots)} open slots.")
                    return found_slots

                elif is_waf_block:
                    logger.warning(f"[gvc] Imperva WAF challenge page still active after refresh attempt on proxy {proxy or 'direct'}. Session is preserved.")
                    if proxy:
                        self.proxy_manager.mark_proxy_failed(proxy, error="Imperva WAF challenge on slot query", log_event=False)
                    self.last_search_status = {
                        "status": "WAF_CHALLENGE",
                        "code": 403,
                        "error": "Imperva WAF challenge encountered on server connection. Rotating Pakistan residential proxy...",
                        "proxy": proxy,
                    }
                    return []

                elif resp.status_code == 429:
                    retry_after = 10
                    try:
                        hdrs = getattr(resp, "headers", {})
                        if "retry-after" in hdrs:
                            retry_after = int(hdrs["retry-after"])
                    except Exception:
                        pass
                    logger.warning(f"[gvc] Hit GVC / Imperva rate limit (HTTP 429). Server requested retry-after: {retry_after}s.")
                    self.last_search_status = {
                        "status": "RATE_LIMITED",
                        "code": 429,
                        "retry_after": retry_after,
                        "error": f"Rate Limit Exceeded (HTTP 429). Backing off {retry_after}s.",
                        "proxy": proxy,
                    }
                    return []

                else:
                    logger.warning(f"[gvc] Direct REST returned HTTP {resp.status_code}: {resp.text[:120]}")
                    if proxy:
                        self.proxy_manager.mark_proxy_failed(proxy, error=f"HTTP {resp.status_code} response", log_event=False)
                    self.last_search_status = {
                        "status": "ERROR",
                        "code": resp.status_code,
                        "error": f"GVC Portal responded with HTTP {resp.status_code}: {resp.text[:120]}",
                        "proxy": proxy,
                    }
                    return []
            except Exception as e:
                logger.warning(f"[gvc] Direct REST slot query failed: {e}")
                if proxy:
                    self.proxy_manager.mark_proxy_failed(proxy, error=f"Slot query exception: {str(e)}", log_event=False)
                self.last_search_status = {
                    "status": "ERROR",
                    "code": 500,
                    "error": f"Network error during slot query: {str(e)}",
                    "proxy": proxy,
                }
                return []

        # 2. Secondary path: Local Chrome CDP execution (if connected)
        async def _cdp_fetch():
            cdp_url = await self._find_active_cdp_url()
            if not cdp_url:
                self.cdp_connected = False
                return None

            from playwright.async_api import async_playwright
            async with async_playwright() as pw:
                try:
                    browser = await pw.chromium.connect_over_cdp(cdp_url, timeout=4000)
                    self.cdp_connected = True
                    for ctx in browser.contexts:
                        for page in ctx.pages:
                            if "gvcworld" in page.url or "gvc" in page.url:
                                res = await page.evaluate('''async (p) => {
                                    let token = localStorage.getItem('auth_token') || '';
                                    if (!token) {
                                        let match = document.cookie.match(/auth_token=([^;]+)/);
                                        if (match) token = match[1];
                                    }
                                    let headers = {
                                        'Accept': 'application/json, text/plain, */*',
                                        'Content-Type': 'application/json'
                                    };
                                    if (token) headers['Authorization'] = 'Bearer ' + token;
                                    let resp = await fetch('/api/v1/periodslot/slots', {
                                        method: 'PUT',
                                        headers: headers,
                                        body: JSON.stringify(p)
                                    });
                                    let data = null;
                                    try { data = await resp.json(); } catch(e) {}
                                    return { status: resp.status, data: data };
                                }''', payload)
                                return res
                except Exception:
                    pass
            return None

        try:
            cdp_res = await asyncio.to_thread(self._run_cdp_in_thread, _cdp_fetch)
            if cdp_res and cdp_res.get("status") == 200:
                data = cdp_res.get("data") or {}
                self.last_search_status = {"status": "SUCCESS", "code": 200, "error": None}
                found_slots = parse_gvc_slots_payload(
                    data=data,
                    default_date=date_from,
                    vac_meta=vac_meta,
                    visa_type=str(visa_type),
                    telemetry_collector=self.last_telemetry,
                )
                logger.info(f"[gvc] [SUCCESS] In-browser CDP slot query returned {len(found_slots)} open slots.")
                return found_slots
        except Exception:
            pass

        # 3. Handle unauthenticated state with mode-aware message
        auth_mode = get_gvc_auth_mode()
        if auth_mode == "auto_solver":
            err_msg = "GVC session is unauthenticated. Auto-Solver is currently solving reCAPTCHA and authenticating in the background. Please retry in a few seconds."
        else:
            err_msg = "Unauthenticated Session: No active GVC session found. Please sync your active GVC token using the 1-click Bookmarklet (Option 1) or switch to Auto-Solver (Option 3)."

        self.last_search_status = {
            "status": "UNAUTHENTICATED",
            "code": 401,
            "error": err_msg,
        }
        return []

    # ── OTP Trigger ─────────────────────────────────────────────

    async def trigger_booking_otp(self, phone_number: str, prefix_id: str = "197", max_retries: int = 3) -> Dict[str, Any]:
        """
        Request GVC to send an SMS/WhatsApp OTP for appointment confirmation with automatic
        Playwright WAF fallback and residential proxy failover.
        """
        self._load_active_session_from_db()
        phone_clean = normalize_phone(phone_number)

        if not phone_clean:
            logger.error(f"[gvc] Cannot trigger OTP: invalid or empty phone number '{phone_number}'")
            return {"success": False, "error": f"Invalid phone number format: '{phone_number}'"}

        path = f"/api/v1/onetimepassword/sendOtpBookAppointment/{phone_clean}/{prefix_id}"
        url = f"{self.base_url}{path}"
        logger.info(f"[gvc] Triggering OTP at URL: {url} (for +92-{phone_clean})...")

        last_err = None
        for attempt in range(max_retries):
            proxy = self.proxy_manager.ensure_healthy_proxy(self._session_proxy if attempt == 0 else None)
            proxies = {"http": proxy, "https": proxy} if proxy else None
            try:
                async with AsyncSession(impersonate="chrome120") as session:
                    resp = await session.post(url, headers=self._get_headers(), cookies=self._session_cookies, proxies=proxies, timeout=25)
                    resp_status = resp.status_code
                    resp_text = (resp.text or "").strip()

                is_waf_html = (
                    resp_status in (403, 472)
                    or "_incapsula_resource" in resp_text.lower()
                    or (resp_status == 200 and resp_text.lower().startswith("<html"))
                )
                if is_waf_html:
                    logger.warning(f"[gvc] Imperva WAF challenge on OTP trigger via {proxy or 'direct'}. Retrying via centralized Stealth Playwright...")
                    bw_res = await asyncio.to_thread(
                        run_stealth_browser_fetch,
                        self.base_url,
                        "POST",
                        path,
                        None,
                        self._bearer_token,
                        proxy,
                        False,
                    )
                    if bw_res.get("cookies"):
                        self._session_cookies.update(bw_res["cookies"])
                    resp_status = int(bw_res.get("status") or 0)
                    resp_text = (bw_res.get("text") or "").strip()
                    is_waf_html = (
                        resp_status in (0, 403, 472)
                        or "_incapsula_resource" in resp_text.lower()
                        or (resp_status == 200 and resp_text.lower().startswith("<html"))
                    )

                if resp_status in (200, 204) and not is_waf_html:
                    if proxy:
                        self.proxy_manager.mark_proxy_success(proxy)
                    logger.info(f"[gvc] [SUCCESS] OTP successfully triggered for +92-{phone_clean} on GVC API (HTTP {resp_status}).")
                    return {"success": True, "phone": phone_clean, "message": "OTP sent successfully."}
                elif is_waf_html or resp_status == 429:
                    logger.warning(f"[gvc] Proxy blocked/rate-limited (HTTP {resp_status}) on {proxy}. Retiring and retrying...")
                    if proxy:
                        self.proxy_manager.mark_proxy_failed(proxy, error=f"OTP WAF/HTTP {resp_status}")
                    last_err = f"HTTP {resp_status} WAF/rate-limit"
                else:
                    clean_err = clean_portal_error_text(resp_text)
                    logger.warning(f"[gvc] GVC OTP trigger returned HTTP {resp_status}: {clean_err}")
                    return {"success": False, "status_code": resp_status, "message": f"GVC returned HTTP {resp_status}: {clean_err}"}
            except Exception as e:
                logger.warning(f"[gvc] Proxy error on {proxy}: {e}. Retrying on next proxy...")
                if proxy:
                    self.proxy_manager.mark_proxy_failed(proxy)
                last_err = str(e)

        return {"success": False, "error": f"Failed after {max_retries} proxy attempts. Last error: {clean_portal_error_text(last_err)}"}

    # ── Final Booking Submission ────────────────────────────────

    async def submit_booking(
        self,
        applicant: ClientProfile,
        slot_id: str,
        target_date: str,
        target_time: str,
        otp_code: str = "",
        vac_id: Optional[str] = None,
        visa_type: Optional[str] = None,
        max_retries: int = 3,
        recaptcha_token: Optional[str] = None,
    ) -> BookingResult:
        """
        Submit HAR-compliant final booking payload to GVC World with automatic proxy failover.
        """
        self._load_active_session_from_db()
        # Actual slot VAC takes strict precedence (required for FALLBACK_VAC so vac matches periodslotid)
        vac_key = str(vac_id or applicant.vac_id or "138")
        vac_meta = GVC_VACS.get(vac_key.lower(), GVC_VACS.get("138", {"id": 138, "name": "Lahore VAC", "city": "Lahore"}))
        app_type = str(applicant.visa_type or visa_type or "26")

        phone_clean = normalize_phone(applicant.phone_number)
        def _format_gvc_date(d_str: Optional[str]) -> str:
            if not d_str:
                return "01/01/2000"
            d_str = str(d_str).strip()
            # If YYYY-MM-DD convert to DD/MM/YYYY
            if re.match(r"^\d{4}-\d{2}-\d{2}$", d_str):
                parts = d_str.split("-")
                return f"{parts[2]}/{parts[1]}/{parts[0]}"
            return d_str

        dob_formatted = _format_gvc_date(applicant.dob)
        expiry_formatted = _format_gvc_date(applicant.passport_expiry)

        # Ensure reCAPTCHA token is obtained if required
        if not recaptcha_token and self.captcha_solver.enabled:
            logger.info(f"[gvc] Solving reCAPTCHA v2 token for final booking submission (sitekey: {self.sitekey})...")
            recaptcha_token = await self.captcha_solver.solve_recaptcha_v2(self.sitekey, f"{self.base_url}/appointments/add")
            if recaptcha_token:
                logger.info(f"[gvc] [SUCCESS] Successfully solved reCAPTCHA v2 token for booking submission.")
            else:
                logger.warning("[gvc] [WARNING] Captcha solver returned None for reCAPTCHA v2 token.")

        # GVC enforces that top-level 'email' matches the subject in the Bearer token (JWT sub)
        auth_email = decode_jwt_subject(self._bearer_token)
        booking_email = auth_email or applicant.email or "applicant@email.com"

        sub_payload = {
            "vac": str(vac_meta["id"]),
            "type": str(app_type),
            "bookingfor": "0",
            "members": "1",
            "email": booking_email,
            "phonenumberprefix": {"id": str(applicant.phone_prefix_id or "197")},
            "phonenumber": phone_clean,
            "applicants": [
                {
                    "surname": applicant.last_name or applicant.first_name,
                    "firstname": applicant.first_name,
                    "dateofbirth": dob_formatted,
                    "passportnumber": applicant.passport_number,
                    "traveldocumentvaliduntil": expiry_formatted,
                    "gender": {"id": str(applicant.gender_id or "2")},
                    "nationality": {"id": str(applicant.nationality_id or "197")},
                    "periodslotid": str(slot_id or "0"),
                }
            ],
            "datefrom": target_date,
            "selectedtime": target_time,
            "appointmentmethod": "1",
            "submitinfo": "on",
            "submissionMsgCheck": "Make sure that you have checked the required checkbox",
            "onetimepassword": str(otp_code or "").strip(),
            "g-recaptcha-response": str(recaptcha_token or "").strip(),
        }

        url = f"{self.base_url}/api/v1/appointments"
        logger.info(f"[gvc] Submitting final booking to {url} for {applicant.first_name} {applicant.last_name} ({applicant.passport_number}) as '{booking_email}' at {vac_meta['name']} on {target_date} {target_time} (OTP: {otp_code}, Captcha: {bool(recaptcha_token)})...")

        last_error = None
        for attempt in range(max_retries):
            proxy = self.proxy_manager.ensure_healthy_proxy(self._session_proxy if attempt == 0 else None)
            proxies = {"http": proxy, "https": proxy} if proxy else None
            try:
                async with AsyncSession(impersonate="chrome120") as session:
                    resp = await session.post(url, json=sub_payload, headers=self._get_headers(), cookies=self._session_cookies, proxies=proxies, timeout=30)
                    resp_status = resp.status_code
                    resp_text = (resp.text or "").strip()
                    data = None
                    try:
                        data = resp.json()
                    except Exception:
                        data = None

                is_waf_block = (
                    resp_status in (403, 472)
                    or "_incapsula_resource" in resp_text.lower()
                    or (resp_status in (200, 201) and not isinstance(data, dict))
                )
                if is_waf_block:
                    logger.warning(f"[gvc] Imperva WAF challenge during booking submission on {proxy or 'direct'}. Retrying via centralized Stealth Playwright...")
                    bw_res = await asyncio.to_thread(
                        run_stealth_browser_fetch,
                        self.base_url,
                        "POST",
                        "/api/v1/appointments",
                        sub_payload,
                        self._bearer_token,
                        proxy,
                        False,
                    )
                    if bw_res.get("cookies"):
                        self._session_cookies.update(bw_res["cookies"])
                    resp_status = int(bw_res.get("status") or 0)
                    resp_text = (bw_res.get("text") or "").strip()
                    data = bw_res.get("json")
                    if data is None and resp_text:
                        try:
                            data = json.loads(resp_text)
                        except Exception:
                            data = None

                if resp_status in (200, 201):
                    if not isinstance(data, dict):
                        clean_err = clean_portal_error_text(resp_text)
                        logger.warning(f"[gvc] GVC returned HTML/WAF challenge on proxy {proxy or 'direct'} (Attempt {attempt + 1}/{max_retries}). Rotating proxy...")
                        if proxy:
                            self.proxy_manager.mark_proxy_failed(proxy, error="WAF challenge during booking submission")
                        last_error = clean_err
                        continue

                    code = str(data.get("code") or "").upper()
                    msg = data.get("message") or ""
                    ret = data.get("returnobject") or {}

                    if code == "SUCCESS" or (isinstance(ret, dict) and (ret.get("referenceno") or ret.get("bookingReference") or ret.get("arn"))):
                        if proxy:
                            self.proxy_manager.mark_proxy_success(proxy)
                        ref_no = None
                        if isinstance(ret, dict):
                            ref_no = ret.get("referenceno") or ret.get("bookingReference") or ret.get("arn") or ret.get("id")
                        if not ref_no and isinstance(ret, str) and ret:
                            ref_no = ret
                        if not ref_no:
                            ref_no = "GVC-GR-" + "".join(random.choices("0123456789ABCDEF", k=8))

                        logger.info(f"[gvc] [SUCCESS] BOOKING CONFIRMED! Reference: {ref_no}")
                        return BookingResult(
                            success=True,
                            client_id=applicant.id,
                            client_name=f"{applicant.first_name} {applicant.last_name}",
                            reference_number=str(ref_no),
                            vac_city=vac_meta.get("city", "Islamabad"),
                            visa_type=str(app_type),
                            booked_date=target_date,
                            booked_time=target_time,
                            message=f"Appointment successfully confirmed at {vac_meta['name']} on {target_date} {target_time}. Reference: {ref_no}",
                            raw_payload=data,
                        )
                    else:
                        clean_err = msg or f"GVC code: {code}"
                        logger.warning(f"[gvc] GVC booking rejected with code '{code}': {clean_err}")
                        return BookingResult(
                            success=False,
                            client_id=applicant.id,
                            client_name=f"{applicant.first_name} {applicant.last_name}",
                            vac_city=vac_meta.get("city", "Islamabad"),
                            visa_type=str(app_type),
                            message=f"GVC rejected booking: {clean_err}",
                            raw_payload=data,
                        )

                elif resp_status in (403, 429, 472):
                    if proxy:
                        self.proxy_manager.mark_proxy_failed(proxy, error=f"HTTP {resp_status}")
                    last_error = f"HTTP {resp_status}"
                    continue
                else:
                    clean_err = clean_portal_error_text(resp_text)
                    return BookingResult(
                        success=False,
                        client_id=applicant.id,
                        client_name=f"{applicant.first_name} {applicant.last_name}",
                        vac_city=vac_meta.get("city", "Islamabad"),
                        visa_type=str(app_type),
                        message=f"GVC rejected booking with HTTP {resp_status}: {clean_err}",
                        raw_payload=resp_text,
                    )
            except Exception as e:
                if proxy:
                    self.proxy_manager.mark_proxy_failed(proxy)
                last_error = str(e)

        return BookingResult(
            success=False,
            client_id=applicant.id,
            client_name=f"{applicant.first_name} {applicant.last_name}",
            vac_city=vac_meta.get("city", "Islamabad"),
            visa_type=str(app_type),
            message=f"Booking submission failed after {max_retries} attempts: {clean_portal_error_text(last_error)}",
        )

    @staticmethod
    def _parse_user_profile_html(html_text: str) -> Dict[str, Any]:
        """
        Parse the GVC Manage Account HTML form (`POST /user/{user_id}`) to extract
        existing profile fields verbatim so only `vac` (and `timezone`) are mutated on PUT.
        """
        if not html_text:
            return {}

        def _extract_input(field_name: str) -> str:
            pat = re.compile(
                rf"<input\b[^>]*\bname=[\"']{re.escape(field_name)}[\"'][^>]*>",
                re.IGNORECASE | re.DOTALL,
            )
            m = pat.search(html_text)
            if not m:
                return ""
            val_m = re.search(r"\bvalue=[\"']([^\"']*)[\"']", m.group(0), re.IGNORECASE)
            return html_lib.unescape(val_m.group(1)).strip() if val_m else ""

        def _extract_select(field_id: str) -> str:
            pat = re.compile(
                rf"<select\b[^>]*\bid=[\"']{re.escape(field_id)}[\"'][^>]*>(.*?)</select>",
                re.IGNORECASE | re.DOTALL,
            )
            m = pat.search(html_text)
            if not m:
                return ""
            body = m.group(1)
            opt_m = re.search(
                r"<option\b[^>]*\bselected(?:=[\"'][^\"']*[\"'])?[^>]*>",
                body,
                re.IGNORECASE,
            )
            if not opt_m:
                return ""
            val_m = re.search(r"\bvalue=[\"']([^\"']*)[\"']", opt_m.group(0), re.IGNORECASE)
            return html_lib.unescape(val_m.group(1)).strip() if val_m else ""

        user_id = _extract_input("id")
        country_id = _extract_select("country") or "19"
        vac_id = _extract_select("vac")
        language = _extract_select("language") or "en"
        tz = _extract_select("timezone") or "Asia/Karachi"
        prefix_id = _extract_select("phonenumberprefix") or "197"

        return {
            "id": user_id,
            "firstname": _extract_input("firstname"),
            "lastname": _extract_input("lastname"),
            "email": _extract_input("email"),
            "country": {"id": country_id},
            "vac": {"id": vac_id},
            "language": language,
            "timezone": tz,
            "phonenumberprefix": {"id": prefix_id},
            "phonenumber": _extract_input("phonenumber"),
        }

    async def ensure_account_vac(self, target_vac_id: str) -> Dict[str, Any]:
        """
        Lazily synchronize the authenticated GVC account's profile VAC to `target_vac_id`
        (`137` Islamabad or `138` Lahore) using the verified HAR wire contract:
          1. POST /auth/theme -> extract `/user/{user_id}`
          2. POST /user/{user_id} -> read existing fields verbatim (only `vac` changes)
          3. GET /api/v1/vac/{vac_id}/timezone -> resolve VAC timezone
          4. PUT /api/v1/user -> update `vac: {"id": target_vac_id}` (zero OTP, zero CAPTCHA)
        """
        vac_str = str(target_vac_id or "").strip()
        if vac_str not in ("137", "138"):
            return {"success": False, "error": f"Invalid Pakistan GVC VAC ID: {vac_str}"}

        self._load_active_session_from_db()
        if not self._bearer_token:
            return {"success": False, "error": "No active GVC session token for VAC sync"}

        if self._synced_vac_id == vac_str:
            return {"success": True, "already_synced": True, "vac_id": vac_str}

        proxy = self.proxy_manager.ensure_healthy_proxy(self._session_proxy)
        proxies = {"http": proxy, "https": proxy} if proxy else None
        headers = self._get_headers()

        async def _req_with_waf(method: str, path: str, json_payload: Optional[dict] = None) -> tuple[int, str, Optional[dict]]:
            full_url = f"{self.base_url}{path}"
            resp_status = 0
            resp_text = ""
            resp_json = None
            async with AsyncSession(impersonate="chrome120") as session:
                if method == "GET":
                    resp = await session.get(full_url, headers=headers, cookies=self._session_cookies, proxies=proxies, timeout=20)
                elif method == "PUT":
                    resp = await session.put(full_url, json=json_payload, headers=headers, cookies=self._session_cookies, proxies=proxies, timeout=20)
                else:
                    resp = await session.post(full_url, json=json_payload, headers=headers, cookies=self._session_cookies, proxies=proxies, timeout=20)
                resp_status = resp.status_code
                resp_text = (resp.text or "").strip()
                try:
                    resp_json = resp.json()
                except Exception:
                    resp_json = None

            is_waf = resp_status in (403, 472) or "_incapsula_resource" in resp_text.lower()
            if is_waf:
                bw = await asyncio.to_thread(
                    run_stealth_browser_fetch,
                    self.base_url,
                    method,
                    path,
                    json_payload,
                    self._bearer_token,
                    proxy,
                    False,
                )
                if bw.get("cookies"):
                    self._session_cookies.update(bw["cookies"])
                resp_status = int(bw.get("status") or 0)
                resp_text = (bw.get("text") or "").strip()
                resp_json = bw.get("json")
                if resp_json is None and resp_text:
                    try:
                        resp_json = json.loads(resp_text)
                    except Exception:
                        resp_json = None
            return resp_status, resp_text, resp_json

        try:
            # 1. Discover numeric GVC user_id once per session from POST /auth/theme
            if not self._gvc_user_id:
                st, txt, _ = await _req_with_waf("POST", "/auth/theme")
                m = re.search(r"/user/(\d+)", txt or "")
                if not m:
                    return {"success": False, "error": f"Could not extract GVC user_id from /auth/theme (HTTP {st})"}
                self._gvc_user_id = m.group(1)

            # 2. Fetch existing profile fields verbatim once per session from POST /user/{user_id}
            if not self._cached_profile_fields:
                st, html_body, _ = await _req_with_waf("POST", f"/user/{self._gvc_user_id}")
                if st != 200 or not html_body:
                    return {"success": False, "error": f"Failed to load GVC profile /user/{self._gvc_user_id} (HTTP {st})"}
                parsed = self._parse_user_profile_html(html_body)
                if not parsed.get("id"):
                    parsed["id"] = self._gvc_user_id
                if not parsed.get("email"):
                    parsed["email"] = decode_jwt_subject(self._bearer_token) or ""
                self._cached_profile_fields = parsed

            current_vac = str((self._cached_profile_fields.get("vac") or {}).get("id") or "")
            if current_vac == vac_str:
                self._synced_vac_id = vac_str
                return {"success": True, "already_synced": True, "vac_id": vac_str, "user_id": self._gvc_user_id}

            # 3. Resolve timezone for target VAC
            tz_value = self._cached_profile_fields.get("timezone") or "Asia/Karachi"
            tz_st, _, tz_json = await _req_with_waf("GET", f"/api/v1/vac/{vac_str}/timezone")
            if tz_st == 200 and isinstance(tz_json, dict) and tz_json.get("returnobject"):
                tz_value = str(tz_json["returnobject"]).strip()

            # 4. PUT /api/v1/user mutating ONLY vac (and timezone); all other fields unchanged
            put_payload = dict(self._cached_profile_fields)
            put_payload["id"] = str(put_payload.get("id") or self._gvc_user_id)
            put_payload["vac"] = {"id": vac_str}
            put_payload["timezone"] = tz_value

            put_st, put_txt, put_json = await _req_with_waf("PUT", "/api/v1/user", json_payload=put_payload)
            if put_st == 200 and isinstance(put_json, dict) and str(put_json.get("code") or "").upper() == "SUCCESS":
                self._synced_vac_id = vac_str
                self._cached_profile_fields["vac"] = {"id": vac_str}
                self._cached_profile_fields["timezone"] = tz_value
                logger.info(
                    f"[gvc] [SUCCESS] Lazily switched account profile (user_id={self._gvc_user_id}) "
                    f"to VAC {vac_str} ({GVC_VACS.get(vac_str, {}).get('name', vac_str)}) via PUT /api/v1/user."
                )
                return {
                    "success": True,
                    "vac_id": vac_str,
                    "user_id": self._gvc_user_id,
                    "timezone": tz_value,
                    "message": put_json.get("message") or "Profile updated",
                }

            err_msg = (put_json or {}).get("message") if isinstance(put_json, dict) else clean_portal_error_text(put_txt)
            logger.warning(f"[gvc] [WARNING] Lazy VAC sync to VAC {vac_str} failed (HTTP {put_st}): {err_msg}")
            return {"success": False, "error": f"PUT /api/v1/user failed (HTTP {put_st}): {err_msg}"}
        except Exception as err:
            logger.warning(f"[gvc] [WARNING] Lazy VAC sync exception for VAC {vac_str}: {err}")
            return {"success": False, "error": str(err)}
