"use strict";

const $ = (id) => document.getElementById(id);
const messagesEl = $("messages");
const traceListEl = $("trace-list");
const cartBodyEl = $("cart-body");

let agentState = {};
let currentCity = null;
let currentTrace = [];
let abortController = null;
let trackingSource = null;
let authMode = "signup";

// ---------- API helpers ----------

async function apiJson(path, options = {}) {
  const res = await fetch(path, { headers: { "Content-Type": "application/json" }, ...options });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    const detail = body.detail || {};
    throw new Error(detail.message ? `${detail.code}: ${detail.message}` : `HTTP ${res.status}`);
  }
  return body;
}

function parseList(text) {
  return text.split(",").map((s) => s.trim().toLowerCase()).filter(Boolean);
}

function intOrNull(text) {
  const n = Number.parseInt(text, 10);
  return Number.isInteger(n) && n > 0 ? n : null;
}

// ---------- Chat rendering ----------

function appendMessage(role, text) {
  const li = document.createElement("li");
  li.className = role;
  li.textContent = text;
  messagesEl.appendChild(li);
  return li;
}

function traceItem(entry) {
  const li = document.createElement("li");
  li.textContent = `${entry.tool} — ${entry.status}: ${entry.summary}`;
  return li;
}

function renderTrace(entries) {
  traceListEl.replaceChildren(...entries.map(traceItem));
  if (entries.length === 0) {
    traceListEl.replaceChildren(Object.assign(document.createElement("li"), {
      textContent: "No tool calls yet.",
    }));
  }
}

function updateQuickActions() {
  const waiting = ["confirm", "budget_ack", "alternative_approval"].includes(agentState.awaiting);
  $("quick-actions").hidden = !waiting;
}

// ---------- Cart panel (always server truth) ----------

function renderCart(cart) {
  cartBodyEl.replaceChildren();
  if (!cart.items || cart.items.length === 0) {
    const p = document.createElement("p");
    p.textContent = "Cart khaali hai — chat se kuch order karo.";
    cartBodyEl.appendChild(p);
    return;
  }
  const ul = document.createElement("ul");
  for (const item of cart.items) {
    const li = document.createElement("li");
    li.textContent = `${item.name} ×${item.quantity} — ₹${item.unit_price * item.quantity}`;
    ul.appendChild(li);
  }
  cartBodyEl.appendChild(ul);
  const total = document.createElement("p");
  total.className = "cart-total";
  total.textContent = `Total ₹${cart.total} · ETA ~${cart.eta_minutes} min · ${cart.restaurant_id}`;
  cartBodyEl.appendChild(total);
}

async function refreshCart() {
  try {
    renderCart(await apiJson("/api/cart"));
  } catch (err) {
    appendMessage("system", `Cart load nahi hua (${err.message})`);
  }
}

// ---------- Order tracking (SSE) ----------

const STAGES = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"];

function renderTracking(tracked) {
  $("tracking-empty").hidden = true;
  const list = $("tracking-list");
  list.hidden = false;
  list.replaceChildren();
  const stages = tracked.status === "CANCELLED" ? ["PLACED", "CANCELLED"] : STAGES;
  const currentIdx = stages.indexOf(tracked.status);
  for (const [i, stage] of stages.entries()) {
    const li = document.createElement("li");
    li.textContent = stage;
    if (tracked.status === "CANCELLED" && stage === "CANCELLED") {
      li.className = "cancelled-current";
    } else if (i < currentIdx) {
      li.className = "done";
    } else if (i === currentIdx) {
      li.className = "current";
    }
    list.appendChild(li);
  }
  const note = document.createElement("li");
  note.textContent = `Order #${tracked.id} · ₹${tracked.total} · ETA ~${tracked.eta_minutes} min`;
  list.appendChild(note);
}

function startTracking(orderId) {
  if (trackingSource) trackingSource.close();
  trackingSource = new EventSource(`/api/orders/${orderId}/stream`);
  trackingSource.addEventListener("order_status", (ev) => {
    const tracked = JSON.parse(ev.data);
    renderTracking(tracked);
    if (tracked.status === "DELIVERED" || tracked.status === "CANCELLED") {
      trackingSource.close();
      trackingSource = null;
    }
  });
  trackingSource.addEventListener("error", (ev) => {
    if (ev.data) {
      const err = JSON.parse(ev.data);
      appendMessage("system", `Tracking error (${err.code}: ${err.message})`);
    }
    if (trackingSource && trackingSource.readyState === EventSource.CLOSED) {
      trackingSource = null;
    }
  });
}

