"""Revisioned itinerary and explicit travel milestones for one paired private window."""

from __future__ import annotations

import math
import re
import time
from uuid import uuid4

from .mobile_receipts import RequestConflict, fingerprint, operation_id, scope_id


_FIELDS = {
    "title": 160, "origin_city": 80, "dest_city": 80, "mode": 32, "status": 32,
    "flight_no": 24, "source": 32, "carriage_seat": 64, "gate_platform": 64,
    "reaction_mode": 32, "proactive_travel_mode": 32,
}
_LIMITS = {"origin_lat": (-90, 90), "origin_lng": (-180, 180), "dest_lat": (-90, 90),
           "dest_lng": (-180, 180), "delay_minutes": (0, 2880)}
_TIME_FIELDS = ("departure_at", "eta_at", "eta_minutes")


def _identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}", value)


def _plan(payload, plan_id, timestamp):
    doc = {"plan_id": plan_id or "tplan_" + uuid4().hex, "updated_at": timestamp}
    for key, size in _FIELDS.items():
        value = payload.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or len(value) > size:
            raise ValueError()
        doc[key] = value.strip()
    for key in (*_LIMITS, *_TIME_FIELDS):
        value = payload.get(key)
        if value is None:
            continue
        if key in _TIME_FIELDS and isinstance(value, str) and 0 < len(value) <= 64:
            doc[key] = value
            continue
        lo, hi = _LIMITS.get(key, (0, 10**13))
        if type(value) not in (int, float) or not lo <= value <= hi:
            raise ValueError()
        doc[key] = value
    if not doc.get("dest_city") and isinstance(payload.get("destination"), str):
        doc["dest_city"] = payload["destination"].strip()[:80]
    origin, dest = doc.get("origin_city", ""), doc.get("dest_city", "")
    title = doc.get("title") or (f"{origin} → {dest}" if origin and dest else dest or doc.get("flight_no") or origin)
    if not title:
        raise ValueError()
    doc.update(title=title, destination=dest or title, mode=doc.get("mode") or "flight",
               status=doc.get("status") or "planned", source=doc.get("source") or "manual")
    return doc


def change_plan(gateway, auth, token, action, payload):
    """Serialize reads and mutations with sign-out, storing only the current plan and compact receipts."""
    if not isinstance(payload, dict):
        raise ValueError()
    ledger = gateway._mobile_receipts
    owner = scope_id(gateway, auth)
    uid = auth["user_id"]
    device = scope_id(gateway, auth, device=True)
    request = payload.get("request_id", "")
    plan_id = payload.get("plan_id", "")
    expected = payload.get("expected_revision")
    if isinstance(expected, str) and expected.isascii() and expected.isdigit() and len(expected) <= 19:
        expected = int(expected)
    versioned = expected is not None or "request_id" in payload
    if versioned and (not _identifier(request) or type(expected) is not int or expected < 0 or not plan_id):
        raise ValueError()
    if plan_id and not _identifier(plan_id):
        raise ValueError()
    with gateway._mobile_state_lock, ledger.transaction() as db:
        if not gateway._mobile_request_current(auth, token):
            return None
        value = ledger.read(db, owner, "manual_trip", {"revision": 0, "plan": None})
        plan = value["plan"]
        revision = value["revision"]
        selected = (revision, (plan or {}).get("plan_id"))
        if action == "read":
            gateway._mobile_open_plans[device] = selected
        else:
            operation = operation_id("plan", request)
            signature = fingerprint([action, payload])
            if versioned:
                saved = ledger.find(db, owner, operation, signature)
                if saved is not None:
                    result = None if action == "delete" else _plan(payload, plan_id, saved["updated_at"])
                    return {**saved, "plan": result, "deduplicated": True}
                if expected != revision:
                    raise RequestConflict()
            elif value.get("protected"):
                raise RequestConflict()
            if action == "delete":
                if not plan or (plan_id and plan_id != selected[1]):
                    raise RequestConflict()
                if not plan_id and gateway._mobile_open_plans.get(device) != selected:
                    raise RequestConflict()
            timestamp = round(time.time(), 3)
            plan = None if action == "delete" else _plan(payload, plan_id, timestamp)
            revision += 1
            ledger.write(db, owner, "manual_trip", {
                "revision": revision, "plan": plan, "protected": versioned,
            })
            result = {"revision": revision, "accepted": True, "request_id": request,
                      "deleted": action == "delete", "available": plan is not None, "updated_at": timestamp}
            if versioned:
                ledger.save(db, owner, operation, signature, result)
        if plan is None:
            gateway._mobile_trip_plans.pop(uid, None)
            if action == "delete":
                deleted_plan_id = selected[1]
                existing_travel = getattr(gateway, "_mobile_travel", {}).get(uid)
                if isinstance(existing_travel, dict):
                    ev_plan_id = existing_travel.get("trip_plan_id")
                    if (deleted_plan_id and ev_plan_id == deleted_plan_id) or (
                        not ev_plan_id and existing_travel.get("source") != "life_signal"
                    ):
                        gateway._mobile_travel.pop(uid, None)
                inferred = getattr(gateway, "_mobile_inferred_plans", {}).get(uid)
                if isinstance(inferred, dict) and deleted_plan_id and inferred.get("plan_id") == deleted_plan_id:
                    gateway._mobile_inferred_plans.pop(uid, None)
        else:
            gateway._mobile_trip_plans[uid] = plan
        reaction = (plan or {}).get("reaction_mode") or "milestones"
        if action == "read":
            return {"plan": plan, "revision": revision, "available": plan is not None, "reaction_mode": reaction}
        return {**result, "plan": plan, "deduplicated": False}


def accept_event(gateway, auth, token, payload, result):
    """Persist a tombstone before exposing an event to subscribers, without retaining its coordinates."""
    event_id = payload["event_id"]
    if not _identifier(event_id):
        raise ValueError()
    if "occurred_at" in payload:
        at = payload["occurred_at"]
        if type(at) not in (int, float) or not math.isfinite(at) or at <= 0:
            raise ValueError()
    ledger = gateway._mobile_receipts
    key, signature = operation_id("event", event_id), fingerprint(payload)
    owner = scope_id(gateway, auth)
    with gateway._mobile_state_lock, ledger.transaction() as db:
        if not gateway._mobile_request_current(auth, token):
            return None
        previous = ledger.find(db, owner, key, signature)
        if previous:
            return {**previous, "deduplicated": True}
        trip_id = payload.get("trip_plan_id")
        if trip_id:
            value = ledger.read(db, owner, "manual_trip", {})
            if (value.get("plan") or {}).get("plan_id") != trip_id:
                raise RequestConflict()
        occurred_at = payload.get("occurred_at", time.time())
        terminal = result["phase"] in {"arrived", "cancelled", "completed"}
        # Persist only an ordering marker. Equal timestamps favour the terminal
        # event even when the app reconnects or the gateway restarts.
        last = ledger.read(db, owner, "travel_order", {})
        if (last.get("at", 0) > occurred_at
                or (last.get("at") == occurred_at and last.get("terminal") and not terminal)):
            result = {**result, "accepted": False, "outdated": True}
        else:
            ledger.write(db, owner, "travel_order", {
                "at": occurred_at,
                "terminal": terminal,
                **({"trip_plan_id": trip_id} if trip_id else {}),
            })
        ledger.save(db, owner, key, signature, result)
    return result
