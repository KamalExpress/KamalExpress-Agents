"""
agents/appointments/fleet_manager.py
───────────────────────────────────
Multi-Account GVC Portal Fleet Manager & Parallel Worker Dispatcher.

Coordinates parallel autonomous booking workers across multiple staff GVC accounts.
Each account operates with defined capabilities:
  1. SLOT_CHECKER: Dedicated scanner. Polls VAC availability and populates SlotDiscoveryCache.
  2. BOOKER: Dedicated execution booker. Idles in "Hot Standby" and executes instant bookings upon slot detection.
  3. HYBRID: Combined autonomous worker (Default).
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Set

from .booking_engine import execute_booking

from .db import (
    claim_next_client,
    claim_next_client_any_date,
    claim_next_client_flexible_vac,
    get_client_by_id,
    _matches_date_range,
    record_discovered_hot_slots,
    get_active_hot_slots,
    mark_hot_slot_consumed,
    get_gvc_portal_accounts,
    get_gvc_portal_account_by_id,
    update_gvc_account_session,
    update_gvc_portal_account,
    update_client_status,
    log_system_event,
    mask_phone_pii,
    get_next_persona_name,
    save_raw_confirmation,
    record_worker_task,
    record_worker_error,
    record_booking_step,
    get_system_setting,
    get_discovered_slots_history,
    record_discovered_slot_history,
)
from .otp import wait_for_otp
from .portals.gvc import (
    GVCPortalDriver,
    GVC_VACS,
    GVC_VISA_TYPES,
    GVC_VISA_DAY_RULES,
    is_visa_type_active_today,
)
from .portals.gvc_auth import gvc_auth_solver
from .schemas import AvailableSlot, ClientProfile

logger = logging.getLogger(__name__)


def get_scan_pacing_profile() -> Dict[str, Any]:
    """
    Resolve mode-aware, WAF-safe scanning parameters from `system_settings`.
      - `drop_window`: win-first fast detection (5s negative cache, 3-6s scout jitter, 0.3-0.6s date spacing)
      - `normal`: off-drop proxy-saving cruise (45s negative cache, 15-30s scout jitter, 1.0s date spacing)
    """
    mode = (get_system_setting("scan_mode", "normal") or "normal").strip().lower()
    strategy = (
        get_system_setting("scan_date_strategy", "priority_plus_periodic_sweep")
        or "priority_plus_periodic_sweep"
    ).strip().lower()
    if mode == "drop_window":
        return {
            "mode": "drop_window",
            "strategy": strategy,
            "neg_ttl": 5,
            "sleep_min": 3.0,
            "sleep_max": 6.0,
            "date_delay_min": 0.3,
            "date_delay_max": 0.6,
            "full_sweep_every": 3,
        }
    return {
        "mode": "normal",
        "strategy": strategy,
        "neg_ttl": 45,
        "sleep_min": 15.0,
        "sleep_max": 30.0,
        "date_delay_min": 1.0,
        "date_delay_max": 1.2,
        "full_sweep_every": 4,
    }


class SlotDiscoveryCache:
    """
    Thread-safe shared cache for slot availability across workers with:
      1. Loop-safe `asyncio.Event` instant (<10ms) broadcast wakeup for BOOKER workers.
      2. Atomic in-flight `reserve_slot()` / `release_slot()` to prevent N-worker collisions on slots[0].
    """
    _instance: Optional[SlotDiscoveryCache] = None
    _lock = threading.Lock()

    def __init__(self):
        self._cache: Dict[str, dict] = {}
        self._halted_centers: Set[str] = set()
        self._reservations: Dict[str, int] = {}
        self._waiters: List[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
        # Unified In-RAM Date x Slot State Matrix:
        #   bucket ("vac_id:visa_type") -> date_str ("DD/MM/YYYY") -> {state, slots, ...}
        self._matrix: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._slot_index: Dict[str, tuple[str, str]] = {}  # slot_id -> (bucket, date_str)

    @classmethod
    def get_instance(cls) -> SlotDiscoveryCache:
        with cls._lock:
            if cls._instance is None:
                cls._instance = SlotDiscoveryCache()
            return cls._instance

    def _effective_capacity(self, slot: AvailableSlot) -> int:
        cap = int(getattr(slot, "available_capacity", 0) or 0)
        res = self._reservations.get(str(getattr(slot, "slot_id", "")), 0)
        return max(0, cap - res)

    def _notify_waiters_locked(self) -> None:
        for loop, ev in list(self._waiters):
            try:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(ev.set)
            except Exception:
                pass

    async def wait_for_open(self, timeout: float = 5.0) -> bool:
        """Await instant notification (<10ms) when any bucket receives genuine open slots."""
        if self.get_any_open() is not None:
            return True
        loop = asyncio.get_running_loop()
        ev = asyncio.Event()
        entry = (loop, ev)
        with self._lock:
            if self._get_any_open_locked() is not None:
                return True
            self._waiters.append(entry)
        try:
            await asyncio.wait_for(ev.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False
        finally:
            with self._lock:
                if entry in self._waiters:
                    self._waiters.remove(entry)

    def get(self, vac_id: str, visa_type: str) -> Optional[List[AvailableSlot]]:
        key = f"{vac_id}:{visa_type}"
        with self._lock:
            entry = self._cache.get(key)
            if not entry:
                return None
            if time.time() - entry["timestamp"] > entry["ttl"]:
                return None
            return entry["slots"]

    def _get_any_open_locked(self) -> Optional[tuple[str, str, List[AvailableSlot]]]:
        now_ts = time.time()
        for key, entry in self._cache.items():
            if now_ts - entry["timestamp"] > entry["ttl"]:
                continue
            slots = entry.get("slots") or []
            if any(self._effective_capacity(s) > 0 for s in slots):
                parts = key.split(":", 1)
                if len(parts) == 2:
                    return parts[0], parts[1], slots
        return None

    def get_any_open(self) -> Optional[tuple[str, str, List[AvailableSlot]]]:
        """Return (vac_id, visa_type, slots) for any unexpired bucket with unreserved open slots."""
        with self._lock:
            return self._get_any_open_locked()

    def reserve_slot(
        self,
        vac_id: str,
        visa_type: str,
        exclude_slot_ids: Optional[Set[str]] = None,
    ) -> Optional[AvailableSlot]:
        """Atomically reserve one unreserved open slot in the given bucket (prevents N-worker collisions)."""
        key = f"{vac_id}:{visa_type}"
        excluded = exclude_slot_ids or set()
        with self._lock:
            entry = self._cache.get(key)
            if not entry or (time.time() - entry["timestamp"] > entry["ttl"]):
                return None
            for slot in entry.get("slots") or []:
                sid = str(getattr(slot, "slot_id", ""))
                if sid in excluded:
                    continue
                if self._effective_capacity(slot) > 0:
                    self._reservations[sid] = self._reservations.get(sid, 0) + 1
                    self._sync_matrix_slot_state_locked(sid)
                    return slot
            return None

    def reserve_any_open_slot(
        self,
        exclude_slot_ids: Optional[Set[str]] = None,
    ) -> Optional[tuple[str, str, AvailableSlot, int]]:
        """Atomically reserve an unreserved open slot from any active bucket for cross-bucket BOOKER wakeup."""
        now_ts = time.time()
        excluded = exclude_slot_ids or set()
        with self._lock:
            for key, entry in self._cache.items():
                if now_ts - entry["timestamp"] > entry["ttl"]:
                    continue
                slots = entry.get("slots") or []
                open_count = sum(1 for s in slots if getattr(s, "available_capacity", 0) > 0)
                for slot in slots:
                    sid = str(getattr(slot, "slot_id", ""))
                    if sid in excluded:
                        continue
                    if self._effective_capacity(slot) > 0:
                        self._reservations[sid] = self._reservations.get(sid, 0) + 1
                        self._sync_matrix_slot_state_locked(sid)
                        parts = key.split(":", 1)
                        if len(parts) == 2:
                            return parts[0], parts[1], slot, open_count
            return None

    def release_slot(self, slot_id: str, consumed: bool = False) -> None:
        """Release an in-flight slot reservation; if `consumed=True`, decrement slot capacity."""
        sid = str(slot_id or "")
        if not sid:
            return
        with self._lock:
            curr = self._reservations.get(sid, 0)
            if curr > 1:
                self._reservations[sid] = curr - 1
            else:
                self._reservations.pop(sid, None)
            if consumed:
                for entry in self._cache.values():
                    for slot in entry.get("slots") or []:
                        if str(getattr(slot, "slot_id", "")) == sid and getattr(slot, "available_capacity", 0) > 0:
                            slot.available_capacity -= 1
                self._sync_matrix_slot_state_locked(sid, consumed=True)
            else:
                self._sync_matrix_slot_state_locked(sid, consumed=False)
                # Released unconsumed slot is available again — wake any waiting booker immediately
                self._notify_waiters_locked()

    def _sync_matrix_slot_state_locked(self, slot_id: str, consumed: bool = False) -> None:
        """Keep the in-RAM date x slot matrix synchronized with reservation/booking transitions."""
        loc = self._slot_index.get(str(slot_id))
        if not loc:
            return
        bucket, date_str = loc
        date_rec = (self._matrix.get(bucket) or {}).get(date_str)
        if not date_rec:
            return
        slot_rec = (date_rec.get("slots") or {}).get(str(slot_id))
        if not slot_rec:
            return

        if consumed:
            slot_rec["booked"] = int(slot_rec.get("booked", 0)) + 1
            if int(slot_rec.get("capacity", 0)) > 0:
                slot_rec["capacity"] = int(slot_rec["capacity"]) - 1
        res_cnt = self._reservations.get(str(slot_id), 0)
        slot_rec["reserved"] = res_cnt
        eff = max(0, int(slot_rec.get("capacity", 0)) - res_cnt)
        if int(slot_rec.get("capacity", 0)) <= 0:
            slot_rec["state"] = "BOOKED" if int(slot_rec.get("booked", 0)) > 0 else "UNAVAILABLE"
        elif eff <= 0:
            slot_rec["state"] = "RESERVED"
        else:
            slot_rec["state"] = "AVAILABLE"

        # Recompute date-level summary
        all_slots = list((date_rec.get("slots") or {}).values())
        open_rem = sum(1 for s in all_slots if int(s.get("capacity", 0)) > 0)
        date_rec["open_slots"] = open_rem
        date_rec["updated_at"] = time.time()
        if all_slots and open_rem == 0 and date_rec.get("state") == "OPEN":
            date_rec["state"] = "EXHAUSTED"

    def preload_month_matrix(
        self,
        month_str: str,
        vac_ids: Optional[List[str]] = None,
        visa_types: Optional[List[str]] = None,
        calendar_service: Any = None,
    ) -> Dict[str, Any]:
        """
        Pre-load all valid consular operational dates for `month_str` (e.g. '01/2027')
        into RAM as UNRELEASED placeholders across target VACs & visa types.
        Existing hydrated dates are preserved without overwriting live slot IDs.
        """
        if calendar_service is None:
            from .calendar_service import operational_calendar as calendar_service
        target_vacs = [str(v) for v in (vac_ids or ["137", "138"])]
        target_types = [str(vt) for vt in (visa_types or ["26", "2"])]
        dates_by_type = calendar_service.precompute_month(month_str, visa_types=target_types)

        # Normalize month_key to MM/YYYY
        clean_m = (month_str or "").strip()
        if "-" in clean_m:
            y_p, m_p = clean_m.split("-", 1)
            month_key = f"{int(m_p):02d}/{int(y_p):04d}"
        elif "/" in clean_m:
            m_p, y_p = clean_m.split("/", 1)
            month_key = f"{int(m_p):02d}/{int(y_p):04d}"
        else:
            month_key = clean_m

        loaded_dates = 0
        with self._lock:
            for vac_id in target_vacs:
                for vt in target_types:
                    bucket = f"{vac_id}:{vt}"
                    b_map = self._matrix.setdefault(bucket, {})
                    for d_str in dates_by_type.get(vt, []):
                        if d_str not in b_map:
                            b_map[d_str] = {
                                "date": d_str,
                                "month_key": month_key,
                                "state": "UNRELEASED",
                                "slots": {},
                                "booked_times": [],
                                "open_times": [],
                                "total_slots": 0,
                                "open_slots": 0,
                                "updated_at": 0.0,
                            }
                            loaded_dates += 1
        return {
            "month_key": month_key,
            "vac_ids": target_vacs,
            "visa_types": target_types,
            "loaded_dates": loaded_dates,
            "dates_per_type": {vt: len(dates_by_type.get(vt, [])) for vt in target_types},
        }

    def hydrate_date(
        self,
        vac_id: str,
        visa_type: str,
        date_str: str,
        state: str,
        slots: Optional[List[AvailableSlot]] = None,
        booked_times: Optional[List[str]] = None,
        open_times: Optional[List[str]] = None,
        total_slots: int = 0,
        cache_ttl: int = 90,
    ) -> None:
        """
        Hydrate a probed date in the RAM matrix with live server-issued periodslotids
        and capacity from PUT /api/v1/periodslot/slots. Automatically merges open slots
        into the bucket cache so bookers can fall back across all open dates in RAM.
        """
        bucket = f"{vac_id}:{visa_type}"
        parts = (date_str or "").split("/")
        month_key = f"{parts[1]}/{parts[2]}" if len(parts) == 3 else ""
        now_ts = time.time()
        open_list = [s for s in (slots or []) if getattr(s, "available_capacity", 0) > 0]
        eff_state = "OPEN" if open_list else (state or "UNRELEASED").upper()

        with self._lock:
            b_map = self._matrix.setdefault(bucket, {})
            existing = b_map.get(date_str) or {}
            prev_slots = existing.get("slots") or {}
            slot_map: Dict[str, Dict[str, Any]] = {}
            for s in open_list:
                sid = str(getattr(s, "slot_id", ""))
                if not sid:
                    continue
                res_cnt = self._reservations.get(sid, 0)
                cap = int(getattr(s, "available_capacity", 0) or 0)
                prev_booked = int((prev_slots.get(sid) or {}).get("booked", 0))
                slot_state = "RESERVED" if max(0, cap - res_cnt) == 0 else "AVAILABLE"
                slot_map[sid] = {
                    "slot_id": sid,
                    "time": str(getattr(s, "time", "") or ""),
                    "capacity": cap,
                    "reserved": res_cnt,
                    "booked": prev_booked,
                    "state": slot_state,
                }
                self._slot_index[sid] = (bucket, date_str)

            b_map[date_str] = {
                "date": date_str,
                "month_key": existing.get("month_key") or month_key,
                "state": eff_state,
                "slots": slot_map,
                "booked_times": list(booked_times or [])[:16],
                "open_times": list(open_times or [s["time"] for s in slot_map.values()])[:16],
                "total_slots": int(total_slots or len(slot_map)),
                "open_slots": len(slot_map),
                "updated_at": now_ts,
            }

            # Merge newly discovered open slots across dates into bucket cache (non-destructive)
            if open_list:
                cur_entry = self._cache.get(bucket)
                merged_by_id: Dict[str, AvailableSlot] = {}
                if cur_entry and (now_ts - cur_entry["timestamp"] <= cur_entry["ttl"]):
                    for prev_s in cur_entry.get("slots") or []:
                        if getattr(prev_s, "available_capacity", 0) > 0:
                            merged_by_id[str(prev_s.slot_id)] = prev_s
                for s in open_list:
                    merged_by_id[str(s.slot_id)] = s
                self._cache[bucket] = {
                    "slots": list(merged_by_id.values()),
                    "timestamp": now_ts,
                    "ttl": max(int(cache_ttl), 90),
                }
                self._halted_centers.add(bucket)
                self._notify_waiters_locked()

    def get_scannable_dates(
        self,
        vac_id: str,
        visa_type: str,
        candidate_dates: List[str],
        skip_booked_out_ttl: float = 120.0,
    ) -> List[str]:
        """
        Filter candidate scan dates using the RAM matrix so scouts skip dates recently
        confirmed BOOKED_OUT or EXHAUSTED and focus probes on UNRELEASED/OPEN dates.
        """
        bucket = f"{vac_id}:{visa_type}"
        now_ts = time.time()
        with self._lock:
            b_map = self._matrix.get(bucket) or {}
            filtered: List[str] = []
            for d_str in candidate_dates:
                rec = b_map.get(d_str)
                if not rec:
                    filtered.append(d_str)
                    continue
                st = rec.get("state", "UNRELEASED")
                age = now_ts - float(rec.get("updated_at") or 0.0)
                if st in ("BOOKED_OUT", "EXHAUSTED") and age < skip_booked_out_ttl:
                    continue
                filtered.append(d_str)
            return filtered if filtered else list(candidate_dates)

    def get_matrix_snapshot(
        self,
        vac_id: Optional[str] = None,
        visa_type: Optional[str] = None,
        month_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Return an O(1) RAM snapshot of the date x slot state matrix with summary counters."""
        with self._lock:
            buckets_out: Dict[str, Any] = {}
            summary = {
                "total_dates": 0,
                "unreleased_dates": 0,
                "open_dates": 0,
                "booked_out_dates": 0,
                "exhausted_dates": 0,
                "available_slots": 0,
                "reserved_slots": 0,
                "booked_slots": 0,
            }
            for bucket, date_map in sorted(self._matrix.items()):
                parts = bucket.split(":", 1)
                b_vac, b_visa = (parts[0], parts[1]) if len(parts) == 2 else (bucket, "")
                if vac_id and str(b_vac) != str(vac_id):
                    continue
                if visa_type and str(b_visa) != str(visa_type):
                    continue
                dates_list = []
                for d_str, rec in date_map.items():
                    if month_key and rec.get("month_key") != month_key:
                        continue
                    st = rec.get("state", "UNRELEASED")
                    summary["total_dates"] += 1
                    if st == "OPEN":
                        summary["open_dates"] += 1
                    elif st == "BOOKED_OUT":
                        summary["booked_out_dates"] += 1
                    elif st == "EXHAUSTED":
                        summary["exhausted_dates"] += 1
                    else:
                        summary["unreleased_dates"] += 1
                    slots_copy = []
                    for srec in (rec.get("slots") or {}).values():
                        sc = dict(srec)
                        slots_copy.append(sc)
                        if sc.get("state") == "AVAILABLE":
                            summary["available_slots"] += max(0, int(sc.get("capacity", 0)) - int(sc.get("reserved", 0)))
                        elif sc.get("state") == "RESERVED":
                            summary["reserved_slots"] += int(sc.get("reserved", 0))
                        summary["booked_slots"] += int(sc.get("booked", 0))
                    dates_list.append({
                        "date": d_str,
                        "month_key": rec.get("month_key", ""),
                        "state": st,
                        "open_slots": rec.get("open_slots", 0),
                        "total_slots": rec.get("total_slots", 0),
                        "open_times": list(rec.get("open_times") or []),
                        "booked_times": list(rec.get("booked_times") or []),
                        "slots": slots_copy,
                    })
                if dates_list:
                    buckets_out[bucket] = {
                        "vac_id": b_vac,
                        "visa_type": b_visa,
                        "dates": dates_list,
                    }
            return {"summary": summary, "buckets": buckets_out}

    def set(self, vac_id: str, visa_type: str, slots: List[AvailableSlot], ttl: int = 45) -> None:
        key = f"{vac_id}:{visa_type}"
        with self._lock:
            self._cache[key] = {
                "slots": slots,
                "timestamp": time.time(),
                "ttl": ttl,
            }
            if slots and any(getattr(s, "available_capacity", 0) > 0 for s in slots):
                self._halted_centers.add(key)
                self._notify_waiters_locked()

    def is_center_halted(self, vac_id: str, visa_type: str) -> bool:
        key = f"{vac_id}:{visa_type}"
        with self._lock:
            return key in self._halted_centers

    def resume_center(self, vac_id: Optional[str] = None, visa_type: Optional[str] = None) -> None:
        with self._lock:
            if vac_id and visa_type:
                key = f"{vac_id}:{visa_type}"
                self._halted_centers.discard(key)
                self._cache.pop(key, None)
            else:
                self._halted_centers.clear()
                self._cache.clear()
                self._reservations.clear()
                self._matrix.clear()
                self._slot_index.clear()


