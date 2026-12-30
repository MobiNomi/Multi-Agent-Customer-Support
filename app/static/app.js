/* Customer support chat for one business: / is the default business, /b/<slug> any other. */
(() => {
  "use strict";

  const API = window.ACME_API_BASE || "";   // same origin by default
  const DESKS = {
    billing_agent:    { name: "Orders & billing", key: "billing" },
    technical_agent:  { name: "Technical",    key: "technical" },
    general_agent:    { name: "General",      key: "general" },
    human_escalation: { name: "Support team", key: "human" },
    guardrail:        { name: "Safety",       key: "guard" },
  };
  // Thumbs icons (outline, 24px grid), drawn with the text colour.
  const ICON = {
    up: '<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="M7 11v10H4a1 1 0 0 1-1-1v-8a1 1 0 0 1 1-1h3Zm0 0 4-8a3 3 0 0 1 3 3v4h5.3a2 2 0 0 1 2 2.3l-1.2 7.4A2 2 0 0 1 18.1 21H7"/></svg>',
    down: '<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="M17 13V3h3a1 1 0 0 1 1 1v8a1 1 0 0 1-1 1h-3Zm0 0-4 8a3 3 0 0 1-3-3v-4H4.7a2 2 0 0 1-2-2.3l1.2-7.4A2 2 0 0 1 5.9 3H17"/></svg>',
  };
  const MASKED_WORDS = {
    card_masked: "card number", cnic_masked: "CNIC number", password_masked: "password",
    cvv_masked: "card security code", iban_masked: "bank account number",
  };
  const INTENTS = {
    billing: "an orders or billing question",
    technical: "a technical problem",
    general: "a general question",
    escalate: "a request for a person",
    off_topic: "an off-topic request",
    unsafe: "a request it can't help with",
  };

  const $ = (id) => document.getElementById(id);
  const els = {
    log: $("log"), form: $("composer"), input: $("input"), send: $("send"),
    chatView: $("chat-view"), chatActions: $("chat-actions"), accountName: $("account-name"), signOut: $("sign-out"),
    loginView: $("login-view"), loginForm: $("login-form"), email: $("email"), password: $("password"),
    emailError: $("email-error"), passwordError: $("password-error"), loginError: $("login-error"),
    loginNotice: $("login-notice"), loginSubmit: $("login-submit"),
    demoAccounts: $("demo-accounts"), demoList: $("demo-list"), demoPassword: $("demo-password"),
    demoStaff: $("demo-staff"),
    signinPanel: $("signin-panel"), signupPanel: $("signup-panel"), toSignupLine: $("to-signup-line"),
    toSignup: $("to-signup"), toSignin: $("to-signin"), signupForm: $("signup-form"),
    suName: $("su-name"), suEmail: $("su-email"), suPassword: $("su-password"), suConfirm: $("su-confirm"),
    suNameError: $("su-name-error"), suEmailError: $("su-email-error"),
    suPasswordError: $("su-password-error"), suConfirmError: $("su-confirm-error"),
    signupError: $("signup-error"), signupSubmit: $("signup-submit"),
    newChat: $("new-chat"), toggle: $("toggle-panel"), closePanel: $("close-panel"),
    panelBody: $("panel-body"),
    loginTitle: $("login-title"), loginLead: $("login-lead"), guestStart: $("guest-start"), guestButton: $("guest-button"),
    guestError: $("guest-error"), orLine: $("or-line"), signinTabs: $("signin-tabs"), tabCode: $("tab-code"),
    tabPassword: $("tab-password"), codePanel: $("code-panel"), passwordPanel: $("password-panel"),
    signedInLabel: $("signed-in-label"), accountLink: $("account-link"), guestBar: $("guest-bar"),
    guestVerify: $("guest-verify"),
  };
  const state = {
    account: null, customerId: null, sessionId: null, busy: false, demoLoaded: false, optionsLoaded: false,
    lastUpdateId: 0, seenUpdates: new Set(), cards: new Map(), pollTimer: null, polling: false,
    business: null,   // { slug, name, bot_name, greeting, currency, chat_path, guest_chat, code_sign_in }
    demo: false,      // demo mode (the demo accounts loaded): codes can be read at /dev/outbox
  };
  const isGuest = () => Boolean(state.account && state.account.role === "guest");
  const pathMatch = window.location.pathname.match(/^\/b\/([a-z0-9-]+)\/?$/);
  const BUSINESS_SLUG = pathMatch ? pathMatch[1] : null;   // null = the default business
  const POLL_MS = 8000;   // how often an open chat checks for support-team messages
  const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
  const narrow = window.matchMedia("(max-width: 900px)");

  // localStorage can be blocked (private mode, sandboxed frames): never let it break the chat.
  const store = {
    get(k) { try { return localStorage.getItem(k); } catch { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch { /* ignore */ } },
    del(k) { try { localStorage.removeItem(k); } catch { /* ignore */ } },
  };
  const sessionKey = (customerId) => `acme:session:${customerId}`;
  const detailsKey = (sessionId) => `acme:details:${sessionId}`;
  const replyData = new WeakMap();   // article element -> API response, for the details panel

  function loadDetails(sessionId) {
    try { return JSON.parse(store.get(detailsKey(sessionId)) || "[]"); } catch { return []; }
  }
  function saveDetails(sessionId, data) {
    const list = loadDetails(sessionId);
    list.push(data);
    store.set(detailsKey(sessionId), JSON.stringify(list.slice(-50)));
  }

  // ---------- helpers ----------

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }

  function scrollDown() { els.log.scrollTop = els.log.scrollHeight; }

  function currentCustomer() { return state.account; }

  function prettySource(source) { return source.split(" > ").join(" › "); }

  // ---------- safe markdown ----------
  // Model output is untrusted: everything is HTML-escaped first, then a few patterns are formatted.

  function escapeHtml(s) {
    return s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  function inline(text) {
    return text
      .replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      // [Refund policy &gt; Annual plans]  ->  citation chip showing the section name
      .replace(/\[([^\[\]\n]+? &gt; [^\[\]\n]+?)\]/g, (_, src) => {
        const parts = src.split(" &gt; ");
        return `<span class="cite" title="${parts.join(" › ")}">${parts[parts.length - 1]}</span>`;
      });
  }

  function renderMarkdown(raw) {
    const lines = escapeHtml(String(raw).trim()).split("\n");
    const out = [];
    let para = [], list = null, table = [];

    const flushPara = () => { if (para.length) { out.push(`<p>${inline(para.join("<br>"))}</p>`); para = []; } };
    const flushList = () => {
      if (list) { out.push(`<${list.type}>${list.items.map((i) => `<li>${inline(i)}</li>`).join("")}</${list.type}>`); list = null; }
    };
    const flushTable = () => {
      if (!table.length) return;
      const rows = table
        .filter((r) => !(/^[|\s:-]+$/.test(r) && r.includes("-")))
        .map((r) => r.replace(/^\||\|$/g, "").split("|").map((c) => inline(c.trim())));
      const [head, ...body] = rows;
      out.push(`<div class="table-wrap"><table><thead><tr>${head.map((c) => `<th>${c}</th>`).join("")}</tr></thead>` +
               `<tbody>${body.map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`);
      table = [];
    };

    for (const line of lines) {
      const t = line.trim();
      let m;
      if (t.startsWith("|")) { flushPara(); flushList(); table.push(t); continue; }
      flushTable();
      if (!t) { flushPara(); flushList(); continue; }
      if ((m = t.match(/^[-*•]\s+(.*)$/))) {
        flushPara();
        if (!list || list.type !== "ul") { flushList(); list = { type: "ul", items: [] }; }
        list.items.push(m[1]); continue;
      }
      if ((m = t.match(/^\d+[.)]\s+(.*)$/))) {
        flushPara();
        if (!list || list.type !== "ol") { flushList(); list = { type: "ol", items: [] }; }
        list.items.push(m[1]); continue;
      }
      if ((m = t.match(/^#{1,6}\s+(.*)$/))) { flushPara(); flushList(); out.push(`<p class="md-heading">${inline(m[1])}</p>`); continue; }
      flushList();
      para.push(t);
    }
    flushPara(); flushList(); flushTable();
    return out.join("");
  }

  // ---------- messages ----------

  function addCustomerMessage(text) {
    const article = el("article", "msg msg-customer");
    article.append(el("div", "bubble", text));
    els.log.append(article);
    scrollDown();
  }

  function ticketIcon() {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 16 16");
    svg.setAttribute("aria-hidden", "true");
    svg.innerHTML = '<path d="M2 5.5V4a1 1 0 011-1h10a1 1 0 011 1v1.5a1.5 1.5 0 000 3V12a1 1 0 01-1 1H3a1 1 0 01-1-1V8.5a1.5 1.5 0 000-3z" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M10 3.5v9" stroke="currentColor" stroke-width="1.3" stroke-dasharray="1.5 1.5"/>';
    return svg;
  }

  function buildMeta(data) {
    const meta = el("div", "msg-meta");
    if (data.ticket_id) {
      const t = el("span", "meta-ticket");
      t.append(ticketIcon(), document.createTextNode(`Ticket ${data.ticket_id} opened`));
      meta.append(t);
    }
    if (data.needs_human) {
      meta.append(el("div", "handoff-note", "Human agents reply Monday to Friday, 9:00 to 18:00 PKT."));
    }
    return meta.childElementCount ? meta : null;
  }

  function addBotMessage(data, { isNew = true } = {}) {
    const desk = DESKS[data.assigned_agent];
    const article = el("article", `msg msg-bot ${desk ? `desk-${desk.key}` : "desk-none"}${isNew ? " is-new" : ""}`);
    if (desk) {
      article.append(el("div", "desk-tab", desk.name));
      article.setAttribute("aria-label", `Reply from the ${desk.name} desk`);
    }
    const bubble = el("div", "bubble");
    const body = el("div", "msg-text");
    body.innerHTML = renderMarkdown(data.response || "");
    bubble.append(body);
    const meta = buildMeta(data);
    if (meta) bubble.append(meta);
    article.append(bubble);
    for (const action of data.actions || []) article.append(actionCard(action));
    if (data.turn_id) article.append(ratingRow(data));
    if (data.needs_verification && isGuest() && isNew) {
      els.log.querySelectorAll(".verify-card").forEach((c) => c.remove());   // only the latest one
      article.append(verifyCard(data._question));
    }
    if (data.assigned_agent) {   // replies with routing details can be opened in the panel
      replyData.set(article, data);
      article.classList.add("has-details");
      bubble.tabIndex = 0;
      bubble.setAttribute("aria-label", "Show how this reply was made");
      const open = () => { selectReply(article); setPanel(true); };
      bubble.addEventListener("click", (e) => { if (!window.getSelection().toString()) open(); });
      bubble.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); open(); } });
    }
    els.log.append(article);
    scrollDown();
    return article;
  }

  // "Helpful?" with thumbs up and down. A thumbs down asks what went wrong (optional); it goes to the
  // business's team, on their dashboard. Pressing the same thumb again takes the rating back.
  function ratingRow(data) {
    const row = el("div", "rate");
    const label = el("span", "rate-label", "Helpful?");
    const status = el("span", "rate-status");
    status.setAttribute("role", "status");
    const slot = el("div", "rate-why-slot");
    let current = data.rating ?? null;
    const thumb = (kind, name) => {
      const b = el("button", "rate-btn");
      b.type = "button";
      b.innerHTML = ICON[kind];
      b.setAttribute("aria-label", name);
      b.title = name;
      return b;
    };
    const up = thumb("up", "Helpful");
    const down = thumb("down", "Not helpful");
    const paint = () => {
      up.setAttribute("aria-pressed", String(current === 1));
      down.setAttribute("aria-pressed", String(current === -1));
    };
    async function send(rating, comment) {
      up.disabled = down.disabled = true;
      try {
        const res = await fetch(`${API}/api/v1/feedback`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ turn_id: data.turn_id, rating, comment: comment || null }),
        });
        if (res.status === 401) { showLogin("Your session has ended. Sign in again to continue."); return false; }
        if (!res.ok) { status.textContent = "Couldn't save that. Try again."; return false; }
        return true;
      } catch {
        status.textContent = "Couldn't reach the server. Try again.";
        return false;
      } finally {
        up.disabled = down.disabled = false;
      }
    }
    function whyForm() {
      const form = el("form", "rate-why");
      const input = el("input");
      input.type = "text";
      input.maxLength = 500;
      input.placeholder = "What went wrong? (optional)";
      input.setAttribute("aria-label", "What went wrong? (optional)");
      const go = el("button", "rate-send", "Send");
      go.type = "submit";
      const skip = el("button", "rate-skip", "Skip");
      skip.type = "button";
      skip.addEventListener("click", () => { slot.replaceChildren(); status.textContent = "Thanks for telling us."; down.focus(); });
      const team = (state.business && state.business.name) || "support";
      form.append(input, go, skip, el("p", "rate-hint", `Goes to the ${team} team, to improve the answers.`));
      form.addEventListener("submit", async (e) => {
        e.preventDefault();
        if (!input.value.trim()) { skip.click(); return; }
        if (await send(-1, input.value.trim())) {
          slot.replaceChildren();
          status.textContent = "Thanks, that helps the team fix it.";
          down.focus();
        }
      });
      return form;
    }
    up.addEventListener("click", async () => {
      const next = current === 1 ? 0 : 1;
      if (!(await send(next))) return;
      current = next || null;
      paint();
      slot.replaceChildren();
      status.textContent = current ? "Thanks!" : "";
    });
    down.addEventListener("click", async () => {
      const next = current === -1 ? 0 : -1;
      if (!(await send(next))) return;
      current = next || null;
      paint();
      status.textContent = "";
      slot.replaceChildren(...(current === -1 ? [whyForm()] : []));
      slot.querySelector("input")?.focus();
    });
    paint();
    row.append(label, up, down, status);
    const wrap = el("div", "rate-wrap");
    wrap.append(row, slot);
    return wrap;
  }

  // ---------- sign-in without a password ----------

  // Order number + email, then the 6-digit code from the email. Used on the sign-in page and, for guests,
  // inside the chat. `onSignedIn(account)` runs when the code is right.
  function codeForm({ onSignedIn, idPrefix }) {
    const wrap = el("div", "code-flow");
    const ask = el("form", "login-form code-form");
    ask.noValidate = true;
    const field = (id, label, attrs) => {
      const l = el("label", null, label);
      l.htmlFor = `${idPrefix}-${id}`;
      const input = el("input");
      input.id = l.htmlFor;
      Object.assign(input, attrs);
      return [l, input];
    };
    const [orderLabel, order] = field("order", "Order number", { type: "text", placeholder: "ORD-2001", autocomplete: "off",
                                                                 spellcheck: false, maxLength: 40, autocapitalize: "characters" });
    const [emailLabel, email] = field("email", "Email you ordered with", { type: "email", autocomplete: "email",
                                                                         spellcheck: false, maxLength: 254 });
    const askError = el("p", "form-error");
    askError.setAttribute("role", "alert");
    askError.hidden = true;
    const askButton = el("button", "btn-primary", "Email me a code");
    askButton.type = "submit";
    ask.append(orderLabel, order, emailLabel, email, askError, askButton);

    const check = el("form", "login-form code-form");
    check.noValidate = true;
    check.hidden = true;
    const sent = el("p", "code-sent");
    sent.setAttribute("role", "status");
    const [codeLabel, code] = field("code", "6-digit code", { type: "text", inputMode: "numeric", autocomplete: "one-time-code",
                                                              maxLength: 9, placeholder: "123456" });
    const checkError = el("p", "form-error");
    checkError.setAttribute("role", "alert");
    checkError.hidden = true;
    const checkButton = el("button", "btn-primary", "Sign in");
    checkButton.type = "submit";
    const again = el("p", "code-again");
    const resend = el("button", "link-button", "Send a new code");
    resend.type = "button";
    const change = el("button", "link-button", "Use a different order");
    change.type = "button";
    again.append(resend, " · ", change);
    check.append(sent, codeLabel, code, checkError, checkButton, again);
    const demoHint = () => {          // demo mode: demo customers' emails go to the test inbox, not the internet
      const demo = el("p", "field-hint code-demo");
      const link = el("a", null, "test inbox");
      link.href = "/dev/outbox";
      link.target = "_blank";
      link.rel = "noopener";
      demo.append("Demo: the code is in the ", link, ".");
      return demo;
    };
    let challenge = null;

    async function post(path, body) {
      const res = await fetch(`${API}${path}`, { method: "POST", headers: { "Content-Type": "application/json" },
                                                 body: JSON.stringify({ ...body, business: state.business && state.business.slug }) });
      let data = null;
      try { data = await res.json(); } catch { /* ignore */ }
      return { res, data };
    }
    const fail = (p, text) => { p.textContent = text; p.hidden = false; };

    async function requestCode() {
      askError.hidden = true;
      const o = order.value.trim(), e = email.value.trim();
      if (!o) { fail(askError, "Enter your order number."); order.focus(); return; }
      if (!EMAIL_RE.test(e)) { fail(askError, "Enter the email address you used for the order."); email.focus(); return; }
      askButton.disabled = true;
      try {
        const { res, data } = await post("/api/v1/auth/code", { order_id: o, email: e });
        if (res.status !== 202) { fail(askError, (data && data.detail) || "Couldn't send a code. Try again."); return; }
        challenge = data.challenge;
        sent.textContent = data.note;
        if (state.demo && !check.querySelector(".code-demo")) check.append(demoHint());
        ask.hidden = true;
        check.hidden = false;
        code.value = "";
        checkError.hidden = true;
        code.focus();
      } catch {
        fail(askError, "Can't reach the server. Check your connection and try again.");
      } finally {
        askButton.disabled = false;
      }
    }
    ask.addEventListener("submit", (ev) => { ev.preventDefault(); ev.stopPropagation(); requestCode(); });
    check.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      checkError.hidden = true;
      if (code.value.replace(/\D/g, "").length !== 6) { fail(checkError, "Type the 6 digits from the email."); code.focus(); return; }
      checkButton.disabled = true;
      try {
        const { res, data } = await post("/api/v1/auth/code/verify", { challenge, code: code.value });
        if (res.ok) { onSignedIn(data.customer); return; }
        fail(checkError, (data && data.detail) || "Couldn't check the code. Try again.");
        code.select();
      } catch {
        fail(checkError, "Can't reach the server. Check your connection and try again.");
      } finally {
        checkButton.disabled = false;
      }
    });
    resend.addEventListener("click", () => { check.hidden = true; ask.hidden = false; requestCode(); });
    change.addEventListener("click", () => { check.hidden = true; ask.hidden = false; order.select(); order.focus(); });
    wrap.append(ask, check);
    return wrap;
  }

  // Under a reply that needed an account: verify here, then the question is asked again as the customer.
  function verifyCard(question) {
    const card = el("section", "verify-card");
    card.setAttribute("aria-label", "Verify with your order number");
    card.append(el("h3", null, "Verify with your order number"),
      el("p", "verify-text", "We'll email a code to the address on the order. Then I can look into it for you."));
    card.append(codeForm({ idPrefix: `verify-${Date.now()}`, onSignedIn: (account) => showChat(account, { ask: question }) }));
    return card;
  }

  function openVerify() {
    let card = els.log.querySelector(".verify-card");
    if (!card) {
      card = verifyCard(null);
      els.log.append(card);
    }
    card.scrollIntoView({ block: "nearest", behavior: "smooth" });
    card.querySelector("input").focus();
  }

  async function startGuest() {
    els.guestError.hidden = true;
    els.guestButton.disabled = true;
    try {
      const res = await fetch(`${API}/api/v1/auth/guest`, { method: "POST", headers: { "Content-Type": "application/json" },
                                                            body: JSON.stringify({ business: state.business && state.business.slug }) });
      let data = null;
      try { data = await res.json(); } catch { /* ignore */ }
      if (res.status === 201) { showChat(data.customer); return; }
      els.guestError.textContent = (data && data.detail) || "Couldn't start the chat. Try again.";
      els.guestError.hidden = false;
    } catch {
      els.guestError.textContent = "Can't reach the server. Check that it's running, then try again.";
      els.guestError.hidden = false;
    } finally {
      els.guestButton.disabled = false;
    }
  }

  function selectTab(which) {
    const code = which === "code";
    els.tabCode.setAttribute("aria-selected", String(code));
    els.tabPassword.setAttribute("aria-selected", String(!code));
    els.tabCode.tabIndex = code ? 0 : -1;
    els.tabPassword.tabIndex = code ? -1 : 0;
    els.codePanel.hidden = !code;
    els.passwordPanel.hidden = code;
  }

  // The sign-in page offers what the business allows: guest chat, order number + code, password.
  function setUpSignIn() {
    const b = state.business || {};
    const guests = b.guest_chat !== false, codes = b.code_sign_in !== false;
    els.guestStart.hidden = !guests;
    els.orLine.hidden = !guests;
    els.signinTabs.hidden = !codes;
    els.loginTitle.textContent = guests ? "How can we help?" : "Sign in to get help";
    els.loginLead.textContent = guests
      ? `Ask ${b.name || "us"} a question, or sign in to see your orders and requests.`
      : `Use your ${b.name || ""} order number, or the email and password on your account.`.replace("  ", " ");
    if (codes && !els.codePanel.childElementCount) {
      els.codePanel.append(codeForm({ idPrefix: "signin", onSignedIn: (account) => showChat(account) }));
    }
    selectTab(codes ? (els.passwordPanel.dataset.chosen ? "password" : "code") : "password");
    if (!codes) els.codePanel.hidden = true;
  }

  function selectReply(article) {
    for (const a of els.log.querySelectorAll(".msg-bot.is-selected")) a.classList.remove("is-selected");
    article.classList.add("is-selected");
    const all = [...els.log.querySelectorAll(".msg-bot.has-details")];
    renderPanel(replyData.get(article), all[all.length - 1] === article);
  }

  function showMasked(data) {
    // Show the customer exactly what was sent and saved, and say what was hidden.
    const bubbles = els.log.querySelectorAll(".msg-customer");
    const article = bubbles[bubbles.length - 1];
    if (!article) return;
    article.querySelector(".bubble").textContent = data.message_masked;
    const hidden = (data.guardrails || []).map((g) => MASKED_WORDS[g.kind]).filter(Boolean);
    if (hidden.length) article.append(el("p", "masked-note", `Hidden before sending, for your safety: ${hidden.join(", ")}.`));
  }

  function addTyping() {
    const article = el("article", "msg msg-bot desk-none typing");
    article.setAttribute("aria-label", "The assistant is writing a reply");
    const bubble = el("div", "bubble");
    for (let i = 0; i < 3; i++) bubble.append(el("span", "dot"));
    article.append(bubble);
    els.log.append(article);
    scrollDown();
    return article;
  }

  function errorMessage(err) {
    if (err.status === 503) return err.detail || "The assistant isn't connected to its AI model. Add GROQ_API_KEY to the .env file and restart the server.";
    if (err.status === 422) return "That message couldn't be sent. Keep it under 4,000 characters.";
    if (err.status === 429 && err.detail) return err.detail;
    if (err.status) return "The server hit an error while answering. Try again; if it keeps happening, check the server log.";
    return "Can't reach the server. Check that it's running, then try again.";
  }

  function addError(err, text) {
    const box = el("div", "msg-error");
    box.setAttribute("role", "alert");
    box.append(el("span", null, errorMessage(err)));
    const retry = el("button", "btn-quiet", "Try again");
    retry.type = "button";
    retry.addEventListener("click", () => { box.remove(); request(text); });
    box.append(retry);
    els.log.append(box);
    scrollDown();
  }

  // ---------- requests that need the customer's OK ----------
  // The assistant only proposes changes. Nothing happens until the customer presses Confirm here;
  // refunds then wait for a staff member's approval, and the outcome arrives as a support message.

  const CONFIRM_LABELS = { refund: "Confirm refund request", update_email: "Confirm email change", cancel_order: "Confirm cancellation" };
  const UPDATE_TONES = { action_submitted: "wait", action_completed: "done", action_cancelled: "off", action_failed: "stop" };

  // Same format as the server: $149.00, Rs 4,500, €20.00, AED 99.00.
  function money(n) {
    if (n == null) return "";
    const currency = (state.business && state.business.currency) || "USD";
    if (currency === "PKR") return `Rs ${n.toLocaleString("en-US", { maximumFractionDigits: Number.isInteger(n) ? 0 : 2 })}`;
    const two = { minimumFractionDigits: 2, maximumFractionDigits: 2 };
    const symbol = { USD: "$", EUR: "€", GBP: "£" }[currency];
    return symbol ? `${symbol}${n.toLocaleString("en-US", two)}` : `${currency} ${n.toLocaleString("en-US", two)}`;
  }

  function cardStatus(a) {
    switch (a.status) {
      case "awaiting_customer":
        return ["ask", a.requires_staff
          ? "Nothing happens until you confirm. Our billing team then reviews it, usually within 1 business day."
          : "Nothing changes until you confirm."];
      case "awaiting_staff": return ["wait", "Confirmed. Waiting for the billing team's approval."];
      case "processing": return ["wait", "Being processed."];
      case "completed": return ["done", a.kind === "refund" ? "Approved by the billing team." : "Done."];
      case "rejected": return ["stop", `Declined by the support team${a.resolution_note ? `: ${a.resolution_note}` : "."}`];
      case "cancelled": return ["off", a.resolution_note || "Cancelled. Nothing was changed."];
      case "expired": return ["off", "Expired before it was confirmed. Ask again if you still need it."];
      case "failed": return ["stop", `Couldn't be completed${a.result ? `: ${a.result}` : "."}`];
      default: return ["off", a.status_text || a.status];
    }
  }

  function actionCard(action) {
    const card = el("section", "action-card");
    card.dataset.actionId = action.id;
    if (!state.cards.has(action.id)) state.cards.set(action.id, new Set());
    state.cards.get(action.id).add(card);
    renderCard(card, action);
    return card;
  }

  function renderCard(card, a) {
    const [tone, text] = cardStatus(a);
    card.className = `action-card tone-${tone}`;
    card.setAttribute("aria-label", `${a.kind_label}: ${a.status_text}`);
    const head = el("div", "action-head");
    head.append(el("span", "action-kind", a.kind_label), el("span", "action-id", a.id));
    const summary = el("p", "action-summary", a.summary);
    const status = el("p", "action-status", text);
    status.setAttribute("role", "status");
    const error = el("p", "action-error");
    error.setAttribute("role", "alert");
    error.hidden = true;
    card.replaceChildren(head, summary, status);

    if (a.status === "awaiting_customer") {
      const row = el("div", "action-buttons");
      const yes = el("button", "btn-confirm", CONFIRM_LABELS[a.kind] || "Confirm");
      const no = el("button", "btn-quiet", "Not now");
      yes.type = no.type = "button";
      yes.addEventListener("click", () => decide(a, "confirm", card));
      no.addEventListener("click", () => decide(a, "cancel", card));
      row.append(yes, no);
      card.append(row);
    } else if (a.status === "awaiting_staff") {
      const withdraw = el("button", "link-button action-withdraw", "Withdraw request");
      withdraw.type = "button";
      withdraw.addEventListener("click", () => decide(a, "cancel", card));
      card.append(withdraw);
    }
    card.append(error);
  }

  function updateCards(action) {
    for (const card of state.cards.get(action.id) || []) {
      if (card.classList.contains("is-busy")) continue;
      const before = card.querySelector(".action-status")?.textContent;
      renderCard(card, action);
      if (before && before !== card.querySelector(".action-status").textContent) card.classList.add("just-changed");
    }
  }

  async function decide(action, verb, card) {
    if (card.classList.contains("is-busy")) return;
    card.classList.add("is-busy");
    for (const b of card.querySelectorAll("button")) b.disabled = true;
    const error = card.querySelector(".action-error");
    try {
      const res = await fetch(`${API}/api/v1/actions/${encodeURIComponent(action.id)}/${verb}`, { method: "POST" });
      if (res.status === 401) { showLogin("Your session has ended. Sign in again to continue."); return; }
      let data = null;
      try { data = await res.json(); } catch { /* ignore */ }
      card.classList.remove("is-busy");
      if (res.ok) {
        updateCards(data.action);
        for (const u of data.updates || []) addSupportUpdate(u);
        return;
      }
      // 409 or 410: it changed meanwhile (expired, already decided). Show why, then where it stands now.
      const why = (data && data.detail) || "That didn't work. Try again in a moment.";
      await refreshAction(action.id);
      const fresh = card.querySelector(".action-error");
      fresh.textContent = why;
      fresh.hidden = false;
    } catch {
      card.classList.remove("is-busy");
      for (const b of card.querySelectorAll("button")) b.disabled = false;
      error.textContent = "Can't reach the server. Check that it's running, then try again.";
      error.hidden = false;
    }
  }

  async function refreshAction(id) {
    try {
      const res = await fetch(`${API}/api/v1/actions/${encodeURIComponent(id)}`);
      if (res.ok) updateCards(await res.json());
    } catch { /* keep what is shown */ }
  }

  // Messages from the support team (staff decisions and replies) and automatic account updates.
  function addSupportUpdate(u, { isNew = true } = {}) {
    if (u.id != null) {
      if (state.seenUpdates.has(u.id)) return;
      state.seenUpdates.add(u.id);
      state.lastUpdateId = Math.max(state.lastUpdateId, u.id);
    }
    const empty = els.log.querySelector(".empty");
    if (empty) empty.remove();
    if (u.author) {
      const first = u.author.split(" ")[0];
      const article = el("article", `msg msg-bot msg-support desk-human${isNew ? " is-new" : ""}`);
      article.setAttribute("aria-label", `Message from ${u.author} of the support team`);
      article.append(el("div", "desk-tab", `Support team · ${first}`));
      const bubble = el("div", "bubble");
      const body = el("div", "msg-text");
      body.innerHTML = renderMarkdown(u.content || "");
      bubble.append(body);
      article.append(bubble);
      els.log.append(article);
    } else {
      const line = el("div", `event-line tone-${UPDATE_TONES[u.kind] || "off"}${isNew ? " is-new" : ""}`);
      line.append(el("span", "event-mark"), el("p", null, u.content));
      els.log.append(line);
    }
    scrollDown();
  }

  async function poll() {
    if (!state.sessionId || !state.account || state.busy || state.polling) return;
    if (document.visibilityState !== "visible") return;
    state.polling = true;
    const sid = state.sessionId;
    try {
      const res = await fetch(`${API}/api/v1/sessions/${encodeURIComponent(sid)}/updates?after=${state.lastUpdateId}`);
      if (res.status === 401) { showLogin("Your session has ended. Sign in again to continue."); return; }
      if (!res.ok || sid !== state.sessionId) return;
      const data = await res.json();
      for (const a of data.actions) updateCards(a);
      for (const u of data.updates) addSupportUpdate(u);
    } catch { /* try again next time */ } finally {
      state.polling = false;
    }
  }

  function startPolling() {
    stopPolling();
    state.pollTimer = setInterval(poll, POLL_MS);
  }

  function stopPolling() {
    if (state.pollTimer) clearInterval(state.pollTimer);
    state.pollTimer = null;
  }

  // ---------- details panel ----------

  function describeTool(call) {
    const a = call.args || {};
    if (call.refused) return "Wanted to look at the customer's account, but guests can't: asked them to verify";
    switch (call.name) {
      case "search_knowledge_base": return `Searched help articles for “${a.query || ""}”`;
      case "get_order_payments": return `Checked the payments on ${a.order_id || "an order"}`;
      case "get_customer_details": return "Looked up the customer's account, orders and tickets";
      case "create_support_ticket": return `Opened a ${a.priority ? `${a.priority.toLowerCase()}-priority ` : ""}${a.category || "support"} ticket`;
      case "request_refund": return `Prepared a refund request for ${a.transaction_id || "a payment"}, for the customer to confirm`;
      case "update_email": return `Prepared a change of sign-in email, for the customer to confirm`;
      case "cancel_order": return `Prepared the cancellation of ${a.order_id || "an order"}, for the customer to confirm`;
      case "get_my_requests": return "Checked the customer's earlier requests";
      default: return `Used ${call.name}`;
    }
  }

  function codeLine(call) {
    // Function name on the first line, one argument per line below it.
    const args = Object.entries(call.args || {}).map(([k, v]) => `  ${k}: ${JSON.stringify(v)}`);
    return [call.name, ...args].join("\n");
  }

  function showPanelMessage(text) {
    els.panelBody.replaceChildren(el("p", "panel-empty", text));
  }

  function renderPanel(data, isLatest = true) {
    const desk = DESKS[data.assigned_agent];
    const frag = document.createDocumentFragment();

    const dl = el("dl", "route");
    dl.append(el("dt", null, "Answered by"));
    const dd = el("dd");
    const label = !desk ? "Unknown" : desk.key === "human" ? "Support team"
      : desk.key === "guard" ? "Safety check" : `${desk.name} desk`;
    const pill = el("span", `desk-pill ${desk ? `desk-${desk.key}` : ""}`, label);
    dd.append(pill);
    dl.append(dd);
    if (typeof data.confidence === "number" && data.intent !== "blocked") {
      dl.append(el("dt", null, "Router confidence"));
      const conf = el("dd", desk ? `desk-${desk.key}` : "");
      const meter = el("span", "meter");
      const fill = el("span");
      fill.style.width = `${Math.round(data.confidence * 100)}%`;
      meter.append(fill);
      conf.append(meter, document.createTextNode(`${Math.round(data.confidence * 100)}%`));
      dl.append(conf);
    }
    frag.append(dl);

    frag.append(el("h3", null, "Steps"));
    const steps = el("ol", "steps");
    const step = (text, code) => {
      const li = el("li", null, text);
      if (code) li.append(el("span", "step-code", code));
      steps.append(li);
    };
    if (data.intent === "blocked") {
      step("The safety check stopped the message before it reached the AI.");
    } else if (data.intent) {
      step(`The router read the message as ${INTENTS[data.intent] || data.intent}.`);
    }
    if (data.assigned_agent === "guardrail") {
      step("Answered with a standard reply. No agent or tool was used.");
    } else if (data.assigned_agent === "human_escalation") {
      step(`Handed over to the support team${data.ticket_id ? ` with escalated ticket ${data.ticket_id}` : ""}.`);
    } else {
      for (const call of data.tools_used || []) step(describeTool(call), codeLine(call));
      if (desk) step(`The ${desk.name} desk wrote the reply.`);
    }
    frag.append(steps);

    const lookedUp = data.retrieved || data.sources || [];
    if (lookedUp.length) {
      frag.append(el("h3", null, "Help articles looked up"));
      const ul = el("ul", "sources-list");
      for (const src of lookedUp) {
        const parts = src.split(" > ");
        const li = el("li");
        li.append(el("span", "source-doc", parts[0]), document.createTextNode(parts.slice(1).join(" › ") || parts[0]));
        if ((data.sources || []).includes(src)) li.append(el("span", "source-cited", " (cited)"));
        ul.append(li);
      }
      frag.append(ul);
    }

    if (data.guardrails && data.guardrails.length) {
      frag.append(el("h3", null, "Safety checks"));
      const ul = el("ul", "guard-list");
      for (const g of data.guardrails) ul.append(el("li", null, g.message));
      frag.append(ul);
    }

    frag.append(el("p", "panel-note", isLatest
      ? "Showing the latest reply. Select any earlier reply to see how it was made."
      : "Showing an earlier reply. Select another reply to switch."));
    els.panelBody.replaceChildren(frag);
  }

  function setPanel(open) {
    document.body.classList.toggle("panel-open", open);
    document.body.classList.toggle("panel-closed", !open);
    els.toggle.setAttribute("aria-expanded", String(open));
    els.toggle.textContent = narrow.matches ? "Details" : open ? "Hide details" : "Show details";
  }

  // ---------- conversation ----------

  // Starter questions. The two demo businesses get ones that fit them; any other business gets general ones.
  const SUGGESTIONS = {
    acmecloud: (order) => [order && `I was charged twice for order ${order}`, "Can I get a refund on my yearly plan?",
      "My API keeps returning error 401", "I want to change the email I sign in with", "I'd like to talk to a person"],
    "neel-threads": (order) => [order && `Where is my order ${order}?`, "How long does delivery take to Multan?",
      "Can I exchange a kurta for a bigger size?", "Do you have cash on delivery?", "I'd like to talk to a person"],
  };
  const GENERAL_SUGGESTIONS = (order) => [order && `What's happening with my order ${order}?`,
    "What is your refund policy?", "How long does delivery take?", "I want to change the email I sign in with",
    "I'd like to talk to a person"];

  function suggestions(customer) {
    const order = customer && customer.orders.length ? customer.orders[0] : null;
    const make = (state.business && SUGGESTIONS[state.business.slug]) || GENERAL_SUGGESTIONS;
    return make(order).filter(Boolean);
  }

  function renderEmptyState() {
    const customer = currentCustomer();
    const first = customer ? customer.name.split(" ")[0] : null;
    const wrap = el("div", "empty");
    wrap.append(el("h1", "empty-title", first ? `Hi ${first}, what can we help with?` : "What can we help with?"));
    const greeting = state.business && state.business.greeting;
    wrap.append(el("p", "empty-text", greeting
      ? `${greeting} If you'd rather talk to a person, just say so.`
      : "Ask about your orders, payments or your account. If you'd rather talk to a person, just say so."));
    const list = el("div", "suggestions");
    for (const text of suggestions(customer)) {
      const b = el("button", "suggestion", text);
      b.type = "button";
      b.addEventListener("click", () => sendMessage(text));
      list.append(b);
    }
    wrap.append(list);
    els.log.append(wrap);
  }

  async function openConversation() {
    els.log.replaceChildren();
    state.lastUpdateId = 0;
    state.seenUpdates = new Set();
    state.cards = new Map();
    showPanelMessage("Send a message to see which desk answered, what it checked and which help articles it used.");
    state.sessionId = store.get(sessionKey(state.customerId));
    if (state.sessionId) {
      try {
        const res = await fetch(`${API}/api/v1/sessions/${encodeURIComponent(state.sessionId)}/messages`);
        if (res.status === 401) { showLogin("Your session has ended. Sign in again to continue."); return; }
        if (res.ok) {
          const data = await res.json();
          if (data.messages.length) {
            const saved = loadDetails(state.sessionId);
            els.log.append(el("p", "history-note", "Earlier in this conversation"));
            let last = null;
            for (const m of data.messages) {
              if (m.role === "customer") { addCustomerMessage(m.content); continue; }
              if (m.role === "support") {
                addSupportUpdate({ id: m.update_id, kind: m.kind, author: m.author, content: m.content }, { isNew: false });
                continue;
              }
              const details = saved.find((d) => d.response === m.content);
              // Request cards always come from the server, so they show the current status.
              const article = addBotMessage({ ...(details || { response: m.content }), actions: m.actions || [],
                                             turn_id: m.turn_id || null, rating: m.rating ?? null }, { isNew: false });
              if (details) last = article;
            }
            state.lastUpdateId = Math.max(state.lastUpdateId, data.last_update_id || 0);
            if (last) selectReply(last);
            else showPanelMessage("Details for these replies aren't saved in this browser. They appear for new messages.");
            return;
          }
        }
      } catch { /* fall through to a fresh start */ }
    }
    renderEmptyState();
  }

  function setBusy(busy) {
    state.busy = busy;
    els.send.disabled = busy;
  }

  async function request(text) {
    setBusy(true);
    const typing = addTyping();
    try {
      const res = await fetch(`${API}/api/v1/chat`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message: text, session_id: state.sessionId || undefined }),
      });
      if (res.status === 401) {
        typing.remove();
        showLogin("Your session has ended. Sign in again and your message will still be in the box.");
        els.input.value = text;
        return;
      }
      let data = null;
      try { data = await res.json(); } catch { /* non-JSON error page */ }
      if (!res.ok) throw Object.assign(new Error("request failed"), { status: res.status, detail: data && data.detail });
      typing.remove();
      data._question = text;          // asked again by itself if a guest verifies from this reply
      state.sessionId = data.session_id;
      store.set(sessionKey(state.customerId), data.session_id);
      if (data.message_masked) showMasked(data);
      saveDetails(data.session_id, data);
      selectReply(addBotMessage(data));
    } catch (err) {
      typing.remove();
      addError(err, text);
    } finally {
      setBusy(false);
    }
  }

  function sendMessage(raw) {
    const text = raw.trim();
    if (!text || state.busy) return;
    const empty = els.log.querySelector(".empty");
    if (empty) empty.remove();
    addCustomerMessage(text);
    request(text);
  }

  // ---------- sign-in ----------

  function showChat(account, { ask = null } = {}) {
    if (state.business && account.business && account.business.slug !== state.business.slug) {
      // Signed in to another business in this browser: that sign-in doesn't count here.
      showLogin(`You're signed in to ${account.business.name}. Sign in with your ${state.business.name} account to chat here.`);
      return;
    }
    state.account = account;
    state.customerId = account.id;
    // Plans are a software-company idea; shop customers just have "Customer".
    const guest = account.role === "guest";
    els.signedInLabel.textContent = guest ? "Chatting as" : "Signed in as";
    els.accountName.textContent = guest ? "Guest"
      : account.plan && account.plan !== "Customer" ? `${account.name} (${account.plan})` : account.name;
    els.accountLink.hidden = guest;                  // guests have no account page
    els.signOut.textContent = guest ? "Leave" : "Sign out";
    els.guestBar.hidden = !guest || !(state.business && state.business.code_sign_in !== false);
    els.loginView.hidden = true;
    els.chatView.hidden = false;
    els.chatActions.hidden = false;
    document.body.classList.remove("is-loading");
    openConversation().then(() => {
      if (ask) {            // a guest just verified: carry on with the question that needed the account
        const empty = els.log.querySelector(".empty");
        if (empty) empty.remove();
        els.log.append(el("p", "history-note", `You're signed in as ${account.name}. Asking your question again.`));
        sendMessage(ask);
      } else {
        els.input.focus();
      }
    });
    startPolling();
  }

  function showLogin(notice) {
    stopPolling();
    state.account = null;
    state.customerId = null;
    state.sessionId = null;
    els.log.replaceChildren();
    els.chatView.hidden = true;
    els.chatActions.hidden = true;
    els.loginView.hidden = false;
    document.body.classList.remove("is-loading");
    els.loginNotice.hidden = !notice;
    els.loginNotice.textContent = notice || "";
    clearLoginErrors();
    els.password.value = "";
    els.guestBar.hidden = true;
    showSigninPanel();
    loadDemoAccounts().then(setUpSignIn);
    loadAuthOptions();
  }

  function showSigninPanel() {
    els.signupPanel.hidden = true;
    els.signinPanel.hidden = false;
    setUpSignIn();
    if (!els.guestStart.hidden) els.guestButton.focus();
    else if (!els.codePanel.hidden) els.codePanel.querySelector("input").focus();
    else (els.email.value ? els.password : els.email).focus();
  }

  function showSignupPanel() {
    els.signinPanel.hidden = true;
    els.signupPanel.hidden = false;
    clearSignupErrors();
    if (!els.suEmail.value && els.email.value) els.suEmail.value = els.email.value.trim();
    els.suName.focus();
  }

  function clearLoginErrors() {
    for (const [input, msg] of [[els.email, els.emailError], [els.password, els.passwordError]]) {
      input.removeAttribute("aria-invalid");
      msg.hidden = true;
    }
    els.loginError.hidden = true;
  }

  function fieldError(input, msg, text) {
    input.setAttribute("aria-invalid", "true");
    input.setAttribute("aria-describedby", msg.id);
    msg.textContent = text;
    msg.hidden = false;
  }

  function validateLogin() {
    clearLoginErrors();
    const email = els.email.value.trim();
    let ok = true;
    if (!email) { fieldError(els.email, els.emailError, "Enter your email address."); ok = false; }
    else if (!EMAIL_RE.test(email)) { fieldError(els.email, els.emailError, "Enter an email address like name@example.com."); ok = false; }
    if (!els.password.value) { fieldError(els.password, els.passwordError, "Enter your password."); ok = false; }
    if (!ok) (els.email.getAttribute("aria-invalid") ? els.email : els.password).focus();
    return ok;
  }

  async function signIn(email, password) {
    els.loginNotice.hidden = true;           // an old "signed out" or "session ended" note no longer applies
    els.loginError.hidden = true;
    els.loginSubmit.disabled = true;
    els.loginSubmit.textContent = "Signing in";
    try {
      const res = await fetch(`${API}/api/v1/auth/login`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email, password, business: state.business && state.business.slug }),
      });
      let data = null;
      try { data = await res.json(); } catch { /* ignore */ }
      if (res.ok) { showChat(data.customer); return; }
      els.loginError.textContent = res.status === 401 || res.status === 403 || res.status === 429
        ? (data && data.detail) || "Email or password is incorrect."
        : "Sign-in failed on the server. Try again in a moment.";
      els.loginError.hidden = false;
      els.password.select();
    } catch {
      els.loginError.textContent = "Can't reach the server. Check that it's running, then try again.";
      els.loginError.hidden = false;
    } finally {
      els.loginSubmit.disabled = false;
      els.loginSubmit.textContent = "Sign in";
    }
  }

  async function loadDemoAccounts() {
    if (state.demoLoaded) return;
    state.demoLoaded = true;
    try {
      const res = await fetch(`${API}/api/v1/demo/accounts`);
      if (!res.ok) return;                 // demo mode is off
      const all = await res.json();
      state.demo = true;
      const here = state.business ? state.business.slug : null;
      // This business's customers; team accounts sign in on the console at /staff.
      const accounts = all.filter((a) => a.role === "customer" && a.business_slug === here);
      els.demoStaff.hidden = !all.some((a) => a.role !== "customer");
      const others = new Map(all.filter((a) => a.business_slug && a.business_slug !== here)
        .map((a) => [a.business_slug, a.business_name]));
      if (others.size) {
        const line = el("p", "demo-text demo-other");
        line.append("Another demo business: ");
        [...others].forEach(([slug, name], i) => {
          if (i) line.append(", ");
          const link = el("a", null, name);
          link.href = `/b/${slug}`;
          line.append(link);
        });
        line.append(".");
        els.demoAccounts.append(line);
      }
      if (!accounts.length) { els.demoAccounts.hidden = !others.size; return; }
      els.demoPassword.textContent = accounts[0].password;
      els.demoAccounts.querySelector(".demo-text").firstChild.textContent =
        accounts.length > 1 ? "Both use the password " : "Password ";
      for (const a of accounts) {
        const b = el("button", "demo-account");
        b.type = "button";
        const meta = a.plan && a.plan !== "Customer" ? `${a.email}, ${a.plan} plan` : a.email;
        b.append(el("span", "demo-account-name", `Sign in as ${a.name}`),
                 el("span", "demo-account-meta", meta));
        b.addEventListener("click", () => {
          els.passwordPanel.dataset.chosen = "1";
          selectTab("password");
          els.email.value = a.email;
          els.password.value = a.password;
          clearLoginErrors();
          signIn(a.email, a.password);
        });
        els.demoList.append(b);
      }
      els.demoAccounts.hidden = false;
    } catch { /* demo list is optional */ }
  }

  async function loadAuthOptions() {
    if (state.optionsLoaded) return;
    try {
      const res = await fetch(`${API}/api/v1/auth/options`);
      if (!res.ok) return;
      const options = await res.json();
      state.optionsLoaded = true;
      els.toSignupLine.hidden = !options.registration_enabled;
    } catch { /* sign-up link stays hidden */ }
  }

  // ---------- create account ----------

  const signupFields = () => [
    [els.suName, els.suNameError], [els.suEmail, els.suEmailError],
    [els.suPassword, els.suPasswordError], [els.suConfirm, els.suConfirmError],
  ];

  function clearSignupErrors() {
    for (const [input, msg] of signupFields()) { input.removeAttribute("aria-invalid"); msg.hidden = true; }
    els.signupError.hidden = true;
    els.signupError.replaceChildren();
  }

  function validateSignup() {
    clearSignupErrors();
    const name = els.suName.value.trim(), email = els.suEmail.value.trim(), pw = els.suPassword.value;
    if (!name) fieldError(els.suName, els.suNameError, "Enter your name.");
    if (!email) fieldError(els.suEmail, els.suEmailError, "Enter your email address.");
    else if (!EMAIL_RE.test(email)) fieldError(els.suEmail, els.suEmailError, "Enter an email address like name@example.com.");
    if (pw.length < 8) fieldError(els.suPassword, els.suPasswordError, "Use a password of at least 8 characters.");
    else if (els.suConfirm.value !== pw) fieldError(els.suConfirm, els.suConfirmError, "The two passwords don't match.");
    const firstBad = signupFields().find(([input]) => input.getAttribute("aria-invalid"));
    if (firstBad) { firstBad[0].focus(); return false; }
    return true;
  }

  function signupFailure(text, offerSignIn) {
    els.signupError.replaceChildren(document.createTextNode(text));
    if (offerSignIn) {
      const b = el("button", "link-button", "Go to sign in");
      b.type = "button";
      b.addEventListener("click", () => { els.email.value = els.suEmail.value.trim(); showSigninPanel(); });
      els.signupError.append(" ", b);
    }
    els.signupError.hidden = false;
  }

  async function createAccount() {
    els.signupSubmit.disabled = true;
    els.signupSubmit.textContent = "Creating account";
    try {
      const res = await fetch(`${API}/api/v1/auth/register`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: els.suName.value.trim(), email: els.suEmail.value.trim(),
                               password: els.suPassword.value, business: state.business && state.business.slug }),
      });
      let data = null;
      try { data = await res.json(); } catch { /* ignore */ }
      if (res.status === 201) {
        els.signupForm.reset();
        showChat(data.customer);
        return;
      }
      const detail = data && typeof data.detail === "string" ? data.detail : null;
      if (res.status === 422 && detail && /password/i.test(detail)) {
        fieldError(els.suPassword, els.suPasswordError, detail);
        els.suPassword.focus();
      } else if (res.status === 422 && detail && /email/i.test(detail)) {
        fieldError(els.suEmail, els.suEmailError, detail);
        els.suEmail.focus();
      } else if (res.status === 409) {
        signupFailure("An account with this email already exists.", true);
      } else {
        signupFailure(detail || "The account couldn't be created. Try again in a moment.", false);
      }
    } catch {
      signupFailure("Can't reach the server. Check that it's running, then try again.", false);
    } finally {
      els.signupSubmit.disabled = false;
      els.signupSubmit.textContent = "Create account";
    }
  }

  async function signOut() {
    // Forget this browser's copies of the conversation details; the server keeps the chat itself.
    const guest = isGuest();
    if (state.sessionId) store.del(detailsKey(state.sessionId));
    try { await fetch(`${API}/api/v1/auth/logout`, { method: "POST" }); } catch { /* still sign out locally */ }
    showLogin(guest ? "You've left the guest chat." : "You're signed out.");
  }

  // ---------- events ----------

  els.form.addEventListener("submit", (e) => {
    e.preventDefault();
    if (state.busy) return;
    const text = els.input.value;
    els.input.value = "";
    els.input.style.height = "";
    sendMessage(text);
  });

  els.input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      els.form.requestSubmit();
    }
  });

  els.input.addEventListener("input", () => {
    els.input.style.height = "auto";
    els.input.style.height = `${Math.min(els.input.scrollHeight, 160)}px`;
  });

  els.loginForm.addEventListener("submit", (e) => {
    e.preventDefault();
    if (validateLogin()) signIn(els.email.value.trim(), els.password.value);
  });
  for (const input of [els.email, els.password]) {
    input.addEventListener("input", () => {
      if (input.getAttribute("aria-invalid")) clearLoginErrors();
    });
  }
  els.signOut.addEventListener("click", signOut);
  els.guestButton.addEventListener("click", startGuest);
  els.guestVerify.addEventListener("click", openVerify);
  els.tabCode.addEventListener("click", () => { delete els.passwordPanel.dataset.chosen; selectTab("code"); });
  els.tabPassword.addEventListener("click", () => { els.passwordPanel.dataset.chosen = "1"; selectTab("password"); els.email.focus(); });
  els.signinTabs.addEventListener("keydown", (e) => {     // arrow keys move between the two tabs
    if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
    const next = e.target === els.tabCode ? els.tabPassword : els.tabCode;
    next.click();
    next.focus();
  });
  els.toSignup.addEventListener("click", showSignupPanel);
  els.toSignin.addEventListener("click", showSigninPanel);
  els.signupForm.addEventListener("submit", (e) => {
    e.preventDefault();
    if (validateSignup()) createAccount();
  });
  for (const [input] of signupFields()) {
    input.addEventListener("input", () => {
      if (input.getAttribute("aria-invalid")) {
        const pair = signupFields().find(([i]) => i === input);
        input.removeAttribute("aria-invalid");
        pair[1].hidden = true;
      }
    });
  }

  els.newChat.addEventListener("click", () => {
    if (state.sessionId) store.del(detailsKey(state.sessionId));
    store.del(sessionKey(state.customerId));
    openConversation();
    els.input.focus();
  });

  document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") poll(); });
  narrow.addEventListener("change", () => setPanel(!narrow.matches));
  els.toggle.addEventListener("click", () => setPanel(!document.body.classList.contains("panel-open")));
  els.closePanel.addEventListener("click", () => setPanel(false));
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && narrow.matches && document.body.classList.contains("panel-open")) setPanel(false);
  });

  // ---------- start ----------

  function applyBusiness(b) {
    state.business = b;
    document.title = `${b.name} Support`;
    for (const node of document.querySelectorAll("[data-business-name]")) node.textContent = b.name;
    const brand = document.querySelector(".brand");
    brand.href = BUSINESS_SLUG ? b.chat_path : "/";
    brand.setAttribute("aria-label", `${b.name} Support home`);
    document.getElementById("forgot-link").href = `/account#forgot=customer&business=${encodeURIComponent(b.slug)}`;
  }

  function showNoBusiness(text) {
    els.loginView.hidden = false;
    document.body.classList.remove("is-loading");
    const panel = els.signinPanel;
    panel.replaceChildren(el("h1", "login-title", "This help page doesn't exist"), el("p", "login-text", text));
    const p = el("p", "login-text");
    const link = el("a", null, "set up a business");
    link.href = "/setup";
    p.append("Running a business? You can ", link, " and get your own help page.");
    panel.append(p);
  }

  if (narrow.matches) els.input.placeholder = "Ask a question";
  setPanel(!narrow.matches);
  fetch(`${API}/api/v1/businesses/${BUSINESS_SLUG ? encodeURIComponent(BUSINESS_SLUG) : "default"}`)
    .then(async (res) => {
      if (res.status === 404) {
        showNoBusiness(BUSINESS_SLUG ? "Check the link you were given." : "No business has been set up yet.");
        return;
      }
      if (!res.ok) throw new Error("business");
      const business = await res.json();
      applyBusiness(business);
      if (!business.open) {   // the owner hasn't confirmed their email yet
        showNoBusiness("This help page isn't open yet. Please check back soon.");
        els.signinPanel.querySelector(".login-title").textContent = `${business.name} isn't open yet`;
        return;
      }
      const me = await fetch(`${API}/api/v1/auth/me`);
      if (me.ok) showChat(await me.json()); else showLogin();
    })
    .catch(() => showLogin("Can't reach the server. Check that it's running, then reload the page."));
})();
