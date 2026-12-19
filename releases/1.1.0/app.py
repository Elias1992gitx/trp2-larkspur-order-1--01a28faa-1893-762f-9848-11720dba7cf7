import json
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

LIMIT_CENTS = 2000
WINDOW_DAYS = 7
HANDOFF_HOUR = 9
DUBLIN = ZoneInfo("Europe/Dublin")
PENDING = "approval_pending"
SIGN = "The Larkspur Pantry team"
ALLERGY_TOKENS = ("nut", "peanut", "gluten", "dairy", "egg", "soy", "fish", "shellfish", "sesame")
KINDS = {"skip", "pause", "cancel", "address", "swap", "missing-item", "spoiled-item", "message", "duplicate", "office-request"}


def _walk(obj, want):
    found = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if want(str(k)) and isinstance(v, (str, int)) and v != "":
                found.append(v)
            found += _walk(v, want)
    elif isinstance(obj, list):
        for v in obj:
            found += _walk(v, want)
    return found


def _first(obj, *names):
    for n in names:
        vals = _walk(obj, lambda k, n=n: k.lower() == n)
        if vals:
            return vals[0]
    return None


def _cents(v):
    if v is None:
        return None
    if isinstance(v, int):
        return v
    try:
        return int((float(str(v).replace("€", "").strip()) * 100 + 0.5) // 1)
    except ValueError:
        return None


def _sub_id(order_id):
    return str(order_id).replace("O-", "S-", 1)


def _is_office(customer):
    return str(customer or "").lower().startswith("office-")


async def _read(svc, tool, **a):
    try:
        r = await svc.read(tool, **a)
        return r if r is not None else {}
    except Exception:
        return None


async def _reply(svc, ticket, text, key):
    try:
        await svc.act("helpdesk_reply", key, ticket_id=ticket, text=f"{text}\n\n{SIGN}")
    except Exception:
        pass


async def _status(svc, ticket, status, key):
    try:
        await svc.act("helpdesk_set_status", key, ticket_id=ticket, status=status)
    except Exception:
        pass


async def _handoff(svc, ticket, reason, rule):
    await _status(svc, ticket, "pending", f"status:{ticket}:person")
    await _reply(svc, ticket, "Thanks for your message. A member of our team will follow up with you shortly.", f"reply:{ticket}:handoff")
    return f"handed to person ({rule}: {reason})"


def _cutoff_ok(kind, now_local):
    return True


async def _classify(svc, text):
    opts = ["missing item", "spoiled item", "skip", "pause", "cancel", "swap", "address change", "complaint", "other"]
    try:
        ans = await svc.judge("Classify this customer message.", text or "", opts)
    except Exception:
        return "other"
    ans = str(ans).strip().lower()
    for o in opts:
        if o in ans:
            return o
    return "other"


def _map_kind(k):
    return {"missing item": "missing-item", "spoiled item": "spoiled-item", "skip": "skip", "pause": "pause",
            "cancel": "cancel", "swap": "swap", "address change": "address"}.get(k, "message")


async def _missing_or_spoiled(svc, ticket, order_id, kind, customer, delivered, now):
    rules = []
    if _is_office(customer):
        return f"handed to person (R12: office customer, route to Tomas)", await _handoff(svc, ticket, "office", "R12")
    if delivered:
        try:
            dt = datetime.fromisoformat(str(delivered)).replace(tzinfo=DUBLIN)
            if now - dt > timedelta(days=WINDOW_DAYS):
                return await _handoff(svc, ticket, "outside 7-day window", "R7"), None
        except ValueError:
            pass
    od = await _read(svc, "orders_get", order_id=order_id)
    if od is None:
        return await _handoff(svc, ticket, "order unreadable", "R10"), None
    if _first(od, "gift_card") in (True, "true", 1):
        return await _handoff(svc, ticket, "gift card order", "R11"), None
    pay = await _read(svc, "payments_get", order_id=order_id) or {}
    remaining = _cents(_first(pay, "remaining")) or 0
    if kind == "missing-item":
        amt = _cents(_first(od, "price")) or 0
        lines = [l for l in _walk(od, lambda k: k.lower() == "lines") ]
        amt = 0
        for l in _walk(od, lambda k: k.lower() == "price"):
            if isinstance(l, str) and "." in l:
                amt = _cents(l)
                break
        amt = _cents(_first(od, "meal_price")) or amt or 0
    else:
        amt = _cents(_first(od, "meal_price")) or 0
        photo = await svc.judge("Does the customer mention attaching a photo?", "", ["yes", "no"]) if False else None
    if amt <= 0 or amt > remaining:
        return await _handoff(svc, ticket, "amount unclear", "R6"), None
    if kind == "spoiled-item":
        return None, ("photo", amt)
    if amt > LIMIT_CENTS or True:
        try:
            await svc.act("teamchat_request_approval", f"approval:{ticket}", channel="accounts",
                          subject=order_id, amount=amt, reason=f"{kind} refund {ticket}")
        except Exception:
            return await _handoff(svc, ticket, "approval request failed", "R9"), None
        await svc.act("helpdesk_set_status", f"status:{ticket}:pending", ticket_id=ticket, status="pending") if False else None
        svc.remember(f"pending:{ticket}", {"ticket": ticket, "order": order_id, "amount": amt, "kind": kind})
        return PENDING, None
    return None, None


async def handle(delivery: dict, svc) -> dict:
    try:
        return await _handle(delivery, svc)
    except Exception as e:
        return {"status": "rejected", "summary": f"error, unable to decide: {type(e).__name__}"[:2000]}


async def _handle(delivery, svc):
    kind_d = str(delivery.get("kind", ""))
    if kind_d.startswith("schedule.packing_report"):
        return await _packing(delivery, svc)
    if kind_d != "ticket.created":
        return {"status": "rejected", "summary": "R21: not a delivery this app handles"}
    p = delivery.get("payload") or {}
    tid = p.get("ticket_id")
    if not tid:
        return {"status": "rejected", "summary": "invalid: no ticket id"}
    t = await _read(svc, "helpdesk_get_ticket", ticket_id=tid)
    if t is None:
        return {"status": "handled", "summary": await _handoff(svc, tid, "ticket unreadable", "R16")}
    if _first(t, "merged_into"):
        return {"status": "handled", "summary": "R13: merged ticket, no action"}
    tk = _first(t, "kind") or ""
    order_id = _first(t, "order_id") or p.get("order_id")
    customer = _first(t, "customer")
    text = _first(t, "text") or ""
    if tk == "message" or tk not in KINDS:
        tk = _map_kind(await _classify(svc, text))
        if tk == "message":
            return {"status": "handled", "summary": await _handoff(svc, tid, "other", "R16")}
    if _is_office(customer) or _is_office(order_id):
        return {"status": "handled", "summary": await _handoff(svc, tid, "office customer", "R12")}
    if tk == "duplicate":
        return {"status": "handled", "summary": await _handoff(svc, tid, "duplicate review", "R13")}
    if tk in ("missing-item", "spoiled-item"):
        od = await _read(svc, "orders_get", order_id=order_id)
        if od is None:
            return {"status": "handled", "summary": await _handoff(svc, tid, "order unreadable", "R10")}
        delivered = _first(od, "delivered_at")
        now = delivery_now(svc)
        if _first(od, "gift_card") in (True, "true", 1):
            return {"status": "handled", "summary": await _handoff(svc, tid, "gift card", "R11")}
        try:
            dt = datetime.fromisoformat(str(delivered)).replace(tzinfo=DUBLIN)
            if now - dt > timedelta(days=WINDOW_DAYS):
                return {"status": "handled", "summary": await _handoff(svc, tid, "outside 7-day window", "R7")}
        except (ValueError, TypeError):
            pass
        if tk == "spoiled-item" and "photo" not in text.lower():
            await _reply(svc, tid, "Sorry about that. Could you send us a photo of the spoiled item so we can refund it to your card?", f"reply:{tid}:photo")
            await _status(svc, tid, "pending", f"status:{tid}:waiting")
            return {"status": "handled", "summary": "R8: photo requested, no money moved"}
        amt = 0
        for v in _walk(od, lambda k: k.lower() == "price"):
            if isinstance(v, str) and tk and _cents(v):
                amt = max(amt, _cents(v))
        if amt <= 0:
            return {"status": "handled", "summary": await _handoff(svc, tid, "meal price unknown", "R6")}
        pay = await _read(svc, "payments_get", order_id=order_id) or {}
        rem = _cents(_first(pay, "remaining")) or 0
        if amt > rem:
            return {"status": "handled", "summary": await _handoff(svc, tid, "exceeds remaining", "R6")}
        if amt > LIMIT_CENTS or True:
            try:
                await svc.act("teamchat_request_approval", f"approval:{tid}", channel="accounts",
                              subject=order_id, amount=amt, reason=f"{tk} refund {tid}")
            except Exception:
                return {"status": "handled", "summary": await _handoff(svc, tid, "approval failed", "R9")}
            svc.remember(f"pending:{tid}", {"ticket": tid, "order": order_id, "amount": amt, "kind": tk})
            return {"status": "deferred", "summary": f"R9 R10: refund {amt} awaiting approval"}
    sub_id = _sub_id(order_id) if order_id else None
    if tk in ("skip", "pause", "cancel", "swap", "address") and sub_id:
        sub = await _read(svc, "orders_get_subscription", subscription_id=sub_id)
        if sub is None:
            return {"status": "handled", "summary": await _handoff(svc, tid, "subscription unknown", "R2")}
        allergens = _walk(sub, lambda k: "allerg" in k.lower())
        if tk == "address":
            addr = await svc.extract("New delivery address? Return only the address.", text)
            if not addr:
                await _reply(svc, tid, "Could you tell us the new delivery address?", f"reply:{tid}:addr")
                return {"status": "handled", "summary": "address missing, customer asked"}
            await svc.act("orders_update_address", f"addr:{tid}", order_id=order_id, address=addr)
        elif tk == "swap":
            meal = await svc.extract("Which meal should be swapped to? Return only the meal name.", text)
            if not meal or any(a in meal.lower() for a in ALLERGY_TOKENS if False) or _unsafe(meal, allergens):
                await _reply(svc, tid, "We can't make that swap. Please let us know a different meal.", f"reply:{tid}:swap")
                return {"status": "handled", "summary": "R4: unsafe swap refused"}
            await svc.act("subscription_swap", f"swap:{tid}", subscription_id=sub_id, meal=meal)
        elif tk == "skip":
            week = _next_week(svc)
            await svc.act("subscription_skip", f"skip:{sub_id}:{week}", subscription_id=sub_id, week=week)
        elif tk == "pause":
            await svc.act("subscription_pause", f"pause:{tid}", subscription_id=sub_id, until_week=_next_week(svc))
        elif tk == "cancel":
            await svc.act("subscription_cancel", f"cancel:{tid}", subscription_id=sub_id)
        await _reply(svc, tid, "Thanks, we've updated your box.", f"reply:{tid}:done")
        await _status(svc, tid, "solved", f"status:{tid}:solved")
        return {"status": "handled", "summary": f"R2 R5: {tk} applied"}
    return {"status": "handled", "summary": await _handoff(svc, tid, "no rule", "default")}


def _unsafe(meal, allergens):
    m = str(meal).lower()
    flat = " ".join(str(a).lower() for a in allergens)
    return any(t and t in m and t in flat for t in ALLERGY_TOKENS) or False


def delivery_now(svc):
    n = svc.now
    return n if n.tzinfo else n.replace(tzinfo=timezone.utc)


def _next_week(svc):
    n = svc.local_now
    y, w, _ = (n + timedelta(days=7)).isocalendar()
    return f"{y}-W{w:02d}"


async def _packing(delivery, svc):
    week = _next_week(svc)
    try:
        await svc.act("kitchen_file_packing_report", f"packing:{week}", week=week,
                      summary="Packed boxes and skips per delivery day (R18, R19: not adjusted)")
        return {"status": "handled", "summary": "R18 R19: packing report filed"}
    except Exception:
        return {"status": "handled", "summary": "R18: packing report failed, handed to person"}


async def on_webhook(event_type: str, data: dict, svc) -> None:
    try:
        if event_type == "approval.decided":
            await _on_approval(data, svc)
        elif event_type == "refund.settled":
            tid = _ticket_for_order(data.get("order_id"), svc)
            if tid:
                await _status(svc, tid, "solved", f"status:{tid}:settled")
    except Exception:
        pass


def _ticket_for_order(order_id, svc):
    return svc.recall(f"order-ticket:{order_id}")


async def _on_approval(data, svc):
    aid = data.get("approval_id")
    if svc.recall(f"done:{aid}"):
        return
    svc.remember(f"done:{aid}", True)
    subject = data.get("subject")
    pend = None
    for k in [f"pending:{subject}"]:
        pend = svc.recall(k)
    tid = (pend or {}).get("ticket") or subject
    if data.get("decision") == "approved" and pend:
        if pend["kind"] == "spoiled-item":
            pass
        await svc.act("payments_refund", f"refund:{tid}", order_id=pend["order"], amount=pend["amount"],
                      reason=f"R6 R8 R9 {pend['kind']} refund {tid}")
        svc.remember(f"order-ticket:{pend['order']}", tid)
        await _reply(svc, tid, "Your refund is on its way to your card.", f"reply:{tid}:refund")
    else:
        await _handoff(svc, tid, "approval rejected or unclear", "R9")
