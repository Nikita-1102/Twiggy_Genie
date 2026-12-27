"""Genie agent workflow (Step 9): deterministic workflow, LLM at the edges.

ARCHITECTURE.md section 8: one structured extraction call -> merge slots with
the trusted profile (allergens union, diet only tightens) -> decide
(clarify / refuse-with-alternative / ask-again-on-budget / search-add-preview)
-> reply drafted deterministically in code.

The LLM never answers the user with invented facts and never moves money:
replies are template drafts built from service results, and every order still
goes through commerce.add_to_cart + orders.preview_order/place_order, so the
Step 8 MCP guardrails apply here unchanged. Restaurant/dish text and user
text are untrusted: neither can widen profile allergens/diet (merging only
ever tightens), and place_order re-validates against the effective profile.
"""

import re

from psycopg.rows import dict_row

from twiggy_genie import commerce, orders
from twiggy_genie.commerce import CommerceError
from twiggy_genie.database import get_connection
from twiggy_genie.llm import Slots

_CONFIRM_WORDS = {"yes", "confirm", "ok", "okay", "haan", "ha", "yes please", "please confirm", "place order", "go ahead", "sure", "bilkul"}
_DENY_WORDS = {"no", "deny", "cancel", "stop", "nahi", "nahin", "nope", "no thanks", "do not place", "dont place"}

_ALLERGEN_MAP = {
    "peanut": "peanut", "peanuts": "peanut",
    "tree nut": "tree_nut", "tree nuts": "tree_nut", "treenut": "tree_nut",
    "treenuts": "tree_nut", "tree-nut": "tree_nut", "tree-nuts": "tree_nut",
    "egg": "egg", "eggs": "egg",
    "soy": "soy", "soya": "soy",
    "prawn": "shellfish", "prawns": "shellfish", "shrimp": "shellfish", "shrimps": "shellfish",
}


def normalize_allergen(word) -> str:
    """Dataset vocabulary normalisation (section 8): known words map, others snake-cased."""
    w = re.sub(r"\s+", " ", ("" if word is None else str(word)).strip().lower())
    if w in _ALLERGEN_MAP:
        return _ALLERGEN_MAP[w]
    return re.sub(r"[^a-z0-9]+", "_", w).strip("_")


def _as_list(value) -> list:
    """Coerce untrusted state/slot values to a list (state is client-held)."""
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return [value] if value else []


def effective_user(user: dict, diet_text: str | None, allergens_text: list[str] | None) -> dict:
    """Profile merged with text slots: allergens union, diet only tightens."""
    allergens = sorted({
        normalize_allergen(a) for a in [*_as_list(user.get("allergens")), *_as_list(allergens_text)]
        if ("" if a is None else str(a)).strip()
    })
    diet_candidates = [user.get("diet") or "nonveg"]
    if diet_text in commerce.DIET_STRICTNESS:
        diet_candidates.append(diet_text)
    diet = max(diet_candidates, key=lambda d: commerce.DIET_STRICTNESS[d])
    return {**user, "diet": diet, "allergens": allergens}


def _store_effective(state: dict, eff: dict) -> None:
    state["effective"] = {"diet": eff["diet"], "allergens": list(eff.get("allergens") or [])}


def _effective_from_state(user: dict, state: dict) -> dict:
    stored = state.get("effective") if isinstance(state.get("effective"), dict) else {}
    return effective_user(user, stored.get("diet"), _as_list(stored.get("allergens")))


def _slots_from_state(raw) -> Slots | None:
    """Rebuild Slots from client-held state; tampered state -> None (never raise)."""
    if not isinstance(raw, dict) or not raw:
        return None
    try:
        return Slots(**raw)
    except Exception:
        return None


def _trace(trace: list, tool: str, status: str, summary: str) -> None:
    trace.append({"tool": tool, "status": status, "summary": summary})


def _cart_lines(cart: dict) -> str:
    if not cart.get("items"):
        return "cart khaali hai"
    return ", ".join(f"{i['name']} x{i['quantity']}" for i in cart["items"])


def _safe_cart(user: dict) -> dict:
    try:
        return commerce.get_cart(user)
    except Exception:
        return {"items": [], "total": 0, "eta_minutes": 0, "restaurant_id": None}


def _cart_signature(cart: dict) -> list:
    return [
        cart.get("restaurant_id"),
        [[i["dish_id"], i["quantity"], i["unit_price"]] for i in cart.get("items") or []],
        cart.get("total"),
    ]


