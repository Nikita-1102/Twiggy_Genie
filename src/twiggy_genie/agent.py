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

_CONFIRM_WORDS = {
    "yes", "yeah", "yep", "yup", "sure", "ok", "okay", "ok then", "okay then",
    "confirm", "confirmed", "haan", "ha", "bilkul", "theek", "theek hai",
    "yes please", "yes confirm", "yes please confirm", "yes place it",
    "please confirm", "place order", "place it", "go ahead",
}
_DENY_WORDS = {
    "no", "nope", "nah", "nahi", "nahin", "deny", "cancel", "stop",
    "no thanks", "no thank you", "no please", "please dont", "please dont place",
    "do not", "do not place", "dont", "dont place", "not now", "hold on",
}


def _shortcut_word(text: str | None) -> str:
    """Normalise a short confirmation/denial so punctuation never forces an LLM call."""
    t = re.sub(r"['’]", "", (text or "").lower())
    return re.sub(r"[\s,.!]+", " ", t).strip()

# Reply language follows the user's language this turn: distinctive roman
# Hindi words (or Devanagari script) -> Hinglish, plain English words ->
# English, and a bare "yes"/dish name keeps the previous turn's language.
_HINGLISH_TOKENS = {
    "hai", "hain", "hoon", "kya", "mujhe", "mera", "meri", "mere", "tum",
    "tumhara", "tumhari", "nahi", "nahin", "haan", "kar", "kardo", "karna",
    "karun", "karo", "karke", "kuch", "batao", "bata", "chahiye", "khana",
    "kha", "lao", "dun", "diya", "gaya", "hoga", "hogi", "mat", "bilkul",
    "theek", "aur", "mein", "ka", "ki", "ke", "ko", "se", "bhi", "yeh", "woh",
}
# Note: bare "yes"/"no" are deliberately absent — a one-word confirmation
# keeps the previous turn's language instead of forcing English.
_ENGLISH_TOKENS = {
    "confirm", "please", "the", "a", "an", "something",
    "order", "track", "cancel", "remove", "change", "make", "it", "under",
    "for", "with", "without", "my", "me", "i", "want", "need", "give",
    # Common English phrasing ("what do you suggest") must read as English,
    # not fall back to the previous turn's language.
    "what", "do", "you", "suggest", "suggests", "recommend", "is", "are",
    "there", "else", "show", "list", "tell", "available", "some", "any",
    "would", "like", "eat", "food",
}


# Preference memory (Step 13): deterministic "usual" phrases — no extraction
# needed, and no order is ever invented for a user with no history.
_USUAL_PHRASES = (
    "my usual", "usual order", "the usual", "my regular", "mera usual",
    "wahi order", "wahi repeat", "repeat my", "repeat kar do", "order again",
    "same as last", "same again", "hamesha wala", "phir se wahi", "wahi lao",
)


def _is_usual_request(text: str | None) -> bool:
    t = re.sub(r"\s+", " ", (text or "").lower())
    return any(p in t for p in _USUAL_PHRASES)


# Browse-only requests ("show me options", "options dikhao"): the user wants a
# list, NOT an add. Deterministic in code (not prompt-only), and it overrides a
# deny/order classification — "no dont add, just show me all the options" must
# list options, never add to cart and never just refuse.
_BROWSE_RE = re.compile(
    r"\b(show|list|display|batao|dikhao|bataiye|dikhaiye)\b[^.!?]{0,60}\boptions?\b"
    r"|\boptions?\b[^.!?]{0,30}\b(dikhao|batao|show)\b"
    r"|\bwhat are (my|the) options\b"
    r"|\b(saare|sare|all) options\b"
    r"|\bwhat do you (suggest|recommend)\b"
    r"|\b(suggest|recommend)\b"
    r"|\bwhat else\b"
    r"|\baur kya hai\b"
    r"|\bwhat (is|are) there\b"
)

# A suggestion request ("what do you suggest") asks for a FRESH broad list,
# never the previous (possibly failed) search repeated.
_SUGGEST_RE = re.compile(
    r"\b(suggest|recommend)\b|\bwhat else\b|\baur kya hai\b|\bwhat do you\b"
)


def _is_suggest_request(text: str | None) -> bool:
    return bool(_SUGGEST_RE.search(_match_text(text)))


# Sweet-category words ("meethe mein", "something sweet", "mithai") are not
# dish-name tokens in the dataset — they map to the Desserts cuisine, or
# every such search wrongly returns zero results.
_SWEET_WORDS = {
    "meethe", "meetha", "meethi", "sweet", "sweets", "dessert", "desserts",
    "mithai",
}


def _apply_sweet_cuisine(slots: Slots, text: str | None) -> None:
    haystacks = [_match_text(text), (slots.dish_query or "").lower(), (slots.cuisine or "").lower()]
    if not any(w in _SWEET_WORDS for h in haystacks for w in re.findall(r"[a-z]+", h)):
        return
    _cuisine_alias = slots.cuisine is not None and (
        slots.cuisine.strip().lower() in _SWEET_WORDS
        or "dessert" in slots.cuisine.lower() or "sweet" in slots.cuisine.lower()
    )
    if slots.cuisine is None or _cuisine_alias:
        # Strip sweet words AND generic filler/stopwords: extractors variously
        # return "meethe", "something sweet", or the WHOLE phrase
        # "aur kya hai meethe mein" as dish_query — every leftover token
        # would be AND-matched against dish names and match nothing.
        _strip = _SWEET_WORDS | {
            "something", "kuch", "kuchh", "anything", "some", "any", "dish",
            "dishes", "khana", "khaana", "food", "item", "items", "option",
            "options", "aur", "kya", "hai", "hain", "mein", "me", "what", "is",
            "are", "there", "else", "in", "ka", "ki", "ke", "ko", "se", "bhi",
            "yeh", "woh", "ya", "or", "and", "please",
        }
        kept = [t for t in re.split(r"\s+", (slots.dish_query or "").strip().lower()) if t and t.strip(".,") not in _strip]
        if not kept or _cuisine_alias:
            slots.cuisine = "Desserts"
        slots.dish_query = " ".join(kept) or None