slot_cache = SlotDiscoveryCache.get_instance()


class AccountWorkerInstance:
    """
    Dedicated worker lifecycle for a single GVC portal account.
    """

    def __init__(self, account_id: int):
        self.account_id = account_id
        self._running = False
        self._task: Optional[asyncio.Task] = None
        # Strict isolation by construction: fleet workers NEVER read global gvc_sessions
        self._driver = GVCPortalDriver(strict_isolation=True)
        self._last_status = "IDLE"
        self._last_error: Optional[str] = None
        self._last_checked: Optional[str] = None
        self._last_checked_date: Optional[str] = None
        self._last_checked_dates: List[str] = []
        self._last_checked_times: List[str] = []
        self._last_date_states: Dict[str, Dict[str, Any]] = {}
        self._total_scans = 0
        self._total_booked = 0
        self._is_pre_staged = False

    @property
    def is_running(self) -> bool:
        return self._running and self._task is not None and not self._task.done()

    @property
    def is_authenticated(self) -> bool:
        acc = get_gvc_portal_account_by_id(self.account_id)
        return bool(acc and acc.get("is_authenticated") and (acc.get("auth_token") or acc.get("bearer_token")))

    @property
    def _is_authenticated(self) -> bool:
        return self.is_authenticated

    def get_telemetry(self) -> dict:
        acc = get_gvc_portal_account_by_id(self.account_id) or {}
        persona = acc.get("worker_persona_name") or get_next_persona_name(self.account_id)
        return {
            "account_id": self.account_id,
            "account_label": acc.get("account_label", f"Account #{self.account_id}"),
            "worker_persona_name": persona,
            "account_role": acc.get("account_role", "HYBRID"),
            "owner_username": acc.get("owner_username", "staff"),
            "email": acc.get("email", ""),
            "otp_phone": acc.get("otp_phone_number", ""),
            "otp_phone_masked": mask_phone_pii(acc.get("otp_phone_number")),
            "vac_id": acc.get("target_vac_id", "138"),
            "visa_type": acc.get("target_visa_type", "26"),
            "target_date_from": acc.get("target_date_from", ""),
            "is_running": self.is_running,
            "is_worker_active": acc.get("is_worker_active", True),
            "is_authenticated": acc.get("is_authenticated", False),
            "bound_jwt_subject": self._driver.get_bound_jwt_subject(),
            "is_pre_staged": self._is_pre_staged,
            "last_status": self._last_status,
            "last_error": self._last_error or acc.get("last_error"),
            "last_checked": self._last_checked or acc.get("last_checked_at"),
            "last_checked_date": self._last_checked_date,
            "last_checked_dates": list(self._last_checked_dates),
            "last_checked_times": list(self._last_checked_times),
            "last_date_states": dict(self._last_date_states),
            "unreleased_dates": sorted(d for d, info in self._last_date_states.items() if info.get("state") == "UNRELEASED"),
            "booked_out_dates": sorted(d for d, info in self._last_date_states.items() if info.get("state") == "BOOKED_OUT"),
            "total_scans": self._total_scans,
            "total_booked": acc.get("total_booked_count", 0),
        }

    def start(self) -> None:
        """Start the worker task for this account."""
        if self.is_running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop())
        logger.info(f"[fleet_worker #{self.account_id}] Started worker loop.")

    def stop(self) -> None:
        """Stop this account's worker task."""
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
        self._last_status = "STOPPED"
        logger.info(f"[fleet_worker #{self.account_id}] Stopped worker loop.")

    def pre_stage(self) -> bool:
        """Pre-stage worker (BOOKER, SLOT_CHECKER, or HYBRID) into warm session-bound readiness."""
        acc = get_gvc_portal_account_by_id(self.account_id)
        if not acc or not acc.get("is_authenticated"):
            self._is_pre_staged = False
            return False
        cookies_dict = {}
        try:
            cookies_dict = json.loads(acc.get("cookies_json") or "{}")
        except Exception:
            cookies_dict = {}
        self._driver.bind_account_session(
            account_id=self.account_id,
            bearer_token=acc.get("bearer_token") or acc.get("auth_token"),
            cookies=cookies_dict,
            proxy_url=acc.get("assigned_proxy_url") or self._driver._session_proxy,
            strict_isolation=True,
        )
        self._is_pre_staged = True
        role = (acc.get("account_role") or "HYBRID").upper()
        self._last_status = f"PRE_STAGED ({role} Hot Standby)"
        fleet_manager.log_event(
            f"Operator '{acc.get('worker_persona_name', 'Operator')}' ({role}) pre-staged in Hot Standby readiness on sticky session.",
            level="INFO",
            category="FLEET",
            account_id=self.account_id,
            worker_name=acc.get("worker_persona_name"),
        )
        return True

    async def _loop(self) -> None:
        """Independent polling and auto-booking loop."""
        # Stagger cold-start so 1 scout populates the 3m shared slot_cache before sibling workers poll
        stagger_s = (self.account_id % 8) * 2.0
        if stagger_s > 0:
            await asyncio.sleep(stagger_s)
        while self._running:
            try:
                acc = get_gvc_portal_account_by_id(self.account_id)
                if not acc:
                    logger.warning(f"[fleet_worker #{self.account_id}] Account removed from DB. Exiting worker.")
                    break

                if not acc.get("is_worker_active"):
                    self._last_status = "PAUSED (Worker Disabled by Staff)"
                    await asyncio.sleep(5)
                    continue

                # ── SINGLE-GATE ENTRY: Service Guard (CapSolver balance & Proxy quota) ──
                from .service_guard import service_guard
                can_run, halt_reason = service_guard.can_proceed()
                if not can_run:
                    self._last_status = "HALTED (Insufficient Balance/Quota)"
                    self._last_error = halt_reason
                    await asyncio.sleep(10)
                    continue

                role = acc.get("account_role", "HYBRID").upper()
                persona = acc.get("worker_persona_name") or get_next_persona_name(self.account_id)

                # 1. Ensure Account Authentication
                auth_mode = acc.get("auth_mode", "auto_solver")
                has_valid_token = bool(acc.get("auth_token")) and acc.get("is_authenticated")

                if not has_valid_token:
                    if auth_mode == "auto_solver":
                        self._last_status = "LOGGING_IN (CapSolver)"
                        login_res = await gvc_auth_solver.login_with_credentials(
                            email=acc["email"],
                            password=acc["password"],
                            account_id=self.account_id,
                        )
                        if login_res.get("success"):
                            if login_res.get("proxy_url"):
                                self._driver._session_proxy = login_res["proxy_url"]
                            update_gvc_account_session(
                                account_id=self.account_id,
                                auth_token=login_res.get("auth_token", ""),
                                bearer_token=login_res.get("bearer_token", ""),
                                cookies_json=json.dumps(login_res.get("cookies", {})),
                                is_authenticated=True,
                            )
                            if login_res.get("proxy_url"):
                                update_gvc_portal_account(self.account_id, {"assigned_proxy_url": login_res["proxy_url"]})
                            acc = get_gvc_portal_account_by_id(self.account_id) or acc
                            self._last_status = "AUTHENTICATED"
                            self._last_error = None
                            fleet_manager.log_event(
                                f"Authentication successful for operator '{persona}' ({acc['email']}).",
                                level="INFO",
                                category="AUTH",
                                account_id=self.account_id,
                                worker_name=persona,
                            )
                        else:
                            self._last_status = "LOGIN_FAILED"
                            self._last_error = login_res.get("error", "Login failed")
                            update_gvc_account_session(
                                account_id=self.account_id,
                                auth_token="",
                                bearer_token="",
                                cookies_json="{}",
                                is_authenticated=False,
                                last_error=self._last_error,
                            )
                            fleet_manager.log_event(
                                f"Authentication failed for operator '{persona}': {self._last_error}",
                                level="ERROR",
                                category="AUTH",
                                account_id=self.account_id,
                                worker_name=persona,
                            )
                            await asyncio.sleep(30)
                            continue
                    else:
                        self._last_status = "STANDBY (Awaiting Manual Token Sync)"
                        await asyncio.sleep(10)
                        continue

                # ── STRICT PER-WORKER SESSION BINDING (Zero cross-worker JWT sharing) ──
                acc_token = acc.get("bearer_token") or acc.get("auth_token") or ""
                acc_cookies: Dict[str, str] = {}
                try:
                    raw_cj = acc.get("cookies_json")
                    if isinstance(raw_cj, str) and raw_cj.strip().startswith("{"):
                        acc_cookies = json.loads(raw_cj)
                    elif isinstance(raw_cj, dict):
                        acc_cookies = dict(raw_cj)
                except Exception:
                    acc_cookies = {}
                self._driver.bind_account_session(
                    account_id=self.account_id,
                    bearer_token=acc_token,
                    cookies=acc_cookies,
                    proxy_url=acc.get("assigned_proxy_url") or self._driver._session_proxy,
                    strict_isolation=True,
                )

                pacing = get_scan_pacing_profile()
                vac_id = str(acc.get("target_vac_id", "138"))
                visa_type = str(acc.get("target_visa_type", "26"))

                # For SLOT_CHECKER workers, dynamically rotate across ALL active (vac_id, visa_type)
                # buckets demanded by QUEUED clients so scouts cover every center & visa type.
                if role == "SLOT_CHECKER":
                    try:
                        from .db import get_all_clients
                        q_pairs = sorted({
                            (str(c.vac_id or "138"), str(c.visa_type or "26"))
                            for c in get_all_clients(status="QUEUED")
                        })
                        if q_pairs:
                            rot = self.account_id % len(q_pairs)
                            ordered_pairs = q_pairs[rot:] + q_pairs[:rot]
                            chosen_pair = None
                            for p_vac, p_visa in ordered_pairs:
                                p_cache = slot_cache.get(vac_id=p_vac, visa_type=p_visa)
                                if p_cache is None or any(getattr(s, "available_capacity", 0) > 0 for s in p_cache):
                                    chosen_pair = (p_vac, p_visa)
                                    break
                            if not chosen_pair:
                                chosen_pair = ordered_pairs[0]
                            vac_id, visa_type = chosen_pair
                    except Exception as mp_err:
                        logger.debug(f"[fleet_worker #{self.account_id}] Multi-bucket pair resolution note: {mp_err}")

                vac_meta = GVC_VACS.get(str(vac_id), GVC_VACS.get("138", {"name": f"VAC {vac_id}"}))

                # 2. Check Shared Cache for Discovered Open Slots First
                cached_slots = slot_cache.get(vac_id=vac_id, visa_type=visa_type)
                slots = []
                reserved_slot: Optional[AvailableSlot] = None
                open_slots_count = 0
                auto_promote_scouts = (
                    str(get_system_setting("auto_promote_scouts_on_drop", "true") or "true").strip().lower()
                    in ("true", "1", "yes", "on")
                )
                promoted_from_scout = False

                if role == "BOOKER":
                    # BOOKER workers wake up in <10ms via asyncio.Event on ANY open bucket
                    res_tuple = slot_cache.reserve_any_open_slot()
                    if res_tuple:
                        vac_id, visa_type, reserved_slot, open_slots_count = res_tuple
                        vac_meta = GVC_VACS.get(str(vac_id), GVC_VACS.get("138", {"name": f"VAC {vac_id}"}))
                        slots = [reserved_slot]
                    else:
                        self._last_status = "HOT_STANDBY (Pre-Staged Booker)"
                        await slot_cache.wait_for_open(timeout=5.0)
                        continue
                elif role == "SLOT_CHECKER" and auto_promote_scouts and slot_cache.get_any_open() is not None:
                    # Drop already detected by a sibling scout: immediately promote this scout to BOOKER
                    res_tuple = slot_cache.reserve_any_open_slot()
                    if res_tuple:
                        vac_id, visa_type, reserved_slot, open_slots_count = res_tuple
                        vac_meta = GVC_VACS.get(str(vac_id), GVC_VACS.get("138", {"name": f"VAC {vac_id}"}))
                        slots = [reserved_slot]
                        promoted_from_scout = True
                elif cached_slots and any(s.available_capacity > 0 for s in cached_slots):
                    slots = cached_slots
                    open_slots_count = sum(1 for s in cached_slots if getattr(s, "available_capacity", 0) > 0)
                else:
                    # SLOT_CHECKER or HYBRID scanning
                    from .calendar_service import operational_calendar
                    if not operational_calendar.is_visa_type_enabled(visa_type):
                        visa_label = GVC_VISA_TYPES.get(str(visa_type), f"Type {visa_type}")
                        self._last_status = f"STANDBY_DISABLED_TYPE (Type {visa_type} disabled)"
                        last_inactive_log = getattr(self, "_last_inactive_day_log", 0)
                        if time.time() - last_inactive_log > 900:
                            self._last_inactive_day_log = time.time()
                            fleet_manager.log_event(
                                f"Operator '{persona}' on standby: {vac_meta.get('name', 'VAC')} ({visa_label}) is disabled by operational policy. Polling paused.",
                                level="INFO",
                                category="FLEET",
                                account_id=self.account_id,
                                worker_name=persona,
                            )
                        await asyncio.sleep(60)
                        continue

                    if cached_slots is not None and len(cached_slots) == 0:
                        self._last_status = f"IDLE (Shared Cache Active — {pacing['mode']})"
                        await asyncio.sleep(min(5.0, float(pacing["neg_ttl"])))
                        continue

                    # Resolve precomputed valid target dates from persistent OperationalCalendarService
                    fallback_start = None
                    if not acc.get("target_date_from"):
                        try:
                            from .db import get_all_clients
                            q_clients = [
                                c for c in get_all_clients(status="QUEUED")
                                if str(c.visa_type) == str(visa_type) and c.preferred_date_start
                            ]
                            if q_clients:
                                fallback_start = q_clients[0].preferred_date_start
                        except Exception:
                            fallback_start = None

                    scan_dates, scan_month = operational_calendar.resolve_worker_scan_dates(
                        visa_type=visa_type,
                        target_date_from=acc.get("target_date_from") or None,
                        fallback_start_date=fallback_start,
                        max_dates=23,
                    )
                    if not scan_dates:
                        scan_dates = [acc.get("target_date_from") or (datetime.now() + timedelta(days=1)).strftime("%d/%m/%Y")]
                    elif len(scan_dates) > 1:
                        offset = (self.account_id * 3) % len(scan_dates)
                        scan_dates = scan_dates[offset:] + scan_dates[:offset]

                    # Priority-first prepend: explicit valid target_dates from QUEUED clients
                    try:
                        from .db import get_all_clients
                        today_d = datetime.utcnow().date()
                        q_all = get_all_clients(status="QUEUED")
                        priority_dates: List[str] = []
                        seen_pd = set()
                        ordered_q = [
                            c for c in q_all
                            if str(c.visa_type) == str(visa_type) and str(c.vac_id) == str(vac_id)
                        ] + [
                            c for c in q_all
                            if str(c.visa_type) == str(visa_type) and str(c.vac_id) != str(vac_id)
                        ]
                        for c in ordered_q:
                            raw_td = getattr(c, "target_dates", "") or ""
                            for tok in str(raw_td).split(","):
                                d_tok = tok.strip()
                                if not d_tok or d_tok in seen_pd:
                                    continue
                                try:
                                    d_obj = datetime.strptime(d_tok, "%d/%m/%Y").date()
                                except ValueError:
                                    continue
                                if d_obj >= today_d and d_obj.weekday() < 5:
                                    seen_pd.add(d_tok)
                                    priority_dates.append(d_tok)
                        if priority_dates:
                            if len(priority_dates) > 1:
                                p_off = self.account_id % len(priority_dates)
                                priority_dates = priority_dates[p_off:] + priority_dates[:p_off]
                            is_periodic_sweep = (
                                pacing["strategy"] != "target_dates_only"
                                and ((self._total_scans + 1) % int(pacing["full_sweep_every"]) == 0)
                            )
                            if is_periodic_sweep:
                                # Append remaining operational dates (+ next month if day >= 15) so surprise drops are never missed
                                extra_dates = [d for d in scan_dates if d not in seen_pd]
                                if today_d.day >= 15:
                                    nm = today_d.month + 1
                                    ny = today_d.year
                                    if nm > 12:
                                        nm, ny = 1, ny + 1
                                    try:
                                        next_m_dates = operational_calendar.get_valid_dates_for_month(f"{nm:02d}/{ny}", visa_type)
                                        for nd in next_m_dates[:10]:
                                            if nd not in seen_pd and nd not in extra_dates:
                                                extra_dates.append(nd)
                                    except Exception:
                                        pass
                                scan_dates = priority_dates + extra_dates
                            else:
                                scan_dates = priority_dates
                    except Exception as pd_err:
                        logger.debug(f"[fleet_worker #{self.account_id}] Priority target_dates lookup note: {pd_err}")

                    # Skip dates recently confirmed BOOKED_OUT / EXHAUSTED in the unified RAM matrix
                    skip_ttl = 120.0 if pacing["mode"] == "drop_window" else 300.0
                    scan_dates = slot_cache.get_scannable_dates(
                        vac_id=vac_id,
                        visa_type=visa_type,
                        candidate_dates=scan_dates,
                        skip_booked_out_ttl=skip_ttl,
                    )

                    self._last_status = f"POLLING_SLOTS ({scan_month or scan_dates[0]})"
                    self._total_scans += 1
                    self._last_checked = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    self._last_checked_dates = []
                    self._last_checked_times = []

                    slots = []
                    status_info = {}
                    for d_idx, probe_date in enumerate(scan_dates):
                        if not self._running:
                            break
                        self._last_checked_date = probe_date
                        self._last_checked_dates.append(probe_date)
                        probe_slots = await self._driver.search_slots(
                            vac_id=vac_id,
                            visa_type=visa_type,
                            date_from=probe_date,
                        )
                        status_info = getattr(self._driver, "last_search_status", {})
                        if status_info.get("status") in ("UNAUTHENTICATED", "WAF_CHALLENGE", "RATE_LIMITED", "ERROR"):
                            break
                        if status_info.get("status") == "SUCCESS":
                            tel = getattr(self._driver, "last_telemetry", None) or {}
                            d_state = tel.get("date_state") or ("OPEN" if probe_slots else "UNRELEASED")
                            state_rec = {
                                "state": d_state,
                                "total_slots": int(tel.get("raw_count", 0) or 0),
                                "open_slots": int(tel.get("verified_count", 0) or 0),
                                "booked_times": list(tel.get("booked_times") or [])[:12],
                                "open_times": list(tel.get("open_times") or [])[:12],
                                "updated_at_utc": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC"),
                            }
                            self._last_date_states[probe_date] = state_rec
                            fleet_manager.record_date_state(vac_id, visa_type, probe_date, state_rec)
                            slot_cache.hydrate_date(
                                vac_id=vac_id,
                                visa_type=visa_type,
                                date_str=probe_date,
                                state=d_state,
                                slots=probe_slots,
                                booked_times=state_rec["booked_times"],
                                open_times=state_rec["open_times"],
                                total_slots=state_rec["total_slots"],
                                cache_ttl=90,
                            )
                        if probe_slots and any(s.available_capacity > 0 for s in probe_slots):
                            slots.extend(probe_slots)
                            self._last_checked_times = [
                                f"{s.date} {s.time}" if getattr(s, "time", None) else str(s.date)
                                for s in probe_slots
                                if getattr(s, "available_capacity", 0) > 0
                            ]
                            break
                        if d_idx < len(scan_dates) - 1:
                            await asyncio.sleep(random.uniform(pacing["date_delay_min"], pacing["date_delay_max"]))

                    if status_info.get("status") == "UNAUTHENTICATED":
                        self._last_status = "SESSION_EXPIRED"
                        update_gvc_account_session(
                            account_id=self.account_id,
                            auth_token="",
                            bearer_token="",
                            cookies_json="{}",
                            is_authenticated=False,
                            last_error="Session expired on portal query",
                        )
                        fleet_manager.log_event(
                            f"Session expired on portal query for operator '{persona}'.",
                            level="ERROR",
                            category="AUTH",
                            account_id=self.account_id,
                            worker_name=persona,
                        )
                        await asyncio.sleep(5)
                        continue

                    if status_info.get("status") == "WAF_CHALLENGE":
                        failed_proxy = status_info.get("proxy") or self._driver._session_proxy
                        if failed_proxy:
                            self._driver.proxy_manager.mark_proxy_failed(
                                failed_proxy,
                                error="Imperva WAF challenge on slot scan",
                                worker_name=persona,
                                account_id=self.account_id,
                                log_event=False,
                            )
                        next_proxy = self._driver.proxy_manager.get_proxy_url()
                        self._driver._session_proxy = next_proxy
                        if next_proxy:
                            update_gvc_portal_account(self.account_id, {"assigned_proxy_url": next_proxy})

                        active_count = len(self._driver.proxy_manager._get_healthy_proxies())
                        total_count = self._driver.proxy_manager.total_proxies
                        clean_failed = failed_proxy.split("@")[-1] if failed_proxy else "direct"
                        clean_next = next_proxy.split("@")[-1] if next_proxy else "default"

                        fleet_manager.log_event(
                            f"Operator '{persona}' encountered Imperva WAF challenge while scanning {vac_meta.get('name', 'VAC')}. Disabled failing proxy {clean_failed} (retired from pool). Rotated to fresh residential proxy {clean_next} ({active_count}/{total_count} active in pool).",
                            level="WARNING",
                            category="PROXY",
                            account_id=self.account_id,
                            worker_name=persona,
                            details={"quarantined_proxy": clean_failed, "next_proxy": clean_next, "active_pool": active_count, "total_pool": total_count},
                        )
                        # ZERO CACHE POISONING: NEVER write [] to slot_cache after a WAF failure!
                        await asyncio.sleep(random.uniform(3.0, 5.0))
                        continue

                    if status_info.get("status") in ("RATE_LIMITED", "ERROR"):
                        backoff = float(status_info.get("retry_after", 5) or 5)
                        self._last_status = f"RETRY_BACKOFF ({status_info.get('status')})"
                        # ZERO CACHE POISONING: NEVER write [] to slot_cache after rate limit or network error!
                        await asyncio.sleep(min(15.0, max(3.0, backoff)))
                        continue

                    if not slots or all(s.available_capacity <= 0 for s in slots):
                        fleet_manager.log_event(
                            f"Operator '{persona}' checked availability for {vac_meta.get('name', 'VAC')} (Type {visa_type}): 0 slots open (Shared cache {pacing['neg_ttl']}s | {pacing['mode']}).",
                            level="INFO",
                            category="FLEET",
                            account_id=self.account_id,
                            worker_name=persona,
                        )

                    # Populate shared discovery cache ONLY after a verified SUCCESS query
                    cache_ttl = 90 if (slots and any(s.available_capacity > 0 for s in slots)) else int(pacing["neg_ttl"])
                    slot_cache.set(vac_id=vac_id, visa_type=visa_type, slots=slots, ttl=cache_ttl)
                    open_slots_count = sum(1 for s in slots if getattr(s, "available_capacity", 0) > 0)

                # 3. Process Detected Slots
                if slots and any(s.available_capacity > 0 for s in slots):
                    self._last_status = f"SLOTS_DETECTED ({open_slots_count or len(slots)} open)"
                    if role != "BOOKER":
                        record_discovered_hot_slots(
                            vac_id=vac_id,
                            visa_type=visa_type,
                            slots=slots,
                            discovered_by=persona,
                            ttl_seconds=90,
                        )
                        fleet_manager.log_event(
                            f"[SLOTS FOUND] Found {open_slots_count or len(slots)} open slots at {vac_meta.get('name', 'VAC')} (Type {visa_type})!",
                            level="SUCCESS",
                            category="SLOT_DISCOVERY",
                            account_id=self.account_id,
                            worker_name=persona,
                        )

                    # Auto Scout -> Booker Promotion on Drop:
                    # When open slots are live, promote SLOT_CHECKER workers into the booking strike
                    # for maximum parallel throughput, then revert to SLOT_CHECKER once exhausted.
                    if role == "SLOT_CHECKER" and not auto_promote_scouts:
                        self._last_status = "SLOTS_DISCOVERED (Notified Booker Fleet)"
                        await asyncio.sleep(3)
                        continue

                    if role == "SLOT_CHECKER":
                        promoted_from_scout = True
                        self._last_status = f"PROMOTED_BOOKER ({open_slots_count or len(slots)} open)"
                        fleet_manager.log_event(
                            f"[ROLE PROMOTION] Scout '{persona}' auto-promoted to BOOKER for active drop at {vac_meta.get('name', 'VAC')} (Type {visa_type}).",
                            level="SUCCESS",
                            category="FLEET",
                            account_id=self.account_id,
                            worker_name=persona,
                            details={"vac_id": vac_id, "visa_type": visa_type, "open_slots": open_slots_count or len(slots)},
                        )
                    else:
                        self._last_status = f"BOOKING_IN_PROGRESS ({open_slots_count or len(slots)} open)"

                    # Execute centralized booking pipeline (BOOKER, HYBRID, or PROMOTED_BOOKER) using atomic slot reservation
                    claimed_any = False

                    while self._running:
                        if reserved_slot is not None:
                            slot = reserved_slot
                            reserved_slot = None
                        else:
                            slot = slot_cache.reserve_slot(vac_id=vac_id, visa_type=visa_type)
                        if not slot:
                            break

                        actual_vac_id = str(getattr(slot, "vac_id", None) or vac_id)
                        client, match_tier = claim_next_client_flexible_vac(
                            destination="Greece",
                            visa_type=visa_type,
                            vac_id=actual_vac_id,
                            worker_id=f"fleet-worker-{self.account_id}",
                            slot_date=slot.date,
                        )
                        if not client:
                            slot_cache.release_slot(slot.slot_id, consumed=False)
                            break

                        claimed_any = True
                        target_phone = client.phone_number or acc.get("otp_phone_number")

                        def _reserve_next_candidate(
                            excluded: Set[str],
                            _vac_id: str = actual_vac_id,
                            _visa_type: str = visa_type,
                        ) -> Optional[AvailableSlot]:
                            nxt = slot_cache.reserve_slot(
                                vac_id=_vac_id,
                                visa_type=_visa_type,
                                exclude_slot_ids=excluded,
                            )
                            if nxt is not None:
                                return nxt
                            any_res = slot_cache.reserve_any_open_slot(exclude_slot_ids=excluded)
                            if any_res and str(any_res[1]) == str(_visa_type):
                                return any_res[2]
                            if any_res:
                                slot_cache.release_slot(any_res[2].slot_id, consumed=False)
                            return None

                        exec_res = await execute_booking(
                            driver=self._driver,
                            client=client,
                            slot_id=slot.slot_id,
                            target_date=slot.date,
                            target_time=slot.time,
                            actual_vac_id=actual_vac_id,
                            visa_type=visa_type,
                            account_id=self.account_id,
                            account_email=acc.get("email", ""),
                            persona=persona,
                            target_phone=target_phone,
                            match_tier=match_tier,
                            triggered_by="auto-fleet-promoted" if promoted_from_scout else "auto-fleet",
                            log_event_fn=fleet_manager.log_event,
                            open_slots_count=open_slots_count or len(slots),
                            slot_capacity=slot.available_capacity,
                            record_steps=True,
                            reserve_next_slot_fn=_reserve_next_candidate,
                            release_slot_fn=slot_cache.release_slot,
                        )
                        if exec_res.get("success"):
                            self._total_booked += 1
                            if not exec_res.get("slot_released"):
                                slot_cache.release_slot(exec_res.get("final_slot_id") or slot.slot_id, consumed=True)
                        elif not exec_res.get("slot_released"):
                            slot_cache.release_slot(exec_res.get("final_slot_id") or slot.slot_id, consumed=False)

                    if promoted_from_scout:
                        self._last_status = "SLOT_CHECKER (Reverted After Drop)"
                        fleet_manager.log_event(
                            f"[ROLE REVERSION] Operator '{persona}' reverted from PROMOTED_BOOKER back to SLOT_CHECKER.",
                            level="INFO",
                            category="FLEET",
                            account_id=self.account_id,
                            worker_name=persona,
                        )

                    if not claimed_any:
                        self._last_status = f"SLOTS_OPEN (Awaiting Matching Queued Applicants for {vac_meta.get('name', 'VAC')})"
                        fleet_manager.log_event(
                            f"Operator '{persona}' detected {open_slots_count or len(slots)} open slot(s) for {vac_meta.get('name', 'VAC')} (Type {visa_type}), but no matching QUEUED applicant was found in intake queue.",
                            level="WARNING",
                            category="QUEUE",
                            account_id=self.account_id,
                            worker_name=persona,
                            details={"vac_id": vac_id, "visa_type": visa_type, "slots_open": open_slots_count or len(slots)},
                        )
                else:
                    self._last_status = "IDLE (No Open Slots Detected)"

                # Mode-aware jittered sleep for scouts/hybrids; bookers loop back immediately to wait_for_open()
                if role != "BOOKER":
                    sleep_interval = random.uniform(pacing["sleep_min"], pacing["sleep_max"])
                    await asyncio.sleep(sleep_interval)

            except asyncio.CancelledError:
                break
            except Exception as e:
                self._last_error = str(e)
                self._last_status = f"ERROR: {str(e)[:60]}"
                logger.error(f"[fleet_worker #{self.account_id}] Worker loop error: {e}", exc_info=True)
                await asyncio.sleep(10)