// ---------- Chat turn over the SSE stream ----------

function handleStreamEvent(event, data, bubble) {
  if (event === "token") {
    bubble.textContent += (bubble.textContent ? " " : "") + data.text;
  } else if (event === "tool_result") {
    currentTrace.push(data);
    renderTrace(currentTrace);
  } else if (event === "cart_updated") {
    refreshCart(); // always re-fetch server truth for the panel
  } else if (event === "error") {
    appendMessage("system", `${data.code}: ${data.message}`);
  } else if (event === "done") {
    agentState = data.state || {};
    updateQuickActions();
    refreshCart();
    if (data.order) startTracking(data.order.id);
  }
}

async function readSseStream(response, bubble) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let cut;
    while ((cut = buffer.indexOf("\n\n")) >= 0) {
      const block = buffer.slice(0, cut);
      buffer = buffer.slice(cut + 2);
      const lines = block.split("\n");
      const event = (lines[0] || "").replace("event:", "").trim();
      const dataLine = lines.find((l) => l.startsWith("data:")) || "";
      if (event) handleStreamEvent(event, JSON.parse(dataLine.replace("data:", "").trim()), bubble);
    }
  }
}

async function sendChat(text) {
  appendMessage("user", text);
  const bubble = appendMessage("agent", "");
  currentTrace = [];
  renderTrace(currentTrace);
  abortController = new AbortController();
  $("send-button").disabled = true;
  $("abort-button").disabled = false;
  try {
    const res = await fetch("/api/agent/chat/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, state: agentState }),
      signal: abortController.signal,
    });
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      const detail = body.detail || {};
      throw new Error(detail.message ? `${detail.code}: ${detail.message}` : `HTTP ${res.status}`);
    }
    await readSseStream(res, bubble);
    if (!bubble.textContent) bubble.textContent = "(koi jawab nahi aaya)";
  } catch (err) {
    if (err.name === "AbortError") {
      bubble.textContent += (bubble.textContent ? " " : "") + "(aborted)";
    } else {
      appendMessage("system", `${err.message} — dobara try karo.`);
    }
  } finally {
    abortController = null;
    $("send-button").disabled = false;
    $("abort-button").disabled = true;
    $("chat-input").focus();
  }
}

// ---------- Auth + profile ----------

function resetSessionView() {
  // A new signup/login is a different session: drop the previous user's
  // chat, trace and tracking from view (server-side data is untouched).
  messagesEl.replaceChildren();
  currentTrace = [];
  renderTrace([]);
  if (trackingSource) { trackingSource.close(); trackingSource = null; }
  $("tracking-list").replaceChildren();
  $("tracking-list").hidden = true;
  $("tracking-empty").hidden = false;
}

function profileLabel(user) {
  const name = (user.name || "").trim();
  return name || user.email;
}

function closeProfileMenu(returnFocus = false) {
  const menu = $("profile-menu");
  if (menu.hidden) return;
  menu.hidden = true;
  $("profile-toggle").setAttribute("aria-expanded", "false");
  if (returnFocus) $("profile-toggle").focus();
}

function showAppView() {
  $("auth-panel").hidden = true;
  $("app-shell").hidden = false;
  $("topbar-actions").hidden = false;
}

function showAuthView(statusText) {
  closeProfileMenu();
  $("app-shell").hidden = true;
  $("topbar-actions").hidden = true;
  $("auth-panel").hidden = false;
  if (statusText != null) $("auth-status").textContent = statusText;
}

function fillProfile(user) {
  currentCity = user.city || null;
  $("profile-toggle").textContent = `👤 ${profileLabel(user)} ▾`;
  $("profile-summary").textContent = `${user.email} · ${user.diet} · ${user.city || "no city"}`;
  $("profile-name").value = user.name || "";
  $("profile-diet").value = user.diet;
  $("profile-allergens").value = (user.allergens || []).join(", ");
  if (user.city) $("profile-city").value = user.city;
  $("profile-address").value = user.address || "";
  $("profile-budget").value = user.budget ?? "";
}