def _is_browse_request(text: str | None) -> bool:
    t = re.sub(r"['’]", "", (text or "").lower())
    t = re.sub(r"[\s,.!]+", " ", t).strip()
    return bool(_BROWSE_RE.search(t))


def _match_text(text: str | None) -> str:
    t = re.sub(r"['’]", "", (text or "").lower())
    return re.sub(r"[\s,.!]+", " ", t).strip()


# Picking a shown browse option by number ("option 5 cart mein add kar do",
# "add 5", "add the 2nd one"): deterministic, never left to the extractor —
# live, "add 5" after a list was read as quantity 5 of the top hit.
_BROWSE_PICK_RES = (
    re.compile(r"\b(?:option|options|number|item|dish)\s*#\s*(\d{1,2})\b"),
    re.compile(r"\b(?:option|options|number|item|dish)\s+(\d{1,2})(?:st|nd|rd|th)?\b"),
    re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)\s+(?:one|option|item|dish|wala|wali)\b"),
    re.compile(r"\b(\d{1,2})\s+(?:wala|wali)\b[^.!?]{0,40}\badd\b"),
    re.compile(r"\badd\b[^.!?]{0,40}\b(\d{1,2})\s+(?:wala|wali)\b"),
    re.compile(r"\badd\s+(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)\s+one\b"),
    re.compile(r"\b(\d{1,2})\s+add\b"),
    re.compile(r"^(?:please\s+)?add\s+(?:the\s+)?#?(\d{1,2})(?:st|nd|rd|th)?(?:\s+one)?(?:\s+please)?$"),
)

# "Show the rest/all of that same list" ("saare 10 dikhao", "baki dikhao"):
# must re-show the stored browse results, not a fresh (re-ranked) search.
_SHOW_REST_RE = re.compile(
    r"\b(saare|sare|all|baki|baaki|baaqi|remaining|rest)\b[^.!?]{0,30}\b(dikhao|dikhaiye|show|batao|bataiye)\b"
    r"|\b(dikhao|dikhaiye|show|batao)\b[^.!?]{0,30}\b(saare|sare|all|baki|baaki|baaqi|remaining|rest)\b"
    r"|\bshow\s+(?:me\s+)?all\b"
)


def _browse_pick_number(text: str | None) -> int | None:
    t = _match_text(text)
    for rx in _BROWSE_PICK_RES:
        m = rx.search(t)
        if m:
            return int(m.group(1))
    return None


def _is_show_rest_request(text: str | None) -> bool:
    return bool(_SHOW_REST_RE.search(_match_text(text)))


# "Clear the whole cart" ("cart khali kar do", "clear my cart"): remove-all,
# never a which-item clarification. Deterministic, before extraction.
_CLEAR_CART_RE = re.compile(
    r"\b(clear|empty|khali)\b[^.!?]{0,30}\bcart\b"
    r"|\bcart\b[^.!?]{0,30}\b(clear|empty|khali|saaf)\b"
    r"|\b(saara|sara|pura|poora|all|everything)\b[^.!?]{0,20}\bcart\b"
    r"|\b(remove|hatao|hata|delete)\b[^.!?]{0,30}\b(everything|all)\b[^.!?]{0,20}\bcart\b"
)


def _is_clear_cart_request(text: str | None) -> bool:
    return bool(_CLEAR_CART_RE.search(_match_text(text)))


def _has_search_filters(slots: Slots) -> bool:
    return any([
        slots.dish_query, slots.cuisine, slots.restaurant_name, slots.dish_id,
        slots.spice, slots.diet, slots.max_total, slots.max_eta_minutes,
        slots.allergens,
    ])


def _browse_lines(items: list[dict], start: int = 1) -> str:
    return "\n".join(
        f"{i}. {r.get('name', '')} — {r.get('restaurant_name', '')} "
        f"(₹{r.get('price', '?')}, ~{r.get('eta_minutes', '?')} min)"
        for i, r in enumerate(items, start)
    )


def _dish_rows(dish_ids: list[str]) -> dict[str, dict]:
    """Stored dish + restaurant rows for pre-validating a usual combo."""
    ids = sorted({d for d in dish_ids if d})
    if not ids:
        return {}
    with get_connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT d.*, r.name AS restaurant_name, r.city AS restaurant_city, "
                "r.is_open AS restaurant_open FROM dishes d "
                "JOIN restaurants r ON r.id = d.restaurant_id WHERE d.id = ANY(%s)",
                (ids,),
            )
            return {r["id"]: dict(r) for r in cur.fetchall()}


def _detect_language(text: str | None, fallback: str | None = None) -> str:
    raw = text or ""
    if any("\u0900" <= ch <= "\u097f" for ch in raw):  # Devanagari script
        return "hinglish"
    tokens = re.findall(r"[a-z]+", raw.lower())
    if any(t in _HINGLISH_TOKENS for t in tokens):
        return "hinglish"
    if any(t in _ENGLISH_TOKENS for t in tokens):
        return "en"
    return fallback if fallback in ("en", "hinglish") else "en"


def _msg(lang: str, *, en: str, hinglish: str) -> str:
    return en if lang == "en" else hinglish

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


def _cart_lines(cart: dict, lang: str = "en") -> str:
    if not cart.get("items"):
        return _msg(lang, en="cart is empty", hinglish="cart khaali hai")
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


def _budget_reason(total: int, user: dict) -> tuple[str, str]:
    """Explain whether the re-ask came from the profile budget, the ₹2,000 limit, or both."""
    over_profile = user.get("budget") is not None and total > user["budget"]
    over_hard = total > orders.BUDGET_RECONFIRM_LIMIT
    if over_profile and over_hard:
        return ("above your budget limit and the ₹2,000 order limit",
                "tumhari budget limit aur ₹2,000 order limit dono ke upar hai")
    if over_profile:
        return "above your budget limit", "tumhari budget limit ke upar hai"
    return "above the ₹2,000 order limit", "₹2,000 order limit ke upar hai"


