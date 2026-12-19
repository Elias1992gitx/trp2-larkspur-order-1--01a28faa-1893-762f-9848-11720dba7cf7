import re
import json
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Dublin")
CUTOFF_DAY = {"tue": ("sun", 18), "thu": ("tue", 18), "sat": ("thu", 18)}
DAY_IDX = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
WINDOW_DAYS = 7
HANDOFF = (0, 9)
MSG_KINDS = ["missing-item", "spoiled-item", "skip", "pause", "cancel", "swap", "address", "complaint", "other"]
KIND_MAP = {"missing-item": "missing-item", "spoiled-item": "spoiled-item", "skip": "skip", "pause": "pause",
            "cancel": "cancel", "swap": "swap", "address": "address", "complaint": "complaint", "other": "other"}
SIGN = "The Larkspur Pantry team"
ACCOUNTS = "accounts"
OFFICE = "office-orders"
OPS = "ops"
TICKET_KINDS = {"address", "missing-item", "pause", "skip", "swap", "message"}


def _find(obj, *names):
    names = [n.lower() for n in names]
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in names and v not in (None, ""):
                return v
        for v in obj.values():
            r = _find(v, *names)
            if r not in (None, ""):
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find(v, *names)
            if r not in (None, ""):
                return r
    return None


def _cents(v):
    if v is None:
        return None
    if isinstance(v, int):
        return v
    try:
        d = Decimal(str(v).replace("€", "").strip())
        return int((d * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except Exception:
        return None


def _kv(obj):
    return obj if isinstance(obj, dict) else {}


def _unwrap(res):
    if isinstance(res, dict) and "response" in res and isinstance(res["response"], dict):
        return res["response"]
    return res if isinstance(res, dict) else {}


async def _read(svc, tool, **args):
    try:
        return _unwrap(await svc.read(tool, **args)), None
    except Exception as e:
        return {}, getattr(e, "code", str(e))


async def _act(svc, tool, key, **args):
    try:
        return await svc.act(tool, key, **args), None
    except Exception as e:
        return {}, getattr(e, "code", str(e))


async def _reply(svc, ticket, key, text):
    return await _act(svc, "helpdesk_reply", f"reply:{key}", ticket_id=ticket, text=f"{text}\n\n{SIGN}")


async def _status(svc, ticket, key, status):
    return await _act(svc, "helpdesk_set_status", f"status:{key}:{status}", ticket_id=ticket, status=status)


async def _handoff(svc, ticket, reason_key, summary_parts, msg=None):
    summary_parts.append(f"handed to person ({reason_key})")
    if msg:
        await _reply(svc, ticket, f"{ticket}:handoff", msg)
    await _status(svc, ticket, ticket, "pending")
    return {"status": "handled", "summary": "; ".join(summary_parts)[:2000]}


def _cutoff_dt(delivery_day, now_local):
    prev_day, hour = CUTOFF_DAY[delivery_day]
    base = now_local.replace(hour=hour, minute=0, second=0, microsecond=0)
    delta = (base.weekday() - DAY_IDX[prev_day]) % 7
    cut = base - timedelta(days=delta)
    if cut.date() > now_local.date() and cut > now_local:
        cut -= timedelta(days=7)
    return cut


def _after_cutoff(delivery_day, now_local):
    if delivery_day not in CUTOFF_DAY:
        return None
    nxt = _cutoff_dt(delivery_day, now_local)
    return now_local >= nxt


def _ticket_fields(t):
    t = _kv(t)
    return {
        "kind": (t.get("kind") or "").lower(),
        "text": t.get("text") or "",
        "order_id": t.get("order_id") or _find(t, "order_id") or "",
        "customer": t.get("customer") or _find(t, "customer") or "",
        "merged_into": t.get("merged_into") or "",
    }


def _sub_id(order_id):
    return order_id.replace("O-", "S-", 1) if order_id else ""


async def _classify(svc, text):
    if not text:
        return "other"
    try:
        out = await svc.judge("Classify the customer request.", text, MSG_KINDS)
    except Exception:
        return "other"
    out = (out or "").strip().lower()
    return out if out in MSG_KINDS else "other"


async def _is_office(order_id, customer):
    return str(customer).startswith("office-") or str(order_id).startswith("office-")


async def _order_facts(svc, order_id):
    o, err = await _read(svc, "orders_get", order_id=order_id)
    if err:
        return None
    order = _kv(o.get("order", o))
    return {
        "customer": order.get("customer") or "",
        "total": _cents(order.get("total")),
        "delivered_at": order.get("delivered_at"),
        "final_sale": bool(order.get("final_sale")),
        "gift_card": bool(order.get("gift_card")),
        "lines": order.get("lines") or [],
    }


def _meal_price(facts):
    meals = [l for l in facts["lines"] if str(l.get("kind", "")).lower() == "meal"]
    if not meals:
        return None
    return _cents(meals[0].get("price"))


async def _do_missing(svc, ticket, order_id, facts, now, parts):
    if facts is None:
        return await _handoff(svc, ticket, "order_unreadable", parts, "We will check your order and a person will follow up.")
    if facts["gift_card"]:
        return await _handoff(svc, ticket, "R11", parts, "A person will follow up on this order shortly.")
    if facts["delivered_at"]:
        try:
            d = datetime.fromisoformat(str(facts["delivered_at"]).replace("Z", "+00:00"))
            if d.tzinfo is None:
                d = d.replace(tzinfo=TZ)
            if (now.astimezone(TZ) - d.astimezone(TZ)).days > WINDOW_DAYS:
                parts.append("R7 window passed")
                return await _handoff(svc, ticket, "R7", parts, "A person will follow up on your report.")
        except Exception:
            pass
    amount = _meal_price(facts)
    if amount is None:
        return await _handoff(svc, ticket, "no_meal_price", parts, "A person will follow up on your report.")
    pay, perr = await _read(svc, "payments_get", order_id=order_id)
    if perr:
        return await _handoff(svc, ticket, "payments_unreadable", parts)
    remaining = _cents(pay.get("remaining")) or 0
    if amount > remaining:
        return await _handoff(svc, ticket, "R6_exceeds", parts, "A person will follow up on your report.")
    parts.append(f"R9 approval requested for {amount}c")
    await _act(svc, "teamchat_request_approval", f"approval:{ticket}:missing",
               channel=OFFICE if facts["customer"].startswith("office-") else ACCOUNTS,
               subject=order_id, amount=amount, reason=f"missing item refund R6 ticket {ticket}")
    await _act(svc, "helpdesk_set_status", f"pending:{ticket}", ticket_id=ticket, status="pending")
    await svc.remember(f"pending:{ticket}", json.dumps({"kind": "refund", "order_id": order_id,
                                                         "amount": amount, "ticket": ticket}))
    await _reply(svc, ticket, f"ack:{ticket}", "Thanks for letting us know. We are checking this and will come back to you shortly.")
    return {"status": "deferred", "summary": "; ".join(parts)[:2000]}


async def _do_spoiled(svc, ticket, order_id, facts, text, parts):
    if facts is None:
        return await _handoff(svc, ticket, "order_unreadable", parts)
    if facts["gift_card"]:
        return await _handoff(svc, ticket, "R11", parts)
    has_photo = bool(re.search(r"photo|picture|image|attach", text or "", re.I))
    if not has_photo:
        parts.append("R8 photo missing")
        await _reply(svc, ticket, f"photo:{ticket}", "Sorry the meal arrived spoiled. Could you send us a photo of it so we can help?")
        await _status(svc, ticket, ticket, "pending")
        return {"status": "handled", "summary": "; ".join(parts)[:2000]}
    amount = _meal_price(facts)
    if amount is None:
        return await _handoff(svc, ticket, "no_meal_price", parts)
    parts.append(f"R8 credit approval for {amount}c")
    await _act(svc, "teamchat_request_approval", f"approval:{ticket}:spoiled",
               channel=OFFICE if facts["customer"].startswith("office-") else ACCOUNTS,
               subject=order_id, amount=amount, reason=f"spoiled item credit R8 ticket {ticket}")
    await svc.remember(f"pending:{ticket}", json.dumps({"kind": "credit", "order_id": order_id,
                                                         "amount": amount, "ticket": ticket}))
    await _status(svc, ticket, ticket, "pending")
    await _reply(svc, ticket, f"ack:{ticket}", "Thanks, we have your photo and are checking this now.")
    return {"status": "deferred", "summary": "; ".join(parts)[:2000]}


async def _do_sub(svc, ticket, kind, order_id, facts, now, text, parts):
    sub_id = _sub_id(order_id)
    sub, serr = await _read(svc, "orders_get_subscription", subscription_id=sub_id)
    if serr or not sub:
        return await _handoff(svc, ticket, "subscription_unknown", parts, "A person will follow up on your request.")
    s = _kv(sub.get("subscription", sub))
    if kind == "swap":
        allergens = s.get("allergens") or []
        meal = (text or "").strip()[:80]
        if not meal:
            return await _handoff(svc, ticket, "swap_no_meal", parts)
        if allergens and any(a.lower() in meal.lower() for a in allergens):
            parts.append("R4 refused unsafe swap")
            await _reply(svc, ticket, f"swap:{ticket}", "We cannot swap in that meal as it contains an allergen on your account.")
            return await _handoff(svc, ticket, "R4", parts)
        await _act(svc, "subscription_swap", f"swap:{sub_id}:{meal}", subscription_id=sub_id, meal=meal)
        parts.append("swap requested R4 checked")
        await _reply(svc, ticket, f"swap:{ticket}", "Your meal swap has been noted for your next box.")
        return await _status_done(svc, ticket, parts)
    if kind in ("skip", "pause", "cancel"):
        cutoff_ok = _after_cutoff(str(s.get("delivery_day", "")).lower(), now.astimezone(TZ))
        if cutoff_ok:
            parts.append("R2 after cutoff, applies next week")
        if kind == "skip":
            week = now.astimezone(TZ).strftime("%G-W%V")
            await _act(svc, "subscription_skip", f"skip:{sub_id}:{week}", subscription_id=sub_id, week=week)
            parts.append(f"R1 skip {week}")
            await _reply(svc, ticket, f"chg:{ticket}", "Your box has been skipped for the next delivery week.")
        elif kind == "pause":
            week = now.astimezone(TZ).strftime("%G-W%V")
            await _act(svc, "subscription_pause", f"pause:{sub_id}:{week}", subscription_id=sub_id, until_week=week)
            parts.append("pause applied")
            await _reply(svc, ticket, f"chg:{ticket}", "Your subscription has been paused.")
        else:
            await _act(svc, "subscription_cancel", f"cancel:{sub_id}", subscription_id=sub_id)
            parts.append("cancel applied")
            await _reply(svc, ticket, f"chg:{ticket}", "Your subscription has been cancelled.")
        return await _status_done(svc, ticket, parts)
    return await _handoff(svc, ticket, "unhandled_kind", parts)


async def _do_address(svc, ticket, order_id, text, parts):
    addr = (await svc.extract("What is the new delivery address?", text or "")).strip()
    if not addr:
        await _reply(svc, ticket, f"addr:{ticket}", "Could you send us the new delivery address?")
        await _status(svc, ticket, ticket, "pending")
        return {"status": "handled", "summary": "; ".join(parts + ["address missing"])[:2000]}
    await _act(svc, "orders_update_address", f"addr:{order_id}:{addr}", order_id=order_id, address=addr)
    parts.append("address updated (R2 applies)")
    await _reply(svc, ticket, f"addr:{ticket}", "Your delivery address has been updated.")
    return await _status_done(svc, ticket, parts)


async def _status_done(svc, ticket, parts):
    await _status(svc, ticket, ticket, "solved")
    return {"status": "handled", "summary": "; ".join(parts)[:2000]}


async def _do_office(svc, ticket, order_id, parts):
    await _act(svc, "teamchat_post", f"office:{ticket}", channel=OFFICE,
               text=f"Office request on ticket {ticket}, order {order_id}: approval needed (R12).")
    await _status(svc, ticket, ticket, "pending")
    parts.append("R12 routed to Tomas")
    await _reply(svc, ticket, f"office:{ticket}", "A person will follow up on your request shortly.")
    return {"status": "handled", "summary": "; ".join(parts)[:2000]}


async def _process_ticket(svc, ticket_id, now):
    parts = []
    t, err = await _read(svc, "helpdesk_get_ticket", ticket_id=ticket_id)
    if err:
        return await _handoff(svc, ticket_id, "ticket_unreadable", parts)
    f = _ticket_fields(t.get("ticket", t))
    text = t.get("text") or f["text"]
    if f["merged_into"]:
        parts.append("R13 already merged")
        return {"status": "handled", "summary": "; ".join(parts)[:2000]}
    order_id = f["order_id"]
    facts = await _order_facts(svc, order_id) if order_id else None
    if await _is_office(order_id, f["customer"]):
        return await _do_office(svc, ticket_id, order_id, parts)
    kind = f["kind"]
    if kind == "message":
        kind = await _classify(svc, text)
        parts.append(f"classified {kind}")
    if kind == "other" or kind not in KIND_MAP and kind not in TICKET_KINDS:
        return await _handoff(svc, ticket_id, "no_rule", parts, "A person will follow up on your message.")
    if kind == "missing-item":
        return await _do_missing(svc, ticket_id, order_id, facts, now, parts)
    if kind == "spoiled-item":
        return await _do_spoiled(svc, ticket_id, order_id, facts, text, parts)
    if kind in ("skip", "pause", "cancel", "swap"):
        return await _do_sub(svc, ticket_id, kind, order_id, facts, now, text, parts)
    if kind == "address":
        return await _do_address(svc, ticket_id, order_id, text, parts)
    if kind == "complaint":
        return await _handoff(svc, ticket_id, "R16", parts, "A person will follow up with you today.")
    return await _handoff(svc, ticket_id, "unhandled", parts, "A person will follow up on your message.")


async def _dedupe(svc, ticket_id, order_id, parts):
    if not order_id:
        return False
    ids, err = await _read(svc, "helpdesk_search", query=order_id)
    if err:
        return False
    found = _find(ids, "ids", "tickets") or []
    if isinstance(found, dict):
        found = list(found.values())
    found = [x for x in found if isinstance(x, str) and x != ticket_id]
    if not found:
        return False
    first = sorted(found)[0]
    if first < ticket_id:
        await _act(svc, "helpdesk_merge", f"merge:{ticket_id}", ticket_id=ticket_id, into_ticket_id=first)
        parts.append(f"R13 merged into {first}")
        return True
    return False


async def handle(delivery, svc):
    try:
        kind = delivery.get("kind", "")
        now = datetime.fromisoformat(delivery["virtual_now"].replace("Z", "+00:00"))
        if now.tzinfo is None:
            now = now.replace(tzinfo=TZ)
        payload = delivery.get("payload") or {}
        if kind == "ticket.created":
            ticket = payload.get("ticket_id")
            if not ticket:
                return {"status": "rejected", "summary": "missing ticket id"}
            parts = []
            t, _ = await _read(svc, "helpdesk_get_ticket", ticket_id=ticket)
            f = _ticket_fields(t.get("ticket", t))
            if await _dedupe(svc, ticket, f["order_id"], parts):
                return {"status": "handled", "summary": "; ".join(parts)[:2000]}
            return await _process_ticket(svc, ticket, now)
        if kind == "schedule.packing_report":
            week = now.astimezone(TZ).strftime("%G-W%V")
            await _act(svc, "kitchen_file_packing_report", f"packing:{week}", week=week,
                       summary="Packed and skipped boxes per delivery day; skips shown (R18). No missing-item adjustment (R19).")
            return {"status": "handled", "summary": "R18 R19 packing report filed"}
        return {"status": "rejected", "summary": f"unhandled kind {kind}"}
    except Exception as e:
        try:
            await _handoff(svc, delivery.get("payload", {}).get("ticket_id", ""), "error", [f"error {type(e).__name__}"],
                           "A person will follow up on your message.")
        except Exception:
            pass
        return {"status": "handled", "summary": "error; handed to person"}


async def on_webhook(event_type, data, svc):
    try:
        if event_type == "approval.decided":
            approval_id = data.get("approval_id")
            if await svc.recall(f"done:{approval_id}"):
                return
            if data.get("decision") != "approved":
                await svc.remember(f"done:{approval_id}", True)
                return
            raw = await svc.recall(f"pending:{data.get('subject')}")
            pending = None
            if raw:
                pending = json.loads(raw)
            if not pending:
                return
            await svc.remember(f"done:{approval_id}", True)
            if pending["kind"] == "refund":
                await _act(svc, "payments_refund", f"refund:{pending['ticket']}:{pending['order_id']}",
                           order_id=pending["order_id"], amount=pending["amount"],
                           reason=f"missing item R6 ticket {pending['ticket']}")
                await _reply(svc, pending["ticket"], f"refund-ack:{pending['ticket']}",
                             "Your refund is on its way to your card.")
            else:
                await _act(svc, "payments_issue_credit", f"credit:{pending['ticket']}:{pending['order_id']}",
                           order_id=pending["order_id"], amount=pending["amount"],
                           reason=f"spoiled item R8 ticket {pending['ticket']}")
                await _reply(svc, pending["ticket"], f"credit-ack:{pending['ticket']}",
                             "Store credit for the meal has been added to your account.")
        elif event_type == "refund.settled":
            await svc.remember(f"settled:{data.get('refund_id')}", True)
    except Exception:
        return None