async function onAuthSubmit(ev) {
  ev.preventDefault();
  const email = $("email").value.trim();
  const password = $("password").value;
  try {
    let user;
    if (authMode === "signup") {
      const budget = intOrNull($("budget").value);
      user = (await apiJson("/api/auth/signup", {
        method: "POST",
        body: JSON.stringify({
          email, password,
          name: $("name").value.trim() || null,
          diet: $("diet").value,
          allergens: parseList($("allergens").value),
          city: $("city").value,
          budget,
        }),
      })).user;
    } else {
      user = (await apiJson("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({ email, password }),
      })).user;
    }
    fillProfile(user);
    resetSessionView();
    agentState = {};
    updateQuickActions();
    showAppView();
    await refreshCart();
  } catch (err) {
    $("auth-status").textContent = err.message;
  }
}

async function onProfileSubmit(ev) {
  ev.preventDefault();
  const payload = {
    diet: $("profile-diet").value,
    allergens: parseList($("profile-allergens").value),
    city: $("profile-city").value,
  };
  const name = $("profile-name").value.trim();
  if (name) payload.name = name;
  const address = $("profile-address").value.trim();
  if (address) payload.address = address;
  const budget = intOrNull($("profile-budget").value);
  if (budget !== null) payload.budget = budget;
  try {
    const cityChanged = Boolean(payload.city) && payload.city !== currentCity;
    const user = await apiJson("/api/profile", { method: "PATCH", body: JSON.stringify(payload) });
    if (cityChanged) {
      // Server cleared the old-city cart; drop client-held browse/pending
      // state too so Bengaluru lists can never be picked/shown again.
      agentState = {};
      updateQuickActions();
      $("profile-status").textContent = "Profile save ho gaya. City badal gayi — cart khaali kar diya gaya hai.";
      fillProfile(user);
      await refreshCart();
    } else {
      $("profile-status").textContent = "Profile save ho gaya.";
      fillProfile(user);
    }
  } catch (err) {
    $("profile-status").textContent = err.message;
  }
}

async function onLogout() {
  closeProfileMenu();
  try {
    await apiJson("/api/auth/logout", { method: "POST" });
  } catch {
    // Clear the local view either way; the cookie is httpOnly so only the
    // server can clear it, and a reload re-checks the session via /api/profile.
  }
  if (abortController) abortController.abort();
  agentState = {};
  updateQuickActions();
  resetSessionView();
  renderCart({ items: [] });
  $("chat-input").value = "";
  $("auth-form").reset();
  showAuthView("Logged out. Login or sign up to start a session.");
  $("email").focus();
}

// ---------- Wiring ----------

$("auth-mode").addEventListener("click", () => {
  authMode = authMode === "signup" ? "login" : "signup";
  $("signup-fields").hidden = authMode === "login";
  $("auth-submit").textContent = authMode === "signup" ? "Sign up" : "Log in";
  $("auth-mode").textContent = authMode === "signup"
    ? "I already have an account" : "Create an account instead";
});
$("auth-form").addEventListener("submit", onAuthSubmit);
$("profile-form").addEventListener("submit", onProfileSubmit);
$("profile-toggle").addEventListener("click", (ev) => {
  ev.stopPropagation();
  const menu = $("profile-menu");
  menu.hidden = !menu.hidden;
  $("profile-toggle").setAttribute("aria-expanded", String(!menu.hidden));
});
document.addEventListener("click", (ev) => {
  if (!$("profile-menu").hidden && !ev.target.closest(".profile-wrap")) closeProfileMenu();
});
document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape") closeProfileMenu(true);
});
$("logout-button").addEventListener("click", onLogout);
$("refresh-cart").addEventListener("click", refreshCart);
$("abort-button").addEventListener("click", () => abortController && abortController.abort());
$("quick-yes").addEventListener("click", () => sendChat("yes"));
$("quick-no").addEventListener("click", () => sendChat("no"));
$("chat-form").addEventListener("submit", (ev) => {
  ev.preventDefault();
  const input = $("chat-input");
  const text = input.value.trim();
  if (!text) return;
  input.value = "";
  sendChat(text);
});

(async function init() {
  try {
    const user = await apiJson("/api/profile");
    fillProfile(user);
    showAppView();
    await refreshCart();
  } catch {
    showAuthView("Login or sign up to start a session.");
  }
})();