def _preview_and_ask(eff: dict, state: dict, trace: list, prefix: str, cart: dict, lang: str = "en") -> str:
    # The conversation now moves to the cart preview: a stored browse list's
    # numbers no longer refer to anything the user is being asked about.
    state.pop("browse_options", None)
    state.pop("browse_slots", None)
    state.pop("browse_shown", None)
    state.pop("browse_failed", None)
    state.pop("browse_city", None)
    try:
        preview = orders.preview_order(eff, acknowledge_budget=False)
    except CommerceError as exc:
        _trace(trace, "preview_order", "error", exc.code)
        state["awaiting"] = None
        return prefix + _msg(lang,
                              en=f"Could not create a preview ({exc.code}): {exc.message}",
                              hinglish=f"Preview nahi ban paya ({exc.code}): {exc.message}")
    _trace(trace, "preview_order", "ok", f"total={preview['total']}")
    _store_effective(state, eff)
    state["preview_signature"] = _cart_signature(cart)
    if preview.get("requires_reconfirmation"):
        state["awaiting"] = "budget_ack"
        en_reason, hi_reason = _budget_reason(preview["total"], eff)
        return prefix + _msg(lang,
                              en=(f"Total is ₹{preview['total']} — that is {en_reason}. "
                                  "Please confirm once more ('yes'), and only then will the order be placed."),
                              hinglish=(f"Total ₹{preview['total']} hai — ye {hi_reason}. "
                                        "Ek baar phir confirm kar do ('yes' bolo), tabhi order place hoga."))
    state["awaiting"] = "confirm"
    return prefix + _msg(lang,
                          en=(f"Cart: {_cart_lines(cart, lang)}. Total ₹{preview['total']}, "
                              f"ETA ~{preview['eta_minutes']} min. Shall I place it? Say 'Yes'."),
                          hinglish=(f"Cart: {_cart_lines(cart, lang)}. Total ₹{preview['total']}, "
                                    f"ETA ~{preview['eta_minutes']} min. Place kar dun? 'Yes' bol do."))