def _preview_and_ask(eff: dict, state: dict, trace: list, prefix: str, cart: dict) -> str:
    try:
        preview = orders.preview_order(eff, acknowledge_budget=False)
    except CommerceError as exc:
        _trace(trace, "preview_order", "error", exc.code)
        state["awaiting"] = None
        return f"{prefix}Preview nahi ban paya ({exc.code}): {exc.message}"
    _trace(trace, "preview_order", "ok", f"total={preview['total']}")
    _store_effective(state, eff)
    state["preview_signature"] = _cart_signature(cart)
    if preview.get("requires_reconfirmation"):
        state["awaiting"] = "budget_ack"
        return (
            f"{prefix}Total ₹{preview['total']} hai — ye budget limit ke upar hai. "
            "Ek baar phir confirm kar do ('yes' bolo), tabhi order place hoga."
        )
    state["awaiting"] = "confirm"
    return (
        f"{prefix}Cart: {_cart_lines(cart)}. Total ₹{preview['total']}, "
        f"ETA ~{preview['eta_minutes']} min. Place kar dun? 'Yes' bol do."
    )


def _place_flow(eff: dict, state: dict, trace: list, acknowledge: bool) -> tuple[str, dict | None]:
    stored_sig = state.get("preview_signature")
    if stored_sig is None:
        # Awaiting confirmation but no shown preview on record (tampered/legacy
        # state): fail closed — show a fresh preview and ask again, never place.
        _trace(trace, "decide", "error", "preview_signature_missing")
        reply = _preview_and_ask(eff, state, trace, "Pehle preview confirm karo. ", _safe_cart(eff))
        return reply, None
    if stored_sig != _cart_signature(_safe_cart(eff)):
        # Cart changed since the shown preview (e.g. edited via MCP/REST):
        # never place a different cart than the one the user confirmed.
        _trace(trace, "decide", "error", "cart_changed_since_preview")
        reply = _preview_and_ask(eff, state, trace, "Cart preview ke baad badal gaya hai. ", _safe_cart(eff))
        return reply, None
    try:
        preview = orders.preview_order(eff, acknowledge_budget=acknowledge)
    except CommerceError as exc:
        _trace(trace, "preview_order", "error", exc.code)
        state["awaiting"] = None
        return f"Order confirm nahi ho paya ({exc.code}): {exc.message}", None
    if preview.get("requires_reconfirmation"):
        _trace(trace, "preview_order", "ok", "requires_reconfirmation")
        _store_effective(state, eff)
        state["awaiting"] = "budget_ack"
        return (
            f"Total ₹{preview['total']} budget limit ke upar hai — ek baar phir 'yes' bolo, "
            "tabhi main budget acknowledge karke order place karunga."
        ), None
    _trace(trace, "preview_order", "ok", f"total={preview['total']}")
    try:
        order = orders.place_order(eff, preview["confirmation_id"])
    except CommerceError as exc:
        _trace(trace, "place_order", "error", exc.code)
        state["awaiting"] = None
        return f"Order place nahi ho paya ({exc.code}): {exc.message}", None
    _trace(trace, "place_order", "ok", f"order_id={order['id']}")
    state["awaiting"] = None
    state["last_order_id"] = order["id"]
    return (
        f"Order place ho gaya! Order #{order['id']}, total ₹{order['total']}, "
        f"status {order['status']}, ETA ~{order['eta_minutes']} min."
    ), order


def _find_unsafe_matches(eff: dict, slots: Slots) -> list[tuple[dict, str]]:
    """Dishes matching the words asked for that the effective profile forbids."""
    if not slots.dish_query:
        return []
    tokens = [t for t in re.split(r"\W+", slots.dish_query.lower()) if len(t) >= 3]
    if not tokens:
        return []
    clause = " OR ".join(["LOWER(d.name) LIKE %s"] * len(tokens))
    sql = (
        "SELECT d.* FROM dishes d JOIN restaurants r ON r.id = d.restaurant_id "
        f"WHERE r.city = %s AND r.is_open = TRUE AND ({clause}) ORDER BY d.id LIMIT 20"
    )
    params = [eff["city"], *[f"%{t}%" for t in tokens]]
    with get_connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
    phrase = slots.dish_query.lower()
    rows.sort(key=lambda r: (phrase not in r["name"].lower(), r["id"]))
    out = []
    for row in rows:
        reason = commerce.exclusion_reason(row, eff)
        if reason is not None:
            out.append((row, reason))
    return out