class GVCFleetManager:
    """
    Singleton manager orchestrating all account worker instances.
    """

    def __init__(self):
        self._workers: Dict[int, AccountWorkerInstance] = {}
        self._running = False
        self._lock = threading.Lock()
        self._activity_logs: List[dict] = []
        self._in_flight_manual_workers: set[int] = set()
        self._manual_worker_rr_index: int = 0
        self._date_states: Dict[str, Dict[str, Dict[str, Any]]] = {}

    def record_date_state(self, vac_id: str, visa_type: str, date_str: str, state_record: Dict[str, Any]) -> None:
        """Record latest UNRELEASED / BOOKED_OUT / OPEN state for a probed (vac_id, visa_type, date)."""
        pair_key = f"VAC {vac_id} / Type {visa_type}"
        with self._lock:
            self._date_states.setdefault(pair_key, {})[date_str] = dict(state_record)

    def get_date_states(self, vac_id: Optional[str] = None, visa_type: Optional[str] = None) -> Dict[str, Dict[str, Dict[str, Any]]]:
        """Return probed date states grouped by 'VAC <id> / Type <type>'."""
        with self._lock:
            if vac_id and visa_type:
                key = f"VAC {vac_id} / Type {visa_type}"
                return {key: dict(self._date_states.get(key, {}))} if key in self._date_states else {}
            return {k: dict(v) for k, v in self._date_states.items()}

    def log_event(
        self,
        message: str,
        level: str = "INFO",
        category: str = "FLEET",
        account_id: Optional[int] = None,
        worker_name: Optional[str] = None,
        details: Optional[dict] = None
    ) -> None:
        """Log event to persistent storage and in-memory activity stream."""
        entry = log_system_event(
            level=level,
            category=category,
            message=message,
            account_id=account_id,
            worker_name=worker_name,
            details=details,
        )
        with self._lock:
            self._activity_logs.insert(0, entry)
            if len(self._activity_logs) > 200:
                self._activity_logs.pop()

    def get_recent_logs(self, limit: int = 50) -> List[dict]:
        with self._lock:
            return list(self._activity_logs[:limit])

    def pre_stage_all_bookers(self) -> int:
        """Pre-stage all authenticated bookers into hot standby readiness."""
        self.refresh_workers()
        count = 0
        for worker in self._workers.values():
            if worker.pre_stage():
                count += 1
        self.log_event(f"Pre-staged {count} booking operator(s) in Hot Standby readiness.", level="SUCCESS", category="FLEET")
        return count

    def reschedule_slot_checks(self, vac_id: Optional[str] = None, visa_type: Optional[str] = None) -> None:
        """Reset slot discovery halted state so checkers resume polling."""
        slot_cache.resume_center(vac_id=vac_id, visa_type=visa_type)
        self.log_event("Rescheduled slot availability checks across centers.", level="INFO", category="SLOT_DISCOVERY")

    def preload_slot_matrix(
        self,
        month_str: str,
        vac_ids: Optional[List[str]] = None,
        visa_types: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Pre-load valid operational dates for a month into the unified RAM date x slot matrix."""
        info = slot_cache.preload_month_matrix(month_str=month_str, vac_ids=vac_ids, visa_types=visa_types)
        self.log_event(
            f"Pre-loaded RAM slot matrix for {info['month_key']} ({info['loaded_dates']} new date cell(s) across VACs {info['vac_ids']}).",
            level="INFO",
            category="FLEET",
            details=info,
        )
        return info

    def start(self) -> None:
        """Start fleet manager, pre-load current + next month RAM slot matrix, and activate workers."""
        self._running = True
        try:
            now_dt = datetime.now()
            cur_m = f"{now_dt.month:02d}/{now_dt.year:04d}"
            next_y, next_m = (now_dt.year + 1, 1) if now_dt.month == 12 else (now_dt.year, now_dt.month + 1)
            nxt_m = f"{next_m:02d}/{next_y:04d}"
            slot_cache.preload_month_matrix(cur_m, vac_ids=["137", "138"], visa_types=["26", "2"])
            slot_cache.preload_month_matrix(nxt_m, vac_ids=["137", "138"], visa_types=["26", "2"])
        except Exception as mx_err:
            logger.warning(f"[fleet_manager] RAM slot matrix preload warning: {mx_err}")
        accounts = get_gvc_portal_accounts(is_admin=True)
        for acc in accounts:
            acc_id = acc["id"]
            if acc_id not in self._workers:
                self._workers[acc_id] = AccountWorkerInstance(acc_id)
            if acc.get("is_worker_active"):
                self._workers[acc_id].start()
        self.log_event(f"GVC Fleet Manager active with {len(self._workers)} registered accounts.", category="FLEET")

    def stop(self) -> None:
        """Stop all workers in the fleet."""
        self._running = False
        for worker in self._workers.values():
            worker.stop()
        self.log_event("GVC Fleet Manager stopped all background workers.", category="FLEET")

    def refresh_workers(self) -> None:
        """Synchronize running worker instances with database accounts."""
        accounts = get_gvc_portal_accounts(is_admin=True)
        active_ids = set()
        for acc in accounts:
            acc_id = acc["id"]
            active_ids.add(acc_id)
            if acc_id not in self._workers:
                self._workers[acc_id] = AccountWorkerInstance(acc_id)
            if acc.get("is_worker_active") and not self._workers[acc_id].is_running and self._running:
                self._workers[acc_id].start()
            elif not acc.get("is_worker_active") and self._workers[acc_id].is_running:
                self._workers[acc_id].stop()

        # Remove deleted workers
        for old_id in list(self._workers.keys()):
            if old_id not in active_ids:
                self._workers[old_id].stop()
                del self._workers[old_id]

    def get_worker(self, account_id: int) -> Optional[AccountWorkerInstance]:
        return self._workers.get(account_id)

    def get_telemetry(self, owner_username: Optional[str] = None, is_admin: bool = False) -> dict:
        """Return fleet telemetry aggregated or scoped to staff user."""
        self.refresh_workers()
        accounts = get_gvc_portal_accounts(owner_username=owner_username, is_admin=is_admin)
        account_telemetries = []
        for acc in accounts:
            acc_id = acc["id"]
            worker = self._workers.get(acc_id)
            if worker:
                account_telemetries.append(worker.get_telemetry())
            else:
                persona = acc.get("worker_persona_name") or get_next_persona_name(acc_id)
                account_telemetries.append({
                    "account_id": acc_id,
                    "account_label": acc["account_label"],
                    "worker_persona_name": persona,
                    "account_role": acc.get("account_role", "HYBRID"),
                    "owner_username": acc["owner_username"],
                    "email": acc["email"],
                    "otp_phone": acc["otp_phone_number"],
                    "otp_phone_masked": mask_phone_pii(acc["otp_phone_number"]),
                    "vac_id": acc["target_vac_id"],
                    "visa_type": acc["target_visa_type"],
                    "target_date_from": acc.get("target_date_from", ""),
                    "is_running": False,
                    "is_worker_active": acc["is_worker_active"],
                    "is_authenticated": acc["is_authenticated"],
                    "is_pre_staged": False,
                    "last_status": "IDLE",
                    "last_error": acc["last_error"],
                    "last_checked": acc["last_checked_at"],
                    "total_scans": 0,
                    "total_booked": acc["total_booked_count"],
                })

        return {
            "fleet_running": self._running,
            "total_accounts": len(accounts),
            "active_workers_count": sum(1 for a in account_telemetries if a.get("is_running")),
            "authenticated_accounts_count": sum(1 for a in account_telemetries if a.get("is_authenticated")),
            "pre_staged_count": sum(1 for a in account_telemetries if a.get("is_pre_staged")),
            "accounts": account_telemetries,
            "date_states": self.get_date_states(),
            "activity_logs": self.get_recent_logs(50),
        }

    async def trigger_client_booking(
        self,
        client_id: int,
        triggered_by: str = "staff",
        assigned_account_id: Optional[int] = None
    ) -> dict:
        """
        Manually trigger the full appointment booking workflow for a specific client.
        Uses an available authenticated worker/driver from the fleet or active GVC session.
        """
        client = get_client_by_id(client_id)
        if not client:
            return {"success": False, "status": "NOT_FOUND", "error": f"Client #{client_id} not found in database."}

        vac_id = str(client.vac_id or "138")
        visa_type = str(client.visa_type or "26")
        vac_meta = GVC_VACS.get(vac_id, GVC_VACS.get("138", {"name": f"VAC {vac_id}"}))

        # 1. Select best authenticated worker / driver (prioritizing idle workers not in-flight)
        self.refresh_workers()
        selected_worker: Optional[AccountWorkerInstance] = None
        selected_account: Optional[dict] = None

        if assigned_account_id and assigned_account_id in self._workers:
            w = self._workers[assigned_account_id]
            if w._is_authenticated:
                selected_worker = w
                selected_account = get_gvc_portal_account_by_id(assigned_account_id)

        if not selected_worker:
            auth_workers = [w for w in self._workers.values() if w._is_authenticated]

            if auth_workers:
                # 1. Filter authenticated workers not currently in-flight
                idle_workers = [w for w in auth_workers if w.account_id not in self._in_flight_manual_workers]
                
                # Check for idle workers matching target VAC and visa type
                matching_idle = []
                for w in idle_workers:
                    acc = get_gvc_portal_account_by_id(w.account_id)
                    if acc and str(acc.get("target_vac_id")) == vac_id and str(acc.get("target_visa_type")) == visa_type:
                        matching_idle.append(w)
                
                # Round-robin pool: matching idle -> any idle -> all authenticated
                pool_to_pick = matching_idle if matching_idle else (idle_workers if idle_workers else auth_workers)
                with self._lock:
                    selected_worker = pool_to_pick[self._manual_worker_rr_index % len(pool_to_pick)]
                    self._manual_worker_rr_index += 1
                selected_account = get_gvc_portal_account_by_id(selected_worker.account_id)

        driver: Optional[GVCPortalDriver] = None
        persona = "Manual Staff Trigger"
        account_id: Optional[int] = None
        target_phone = client.phone_number

        if selected_worker and selected_account:
            driver = selected_worker._driver
            account_id = selected_worker.account_id
            persona = selected_account.get("worker_persona_name") or get_next_persona_name(account_id)
            target_phone = client.phone_number or selected_account.get("otp_phone_number")

            token = selected_account.get("bearer_token") or selected_account.get("auth_token")
            try:
                cj = selected_account.get("cookies_json")
                cookies = json.loads(cj) if isinstance(cj, str) and cj.strip() else (cj if isinstance(cj, dict) else {})
            except Exception:
                cookies = {}
            driver.bind_account_session(
                account_id=account_id,
                bearer_token=token,
                cookies=cookies,
                proxy_url=selected_account.get("assigned_proxy_url") or driver._session_proxy,
                strict_isolation=True,
            )
        else:
            # Fallback to global gvc_driver
            try:
                from .agent import gvc_driver
                if gvc_driver._load_active_session_from_db():
                    driver = gvc_driver
                    persona = "Global GVC Operator"
            except Exception:
                pass

            if not driver:
                # Try auto-login on first registered account if auto_solver mode
                accounts = get_gvc_portal_accounts(is_admin=True)
                for acc in accounts:
                    if (
                        acc.get("status") == "ACTIVE"
                        and acc.get("is_worker_active", True)
                        and acc.get("auth_mode") == "auto_solver"
                        and acc.get("email")
                        and acc.get("password")
                    ):
                        self.log_event(
                            f"Manual booking trigger: Attempting auto-login for Operator '{acc.get('account_label')}'...",
                            level="INFO",
                            category="AUTH",
                        )
                        login_res = await gvc_auth_solver.login_with_credentials(
                            email=acc["email"],
                            password=acc["password"],
                            account_id=acc["id"],
                        )
                        if login_res.get("success"):
                            self.refresh_workers()
                            worker = self._workers.get(acc["id"])
                            if worker and worker._is_authenticated:
                                selected_worker = worker
                                selected_account = acc
                                driver = worker._driver
                                account_id = worker.account_id
                                persona = acc.get("worker_persona_name") or get_next_persona_name(acc["id"])
                                target_phone = client.phone_number or acc.get("otp_phone_number")
                                break

        if not driver:
            msg = "No authenticated GVC operator found. Please log in or sync a session token in GVC Auth Center or Fleet Manager."
            self.log_event(msg, level="WARNING", category="AUTH")
            return {"success": False, "status": "UNAUTHENTICATED", "error": msg}

        if account_id:
            with self._lock:
                self._in_flight_manual_workers.add(account_id)

        try:
            # 2. Check or search for open slots
            cached_slots = slot_cache.get(vac_id=vac_id, visa_type=visa_type)
            slots = cached_slots or []

            if not slots or not any(s.available_capacity > 0 for s in slots):
                self.log_event(
                    f"Operator '{persona}' checking live slot availability for Client #{client.id} ({client.first_name} {client.last_name}) at {vac_meta.get('name', 'VAC')}...",
                    level="INFO",
                    category="SLOT_DISCOVERY",
                    worker_name=persona,
                )
                from .calendar_service import operational_calendar
                probe_dates, _ = operational_calendar.resolve_worker_scan_dates(
                    visa_type=visa_type,
                    target_date_from=client.preferred_date_start or None,
                    max_dates=23,
                )
                if not probe_dates:
                    probe_dates = [client.preferred_date_start]
                # Prepend client's own explicit target_dates so Book Now / Blitz checks them first
                client_td = [t.strip() for t in str(getattr(client, "target_dates", "") or "").split(",") if t.strip()]
                if client_td:
                    today_d = datetime.utcnow().date()
                    valid_ctd = []
                    for d_tok in client_td:
                        try:
                            if datetime.strptime(d_tok, "%d/%m/%Y").date() >= today_d and operational_calendar.is_valid_date(d_tok, str(visa_type)):
                                if d_tok not in valid_ctd:
                                    valid_ctd.append(d_tok)
                        except ValueError:
                            continue
                    if valid_ctd:
                        probe_dates = valid_ctd + [d for d in probe_dates if d not in valid_ctd]
                slots = []
                for p_idx, p_date in enumerate(probe_dates):
                    p_slots = await driver.search_slots(vac_id=vac_id, visa_type=visa_type, date_from=p_date)
                    p_status = getattr(driver, "last_search_status", {})
                    if p_status.get("status") in ("UNAUTHENTICATED", "WAF_CHALLENGE"):
                        break
                    if p_slots and any(s.available_capacity > 0 for s in p_slots):
                        slots = p_slots
                        slot_cache.set(vac_id=vac_id, visa_type=visa_type, slots=slots, ttl=90)
                        break
                    if p_idx < len(probe_dates) - 1:
                        await asyncio.sleep(1.0)

            # Check operational mode setting (Safe Mode vs Blitz Drop Mode)
            require_check_raw = get_system_setting("require_slot_availability_check", "true")
            require_check = str(require_check_raw).lower() in ["true", "1", "yes", "on"]

            # Filter available slots
            available_slots = [s for s in (slots or []) if s.available_capacity > 0]
            if not available_slots:
                visa_label = GVC_VISA_TYPES.get(str(client.visa_type or visa_type), f"Type {client.visa_type or visa_type}")
                vac_name = vac_meta.get("name", f"VAC {vac_id}")

                if require_check:
                    # SAFE MODE: Halt cleanly without triggering OTPs
                    msg = f"No open appointment slots found at {vac_name} ({visa_label}) for Client #{client.id} ({client.first_name} {client.last_name}). Booking halted; applicant remains QUEUED."
                    self.log_event(
                        f"[WARNING] {msg}",
                        level="WARNING",
                        category="SLOT_DISCOVERY",
                        account_id=account_id,
                        worker_name=persona,
                    )
                    return {
                        "success": False,
                        "status": "NO_SLOTS_AVAILABLE",
                        "error": msg,
                        "vac_id": vac_id,
                        "visa_type": visa_type,
                    }
                else:
                    # BLITZ DROP MODE: Resolve a strictly valid future operational date (never use stale past dates)
                    from .calendar_service import operational_calendar
                    today_date = datetime.utcnow().date()

                    def _parse_dmy(val: Optional[str]):
                        if not val:
                            return None
                        s = str(val).strip()
                        for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
                            try:
                                return datetime.strptime(s, fmt).date()
                            except ValueError:
                                continue
                        return None

                    blitz_raw = get_system_setting("blitz_target_date", "")
                    blitz_dt = _parse_dmy(blitz_raw)
                    client_start_dt = _parse_dmy(client.preferred_date_start)

                    # Priority 1: Client's own first valid future target_dates entry
                    client_target_dt = None
                    for tok in str(getattr(client, "target_dates", "") or "").split(","):
                        dt_cand = _parse_dmy(tok.strip())
                        if dt_cand and dt_cand >= today_date and operational_calendar.is_valid_date(dt_cand.strftime("%d/%m/%Y"), str(visa_type)):
                            client_target_dt = dt_cand
                            break

                    # Priority 2: Valid future global blitz_date -> Priority 3: client preferred_date_start
                    chosen_dt = None
                    if client_target_dt:
                        chosen_dt = client_target_dt
                    elif blitz_dt and blitz_dt >= today_date:
                        chosen_dt = blitz_dt
                    elif client_start_dt and client_start_dt >= today_date:
                        chosen_dt = client_start_dt
                    else:
                        chosen_dt = today_date + timedelta(days=1)

                    # Snap to the first valid operational weekday >= chosen_dt for this visa_type
                    valid_month_dates = operational_calendar.get_valid_dates_for_month(chosen_dt.month, chosen_dt.year, str(visa_type))
                    snapped_str = None
                    for d_str in valid_month_dates:
                        d_obj = _parse_dmy(d_str)
                        if d_obj and d_obj >= chosen_dt:
                            snapped_str = d_str
                            break
                    target_date = snapped_str or chosen_dt.strftime("%d/%m/%Y")

                    client_times = [t.strip() for t in str(getattr(client, "target_times", "") or "").split(",") if t.strip()]
                    blitz_time = get_system_setting("blitz_target_time", "")
                    target_time = (client_times[0] if client_times else "") or blitz_time or "09:30"
                    target_slot_id = "0"
                    self.log_event(
                        f"[BLITZ DROP STRIKE] Direct booking strike enabled (Availability Check: OFF). Striking GVC for Client #{client.id} ({client.first_name} {client.last_name}) at {vac_name} ({visa_label}) on target date {target_date} {target_time}...",
                        level="INFO",
                        category="BOOKING",
                        account_id=account_id,
                        worker_name=persona,
                    )
            else:
                target_slot: Optional[AvailableSlot] = None
                client_target_dates = [d.strip() for d in str(getattr(client, "target_dates", "") or "").split(",") if d.strip()]
                client_target_times = [t.strip() for t in str(getattr(client, "target_times", "") or "").split(",") if t.strip()]

                # Priority 1: Exact target_date + exact target_time
                if client_target_dates and client_target_times:
                    for s in available_slots:
                        if s.date in client_target_dates and s.time in client_target_times:
                            target_slot = s
                            break
                # Priority 2: Exact target_date
                if not target_slot and client_target_dates:
                    for s in available_slots:
                        if s.date in client_target_dates:
                            target_slot = s
                            break
                # Priority 3: Date range + preferred target_time
                if not target_slot and client_target_times:
                    for s in available_slots:
                        if _matches_date_range(s.date, client.preferred_date_start, client.preferred_date_end) and s.time in client_target_times:
                            target_slot = s
                            break
                # Priority 4: Preferred date range -> first available slot
                if not target_slot:
                    for s in available_slots:
                        if _matches_date_range(s.date, client.preferred_date_start, client.preferred_date_end):
                            target_slot = s
                            break
                if not target_slot:
                    target_slot = available_slots[0]
                target_date = target_slot.date
                target_time = target_slot.time
                target_slot_id = target_slot.slot_id

            # 3. Mark client in progress & execute centralized 8-step BookingExecutor
            update_client_status(
                client_id=client.id,
                status="IN_PROGRESS",
                notes=f"Booking triggered by {triggered_by} via Operator '{persona}' (Target: {target_date} {target_time})."
            )
            acc_email = selected_account.get("email", "") if selected_account else ""
            actual_slot_vac = str(getattr(target_slot, "vac_id", None) or vac_id) if 'target_slot' in locals() and target_slot else vac_id
            exec_res = await execute_booking(
                driver=driver,
                client=client,
                slot_id=target_slot_id,
                target_date=target_date,
                target_time=target_time,
                actual_vac_id=actual_slot_vac,
                visa_type=str(client.visa_type or visa_type),
                account_id=account_id,
                account_email=acc_email,
                persona=persona,
                target_phone=target_phone,
                match_tier="MANUAL_TRIGGER",
                triggered_by=triggered_by,
                log_event_fn=self.log_event,
                open_slots_count=len(available_slots) if available_slots else 1,
                slot_capacity=getattr(target_slot, "available_capacity", 1) if 'target_slot' in locals() and target_slot else 1,
                record_steps=True,
            )
            if exec_res.get("success") and 'target_slot' in locals() and target_slot:
                target_slot.available_capacity -= 1
            return exec_res
        finally:
            if account_id:
                with self._lock:
                    self._in_flight_manual_workers.discard(account_id)

    async def quick_book_slot(
        self,
        slot_id: str,
        slot_date: str,
        slot_time: str,
        vac_id: str = "138",
        visa_type: str = "26",
        client_id: Optional[int] = None,
        triggered_by: str = "staff",
    ) -> dict:
        """
        Immediately claim a slot and book either a specific client or the next available QUEUED applicant,
        bypassing all date preferences.
        """
        vac_id = str(vac_id)
        visa_type = str(visa_type)
        vac_meta = GVC_VACS.get(vac_id, GVC_VACS.get("138", {"name": f"VAC {vac_id}"}))

        # 1. Select / Claim Client
        client: Optional[ClientProfile] = None
        if client_id:
            client = get_client_by_id(client_id)
            if not client:
                return {"success": False, "status": "NOT_FOUND", "error": f"Client #{client_id} not found."}
            update_client_status(client.id, status="IN_PROGRESS", notes=f"Quick-booked by {triggered_by} for slot {slot_date} {slot_time}.")
        else:
            client = claim_next_client_any_date(
                destination="Greece",
                visa_type=visa_type,
                vac_id=vac_id,
                worker_id=f"quick-book-{triggered_by}",
            )
            if not client:
                msg = f"No eligible QUEUED applicants found for {vac_meta.get('name', 'VAC')} (Visa Type {visa_type}). Please add applicants to the queue first."
                self.log_event(msg, level="WARNING", category="QUEUE")
                return {"success": False, "status": "NO_CLIENTS", "error": msg}

        # 2. Select authenticated worker/driver
        self.refresh_workers()
        selected_worker: Optional[AccountWorkerInstance] = None
        selected_account: Optional[dict] = None

        for worker in self._workers.values():
            if worker.is_authenticated:
                acc = get_gvc_portal_account_by_id(worker.account_id)
                if acc and str(acc.get("target_vac_id")) == vac_id and str(acc.get("target_visa_type")) == visa_type:
                    selected_worker = worker
                    selected_account = acc
                    break

        if not selected_worker:
            for worker in self._workers.values():
                if worker.is_authenticated:
                    selected_worker = worker
                    selected_account = get_gvc_portal_account_by_id(worker.account_id)
                    break

        driver: Optional[GVCPortalDriver] = None
        persona = "Quick Booker"
        account_id: Optional[int] = None
        target_phone = client.phone_number

        if selected_worker and selected_account:
            driver = selected_worker._driver
            account_id = selected_worker.account_id
            persona = selected_account.get("worker_persona_name") or get_next_persona_name(account_id)
            target_phone = client.phone_number or selected_account.get("otp_phone_number")

            token = selected_account.get("bearer_token") or selected_account.get("auth_token")
            try:
                cj = selected_account.get("cookies_json")
                cookies = json.loads(cj) if isinstance(cj, str) and cj.strip() else (cj if isinstance(cj, dict) else {})
            except Exception:
                cookies = {}
            driver.bind_account_session(
                account_id=account_id,
                bearer_token=token,
                cookies=cookies,
                proxy_url=selected_account.get("assigned_proxy_url") or driver._session_proxy,
                strict_isolation=True,
            )
        else:
            try:
                from .agent import gvc_driver
                if gvc_driver._load_active_session_from_db():
                    driver = gvc_driver
                    persona = "Global GVC Operator"
            except Exception:
                pass

        if not driver:
            # Revert client back to QUEUED if no driver available
            update_client_status(client.id, status="QUEUED", notes="Quick-book reverted: No authenticated operator available.")
            msg = "No authenticated GVC operator available to execute booking."
            self.log_event(msg, level="WARNING", category="AUTH")
            return {"success": False, "status": "UNAUTHENTICATED", "error": msg}

        # 3. Delegate to centralized BookingExecutor (fresh OTP, concurrent reCAPTCHA, actual VAC, 8-step audit)
        acc_email = selected_account.get("email", "") if selected_account else ""
        return await execute_booking(
            driver=driver,
            client=client,
            slot_id=slot_id,
            target_date=slot_date,
            target_time=slot_time,
            actual_vac_id=vac_id,
            visa_type=visa_type,
            account_id=account_id,
            account_email=acc_email,
            persona=persona,
            target_phone=target_phone,
            match_tier="QUICK_BOOK",
            triggered_by=f"quick-book-{triggered_by}",
            log_event_fn=self.log_event,
            open_slots_count=1,
            slot_capacity=1,
            record_steps=True,
        )

    async def process_discovered_slots(
        self,
        vac_id: str,
        visa_type: str,
        slots: list,
        triggered_by: str = "slot-search"
    ) -> List[dict]:
        """
        Takes a list of open slots (e.g. from live search or monitor), records them to hot_slots
        with short TTL (90s), and immediately attempts automated bookings for all eligible queued clients.
        """
        if not slots or not any(getattr(s, "available_capacity", 0) > 0 for s in slots):
            return []

        # 1. Record to DB hot_slots with 90s short lifespan
        record_discovered_hot_slots(
            vac_id=vac_id,
            visa_type=visa_type,
            slots=slots,
            discovered_by=triggered_by,
            ttl_seconds=90
        )

        results = []
        for slot in slots:
            cap = getattr(slot, "available_capacity", 1)
            slot_id = getattr(slot, "slot_id", "")
            slot_date = getattr(slot, "date", "")
            slot_time = getattr(slot, "time", "")

            if cap <= 0:
                continue

            res = await self.quick_book_slot(
                slot_id=slot_id,
                slot_date=slot_date,
                slot_time=slot_time,
                vac_id=vac_id,
                visa_type=visa_type,
                triggered_by=triggered_by
            )
            results.append(res)
            if res.get("success"):
                mark_hot_slot_consumed(slot_id)
            elif res.get("status") in ("NO_CLIENTS", "UNAUTHENTICATED"):
                break

        return results

    async def blitz_queue_booking(
        self,
        triggered_by: str = "staff",
        target_vac_id: Optional[str] = None,
        target_visa_type: Optional[str] = None,
        target_date: Optional[str] = None,
        target_time: Optional[str] = None,
    ) -> dict:
        """
        Launches parallel direct booking blitz for QUEUED clients across all active operators.
        Optionally filters clients by VAC and visa type. If none specified, runs autonomously across all queued clients.
        Distributes applicants round-robin across authenticated operator SIMs with an 800ms stagger.
        """
        from .db import get_all_clients, set_system_setting
        all_queued = get_all_clients(status="QUEUED")
        if not all_queued:
            return {"success": False, "message": "No applicants currently in QUEUED status."}

        # Filter by target VAC / Visa type if specified
        queued_clients = all_queued
        if target_vac_id:
            queued_clients = [c for c in queued_clients if str(c.vac_id) == str(target_vac_id)]
        if target_visa_type:
            queued_clients = [c for c in queued_clients if str(c.visa_type) == str(target_visa_type)]

        if not queued_clients:
            vac_label = f" for VAC {target_vac_id}" if target_vac_id else ""
            type_label = f" (Type {target_visa_type})" if target_visa_type else ""
            return {"success": False, "message": f"No QUEUED applicants matching criteria{vac_label}{type_label}."}

        # If custom target date/time specified, save to system settings for this blitz cycle
        if target_date:
            set_system_setting("blitz_target_date", str(target_date))
        if target_time:
            set_system_setting("blitz_target_time", str(target_time))

        # Temporarily enable direct strike mode for blitz execution
        prev_check_mode = get_system_setting("require_slot_availability_check", "true")
        set_system_setting("require_slot_availability_check", "false")

        # Find active authenticated accounts for round-robin dispatch
        auth_accounts = [
            w.account_id for w in self._workers.values()
            if w.is_authenticated
        ]

        vac_desc = f" ({GVC_VACS.get(str(target_vac_id), {}).get('name', f'VAC {target_vac_id}')})" if target_vac_id else " (All VACs)"
        date_desc = f" targeting {target_date} {target_time or '09:30'}" if target_date else " (Autonomous Dates)"
        self.log_event(
            f"[BOOKING BLITZ] Launching direct booking blitz for {len(queued_clients)} queued applicant(s){vac_desc}{date_desc} across {len(auth_accounts) or 1} operator(s)...",
            level="SUCCESS",
            category="BOOKING",
        )

        async def _dispatch_blitz(clients_list: list, accounts_list: list, prev_mode: str):
            try:
                for idx, c in enumerate(clients_list):
                    assigned_acc = accounts_list[idx % len(accounts_list)] if accounts_list else None
                    asyncio.create_task(self.trigger_client_booking(
                        client_id=c.id,
                        assigned_account_id=assigned_acc,
                        triggered_by=f"blitz-{triggered_by}"
                    ))
                    if idx < len(clients_list) - 1:
                        await asyncio.sleep(0.8)  # Stagger SMS/requests to avoid simultaneous gateway flood
            finally:
                # Restore previous check mode after dispatch
                await asyncio.sleep(5)
                set_system_setting("require_slot_availability_check", prev_mode)

        asyncio.create_task(_dispatch_blitz(queued_clients, auth_accounts, prev_check_mode))

        return {
            "success": True,
            "message": f"Dispatched booking blitz for {len(queued_clients)} queued applicant(s) across {len(auth_accounts) or 1} operator(s).",
            "total_clients": len(queued_clients),
            "target_vac_id": target_vac_id,
            "target_visa_type": target_visa_type,
            "target_date": target_date,
            "target_time": target_time,
        }


# Global Fleet Manager Singleton
fleet_manager = GVCFleetManager()