def _place_flow(eff: dict, state: dict, trace: list, acknowledge: bool, lang: str = "en") -> tuple[str, dict | None]:
    stored_sig = state.get("preview_signature")
    if stored_sig is None:
        # Awaiting confirmation but no shown preview on record (tampered/legacy
        # state): fail closed — show a fresh preview and ask again, never place.
        _trace(trace, "decide", "error", "preview_signature_missing")
        prefix = _msg(lang, en="Please confirm the preview first. ", hinglish="Pehle preview confirm karo. ")
        reply = _preview_and_ask(eff, state, trace, prefix, _safe_cart(eff), lang)
        return reply, None
    if stored_sig != _cart_signature(_safe_cart(eff)):
        # Cart changed since the shown preview (e.g. edited via MCP/REST):
        # never place a different cart than the one the user confirmed.
        _trace(trace, "decide", "error", "cart_changed_since_preview")
        prefix = _msg(lang, en="Your cart changed after the preview. ",
                      hinglish="Cart preview ke baad badal gaya hai. ")
        reply = _preview_and_ask(eff, state, trace, prefix, _safe_cart(eff), lang)
        return reply, None
    try:
        preview = orders.preview_order(eff, acknowledge_budget=acknowledge)
    except CommerceError as exc:
        _trace(trace, "preview_order", "error", exc.code)
        state["awaiting"] = None
        return _msg(lang, en=f"Could not confirm the order ({exc.code}): {exc.message}",
                    hinglish=f"Order confirm nahi ho paya ({exc.code}): {exc.message}"), None
    if preview.get("requires_reconfirmation"):
        _trace(trace, "preview_order", "ok", "requires_reconfirmation")
        _store_effective(state, eff)
        state["awaiting"] = "budget_ack"
        en_reason, hi_reason = _budget_reason(preview["total"], eff)
        return _msg(lang,
                    en=(f"Total ₹{preview['total']} is {en_reason} — say 'yes' once more, "
                        "and I will acknowledge the budget and place the order."),
                    hinglish=(f"Total ₹{preview['total']} {hi_reason} — ek baar phir 'yes' bolo, "
                              "tabhi main budget acknowledge karke order place karunga.")), None
    _trace(trace, "preview_order", "ok", f"total={preview['total']}")
    try:
        order = orders.place_order(eff, preview["confirmation_id"])
    except CommerceError as exc:
        _trace(trace, "place_order", "error", exc.code)
        state["awaiting"] = None
        return _msg(lang, en=f"Could not place the order ({exc.code}): {exc.message}",
                    hinglish=f"Order place nahi ho paya ({exc.code}): {exc.message}"), None
    _trace(trace, "place_order", "ok", f"order_id={order['id']}")
    state["awaiting"] = None
    state["last_order_id"] = order["id"]
    return _msg(lang,
                en=(f"Order placed! Order #{order['id']}, total ₹{order['total']}, "
                    f"status {order['status']}, ETA ~{order['eta_minutes']} min."),
                hinglish=(f"Order place ho gaya! Order #{order['id']}, total ₹{order['total']}, "
                          f"status {order['status']}, ETA ~{order['eta_minutes']} min.")), order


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
    # A contextless quantity edit ("make it two") can refer to the only cart
    # item; a named mismatch or any removal must never guess an item.
    if len(items) == 1 and slots.intent == "edit_quantity" and not (slots.dish_id or slots.dish_query):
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
    word = _shortcut_word(text)
    lang = _detect_language(text, state.get("lang") if isinstance(state.get("lang"), str) else None)
    state["lang"] = lang

    def denied_reply() -> str:
        return _msg(lang,
                    en="Okay, I have not placed the order. Your cart is unchanged — tell me if you need anything else.",
                    hinglish="Theek hai, order place nahi kiya. Cart waise hi rakha hai — kuch aur chahiye to batao.")

    # Deterministic short-circuit for yes/no while we are waiting on the user.
    if awaiting in ("confirm", "budget_ack", "alternative_approval") and word in _DENY_WORDS:
        state["awaiting"] = None
        state.pop("pending_slots", None)
        state.pop("proposed_dish_id", None)
        _trace(trace, "decide", "ok", "user_denied")
        return finish(denied_reply())

    if awaiting == "alternative_approval" and word in _CONFIRM_WORDS:
        pending = _slots_from_state(state.get("pending_slots"))
        dish_id = state.get("proposed_dish_id")
        if pending is None or not dish_id:
            # Tampered/incomplete state: do not guess a dish to add.
            _trace(trace, "decide", "error", "alternative_state_invalid")
            state["awaiting"] = None
            state.pop("pending_slots", None)
            state.pop("proposed_dish_id", None)
            return finish(_msg(lang,
                               en="I don't have a clear record of the safe alternative — tell me again what you'd like to eat.",
                               hinglish="Safe alternative ka record clear nahi hai — kya khana hai, dobara batao."))
        eff = _effective_from_state(user, state)
        qty = min(20, max(1, pending.quantity or 1))
        try:
            cart = commerce.add_to_cart(eff, dish_id, qty)
            _trace(trace, "add_to_cart", "ok", f"dish_id={dish_id}")
        except CommerceError as exc:
            _trace(trace, "add_to_cart", "error", exc.code)
            state["awaiting"] = None
            return finish(_msg(lang, en=f"Could not add the alternative ({exc.code}): {exc.message}",
                               hinglish=f"Alternative add nahi ho paya ({exc.code}): {exc.message}"))
        state.pop("proposed_dish_id", None)
        state.pop("pending_slots", None)
        prefix = _msg(lang, en="Safe alternative added. ", hinglish="Safe alternative add kar diya. ")
        reply = _preview_and_ask(eff, state, trace, prefix, cart, lang)
        return finish(reply)

    if awaiting in ("confirm", "budget_ack") and word in _CONFIRM_WORDS:
        eff = _effective_from_state(user, state)
        reply, order = _place_flow(eff, state, trace, acknowledge=(awaiting == "budget_ack"), lang=lang)
        return finish(reply)

    # Preference memory: "order my usual" repeats the last non-cancelled
    # order's combo — but only after re-validating every item against the
    # CURRENT profile/city/open state (a usual can go stale). No history ->
    # clarify, never invent.
    if _is_usual_request(text):
        eff = effective_user(user, None, None)
        hist = orders.last_order_items(eff)
        if not hist:
            q = _msg(lang,
                     en="You haven't placed an order with me yet, so I don't have a 'usual' for you yet. What would you like to order?",
                     hinglish="Tumne abhi tak koi order place nahi kiya, isliye tumhara 'usual' mere paas nahi hai. Kya order karna chahoge?")
            return finish(_clarify(state, Slots(intent="unclear"), trace, q)[0])
        rows = _dish_rows([i["dish_id"] for i in hist])
        fail_item, fail_code = None, None
        for item in hist:
            row = rows.get(item["dish_id"])
            if row is None:
                fail_item, fail_code = item, "DISH_NOT_FOUND"
            elif row.get("restaurant_city") != eff.get("city"):
                fail_item, fail_code = item, "CITY_MISMATCH"
            elif not row.get("restaurant_open"):
                fail_item, fail_code = item, "RESTAURANT_CLOSED"
            else:
                reason = commerce.exclusion_reason(row, eff)
                if reason:
                    fail_item, fail_code = item, reason
            if fail_item:
                break
        if fail_item:
            slots_u = Slots(intent="order", dish_query=fail_item.get("name"),
                            quantity=fail_item.get("quantity") or 1)
            alt = _safe_alternative(eff, slots_u)
            _trace(trace, "decide", "ok", f"refuse:{fail_code}")
            if lang == "en":
                why = {"ALLERGEN_CONFLICT": "it contains an ingredient from your allergen list",
                       "DIET_CONFLICT": "it doesn't fit your diet"}.get(
                           fail_code, "it isn't available right now")
                refuse = f"Sorry, your usual ({fail_item.get('name')}) can't be ordered right now — {why} ({fail_code}). "
            else:
                why = {"ALLERGEN_CONFLICT": "is me tumhare allergen wala ingredient hai",
                       "DIET_CONFLICT": "ye tumhari diet ke hisaab se theek nahi hai"}.get(
                           fail_code, "abhi available nahi hai")
                refuse = f"Sorry, tumhara usual ({fail_item.get('name')}) abhi order nahi ho sakta — {why} ({fail_code}). "
            if alt:
                _store_effective(state, eff)
                state["pending_slots"] = slots_u.model_dump()
                state["awaiting"] = "alternative_approval"
                state["proposed_dish_id"] = alt["id"]
                return finish(refuse + _msg(lang,
                    en=(f"Safe alternative: {alt['name']} ({alt.get('restaurant_name')}, ₹{alt['price']}). "
                        "Shall I add it? Say 'Yes'."),
                    hinglish=(f"Safe alternative: {alt['name']} ({alt.get('restaurant_name')}, ₹{alt['price']}). "
                              "Ye add kar dun? 'Yes' bolo.")))
            return finish(refuse + _msg(lang,
                en="I couldn't find a safe alternative for this right now.",
                hinglish="Iske liye koi safe alternative abhi nahi mila."))
        cart_now = _safe_cart(eff)
        first_restaurant = rows[hist[0]["dish_id"]].get("restaurant_id")
        if cart_now.get("items") and cart_now.get("restaurant_id") != first_restaurant:
            return finish(_msg(lang,
                en="Your cart already has items from another restaurant — clear it first, then I'll add your usual.",
                hinglish="Cart me pehle se dusre restaurant ki items hain — pehle use clear karo, phir tumhara usual add karunga."))
        try:
            cart = cart_now
            for item in hist:
                qty = min(20, max(1, item.get("quantity") or 1))
                cart = commerce.add_to_cart(eff, item["dish_id"], qty)
                _trace(trace, "add_to_cart", "ok", f"dish_id={item['dish_id']}")
        except CommerceError as exc:
            _trace(trace, "add_to_cart", "error", exc.code)
            return finish(_msg(lang,
                en=f"Could not add your usual ({exc.code}): {exc.message} "
                   "If something else is already in your cart, clear it and try again.",
                hinglish=f"Tumhara usual add nahi ho paya ({exc.code}): {exc.message} "
                         "Cart me pehle se kuch aur hai to use clear karke dobara try karo."))
        combo = ", ".join(f"{i['name']} x{i.get('quantity') or 1}" for i in hist)
        prefix = _msg(lang, en=f"Your usual added: {combo}. ", hinglish=f"Tumhara usual add kar diya: {combo}. ")
        return finish(_preview_and_ask(eff, state, trace, prefix, cart, lang))

    # Clear-the-whole-cart (deterministic, no extraction): "cart khali kar do"
    # empties every item and drops any pending confirmation/proposal.
    if _is_clear_cart_request(text):
        eff = effective_user(user, None, None)
        cart_now = _safe_cart(user)
        if not cart_now.get("items"):
            _trace(trace, "decide", "ok", "cart_clear_empty")
            state["awaiting"] = None
            return finish(_msg(lang,
                               en="Your cart is already empty.",
                               hinglish="Cart pehle se khaali hai."))
        try:
            cart = cart_now
            for _item in list(cart_now["items"]):
                cart = commerce.update_cart_item(eff, _item["dish_id"], 0)
                _trace(trace, "update_cart_item", "ok", f"dish_id={_item['dish_id']} qty=0")
        except CommerceError as exc:
            _trace(trace, "update_cart_item", "error", exc.code)
            state["awaiting"] = None
            return finish(_msg(lang,
                               en=f"Could not clear your cart ({exc.code}): {exc.message}",
                               hinglish=f"Cart khali nahi kar paya ({exc.code}): {exc.message}"))
        state["awaiting"] = None
        state.pop("pending_slots", None)
        state.pop("proposed_dish_id", None)
        state.pop("preview_signature", None)
        state.pop("browse_options", None)
        state.pop("browse_slots", None)
        state.pop("browse_shown", None)
        state.pop("browse_failed", None)
        state.pop("browse_city", None)
        return finish(_msg(lang,
                           en="Cart cleared — your cart is empty.",
                           hinglish="Cart khali kar diya — cart khaali hai."))

    # Browse-list follow-ups (deterministic, no extraction): "saare 10 dikhao"
    # re-shows the SAME stored list (6..end, original numbering), and picking
    # by number ("option 5 cart mein add kar do", "add 5") adds exactly the
    # shown item — never a fresh search, never an unrelated safe alternative.
    _stored_browse = state.get("browse_options")
    if (isinstance(_stored_browse, list)
            and state.get("browse_city") not in (None, user.get("city"))):
        # Stored list belongs to the previous city (profile changed without
        # the client resetting state): never pick/show it again.
        for _k in ("browse_options", "browse_slots", "browse_shown", "browse_failed", "browse_city"):
            state.pop(_k, None)
        _stored_browse = None
    # Number-pick and show-rest shortcuts must NEVER reach the LLM when no
    # list is active: "add 2" with no browse list was being read as quantity 2
    # of a random top hit, and "add 11"/"add 0" after a preview mutated cart
    # quantity instead of refusing an out-of-range option number.
    if (_is_show_rest_request(text) and not _is_browse_request(text)
            and not isinstance(_stored_browse, list)):
        _trace(trace, "decide", "ok", "browse_show_rest_no_list")
        return finish(_msg(lang,
                           en="No options list yet — tell me what you'd like to eat and I'll show you safe options.",
                           hinglish="Abhi koi options list nahi hai — kya khana hai batao, main safe options dikhata hoon."))
    _pick = _browse_pick_number(text)
    if _pick is not None and not isinstance(_stored_browse, list):
        _trace(trace, "decide", "ok", "browse_pick_no_list")
        return finish(_msg(lang,
                           en="No options were shown just now, so I can't pick by number — tell me the dish name and I'll check it.",
                           hinglish="Abhi koi options nahi dikhaye the, isliye number se nahi chun sakta — dish ka naam batao, main check karta hoon."))

    if isinstance(_stored_browse, list):
        _stored_browse = [e for e in _stored_browse
                          if isinstance(e, dict) and e.get("id") and e.get("name")]
        if (_is_show_rest_request(text) and not _is_browse_request(text)
                and _stored_browse):
            _shown = state.get("browse_shown")
            _from = _shown if isinstance(_shown, int) and 0 < _shown <= len(_stored_browse) else 5
            if _from >= len(_stored_browse):
                _trace(trace, "decide", "ok", "browse_show_rest_none_left")
                state.pop("browse_shown", None)
                return finish(_msg(lang,
                                   en="Those were all the safe options I found — nothing was added. Tell me which one you want and I'll add it.",
                                   hinglish="Yehi saare safe options the jo mujhe mile — kuch add nahi kiya. Batao kaunsi chahiye, main add kar dunga."))
            _rest = _stored_browse[_from:]
            state["browse_shown"] = len(_stored_browse)
            state["awaiting"] = None
            _trace(trace, "search_dishes", "ok", f"count={len(_stored_browse)}")
            _trace(trace, "decide", "ok", f"browse_show_rest count={len(_rest)}")
            return finish(_msg(lang,
                               en="Here are the remaining safe options (nothing added):\n"
                                  + _browse_lines(_rest, _from + 1)
                                  + f"\nShowing options {_from + 1} to {len(_stored_browse)} of {len(_stored_browse)} safe options. "
                                  + "Tell me which one you want and I'll add it.",
                               hinglish="Ye rahe baki safe options (kuch add nahi kiya):\n"
                                        + _browse_lines(_rest, _from + 1)
                                        + f"\n{len(_stored_browse)} safe options me se options {_from + 1} se {len(_stored_browse)} dikha raha hoon. "
                                        + "Batao kaunsi chahiye, main add kar dunga."))
        if _pick is not None:
            if not _stored_browse:
                _trace(trace, "decide", "ok", "browse_pick_no_list")
                return finish(_msg(lang,
                                   en="No options were shown just now, so I can't pick by number — tell me the dish name and I'll check it.",
                                   hinglish="Abhi koi options nahi dikhaye the, isliye number se nahi chun sakta — dish ka naam batao, main check karta hoon."))
            if not 1 <= _pick <= len(_stored_browse):
                _trace(trace, "decide", "ok", "browse_pick_out_of_range")
                return finish(_msg(lang,
                                   en=f"I only showed {len(_stored_browse)} options — option {_pick} isn't in that list. Tell me a number from 1 to {len(_stored_browse)} or the dish name.",
                                   hinglish=f"Maine sirf {len(_stored_browse)} options dikhaye hain — option {_pick} us list me nahi hai. 1 se {len(_stored_browse)} ke beech ka number ya dish ka naam batao."))
            _chosen = _stored_browse[_pick - 1]
            _browse_slots = _slots_from_state(state.get("browse_slots"))
            eff = effective_user(user,
                                 _browse_slots.diet if _browse_slots else None,
                                 _browse_slots.allergens if _browse_slots else [])
            try:
                cart = commerce.add_to_cart(eff, _chosen["id"], 1)
                _trace(trace, "add_to_cart", "ok", f"dish_id={_chosen['id']}")
            except CommerceError as exc:
                _trace(trace, "add_to_cart", "error", exc.code)
                return finish(_msg(lang,
                                   en=f"Could not add option {_pick} ({exc.code}): {exc.message} "
                                      "If something else is already in your cart, clear it and try again.",
                                   hinglish=f"Option {_pick} add nahi kar paya ({exc.code}): {exc.message} "
                                            "Cart me pehle se kuch aur hai to use clear karke dobara try karo."))
            prefix = _msg(lang, en=f"Added: {_chosen['name']} x1 (₹{_chosen.get('price', '?')}). ",
                          hinglish=f"Add kar diya: {_chosen['name']} x1 (₹{_chosen.get('price', '?')}). ")
            return finish(_preview_and_ask(eff, state, trace, prefix, cart, lang))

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
        # Answering a remove/edit clarification ("which item?" -> "dosa") must
        # keep THAT intent: the extractor labels a bare dish name "order",
        # which would ADD the named item instead of removing/editing it. An
        # explicit add/order verb means the user changed their mind — keep the
        # extracted intent then.
        if prev.intent in ("remove_item", "edit_quantity") and slots.intent in ("order", "unclear"):
            _words = set(_match_text(text).split())
            if not (_words & {"add", "order", "lao", "mangwao", "book"}):
                slots.intent = prev.intent
        if slots.intent == "unclear" and (slots.dish_query or slots.cuisine or slots.restaurant_name):
            slots.intent = "order"
        slots_dump = slots.model_dump()

    # Sweet-category requests ("meethe mein", "something sweet") search the
    # Desserts cuisine, not a dish-name token that matches nothing.
    _apply_sweet_cuisine(slots, text)

    # Browse-only override (deterministic): an explicit "show/list options"
    # request lists safe options and adds nothing, whatever the extractor
    # labelled it (order/deny/unclear).
    if _is_browse_request(text) and slots.intent in ("order", "browse", "confirm", "deny", "unclear"):
        slots.intent = "browse"
    # A filter-less browse ("...just show me all the options") inherits the
    # previous turn's search. A browse WITH its own filters never inherits
    # the previous dish/filters: inheriting a stale dish_query ("ice coffee")
    # into a fresh "spicy under 400" browse wrongly returned no options.
    if (slots.intent == "browse" and not _has_search_filters(slots)
            and not state.get("browse_failed") and not _is_suggest_request(text)):
        pending_browse = _slots_from_state(state.get("pending_slots"))
        if pending_browse is not None:
            for f in ("dish_query", "cuisine", "restaurant_name", "spice", "diet", "max_total", "max_eta_minutes", "quantity", "dish_id"):
                if getattr(slots, f) is None and getattr(pending_browse, f) is not None:
                    setattr(slots, f, getattr(pending_browse, f))
            slots.allergens = sorted(set(slots.allergens) | set(pending_browse.allergens))
    if slots.intent == "browse":
        slots_dump = slots.model_dump()

    # 2. Merge constraints with the trusted profile (only ever tightens).
    eff = effective_user(user, slots.diet, slots.allergens)

    # 3. Decide.
    if slots.intent == "browse":
        # List safe options only: search with the same guardrails, add nothing,
        # place nothing, and drop any pending confirmation (a stray later
        # "yes" must not place the pre-browse cart).
        min_spice_b, max_spice_b = commerce.spice_filter_for(slots.spice)
        browse_results = commerce.search_dishes(
            eff, query=slots.dish_query, cuisine=slots.cuisine,
            min_spice=min_spice_b, max_spice=max_spice_b,
            max_price=slots.max_total if (slots.max_total or 0) > 0 else None,
            max_eta_minutes=slots.max_eta_minutes,
        )
        if slots.dish_id:
            browse_results.sort(key=lambda r: r["id"] != slots.dish_id)
        if slots.restaurant_name:
            matched_b = [r for r in browse_results
                         if slots.restaurant_name.lower() in (r.get("restaurant_name") or "").lower()]
            if matched_b:
                browse_results = matched_b
        _trace(trace, "search_dishes", "ok", f"count={len(browse_results)}")
        _trace(trace, "decide", "ok", f"browse_options count={len(browse_results)}")
        state["awaiting"] = None
        state["pending_slots"] = slots_dump
        # Remember the shown list verbatim so "saare 10 dikhao" shows its
        # remainder and "option 5 add kar do" picks the item the user saw.
        state["browse_options"] = [
            {"id": r["id"], "name": r["name"], "restaurant_name": r["restaurant_name"],
             "price": r["price"], "eta_minutes": r["eta_minutes"]}
            for r in browse_results
        ]
        state["browse_slots"] = slots_dump
        state["browse_shown"] = min(5, len(browse_results))
        state["browse_failed"] = len(browse_results) == 0
        state["browse_city"] = eff.get("city") or user.get("city")
        if not browse_results:
            return finish(_msg(lang,
                               en="No safe options match that in your city — try different filters (dish, cuisine, spice, budget)? Nothing was added.",
                               hinglish="Un filters par tumhari city me koi safe option nahi mila — kuch aur try karo (dish, cuisine, spice, budget)? Kuch add nahi kiya."))
        shown = browse_results[:5]
        lines = _browse_lines(shown, 1)
        more = _msg(lang,
                    en=f"\nShowing top {len(shown)} of {len(browse_results)} safe options. ",
                    hinglish=f"\n{len(browse_results)} safe options me se top {len(shown)} dikha raha hoon. ")
        return finish(_msg(lang,
                           en="Here are safe options (nothing added):\n" + lines + more
                              + "Tell me which one you want and I'll add it.",
                           hinglish="Ye rahe safe options (kuch add nahi kiya):\n" + lines + more
                                    + "Batao kaunsi chahiye, main add kar dunga."))

    if slots.intent == "confirm":
        if state.get("awaiting") in ("confirm", "budget_ack"):
            eff = _effective_from_state(user, state)
            reply, order = _place_flow(eff, state, trace, awaiting == "budget_ack", lang=lang)
            return finish(reply)
        cart = _safe_cart(user)
        if not cart["items"]:
            return finish(_msg(lang,
                               en="Add something to your cart first before confirming — what would you like to eat?",
                               hinglish="Confirm karne ke liye pehle cart me kuch add karo — kya khana hai?"))
        return finish(_preview_and_ask(eff, state, trace, "", cart, lang))

    if slots.intent == "deny":
        state["awaiting"] = None
        _trace(trace, "decide", "ok", "user_denied")
        return finish(denied_reply())

    # An order with only filter slots (spice/budget/ETA/diet, e.g. "something
    # spicy under 300") is still actionable: search can rank by those alone.
    _actionable = any([
        slots.dish_query, slots.cuisine, slots.restaurant_name, slots.dish_id,
        slots.spice, slots.diet, slots.max_total, slots.max_eta_minutes,
        slots.quantity, slots.allergens,
    ])
    # Extractors often label filter-only requests ("something spicy under 300")
    # unclear even though the filters were captured correctly. Descriptive
    # filters (spice/cuisine/diet/ETA/allergens/dish) make those searchable, so
    # promote them to orders; quantity/budget alone still clarifies and merges
    # on the next turn via pending_slots.
    _promotable = any([
        slots.dish_query, slots.cuisine, slots.restaurant_name, slots.dish_id,
        slots.spice, slots.diet, slots.max_eta_minutes, slots.allergens,
    ])
    if slots.intent == "unclear" and _promotable:
        slots.intent = "order"
        slots_dump = slots.model_dump()
    if (slots.intent == "unclear" and not _promotable) or (
        slots.intent == "order" and not _actionable
    ):
        return finish(_clarify(state, slots, trace, _msg(lang,
                                en=("Tell me a bit more — what would you like to eat? Name a dish or cuisine, "
                                    "the quantity and your budget, and I'll find safe options."),
                                hinglish=("Thoda aur batao — kya khana hai? Dish ya cuisine ka naam, quantity, "
                                          "aur budget bata do, main safe options dhundhta hoon.")))[0])

    if slots.intent in ("edit_quantity", "remove_item"):
        cart = _safe_cart(user)
        if not cart["items"]:
            # No referent to edit ("make it two" with nothing ordered): ask one
            # clarifying question (ARCH decide table), place/change nothing.
            return finish(_clarify(state, slots, trace, _msg(lang,
                                    en="Your cart is empty — what would you like to order? Tell me a dish or cuisine name.",
                                    hinglish="Cart khaali hai — kya order karna hai? Dish ya cuisine ka naam batao."))[0])
        target = _resolve_cart_item(cart, slots)
        if target is None:
            named = bool(slots.dish_id or slots.dish_query)
            if slots.intent == "remove_item":
                q = _msg(lang,
                         en=("I couldn't find that item in your cart — which item should I remove? "
                             "Tell me its name." if named else
                             "Which item in your cart should I remove? Tell me its name."),
                         hinglish=("Wo item cart me nahi mila — kaunsi item hataun? Naam batao."
                                   if named else
                                   "Cart me kaunsi item hataun? Item ka naam batao."))
            else:
                q = _msg(lang,
                         en="Which item in your cart should I change? Tell me its name.",
                         hinglish="Cart me kaunsi item change karun? Item ka naam batao.")
            return finish(_clarify(state, slots, trace, q)[0])
        if slots.intent == "edit_quantity" and slots.quantity is None:
            return finish(_clarify(state, slots, trace, _msg(lang,
                                    en=f"What quantity of {target['name']} should I make it?",
                                    hinglish=f"{target['name']} ki quantity kitni kar dun?"))[0])
        qty = 0 if slots.intent == "remove_item" else min(20, max(0, slots.quantity or 1))
        try:
            cart = commerce.update_cart_item(eff, target["dish_id"], qty)
            _trace(trace, "update_cart_item", "ok", f"dish_id={target['dish_id']} qty={qty}")
        except CommerceError as exc:
            _trace(trace, "update_cart_item", "error", exc.code)
            return finish(_msg(lang, en=f"Could not update your cart ({exc.code}): {exc.message}",
                               hinglish=f"Cart update nahi ho paya ({exc.code}): {exc.message}"))
        if not cart["items"]:
            state["awaiting"] = None
            return finish(_msg(lang, en="Item removed, your cart is empty.",
                               hinglish="Item hata diya, cart khaali hai."))
        if slots.intent == "remove_item":
            verb = _msg(lang, en="Item removed.", hinglish="Item hata diya.")
        else:
            verb = _msg(lang, en=f"Quantity updated: {target['name']} x{qty}.",
                        hinglish=f"Quantity update ho gayi: {target['name']} x{qty}.")
        return finish(_preview_and_ask(eff, state, trace, verb + " ", cart, lang))

    if slots.intent in ("track", "cancel_order"):
        oid = slots.order_id or state.get("last_order_id")
        try:
            oid_int = int(oid) if oid is not None else None
        except (TypeError, ValueError):
            return finish(_msg(lang,
                               en="I couldn't understand that order id — tell me the correct order id and I'll track/cancel exactly that one.",
                               hinglish="Order id samajh nahi aaya — sahi order id batao, main wahi track/cancel kar dunga."))
        if oid_int is None:
            return finish(_msg(lang,
                               en="Which order? Tell me the order id and I'll track/cancel exactly that one.",
                               hinglish="Kaunsa order? Order id batao, main wahi track/cancel kar dunga."))
        oid = oid_int
        try:
            if slots.intent == "track":
                tracked = orders.track_order(user, int(oid))
                _trace(trace, "track_order", "ok", f"order_id={oid} status={tracked['status']}")
                return finish(_msg(lang,
                    en=f"Order #{tracked['id']}: status {tracked['status']}, total ₹{tracked['total']}, ETA ~{tracked['eta_minutes']} min.",
                    hinglish=f"Order #{tracked['id']} ka status {tracked['status']} hai, total ₹{tracked['total']}, ETA ~{tracked['eta_minutes']} min."))
            cancelled = orders.cancel_order(user, int(oid))
            _trace(trace, "cancel_order", "ok", f"order_id={oid}")
            return finish(_msg(lang, en=f"Order #{cancelled['id']} cancelled.",
                               hinglish=f"Order #{cancelled['id']} cancel ho gaya."))
        except CommerceError as exc:
            _trace(trace, slots.intent, "error", exc.code)
            return finish(_msg(lang, en=f"That didn't work ({exc.code}): {exc.message}",
                               hinglish=f"Ye nahi ho paya ({exc.code}): {exc.message}"))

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
            return finish(_msg(lang,
                               en="That dish is not available in your city, or it isn't safe for your profile — tell me something else.",
                               hinglish="Wo dish tumhari city me available nahi hai, ya tumhare profile ke hisaab se safe nahi hai — kuch aur batao."))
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
                return finish(_msg(lang,
                    en=(f"No safe dish for this request at '{slots.restaurant_name}'. "
                        f"Safe alternative: {alt['name']} ({alt.get('restaurant_name')}, ₹{alt['price']}). "
                        "Shall I add it? Say 'Yes'."),
                    hinglish=(f"'{slots.restaurant_name}' me is request ke liye koi safe dish nahi mili. "
                              f"Safe alternative: {alt['name']} ({alt.get('restaurant_name')}, ₹{alt['price']}). "
                              "Ye add kar dun? 'Yes' bolo.")))
            state["awaiting"] = None
            return finish(_msg(lang,
                               en=f"No safe dish for this request at '{slots.restaurant_name}' — try something else?",
                               hinglish=f"'{slots.restaurant_name}' me is request ke liye koi safe dish nahi mili — kuch aur try karo?"))

    chosen = next((r for r in results if not slots.max_total or r["price"] * qty <= slots.max_total), None)
    if results and chosen is None:
        _trace(trace, "decide", "ok", "over_text_budget_cap")
        return finish(_msg(lang,
            en=(f"Safe options are available, but none fits your ₹{slots.max_total} budget cap "
                f"with quantity {qty}. Increase the budget or reduce the quantity and I'll look again."),
            hinglish=(f"Safe options mile, lekin koi bhi tumhare ₹{slots.max_total} budget cap ke andar "
                      f"quantity {qty} ke saath nahi aa raha. Budget badhao ya quantity kam karo to main phir dhundhta hoon.")))

    if chosen is None:
        unsafe = _find_unsafe_matches(eff, slots)
        alt = _safe_alternative(eff, slots)
        _store_effective(state, eff)
        state["pending_slots"] = slots_dump
        if unsafe:
            dish, reason = unsafe[0]
            if lang == "en":
                why = ("it contains an ingredient from your allergen list" if reason == "ALLERGEN_CONFLICT"
                       else "it doesn't fit your diet")
                refuse = f"Sorry, I can't order {dish['name']} — {why} ({reason}). "
            else:
                why = ("is me tumhare allergen wala ingredient hai" if reason == "ALLERGEN_CONFLICT"
                       else "ye tumhari diet ke hisaab se theek nahi hai")
                refuse = f"Sorry, {dish['name']} order nahi kar sakta — {why} ({reason}). "
            _trace(trace, "decide", "ok", f"refuse:{reason}")
            if alt:
                state["awaiting"] = "alternative_approval"
                state["proposed_dish_id"] = alt["id"]
                return finish(refuse + _msg(lang,
                    en=(f"Safe alternative: {alt['name']} ({alt.get('restaurant_name')}, ₹{alt['price']}). "
                        "Shall I add it? Say 'Yes'."),
                    hinglish=(f"Safe alternative: {alt['name']} ({alt.get('restaurant_name')}, ₹{alt['price']}). "
                              "Ye add kar dun? 'Yes' bolo.")))
            state["awaiting"] = None
            return finish(refuse + _msg(lang,
                en="I couldn't find a safe alternative for this right now.",
                hinglish="Iske liye koi safe alternative abhi nahi mila."))
        _trace(trace, "decide", "ok", "no_safe_dish")
        if alt:
            state["awaiting"] = "alternative_approval"
            state["proposed_dish_id"] = alt["id"]
            return finish(_msg(lang,
                en=(f"No safe dish for this request in {eff['city']}. "
                    f"Safe option: {alt['name']} ({alt.get('restaurant_name')}, ₹{alt['price']}). "
                    "Shall I add it? Say 'Yes'."),
                hinglish=(f"Is request ke liye {eff['city']} me koi safe dish nahi mili. "
                          f"Safe option: {alt['name']} ({alt.get('restaurant_name')}, ₹{alt['price']}). "
                          "Ye add kar dun? 'Yes' bolo.")))
        state["awaiting"] = None
        return finish(_msg(lang,
                           en=f"No safe dish for this request in {eff['city']} — try something else?",
                           hinglish=f"Is request ke liye {eff['city']} me koi safe dish nahi mili — kuch aur try karo?"))

    try:
        cart = commerce.add_to_cart(eff, chosen["id"], qty)
        _trace(trace, "add_to_cart", "ok", f"dish_id={chosen['id']}")
    except CommerceError as exc:
        _trace(trace, "add_to_cart", "error", exc.code)
        state["awaiting"] = None
        return finish(_msg(lang,
            en=(f"Could not add it ({exc.code}): {exc.message} "
                "If something else is already in your cart, clear it and try again."),
            hinglish=(f"Add nahi kar paya ({exc.code}): {exc.message} "
                      "Cart me pehle se kuch aur hai to use clear karke dobara try karo.")))
    # Remember these filters so a follow-up "just show me all the options"
    # (which extracts no filters of its own) can still list matching options.
    state["pending_slots"] = slots.model_dump()
    prefix = _msg(lang, en=f"Added: {chosen['name']} x{qty} (₹{chosen['price']}). ",
                  hinglish=f"Add kar diya: {chosen['name']} x{qty} (₹{chosen['price']}). ")
    return finish(_preview_and_ask(eff, state, trace, prefix, cart, lang))