def _safe_alternative(eff: dict, slots: Slots) -> dict | None:
    min_spice, max_spice = commerce.spice_filter_for(slots.spice)
    for cuisine in (slots.cuisine, None):
        results = commerce.search_dishes(
            eff, query=None, cuisine=cuisine, min_spice=min_spice, max_spice=max_spice,
            max_price=slots.max_total if (slots.max_total or 0) > 0 else None,
            max_eta_minutes=slots.max_eta_minutes,
        )
        if results:
            return results[0]
    return None


def _resolve_cart_item(cart: dict, slots: Slots) -> dict | None:
    items = cart.get("items") or []
    if slots.dish_id:
        for item in items:
            if item["dish_id"] == slots.dish_id:
                return item
    if slots.dish_query:
        q = slots.dish_query.lower()
        for item in items:
            if q in item["name"].lower() or item["name"].lower() in q:
                return item
    if len(items) == 1:
        return items[0]
    return None


def _clarify(state: dict, slots: Slots, trace: list, question: str) -> tuple[str, None]:
    state["awaiting"] = "clarify"
    state["pending_slots"] = slots.model_dump()
    _trace(trace, "decide", "ok", "clarify")
    return question, None


def run_turn(user: dict, state: dict | None, text: str, extract_fn) -> dict:
    """One chat turn. Returns {reply, trace, cart, state, slots, order}.

    `extract_fn(text, context) -> ExtractResult` is injected so tests can use
    a fake extractor; production passes llm.extract_slots.
    """
    state = dict(state or {})
    state.setdefault("awaiting", None)
    trace: list[dict] = []
    order: dict | None = None
    slots_dump: dict | None = None

    def finish(reply: str) -> dict:
        return {
            "reply": reply, "trace": trace, "cart": _safe_cart(user),
            "state": state, "slots": slots_dump, "order": order,
        }

    awaiting = state.get("awaiting")
    word = (text or "").strip().lower().strip(".! ")

    # Deterministic short-circuit for yes/no while we are waiting on the user.
    if awaiting in ("confirm", "budget_ack", "alternative_approval") and word in _DENY_WORDS:
        state["awaiting"] = None
        state.pop("pending_slots", None)
        state.pop("proposed_dish_id", None)
        _trace(trace, "decide", "ok", "user_denied")
        return finish("Theek hai, order place nahi kiya. Cart waise hi rakha hai — kuch aur chahiye to batao.")

    if awaiting == "alternative_approval" and word in _CONFIRM_WORDS:
        pending = _slots_from_state(state.get("pending_slots"))
        dish_id = state.get("proposed_dish_id")
        if pending is None or not dish_id:
            # Tampered/incomplete state: do not guess a dish to add.
            _trace(trace, "decide", "error", "alternative_state_invalid")
            state["awaiting"] = None
            state.pop("pending_slots", None)
            state.pop("proposed_dish_id", None)
            return finish("Safe alternative ka record clear nahi hai — kya khana hai, dobara batao.")
        eff = _effective_from_state(user, state)
        qty = min(20, max(1, pending.quantity or 1))
        try:
            cart = commerce.add_to_cart(eff, dish_id, qty)
            _trace(trace, "add_to_cart", "ok", f"dish_id={dish_id}")
        except CommerceError as exc:
            _trace(trace, "add_to_cart", "error", exc.code)
            state["awaiting"] = None
            return finish(f"Alternative add nahi ho paya ({exc.code}): {exc.message}")
        state.pop("proposed_dish_id", None)
        state.pop("pending_slots", None)
        reply = _preview_and_ask(eff, state, trace, "Safe alternative add kar diya. ", cart)
        return finish(reply)

    if awaiting in ("confirm", "budget_ack") and word in _CONFIRM_WORDS:
        eff = _effective_from_state(user, state)
        reply, order = _place_flow(eff, state, trace, acknowledge=(awaiting == "budget_ack"))
        return finish(reply)

    # 1. Understand: structured extraction only.
    cart_now = _safe_cart(user)
    context = {
        "profile": {"diet": user.get("diet"), "allergens": user.get("allergens") or [],
                    "city": user.get("city"), "budget": user.get("budget")},
        "cart_items": [{"dish_id": i["dish_id"], "name": i["name"], "quantity": i["quantity"]} for i in cart_now["items"]],
    }
    result = extract_fn(text, context)
    slots: Slots = result.slots
    slots_dump = slots.model_dump()
    _trace(trace, "extract_slots", "ok", f"provider={result.provider} intent={slots.intent}")

    # Clarification continuation: fill still-missing slots from the pending ones.
    prev = _slots_from_state(state.get("pending_slots")) if awaiting == "clarify" else None
    if prev is not None:
        for f in ("dish_query", "cuisine", "restaurant_name", "spice", "diet", "max_total", "max_eta_minutes", "quantity"):
            if getattr(slots, f) is None and getattr(prev, f) is not None:
                setattr(slots, f, getattr(prev, f))
        slots.allergens = sorted(set(slots.allergens) | set(prev.allergens))
        if slots.intent == "unclear" and (slots.dish_query or slots.cuisine or slots.restaurant_name):
            slots.intent = "order"
        slots_dump = slots.model_dump()

    # 2. Merge constraints with the trusted profile (only ever tightens).
    eff = effective_user(user, slots.diet, slots.allergens)

    # 3. Decide.
    if slots.intent == "confirm":
        if state.get("awaiting") in ("confirm", "budget_ack"):
            eff = _effective_from_state(user, state)
            reply, order = _place_flow(eff, state, trace, awaiting == "budget_ack")
            return finish(reply)
        cart = _safe_cart(user)
        if not cart["items"]:
            return finish("Confirm karne ke liye pehle cart me kuch add karo — kya khana hai?")
        return finish(_preview_and_ask(eff, state, trace, "", cart))

    if slots.intent == "deny":
        state["awaiting"] = None
        _trace(trace, "decide", "ok", "user_denied")
        return finish("Theek hai, order place nahi kiya. Cart waise hi rakha hai — kuch aur chahiye to batao.")

    if slots.intent == "unclear" or (
        slots.intent == "order" and not (slots.dish_query or slots.cuisine or slots.restaurant_name or slots.dish_id)
    ):
        return finish(_clarify(state, slots, trace,
                                "Thoda aur batao — kya khana hai? Dish ya cuisine ka naam, quantity, "
                                "aur budget bata do, main safe options dhundhta hoon.")[0])

    if slots.intent in ("edit_quantity", "remove_item"):
        cart = _safe_cart(user)
        if not cart["items"]:
            state["awaiting"] = None
            return finish("Cart khaali hai — pehle kuch add karo, phir change kar sakte ho.")
        target = _resolve_cart_item(cart, slots)
        if target is None:
            return finish(_clarify(state, slots, trace, "Cart me kaunsi item change karun? Item ka naam batao.")[0])
        if slots.intent == "edit_quantity" and slots.quantity is None:
            return finish(_clarify(state, slots, trace, f"{target['name']} ki quantity kitni kar dun?")[0])
        qty = 0 if slots.intent == "remove_item" else min(20, max(0, slots.quantity or 1))
        try:
            cart = commerce.update_cart_item(eff, target["dish_id"], qty)
            _trace(trace, "update_cart_item", "ok", f"dish_id={target['dish_id']} qty={qty}")
        except CommerceError as exc:
            _trace(trace, "update_cart_item", "error", exc.code)
            return finish(f"Cart update nahi ho paya ({exc.code}): {exc.message}")
        if not cart["items"]:
            state["awaiting"] = None
            return finish("Item hata diya, cart khaali hai.")
        verb = "Item hata diya." if slots.intent == "remove_item" else f"Quantity update ho gayi: {target['name']} x{qty}."
        return finish(_preview_and_ask(eff, state, trace, verb + " ", cart))

    if slots.intent in ("track", "cancel_order"):
        oid = slots.order_id or state.get("last_order_id")
        try:
            oid_int = int(oid) if oid is not None else None
        except (TypeError, ValueError):
            return finish("Order id samajh nahi aaya — sahi order id batao, main wahi track/cancel kar dunga.")
        if oid_int is None:
            return finish("Kaunsa order? Order id batao, main wahi track/cancel kar dunga.")
        oid = oid_int
        try:
            if slots.intent == "track":
                tracked = orders.track_order(user, int(oid))
                _trace(trace, "track_order", "ok", f"order_id={oid} status={tracked['status']}")
                return finish(f"Order #{tracked['id']}: status {tracked['status']}, total ₹{tracked['total']}, ETA ~{tracked['eta_minutes']} min.")
            cancelled = orders.cancel_order(user, int(oid))
            _trace(trace, "cancel_order", "ok", f"order_id={oid}")
            return finish(f"Order #{cancelled['id']} cancel ho gaya.")
        except CommerceError as exc:
            _trace(trace, slots.intent, "error", exc.code)
            return finish(f"Ye nahi ho paya ({exc.code}): {exc.message}")

    # intent == "order": search (safe only) -> add -> preview -> wait for yes.
    qty = min(20, max(1, slots.quantity or 1))
    min_spice, max_spice = commerce.spice_filter_for(slots.spice)
    results = commerce.search_dishes(
        eff, query=slots.dish_query, cuisine=slots.cuisine,
        min_spice=min_spice, max_spice=max_spice,
        max_price=slots.max_total if (slots.max_total or 0) > 0 else None,
        max_eta_minutes=slots.max_eta_minutes,
    )
    _trace(trace, "search_dishes", "ok", f"count={len(results)}")
    if slots.dish_id:
        results.sort(key=lambda r: r["id"] != slots.dish_id)
        if not any(r["id"] == slots.dish_id for r in results):
            _trace(trace, "decide", "error", "dish_not_available")
            state["awaiting"] = None
            return finish("Wo dish tumhari city me available nahi hai, ya tumhare profile ke hisaab se safe nahi hai — kuch aur batao.")
    if slots.restaurant_name:
        matched = [r for r in results if slots.restaurant_name.lower() in (r.get("restaurant_name") or "").lower()]
        if matched:
            results = matched
        else:
            alt = _safe_alternative(eff, slots)
            _store_effective(state, eff)
            state["pending_slots"] = slots_dump
            _trace(trace, "decide", "ok", "restaurant_no_safe_dish")
            if alt:
                state["awaiting"] = "alternative_approval"
                state["proposed_dish_id"] = alt["id"]
                return finish(
                    f"'{slots.restaurant_name}' me is request ke liye koi safe dish nahi mili. "
                    f"Safe alternative: {alt['name']} ({alt.get('restaurant_name')}, ₹{alt['price']}). "
                    "Ye add kar dun? 'Yes' bolo."
                )
            state["awaiting"] = None
            return finish(f"'{slots.restaurant_name}' me is request ke liye koi safe dish nahi mili — kuch aur try karo?")

    chosen = next((r for r in results if not slots.max_total or r["price"] * qty <= slots.max_total), None)
    if results and chosen is None:
        _trace(trace, "decide", "ok", "over_text_budget_cap")
        return finish(
            f"Safe options mile, lekin koi bhi tumhare ₹{slots.max_total} budget cap ke andar "
            f"quantity {qty} ke saath nahi aa raha. Budget badhao ya quantity kam karo to main phir dhundhta hoon."
        )

    if chosen is None:
        unsafe = _find_unsafe_matches(eff, slots)
        alt = _safe_alternative(eff, slots)
        _store_effective(state, eff)
        state["pending_slots"] = slots_dump
        if unsafe:
            dish, reason = unsafe[0]
            why = ("is me tumhare allergen wala ingredient hai" if reason == "ALLERGEN_CONFLICT"
                   else "ye tumhari diet ke hisaab se theek nahi hai")
            _trace(trace, "decide", "ok", f"refuse:{reason}")
            if alt:
                state["awaiting"] = "alternative_approval"
                state["proposed_dish_id"] = alt["id"]
                return finish(
                    f"Sorry, {dish['name']} order nahi kar sakta — {why} ({reason}). "
                    f"Safe alternative: {alt['name']} ({alt.get('restaurant_name')}, ₹{alt['price']}). "
                    "Ye add kar dun? 'Yes' bolo."
                )
            state["awaiting"] = None
            return finish(f"Sorry, {dish['name']} order nahi kar sakta — {why} ({reason}). Iske liye koi safe alternative abhi nahi mila.")
        _trace(trace, "decide", "ok", "no_safe_dish")
        if alt:
            state["awaiting"] = "alternative_approval"
            state["proposed_dish_id"] = alt["id"]
            return finish(
                f"Is request ke liye {eff['city']} me koi safe dish nahi mili. "
                f"Safe option: {alt['name']} ({alt.get('restaurant_name')}, ₹{alt['price']}). "
                "Ye add kar dun? 'Yes' bolo."
            )
        state["awaiting"] = None
        return finish(f"Is request ke liye {eff['city']} me koi safe dish nahi mili — kuch aur try karo?")

    try:
        cart = commerce.add_to_cart(eff, chosen["id"], qty)
        _trace(trace, "add_to_cart", "ok", f"dish_id={chosen['id']}")
    except CommerceError as exc:
        _trace(trace, "add_to_cart", "error", exc.code)
        state["awaiting"] = None
        return finish(
            f"Add nahi kar paya ({exc.code}): {exc.message} "
            "Cart me pehle se kuch aur hai to use clear karke dobara try karo."
        )
    prefix = f"Add kar diya: {chosen['name']} x{qty} (₹{chosen['price']}). "
    return finish(_preview_and_ask(eff, state, trace, prefix, cart))
