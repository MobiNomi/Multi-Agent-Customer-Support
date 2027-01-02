/* Setup panel: a business owner sees the dashboard, describes the business, manages help documents, customer
   words, imports orders and manages the team.
   Talks to /api/v1/setup/* with the staff console's session (owners only). */
(() => {
  "use strict";

  const API = window.ACME_API_BASE || "";
  const MAX_UPLOAD_BYTES = 150 * 1024;           // .md and .txt, read here
  const MAX_FILE_BYTES = 10 * 1024 * 1024;      // PDF and Word, read by the server
  const MAX_ORDER_BYTES = 5 * 1024 * 1024;      // orders files (CSV, Excel)
  const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
  const $ = (id) => document.getElementById(id);
  const els = {
    loginView: $("login-view"), setupView: $("setup-view"), actions: $("setup-actions"), main: $("setup-main"),
    brandName: $("brand-name"), ownerName: $("owner-name"), openChat: $("open-chat"), signOut: $("sign-out"),
    signinPanel: $("signin-panel"), signupPanel: $("signup-panel"), loginForm: $("login-form"), email: $("email"),
    password: $("password"), loginError: $("login-error"), loginNotice: $("login-notice"), loginSubmit: $("login-submit"),
    toSignupLine: $("to-signup-line"), toSignup: $("to-signup"), toSignin: $("to-signin"),
    demoAccounts: $("demo-accounts"), demoList: $("demo-list"), demoPassword: $("demo-password"),
    signupForm: $("signup-form"), signupError: $("signup-error"), signupSubmit: $("signup-submit"),
    suBusiness: $("su-business"), suSlug: $("su-slug"), suAbout: $("su-about"), suCurrency: $("su-currency"),
    suName: $("su-name"), suEmail: $("su-email"), suPassword: $("su-password"), slugPrefix: $("slug-prefix"),
    navLinks: [...document.querySelectorAll(".setup-nav a")], navDocs: $("nav-docs"), navTeam: $("nav-team"),
    navWords: $("nav-words"), navDash: $("nav-dashboard"), navOrders: $("nav-orders"),
  };
  const state = { me: null, overview: null, docs: null, team: null, section: "overview", slugEdited: false,
                  demoLoaded: false, editing: null, upload: null, words: null, missed: null, dashDays: 7,
                  orderFile: null, orderColumns: null, orderDateOrder: null, orderQuery: "" };
  const CURRENCIES = ["USD", "PKR", "EUR", "GBP", "AED", "SAR", "INR"];
  const TONE_LABELS = { friendly: "Friendly", formal: "Formal", brief: "Brief" };

  // ---------- helpers ----------

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }

  function button(text, className, onClick, type = "button") {
    const b = el("button", className, text);
    b.type = type;
    if (onClick) b.addEventListener("click", onClick);
    return b;
  }

  const timeFmt = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", year: "numeric" });
  function ago(iso) {
    if (!iso) return "never";
    const mins = Math.max(0, Math.round((Date.now() - new Date(iso).getTime()) / 60000));
    if (mins < 1) return "just now";
    if (mins < 60) return `${mins} min ago`;
    const hours = Math.round(mins / 60);
    if (hours < 24) return `${hours} h ago`;
    const days = Math.round(hours / 24);
    return days < 30 ? `${days} day${days === 1 ? "" : "s"} ago` : timeFmt.format(new Date(iso));
  }

  const chatUrl = () => `${window.location.origin}${state.overview.business.chat_path}`;

  function slugify(text) {
    return text.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 40).replace(/-+$/, "");
  }

  class SignedOut extends Error {}

  async function api(path, { method = "GET", body } = {}) {
    const res = await fetch(`${API}${path}`, {
      method,
      headers: body ? { "Content-Type": "application/json" } : undefined,
      body: body ? JSON.stringify(body) : undefined,
    });
    if (res.status === 401) { showLogin("Your session has ended. Sign in again to continue."); throw new SignedOut(); }
    let data = null;
    try { data = await res.json(); } catch { /* empty */ }
    const detail = data && typeof data.detail === "string" ? data.detail
      : (data && Array.isArray(data.detail) ? "Check the form: something is too long or missing." : null);
    return { ok: res.ok, status: res.status, data, detail };
  }

  function notice(container, text, tone = "done", { keep = false } = {}) {
    if (!keep) container.querySelectorAll(".setup-notice").forEach((n) => n.remove());
    const n = el("p", `setup-notice tone-${tone}`, text);
    n.setAttribute("role", tone === "stop" ? "alert" : "status");
    container.prepend(n);
    if (tone === "done") setTimeout(() => n.remove(), 6000);
    return n;
  }

  function sectionHead(title, text) {
    const head = el("header", "setup-head");
    head.append(el("h1", "setup-title", title));
    if (text) head.append(el("p", "setup-lead", text));
    return head;
  }

  function field(labelText, input, hint) {
    const wrap = el("div", "setup-field");
    const label = el("label", null, labelText);
    label.htmlFor = input.id;
    wrap.append(label, input);
    if (hint) {
      const h = el("p", "field-hint", hint);
      h.id = `${input.id}-hint`;
      input.setAttribute("aria-describedby", h.id);
      wrap.append(h);
    }
    return wrap;
  }

  function input(id, value = "", { type = "text", max, placeholder } = {}) {
    const i = el("input", "field");
    i.id = id; i.type = type; i.value = value || "";
    if (max) i.maxLength = max;
    if (placeholder) i.placeholder = placeholder;
    return i;
  }

  function textarea(id, value = "", rows = 3, max) {
    const t = el("textarea", "field");
    t.id = id; t.rows = rows; t.value = value || "";
    if (max) t.maxLength = max;
    return t;
  }

  function select(id, options, value) {
    const s = el("select", "field");
    s.id = id;
    for (const [v, text] of options) {
      const o = el("option", null, text);
      o.value = v;
      if (v === value) o.selected = true;
      s.append(o);
    }
    return s;
  }

  // ---------- signing in ----------

  function showLogin(note) {
    state.me = null;
    els.setupView.hidden = true;
    els.actions.hidden = true;
    els.loginView.hidden = false;
    document.body.classList.remove("is-loading");
    els.loginNotice.hidden = !note;
    els.loginNotice.textContent = note || "";
    els.password.value = "";
    showSignin();
    loadDemo();
    loadOptions();
  }

  function showSignin() {
    els.signupPanel.hidden = true;
    els.signinPanel.hidden = false;
    (els.email.value ? els.password : els.email).focus();
  }

  function showSignup() {
    els.signinPanel.hidden = true;
    els.signupPanel.hidden = false;
    els.signupError.hidden = true;
    els.suBusiness.focus();
  }

  function notOwner(me) {
    els.loginView.hidden = false;
    document.body.classList.remove("is-loading");
    els.signupPanel.hidden = true;
    els.signinPanel.replaceChildren(
      el("h1", "login-title", "Only owners can change the setup"),
      el("p", "login-text", `You're signed in as ${me.name}, a support agent at ${me.business_name}. Ask your owner `
        + "to give you the owner role, or go back to your work."));
    const back = el("a", "btn-primary btn-link", "Open the support console");
    back.href = "/staff";
    els.signinPanel.append(back);
  }

  async function signIn(email, password) {
    els.loginError.hidden = true;
    els.loginNotice.hidden = true;
    els.loginSubmit.disabled = true;
    els.loginSubmit.textContent = "Signing in";
    try {
      const res = await fetch(`${API}/api/v1/staff/login`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ email, password }),
      });
      let data = null;
      try { data = await res.json(); } catch { /* ignore */ }
      if (res.ok) { start(data.staff); return; }
      els.loginError.textContent = (data && data.detail) || "Sign-in failed on the server. Try again in a moment.";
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

  async function loadDemo() {
    if (state.demoLoaded) return;
    state.demoLoaded = true;
    try {
      const res = await fetch(`${API}/api/v1/demo/accounts`);
      if (!res.ok) return;
      const owners = (await res.json()).filter((a) => a.role === "owner");
      if (!owners.length) return;
      els.demoPassword.textContent = owners[0].password;
      for (const a of owners) {
        const b = el("button", "demo-account");
        b.type = "button";
        b.append(el("span", "demo-account-name", `Sign in as ${a.name}`),
                 el("span", "demo-account-meta", `Owner of ${a.business_name}, ${a.email}`));
        b.addEventListener("click", () => { els.email.value = a.email; els.password.value = a.password; signIn(a.email, a.password); });
        els.demoList.append(b);
      }
      els.demoAccounts.hidden = false;
    } catch { /* optional */ }
  }

  async function loadOptions() {
    try {
      const res = await fetch(`${API}/api/v1/auth/options`);
      if (res.ok) els.toSignupLine.hidden = !(await res.json()).business_signup_enabled;
    } catch { /* link stays hidden */ }
  }

  async function createBusiness() {
    els.signupError.hidden = true;
    const body = {
      business_name: els.suBusiness.value.trim(), slug: els.suSlug.value.trim() || null,
      about: els.suAbout.value.trim(), currency: els.suCurrency.value,
      owner_name: els.suName.value.trim(), email: els.suEmail.value.trim(), password: els.suPassword.value,
    };
    const problems = [];
    if (!body.business_name) problems.push("Enter the business name.");
    if (!body.owner_name) problems.push("Enter your name.");
    if (!EMAIL_RE.test(body.email)) problems.push("Enter an email address like name@example.com.");
    if (body.password.length < 8) problems.push("Use a password of at least 8 characters.");
    if (problems.length) { els.signupError.textContent = problems.join(" "); els.signupError.hidden = false; return; }
    els.signupSubmit.disabled = true;
    els.signupSubmit.textContent = "Creating";
    try {
      const res = await fetch(`${API}/api/v1/setup/signup`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      });
      let data = null;
      try { data = await res.json(); } catch { /* ignore */ }
      if (res.status === 201) {
        els.signupForm.reset();
        start(data.staff, data.email_confirmation_needed
          ? "Your business is ready. Confirm your email to open your help page, then work through the checklist."
          : "Your business is ready. Start with the checklist below.");
        return;
      }
      els.signupError.textContent = (data && typeof data.detail === "string" && data.detail)
        || "The business couldn't be created. Check the form and try again.";
      els.signupError.hidden = false;
    } catch {
      els.signupError.textContent = "Can't reach the server. Check that it's running, then try again.";
      els.signupError.hidden = false;
    } finally {
      els.signupSubmit.disabled = false;
      els.signupSubmit.textContent = "Create business";
    }
  }

  async function signOut() {
    try { await fetch(`${API}/api/v1/staff/logout`, { method: "POST" }); } catch { /* sign out locally */ }
    showLogin("You're signed out.");
  }

  // ---------- signed in ----------

  async function start(me, welcome) {
    if (me.role !== "owner") { notOwner(me); return; }
    state.me = me;
    try { state.outbox = (await fetch(`${API}/api/v1/dev/outbox`)).ok; } catch { state.outbox = false; }
    els.ownerName.textContent = me.name;
    els.loginView.hidden = true;
    els.setupView.hidden = false;
    els.actions.hidden = false;
    document.body.classList.remove("is-loading");
    await refreshOverview();
    go(sectionFromHash(), welcome);
  }

  async function refreshOverview() {
    const { ok, data } = await api("/api/v1/setup/business");
    if (!ok) return;
    state.overview = data;
    const b = data.business;
    els.brandName.textContent = b.name;
    document.title = `${b.name} setup`;
    els.openChat.href = b.chat_path;
    setCount(els.navDocs, data.progress.documents);
    setCount(els.navTeam, data.progress.team_members);
    setCount(els.navWords, data.progress.missed_searches);
    setCount(els.navDash, data.progress.to_review);
    setCount(els.navOrders, data.progress.orders);
  }

  function setCount(node, n) {
    node.textContent = n;
    node.classList.toggle("is-zero", !n);
  }

  function sectionFromHash() {
    const h = window.location.hash.replace("#", "");
    return ["overview", "dashboard", "profile", "knowledge", "orders", "words", "team"].includes(h) ? h : "overview";
  }

  function go(section, message, tone = "done") {
    state.section = section;
    state.editing = null;
    state.upload = null;          // leaving a file preview drops the files still waiting
    state.orderFile = null;       // ...and the orders file being checked
    state.orderColumns = null;
    state.orderDateOrder = null;
    for (const a of els.navLinks) a.setAttribute("aria-current", a.dataset.section === section ? "page" : "false");
    els.main.replaceChildren();
    if (section !== "overview") { const banner = confirmBanner(); if (banner) els.main.append(banner); }
    const render = { overview: renderOverview, dashboard: renderDashboard, profile: renderProfile,
                     knowledge: renderKnowledge, orders: renderOrders, words: renderWords, team: renderTeam }[section];
    Promise.resolve(render()).then(() => {
      if (message) notice(els.main, message, tone);
      els.main.scrollTop = 0;
    }).catch((err) => { if (!(err instanceof SignedOut)) notice(els.main, "Couldn't load this section. Try again.", "stop"); });
  }

  // ---------- overview ----------

  // Until the owner confirms their email, customers can't use the help page.
  function confirmBanner() {
    const p = state.overview.progress;
    if (p.email_confirmed) return null;
    const box = el("div", "setup-banner");
    box.setAttribute("role", "status");
    const text = el("p", null, `Your help page is closed until you confirm your email. We sent a link to ${state.me.email}. `);
    if (state.outbox) {
      const a = el("a", null, "Open the test outbox");
      a.href = "/dev/outbox"; a.target = "_blank"; a.rel = "noopener";
      text.append("Testing on your own computer? ", a, ".");
    }
    const again = button("Send the link again", "btn-quiet", async () => {
      again.disabled = true;
      const { ok, data, detail } = await api("/api/v1/setup/verification-email", { method: "POST" });
      again.disabled = false;
      if (ok) again.textContent = "Sent";
      else if (detail) text.append(el("strong", null, ` ${detail}`));
    });
    box.append(text, again);
    return box;
  }

  function renderOverview() {
    const { business: b, progress: p } = state.overview;
    const frag = document.createDocumentFragment();
    const banner = confirmBanner();
    if (banner) frag.append(banner);
    frag.append(sectionHead(`Set up ${b.name}`,
      "A few steps and your customers can get answers any time, from your own policies and orders, with your team approving anything that moves money."));

    const steps = [
      [p.profile_done, "Describe your business", p.profile_done
        ? `${b.bot_name} knows what you sell and greets customers your way.`
        : "Say what you sell and how the assistant should greet customers. It uses this to stay on topic.", "profile", p.profile_done ? "Edit profile" : "Describe it"],
      [p.documents > 0, "Add your help documents", p.documents
        ? `${p.documents} document${p.documents === 1 ? "" : "s"}. The assistant answers only from these, and says so when they don't cover a question.`
        : "Delivery, returns, payments, sizes, FAQs. Paste them, or upload PDF, Word or text files.", "knowledge", p.documents ? "Manage documents" : "Add documents"],
      [p.orders > 0, "Import your orders", p.orders
        ? `${plural(p.orders, "order")}. Customers can ask where their order is and sign in with its number. Upload again when statuses change.`
        : "Upload a CSV or Excel file of your orders (from Shopify, WooCommerce or your own sheet), so the assistant can answer \u201cwhere is my order?\u201d. Skip this if you don't take orders.",
        "orders", p.orders ? "Manage orders" : "Import orders"],
      [p.team_members > 1, "Invite your team", p.team_members > 1
        ? `${p.team_members} people can approve refunds and answer tickets in the console.`
        : "Add the people who will approve refunds and answer tickets. You can do it all yourself too.", "team", "Manage team"],
    ];
    const list = el("ol", "checklist");
    for (const [done, title, text, section, label] of steps) {
      const li = el("li", `check-item${done ? " is-done" : ""}`);
      const mark = el("span", "check-mark");
      mark.setAttribute("aria-hidden", "true");
      const body = el("div", "check-body");
      body.append(el("h2", null, title), el("p", null, text));
      const link = el("a", "btn-quiet", label);
      link.href = `#${section}`;
      li.append(mark, body, link);
      li.setAttribute("aria-label", `${title}: ${done ? "done" : "to do"}`);
      list.append(li);
    }
    const share = el("li", "check-item check-share");
    const mark = el("span", "check-mark");
    mark.setAttribute("aria-hidden", "true");
    const body = el("div", "check-body");
    body.append(el("h2", null, "Share your help page"),
      el("p", null, "Put this link on your website, Instagram bio or WhatsApp business profile."));
    const row = el("div", "share-row");
    const url = el("code", "share-url", chatUrl());
    const copy = button("Copy link", "btn-quiet", async () => {
      try { await navigator.clipboard.writeText(chatUrl()); copy.textContent = "Copied"; }
      catch { copy.textContent = "Select and copy"; }
      setTimeout(() => { copy.textContent = "Copy link"; }, 2000);
    });
    const open = el("a", "btn-quiet", "Open");
    open.href = b.chat_path; open.target = "_blank"; open.rel = "noopener";
    row.append(url, copy, open);
    body.append(row);
    share.append(mark, body);
    list.append(share);
    frag.append(list);

    if (p.to_review) {
      const look = el("p", "setup-foot setup-foot-alert",
        `${p.to_review} ${p.to_review === 1 ? "reply" : "replies"} couldn't help a customer. `);
      const see = el("a", null, "See them on your dashboard");
      see.href = "#dashboard";
      look.append(see, ".");
      frag.append(look);
    }
    if (p.missed_searches) {
      const missed = el("p", "setup-foot setup-foot-alert",
        `${p.missed_searches} customer search${p.missed_searches === 1 ? "" : "es"} found nothing in your documents. `);
      const fix = el("a", null, "See which words to add");
      fix.href = "#words";
      missed.append(fix, ".");
      frag.append(missed);
    }
    const stats = el("p", "setup-foot",
      `${p.customers} customer account${p.customers === 1 ? "" : "s"} so far. Refund requests and tickets arrive in the `);
    const consoleLink = el("a", null, "support console");
    consoleLink.href = "/staff";
    stats.append(consoleLink, ".");
    frag.append(stats);
    els.main.append(frag);
  }

  // ---------- business profile ----------

  function renderProfile() {
    const b = state.overview.business;
    const form = el("form", "setup-form");
    form.noValidate = true;
    const name = input("bp-name", b.name, { max: 80 });
    const bot = input("bp-bot", b.bot_name, { max: 40 });
    const about = textarea("bp-about", b.about, 3, 600);
    about.placeholder = "Online clothing store in Lahore: lawn suits, kurtas and dupattas, cash on delivery across Pakistan.";
    const greeting = textarea("bp-greeting", b.greeting, 2, 300);
    greeting.placeholder = `Hi! I'm ${b.bot_name}. Ask me about your order, delivery or returns.`;
    const email = input("bp-email", b.support_email || "", { type: "email", max: 254, placeholder: "help@yourshop.com" });
    const currency = select("bp-currency", CURRENCIES.map((c) => [c, c]), b.currency);

    const tones = el("fieldset", "tone-group");
    tones.append(el("legend", null, "How should it talk?"));
    for (const [key, desc] of Object.entries(state.overview.tones)) {
      const label = el("label", "tone-option");
      const radio = el("input");
      radio.type = "radio"; radio.name = "tone"; radio.value = key; radio.checked = key === b.tone;
      const text = el("span", "tone-text");
      text.append(el("strong", null, TONE_LABELS[key] || key), el("span", null, desc));
      label.append(radio, text);
      tones.append(label);
    }

    const save = button("Save profile", "btn-primary", null, "submit");
    const link = el("p", "field-hint", `Help page link: ${b.chat_path} (fixed when the business was created).`);
    form.append(
      field("Business name", name),
      field("Assistant's name", bot, "What customers see it called."),
      field("What you sell", about, "One or two sentences. The assistant uses this to tell your questions from unrelated ones."),
      tones,
      field("Greeting", greeting, "The first thing customers read on your help page."),
      field("Support email", email, "Optional. The assistant can mention it."),
      field("Currency", currency, "Used for amounts in refunds and orders."),
      signInOptions(b), link, save);
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      save.disabled = true;
      const tone = form.querySelector("input[name=tone]:checked");
      const { ok, data, detail } = await api("/api/v1/setup/business", { method: "PUT", body: {
        name: name.value, bot_name: bot.value, about: about.value, greeting: greeting.value,
        support_email: email.value, currency: currency.value, tone: tone ? tone.value : undefined,
        guest_chat: $("bp-guests").checked, code_sign_in: $("bp-codes").checked } }).finally(() => { save.disabled = false; });
      if (!ok) { notice(form, detail || "Couldn't save. Try again.", "stop"); return; }
      state.overview = data;
      els.brandName.textContent = data.business.name;
      notice(form, "Saved. The assistant uses this from the next customer message.");
    });
    els.main.append(sectionHead("Business profile", "Who the assistant works for and how it talks."), form);
    name.focus();
  }

  // How customers can start chatting: as a guest (documents only), with an order number and an emailed code,
  // or with a password (always on).
  function signInOptions(b) {
    const box = el("fieldset", "signin-options");
    box.append(el("legend", null, "How customers start chatting"));
    const option = (id, checked, title, hint) => {
      const row = el("label", "check-row");
      const cb = el("input");
      cb.type = "checkbox";
      cb.id = id;
      cb.checked = checked;
      const text = el("span");
      text.append(el("strong", null, title), el("span", "field-hint", hint));
      row.append(cb, text);
      return row;
    };
    box.append(
      option("bp-guests", b.guest_chat !== false, "Ask a question without an account",
        "Visitors get answers from your documents. They can't see or change any order until they verify."),
      option("bp-codes", b.code_sign_in !== false, "Sign in with an order number",
        "Customers type an order number and their email, and get a 6-digit code by email. Needs email sending set up."),
      el("p", "field-hint", "Signing in with a password always works."));
    return box;
  }

  // ---------- help documents ----------

  async function loadDocs() {
    const { ok, data } = await api("/api/v1/setup/knowledge");
    if (ok) { state.docs = data; setCount(els.navDocs, data.documents.length); }
    return ok;
  }

  async function renderKnowledge() {
    await loadDocs();
    const wrap = el("div", "docs");
    wrap.append(sectionHead("Help documents",
      "The assistant answers only from these. When they don't cover a question, it says so and offers a person, so keep prices and policies current."));

    const tools = el("div", "docs-tools");
    const add = button("Add document", "btn-primary btn-inline", () => openEditor(null));
    const fileInput = el("input");
    fileInput.type = "file";
    fileInput.accept = ".pdf,.docx,.md,.txt,application/pdf,application/vnd.openxmlformats-officedocument.wordprocessingml.document,text/plain,text/markdown";
    fileInput.multiple = true;
    fileInput.className = "sr-only"; fileInput.id = "doc-files";
    const upload = el("label", "btn-quiet", "Upload files (PDF, Word, .txt)");
    upload.htmlFor = "doc-files";
    upload.tabIndex = 0;
    upload.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); fileInput.click(); } });
    fileInput.addEventListener("change", () => uploadFiles([...fileInput.files]).finally(() => { fileInput.value = ""; }));
    tools.append(add, upload, fileInput);
    wrap.append(tools);

    wrap.append(searchTester());
    wrap.append(docTable());
    els.main.append(wrap);
  }

  function docTable() {
    const docs = state.docs.documents;
    if (!docs.length) {
      const empty = el("div", "docs-empty");
      empty.append(el("h2", null, "No documents yet"),
        el("p", null, "Start with the questions customers ask most: delivery times and charges, returns and exchanges, payment methods, and how to reach a person."));
      return empty;
    }
    const table = el("table", "docs-table");
    const head = el("thead");
    const hr = el("tr");
    for (const h of ["Document", "Category", "Words", "Last updated"]) hr.append(el("th", null, h));
    head.append(hr);
    const body = el("tbody");
    for (const d of docs) {
      const tr = el("tr");
      const title = el("td");
      const open = button(d.title, "link-button doc-open", () => openEditor(d.doc_id));
      title.append(open);
      if (d.stale) title.append(" ", el("span", "pill tone-wait", "Check: over 90 days old"));
      const updated = el("td", "doc-updated", `${ago(d.updated_at)}${d.updated_by ? ` by ${d.updated_by}` : ""}`);
      tr.append(title, el("td", null, d.category), el("td", "num", d.words.toLocaleString()), updated);
      body.append(tr);
    }
    table.append(head, body);
    return table;
  }

  function searchTester() {
    const box = el("form", "search-test");
    box.noValidate = true;
    box.append(el("h2", null, "Test a question"),
      el("p", "field-hint", "Type a question the way a customer would. You'll see which parts of your documents the assistant would read (no AI call, no cost)."));
    const row = el("div", "search-row");
    const q = input("search-q", "", { max: 300, placeholder: "How long does delivery take to Multan?" });
    q.setAttribute("aria-label", "Customer question");
    const go = button("Search", "btn-quiet", null, "submit");
    row.append(q, go);
    const out = el("div", "search-results");
    out.setAttribute("aria-live", "polite");
    box.append(row, out);
    box.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (e.target !== box) return;        // a word fix form inside the results
      if (!q.value.trim()) { q.focus(); return; }
      go.disabled = true;
      const { ok, data, detail } = await api("/api/v1/setup/knowledge/search", { method: "POST", body: { query: q.value.trim() } })
        .finally(() => { go.disabled = false; });
      out.replaceChildren();
      if (!ok) { out.append(el("p", "form-error", detail || "Search failed.")); return; }
      out.append(el("p", data.results.length ? "muted" : "search-miss", data.note));
      if (data.also_searched.length) {
        out.append(el("p", "search-also", `Also searched for ${data.also_searched
          .map((a) => `"${a.added}" (for ${a.word})`).join(", ")}.`));
      }
      if (data.unknown_words.length) {
        out.append(wordChips(data.unknown_words, data.results.length ? "Not in your documents:" : "Your documents never use:",
          (note, tone) => { notice(box, note, tone, { keep: true }); refreshOverview(); box.requestSubmit(); }));
      }
      for (const r of data.results) {
        const hit = el("div", "search-hit");
        hit.append(el("p", "search-source", r.source.split(" > ").join(" › ")), el("p", "search-text", r.text));
        out.append(hit);
      }
    });
    return box;
  }

  // ---------- dashboard ----------

  // Outcomes in a fixed order (bottom to top in the chart), with validated categorical colours 1 to 3.
  const OUTCOMES = [
    { key: "answered", name: "Answered", cls: "s1" },
    { key: "no_answer", name: "Couldn't answer", cls: "s2" },
    { key: "handoff", name: "Handed to your team", cls: "s3" },
  ];
  const DESK_NAMES = { billing_agent: "Orders & billing", technical_agent: "Technical", general_agent: "General",
                       human_escalation: "Support team", guardrail: "Safety check" };
  const numFmt = new Intl.NumberFormat();
  const pct = (x) => (x == null ? "–" : `${Math.round(x * 100)}%`);
  const plural = (n, one, many = `${one}s`) => `${numFmt.format(n)} ${n === 1 ? one : many}`;
  const dayOf = (iso) => new Date(`${iso}T00:00:00`);
  const longDay = new Intl.DateTimeFormat(undefined, { weekday: "long", day: "numeric", month: "long" });
  const weekDay = new Intl.DateTimeFormat(undefined, { weekday: "short", day: "numeric" });
  const monthDay = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short" });

  async function renderDashboard() {
    const days = state.dashDays;
    const tz = -new Date().getTimezoneOffset();
    const [d, un, bad] = await Promise.all([
      api(`/api/v1/setup/dashboard?days=${days}&tz=${tz}`),
      api("/api/v1/setup/dashboard/replies?kind=unanswered"),
      api("/api/v1/setup/dashboard/replies?kind=not_helpful"),
    ]);
    if (!d.ok || !un.ok || !bad.ok) throw new Error("Couldn't load the dashboard");
    const data = d.data;
    const wrap = el("div", "dash");
    wrap.append(sectionHead("Dashboard",
      "How your assistant is doing, what customers think of its answers, and what to fix next. Counting started with version 2.6."));
    wrap.append(periodPicker(days));
    const anything = data.questions + data.blocked + data.small_talk;
    if (anything) {
      wrap.append(headline(data), dayChart(data));
    } else {
      wrap.append(el("p", "words-empty",
        `No customer messages in the last ${days} days. Share your help page link (see Overview) and the numbers appear here.`));
    }
    wrap.append(reviewBox(un.data, bad.data, data.missed_searches));
    if (anything) wrap.append(breakdown(data));
    wrap.append(weeklyBox(data.weekly_email));
    els.main.append(wrap);
  }

  function periodPicker(days) {
    const bar = el("div", "dash-filters");
    const group = el("div", "segmented");
    group.setAttribute("role", "group");
    group.setAttribute("aria-label", "Period");
    for (const n of [7, 30, 90]) {
      const b = button(`Last ${n} days`, "segment", () => { if (n !== state.dashDays) { state.dashDays = n; go("dashboard"); } });
      b.setAttribute("aria-pressed", String(n === days));
      group.append(b);
    }
    bar.append(group);
    return bar;
  }

  function tile(label, value, note) {
    const t = el("div", "tile");
    t.append(el("p", "tile-label", label), el("p", "tile-value", value));
    if (note) t.append(el("p", "tile-note", note));
    return t;
  }

  function headline(d) {
    const box = el("section", "dash-top");
    box.setAttribute("aria-label", "Summary");
    const hero = el("div", "dash-hero");
    hero.append(el("p", "hero-value", pct(d.answered_share)),
      el("p", "hero-label", d.questions
        ? `of ${plural(d.questions, "question")} answered by the assistant`
        : "No questions in this period, only greetings or blocked messages"));
    const before = d.previous.answered_share;
    if (d.answered_share != null && before != null) {
      const points = Math.round((d.answered_share - before) * 100);
      const delta = el("p", `delta${points > 0 ? " is-up" : points < 0 ? " is-down" : ""}`);
      if (points) {
        const arrow = el("span", "delta-icon", points > 0 ? "▲" : "▼");
        arrow.setAttribute("aria-hidden", "true");
        delta.append(arrow, " ");
      }
      delta.append(points ? `${Math.abs(points)} point${Math.abs(points) === 1 ? "" : "s"} ${points > 0 ? "higher" : "lower"} than the ${d.days} days before (${pct(before)})`
        : `Same as the ${d.days} days before`);
      hero.append(delta);
    } else if (d.answered_share != null) {
      hero.append(el("p", "delta", `No questions in the ${d.days} days before to compare with.`));
    }
    const diff = d.questions - d.previous.questions;
    const rated = d.ratings.helpful + d.ratings.not_helpful;
    const tiles = el("div", "dash-tiles");
    tiles.append(
      tile("Questions", numFmt.format(d.questions),
        !d.previous.questions ? `None in the ${d.days} days before`
          : `${diff === 0 ? "Same as" : `${diff > 0 ? "+" : "−"}${numFmt.format(Math.abs(diff))} vs`} the ${d.days} days before`),
      tile("Couldn't answer", numFmt.format(d.no_answer), d.questions ? `${pct(d.no_answer / d.questions)} of questions` : null),
      tile("Handed to your team", numFmt.format(d.handoff), d.questions ? `${pct(d.handoff / d.questions)} of questions` : null),
      tile("Rated helpful", rated ? pct(d.ratings.helpful / rated) : "–",
        rated ? `${numFmt.format(d.ratings.helpful)} of ${plural(rated, "rating")}` : "No ratings yet"),
    );
    box.append(hero, tiles);
    return box;
  }

  function niceScale(max) {
    if (max <= 4) return { top: 4, step: 1 };
    const rough = max / 4;
    const mag = 10 ** Math.floor(Math.log10(rough));
    const n = rough / mag;
    const step = (n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10) * mag;
    return { top: Math.ceil(max / step) * step, step };
  }

  // Stacked columns, one per day (HTML, so text stays sharp at any width). Hover or focus a day for its
  // numbers; the table view has every value without hovering.
  function dayChart(d) {
    const rows = d.per_day;
    const box = el("section", "dash-card");
    const title = el("h2", "dash-card-title", "Questions per day");
    title.id = "chart-title";
    box.setAttribute("aria-labelledby", title.id);
    const legend = el("ul", "chart-legend");
    for (const o of OUTCOMES) {
      const li = el("li");
      const key = el("span", `key ${o.cls}`);
      key.setAttribute("aria-hidden", "true");
      li.append(key, o.name);
      legend.append(li);
    }
    const totals = rows.map((r) => r.answered + r.no_answer + r.handoff);
    const { top, step } = niceScale(Math.max(0, ...totals));
    const chart = el("div", "chart");
    const plot = el("div", "chart-plot");
    for (let v = 0; v <= top; v += step) {
      const g = el("div", "chart-grid");
      g.style.bottom = `${(v / top) * 100}%`;
      g.append(el("span", "chart-tick", numFmt.format(v)));
      plot.append(g);
    }
    const cols = el("div", "chart-cols");
    const tip = el("div", "chart-tip");
    tip.hidden = true;
    const labels = el("div", "chart-xlabels");
    labels.setAttribute("aria-hidden", "true");
    const every = rows.length <= 7 ? 1 : 7;
    rows.forEach((r, i) => {
      const col = el("div", "chart-col");
      col.tabIndex = 0;
      col.setAttribute("role", "img");
      col.setAttribute("aria-label", `${longDay.format(dayOf(r.date))}: ${r.answered} answered, ${r.no_answer} couldn't answer, ${r.handoff} handed to your team`);
      if (totals[i]) {
        const stack = el("div", "chart-stack");
        stack.style.height = `${(totals[i] / top) * 100}%`;
        for (const o of OUTCOMES) {
          if (!r[o.key]) continue;
          const seg = el("div", `seg ${o.cls}`);
          seg.style.flex = `${r[o.key]} 1 0px`;
          stack.append(seg);
        }
        col.append(stack);
      }
      const show = () => {
        tip.replaceChildren(el("p", "tip-date", longDay.format(dayOf(r.date))));
        for (const o of [...OUTCOMES].reverse()) {
          const line = el("p", "tip-row");
          const key = el("span", `tip-key ${o.cls}`);
          key.setAttribute("aria-hidden", "true");
          line.append(key, el("strong", null, numFmt.format(r[o.key])), ` ${o.name.toLowerCase()}`);
          tip.append(line);
        }
        tip.hidden = false;
        // Beside the column, never over it: to the right, or to the left near the right edge.
        const right = col.offsetLeft + col.offsetWidth / 2 + 16;
        const left = col.offsetLeft + col.offsetWidth / 2 - 16 - tip.offsetWidth;
        tip.style.left = `${right + tip.offsetWidth <= cols.offsetWidth || left < 0 ? Math.max(0, Math.min(right, cols.offsetWidth - tip.offsetWidth)) : left}px`;
      };
      const hide = () => { tip.hidden = true; };
      col.addEventListener("pointerenter", show);
      col.addEventListener("focus", show);
      col.addEventListener("pointerleave", hide);
      col.addEventListener("blur", hide);
      cols.append(col);
      const date = dayOf(r.date);
      labels.append(el("span", "chart-x", (rows.length - 1 - i) % every === 0
        ? (rows.length <= 7 ? weekDay : monthDay).format(date) : ""));
    });
    cols.append(tip);
    plot.append(cols);
    chart.append(plot, labels);

    const table = el("table", "chart-table");
    table.hidden = true;
    const thead = el("thead");
    const hr = el("tr");
    for (const h of ["Day", ...OUTCOMES.map((o) => o.name), "Total"]) hr.append(el("th", null, h));
    thead.append(hr);
    const tbody = el("tbody");
    rows.forEach((r, i) => {
      const tr = el("tr");
      tr.append(el("td", null, monthDay.format(dayOf(r.date))), ...OUTCOMES.map((o) => el("td", null, numFmt.format(r[o.key]))),
        el("td", null, numFmt.format(totals[i])));
      tbody.append(tr);
    });
    table.append(thead, tbody);
    const toggle = button("Show as a table", "link-button", () => {
      table.hidden = !table.hidden;
      toggle.textContent = table.hidden ? "Show as a table" : "Hide the table";
      toggle.setAttribute("aria-expanded", String(!table.hidden));
    });
    toggle.setAttribute("aria-expanded", "false");
    const foot = el("p", "dash-card-foot");
    foot.append(toggle);
    box.append(title, legend, chart, foot, table);
    return box;
  }

  function reviewBox(unanswered, notHelpful, missed) {
    const box = el("section", "dash-card");
    box.id = "review";
    const title = el("h2", "dash-card-title", "Replies to look at");
    box.setAttribute("aria-labelledby", "review-title");
    title.id = "review-title";
    box.append(title, el("p", "field-hint",
      "From the last 90 days. Fix one by adding a document, or a word your customers use, then mark it done."));
    if (missed) {
      const line = el("p", "dash-card-foot");
      line.append(`Also: ${plural(missed, "customer search", "customer searches")} found nothing in your documents. `);
      const a = el("a", null, "See which words to add");
      a.href = "#words";
      line.append(a, ".");
      box.append(line);
    }
    if (!unanswered.length && !notHelpful.length) {
      box.append(el("p", "words-empty", "Nothing to look at. Replies the assistant couldn't answer, and replies customers rate not helpful, show up here."));
      return box;
    }
    box.append(reviewGroup("Couldn't answer", unanswered, box), reviewGroup("Rated not helpful", notHelpful, box));
    return box;
  }

  function reviewGroup(name, items, box) {
    const group = el("div", "review-group");
    const h = el("h3", null, name);
    h.tabIndex = -1;
    const count = el("span", `count${items.length ? "" : " is-zero"}`, String(items.length));
    h.append(" ", count);
    group.append(h);
    if (!items.length) {
      group.append(el("p", "review-none", "None."));
      return group;
    }
    const list = el("ul", "review-list");
    for (const item of items) {
      const li = el("li", "review-item");
      li.dataset.turn = item.turn_id;
      li.append(el("p", "review-q", item.question ? `“${item.question}”` : "(The customer deleted their account.)"));
      if (item.reply) {
        const a = el("p", "review-a");
        a.append(el("span", "review-who", "Reply: "), item.reply.length > 260 ? `${item.reply.slice(0, 260)}…` : item.reply);
        li.append(a);
      }
      if (item.comment) li.append(el("p", "review-comment", `Customer's note: “${item.comment}”`));
      const foot = el("div", "review-foot");
      foot.append(el("p", "review-meta", `${DESK_NAMES[item.desk] || "Assistant"} · ${ago(item.created_at)}`));
      const actions = el("div", "review-actions");
      if (item.can_open) {
        const open = button("Open chat", "btn-quiet btn-small", () => openChat(item.turn_id, open, box));
        actions.append(open);
      }
      const done = button("Mark as done", "btn-quiet btn-small", async () => {
        done.disabled = true;
        const { ok, detail } = await api(`/api/v1/setup/dashboard/replies/${item.turn_id}/reviewed`, { method: "POST" });
        if (!ok) { done.disabled = false; notice(box, detail || "Couldn't save that. Try again.", "stop", { keep: true }); return; }
        for (const node of box.querySelectorAll(`.review-item[data-turn="${item.turn_id}"]`)) {
          const groupNode = node.closest(".review-group");
          node.remove();
          const left = groupNode.querySelectorAll(".review-item").length;
          setCount(groupNode.querySelector(".count"), left);
          if (!left) groupNode.querySelector(".review-list").replaceWith(el("p", "review-none", "None."));
        }
        await refreshOverview();
        h.focus();                     // the button is gone: keep keyboard users in this list
      });
      done.setAttribute("aria-label", `Mark “${(item.question || "this reply").slice(0, 60)}” as done`);
      actions.append(done);
      foot.append(actions);
      li.append(foot);
      list.append(li);
    }
    group.append(list);
    return group;
  }

  async function openChat(turnId, opener, box) {
    opener.disabled = true;
    const { ok, data, detail } = await api(`/api/v1/setup/dashboard/replies/${turnId}/chat`).finally(() => { opener.disabled = false; });
    if (!ok) { notice(box, detail || "Couldn't open that chat.", "stop", { keep: true }); return; }
    const dlg = el("dialog", "chat-dialog");
    const head = el("div", "chat-dialog-head");
    const h = el("h2", null, `Chat with ${data.customer || "a customer"}`);
    h.id = "chat-dialog-title";
    dlg.setAttribute("aria-labelledby", h.id);
    const close = button("Close", "btn-quiet btn-small", () => dlg.close());
    head.append(h, close);
    const log = el("ol", "chat-dialog-log");
    data.messages.forEach((m, i) => {
      const li = el("li", `chat-line role-${m.role}${i === data.highlight ? " is-highlight" : ""}`);
      const who = m.role === "customer" ? (data.customer || "Customer") : m.role === "support" ? `Support team${m.author ? ` · ${m.author}` : ""}` : "Assistant";
      li.append(el("span", "who", i === data.highlight ? `${who} · this reply` : who), m.content);
      log.append(li);
    });
    dlg.append(head, log, el("p", "chat-dialog-note", "Read only. To write to this customer, open their ticket in the support console."));
    document.body.append(dlg);
    dlg.addEventListener("close", () => { dlg.remove(); opener.focus(); });
    dlg.showModal();
    close.focus();
    dlg.querySelector(".is-highlight")?.scrollIntoView({ block: "center" });
  }

  function miniCard(title, rows, footNode) {
    const card = el("section", "dash-card");
    card.append(el("h2", "dash-card-title", title));
    const dl = el("dl", "mini");
    for (const [label, value] of rows) dl.append(el("dt", null, label), el("dd", null, value));
    card.append(dl);
    if (footNode) card.append(footNode);
    return card;
  }

  function breakdown(d) {
    const grid = el("div", "dash-grid");
    const consoleLine = el("p", "dash-card-foot");
    const link = el("a", null, "Open the support console");
    link.href = "/staff";
    consoleLine.append(link);
    grid.append(
      miniCard("Who answered", [
        ["Orders & billing desk", numFmt.format(d.desks.billing_agent)],
        ["Technical desk", numFmt.format(d.desks.technical_agent)],
        ["General desk", numFmt.format(d.desks.general_agent)],
        ["Your team", numFmt.format(d.handoff)],
      ]),
      miniCard("Refunds", [
        ["Asked for by customers", numFmt.format(d.refunds.asked)],
        ["Approved", `${numFmt.format(d.refunds.approved)} (${d.refunds.approved_amount})`],
        ["Declined", numFmt.format(d.refunds.declined)],
        ["Waiting for your team", numFmt.format(d.refunds.waiting)],
      ], consoleLine),
      miniCard("Safety checks", [
        ["Messages stopped", numFmt.format(d.safety.stopped)],
        ["Private numbers hidden", numFmt.format(d.safety.hidden_numbers)],
        ["Replies corrected", numFmt.format(d.safety.replies_corrected)],
      ]),
      miniCard("Activity", [
        ["Chats", numFmt.format(d.chats)],
        ["Signed-in customers", numFmt.format(d.customers)],
        ["Guests (no account)", numFmt.format(d.guests || 0)],
        ["Guests asked to verify", numFmt.format(d.asked_to_verify || 0)],
        ["Greetings and small talk", numFmt.format(d.small_talk)],
        ["Typical time to answer", d.typical_reply_seconds == null ? "–" : `${d.typical_reply_seconds} s`],
      ]),
    );
    return grid;
  }

  function weeklyBox(w) {
    const box = el("section", "dash-card");
    box.setAttribute("aria-labelledby", "weekly-title");
    const title = el("h2", "dash-card-title", "Weekly summary email");
    title.id = "weekly-title";
    box.append(title, el("p", "field-hint",
      "Every 7 days the owners get these numbers and the questions the assistant couldn't answer, by email. Weeks without questions are skipped."));
    const row = el("label", "switch-row");
    const sw = el("input");
    sw.type = "checkbox";
    sw.setAttribute("role", "switch");
    sw.checked = w.on;
    const status = el("span", null, w.on ? "On" : "Off");
    row.append(sw, status);
    const when = el("p", "dash-card-foot");
    const next = w.last_sent ? new Date(new Date(w.last_sent).getTime() + 7 * 864e5) : null;
    when.textContent = !w.on ? "Turned off." : next ? `Next one around ${monthDay.format(next)}.` : "The first one goes out a week after the app starts.";
    sw.addEventListener("change", async () => {
      sw.disabled = true;
      const { ok, detail } = await api("/api/v1/setup/dashboard/weekly-email", { method: "PUT", body: { on: sw.checked } })
        .finally(() => { sw.disabled = false; });
      if (!ok) { sw.checked = !sw.checked; notice(box, detail || "Couldn't save that. Try again.", "stop", { keep: true }); return; }
      status.textContent = sw.checked ? "On" : "Off";
      when.textContent = sw.checked ? (next ? `Next one around ${monthDay.format(next)}.` : "The first one goes out a week after the app starts.") : "Turned off.";
      notice(box, sw.checked ? "The weekly email is on." : "The weekly email is off.", "done", { keep: true });
    });
    const sendNow = button("Email me this summary now", "btn-quiet", async () => {
      sendNow.disabled = true;
      const { ok, data, detail } = await api("/api/v1/setup/dashboard/weekly-email/send", { method: "POST" })
        .finally(() => { sendNow.disabled = false; });
      if (!ok) { notice(box, detail || "Couldn't send it. Try again.", "stop", { keep: true }); return; }
      notice(box, data.note, data.status === "sent" ? "done" : "wait", { keep: true });
    });
    box.append(row, when, sendNow);
    return box;
  }

  // ---------- customer words ----------

  // Clickable words a search used that the documents don't. Clicking one opens a one-line form:
  // "When customers say <word>, search for <the documents' word>". `onSaved(note, tone)` runs after saving.
  function wordChips(words, label, onSaved) {
    const wrap = el("div", "word-chips");
    const row = el("div", "word-chip-row");
    row.append(el("span", "preview-label", label));
    const slot = el("div", "word-fix-slot");
    for (const w of words) {
      const chip = button(w, "word-chip", () => {
        row.querySelectorAll(".word-chip").forEach((c) => c.setAttribute("aria-pressed", String(c === chip)));
        slot.replaceChildren(wordFix(w, onSaved, () => {
          slot.replaceChildren();
          chip.setAttribute("aria-pressed", "false");
          chip.focus();
        }));
        slot.querySelector("input[data-role=document]").focus();
      });
      chip.setAttribute("aria-pressed", "false");
      chip.title = `Tell the assistant what your documents call "${w}"`;
      row.append(chip);
    }
    wrap.append(row, slot);
    return wrap;
  }

  function wordFix(word, onSaved, onCancel) {
    const form = el("form", "word-fix");
    form.noValidate = true;
    const n = (state.fixCount = (state.fixCount || 0) + 1);
    const said = input(`fix-said-${n}`, word, { max: 40 });
    const means = input(`fix-means-${n}`, "", { max: 60, placeholder: "e.g. vehicle" });
    means.dataset.role = "document";
    const saidLabel = el("label", null, "When customers say");
    saidLabel.htmlFor = said.id;
    const meansLabel = el("label", null, "search your documents for");
    meansLabel.htmlFor = means.id;
    const save = button("Save", "btn-quiet btn-small", null, "submit");
    const cancel = button("Cancel", "link-button", onCancel);
    const err = el("p", "form-error");
    err.hidden = true;
    err.setAttribute("role", "alert");
    form.append(saidLabel, said, meansLabel, means, save, cancel, err);
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (!means.value.trim()) { err.textContent = "Type the word your documents use for it."; err.hidden = false; means.focus(); return; }
      save.disabled = true;
      const { ok, data, detail } = await api("/api/v1/setup/words", { method: "POST",
        body: { customer_words: said.value, document_words: means.value } }).finally(() => { save.disabled = false; });
      if (!ok) { err.textContent = detail || "Couldn't save. Try again."; err.hidden = false; return; }
      onSaved(data.note, data.rule.in_documents ? "done" : "wait");
    });
    return form;
  }

  async function renderWords() {
    const [w, m] = await Promise.all([api("/api/v1/setup/words"), api("/api/v1/setup/missed")]);
    if (!w.ok || !m.ok) throw new Error("Couldn't load customer words");
    state.words = w.data;
    state.missed = m.data;
    setCount(els.navWords, m.data.searches.length);
    const wrap = el("div", "words");
    wrap.append(sectionHead("Customer words",
      `The assistant finds answers by the words in your documents, so a customer who writes "car" won't find a page that says "vehicle". Tell it which words mean the same thing.`));
    wrap.append(missedBox(), rulesBox());
    els.main.append(wrap);
  }

  function boxHead(title, count) {
    const head = el("div", "words-head");
    const h = el("h2", null, title);
    if (count != null) h.append(" ", el("span", `count${count ? "" : " is-zero"}`, String(count)));
    head.append(h);
    return head;
  }

  function missedBox() {
    const searches = state.missed.searches;
    const box = el("section", "words-box words-missed");
    box.setAttribute("aria-label", "Searches that found nothing");
    box.append(boxHead("Searches that found nothing", searches.length),
      el("p", "field-hint", `What the assistant searched for customers in the last ${state.missed.days} days that found nothing in your documents. Click a word to say what your documents call it. If your documents don't cover the question at all, add a document.`));
    if (!searches.length) {
      box.append(el("p", "words-empty", "Nothing here right now. When a customer's question finds nothing in your documents, it shows up here."));
      return box;
    }
    const list = el("ul", "missed-list");
    for (const m of searches) list.append(missedRow(m));
    const hideAll = button("Hide all", "link-button", async () => {
      if (hideAll.dataset.armed !== "1") { hideAll.dataset.armed = "1"; hideAll.textContent = "Press again to hide all"; return; }
      const { ok, detail } = await api("/api/v1/setup/missed/dismiss-all", { method: "POST" });
      if (!ok) { notice(box, detail || "Couldn't hide them. Try again.", "stop", { keep: true }); return; }
      await refreshOverview();
      go("words", "Hidden. New searches that find nothing will still show up here.");
    });
    const foot = el("p", "words-foot");
    foot.append(hideAll);
    box.append(list, foot);
    return box;
  }

  function missedRow(m) {
    const li = el("li", "missed-item");
    const top = el("div", "missed-top");
    const text = el("div", "missed-text");
    text.append(el("p", "missed-query", `“${m.query}”`),
      el("p", "missed-meta", `${m.times} time${m.times === 1 ? "" : "s"} · last ${ago(m.last_seen)}`));
    const hide = button("Hide", "btn-quiet btn-small", async () => {
      hide.disabled = true;
      const { ok, detail } = await api(`/api/v1/setup/missed/${m.id}/dismiss`, { method: "POST" });
      if (!ok) { hide.disabled = false; notice(li, detail || "Couldn't hide it.", "stop"); return; }
      li.remove();
      await refreshOverview();
      if (!document.querySelector(".missed-item")) go("words");
    });
    hide.setAttribute("aria-label", `Hide “${m.query}”`);
    top.append(text, hide);
    li.append(top, wordChips(m.words, "Not in your documents:", async (note, tone) => {
      await refreshOverview();
      go("words", note, tone);
    }));
    return li;
  }

  function rulesBox() {
    const { rules, built_in: builtIn, max_rules: max } = state.words;
    const box = el("section", "words-box");
    box.setAttribute("aria-label", "Words that mean the same");
    box.append(boxHead("Words that mean the same", null),
      el("p", "field-hint", `When a customer's search uses a word on the left, the assistant also looks for the word on the right. Small differences don't matter: "cars" matches "car". Up to ${max} rules.`));

    const form = el("form", "word-form");
    form.noValidate = true;
    const said = input("wf-said", "", { max: 600, placeholder: "car, gari, automobile" });
    const means = input("wf-means", "", { max: 60, placeholder: "vehicle" });
    const save = button("Add", "btn-primary btn-inline", null, "submit");
    const cancel = button("Cancel", "btn-quiet", () => reset());
    cancel.hidden = true;
    const row = el("div", "word-form-row");
    const arrow = el("span", "word-arrow", "→");
    arrow.setAttribute("aria-hidden", "true");
    row.append(field("Customers say", said, "Separate words with commas. Short phrases work too, like kab milega."),
      arrow, field("Your documents say", means), save, cancel);
    form.append(row);
    let editing = null;
    function reset() {
      editing = null;
      said.value = ""; means.value = "";
      save.textContent = "Add";
      cancel.hidden = true;
      form.classList.remove("is-editing");
    }
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!said.value.trim()) { notice(form, "Type at least one word customers use.", "stop"); said.focus(); return; }
      if (!means.value.trim()) { notice(form, "Type the word your documents use.", "stop"); means.focus(); return; }
      save.disabled = true;
      const path = editing ? `/api/v1/setup/words/${editing}` : "/api/v1/setup/words";
      const { ok, data, detail } = await api(path, { method: editing ? "PUT" : "POST",
        body: { customer_words: said.value, document_words: means.value } }).finally(() => { save.disabled = false; });
      if (!ok) { notice(form, detail || "Couldn't save. Try again.", "stop"); return; }
      await refreshOverview();
      go("words", data.note, data.rule.in_documents ? "done" : "wait");
    });
    box.append(form);

    if (!rules.length) {
      box.append(el("p", "words-empty", "No rules yet. Add the words your customers use: nicknames, Roman Urdu, short forms like COD."));
    } else {
      const list = el("ul", "rule-list");
      for (const r of rules) {
        const li = el("li", "rule-item");
        const words = el("p", "rule-words");
        const arrowSmall = el("span", "word-arrow", "→");
        arrowSmall.setAttribute("aria-hidden", "true");
        words.append(el("span", "rule-said", r.customer_words.join(", ")), " ", arrowSmall, " ",
          el("strong", "rule-means", r.document_words));
        words.setAttribute("aria-label", `${r.customer_words.join(", ")} means ${r.document_words}`);
        if (!r.in_documents) words.append(" ", el("span", "pill tone-wait", "Not in your documents yet"));
        const meta = el("p", "rule-meta", `${r.updated_by || "Someone"} · ${ago(r.updated_at)}`);
        const actions = el("div", "rule-actions");
        const edit = button("Edit", "btn-quiet btn-small", () => {
          editing = r.id;
          said.value = r.customer_words.join(", ");
          means.value = r.document_words;
          save.textContent = "Save changes";
          cancel.hidden = false;
          form.classList.add("is-editing");
          said.focus();
        });
        const del = button("Remove", "btn-quiet btn-small btn-danger", async () => {
          if (del.dataset.armed !== "1") { del.dataset.armed = "1"; del.textContent = "Press again"; return; }
          const { ok, detail } = await api(`/api/v1/setup/words/${r.id}`, { method: "DELETE" });
          if (!ok) { notice(li, detail || "Couldn't remove it.", "stop"); return; }
          await refreshOverview();
          go("words", `Removed. Searches no longer add "${r.document_words}" for ${r.customer_words.join(", ")}.`);
        });
        edit.setAttribute("aria-label", `Edit the rule for ${r.document_words}`);
        del.setAttribute("aria-label", `Remove the rule for ${r.document_words}`);
        actions.append(edit, del);
        const text = el("div", "rule-text");
        text.append(words, meta);
        li.append(text, actions);
        list.append(li);
      }
      box.append(list);
    }

    const more = el("details", "built-in");
    more.append(el("summary", null, `Built in for every business (${builtIn.length})`));
    const ul = el("ul", "built-in-list");
    for (const b of builtIn) {
      const li = el("li");
      const arrow = el("span", "word-arrow", "→");
      arrow.setAttribute("aria-hidden", "true");
      li.append(`${b.customer_words} `, arrow, " ", el("strong", null, b.document_words));
      ul.append(li);
    }
    more.append(ul);
    box.append(more);
    return box;
  }

  // ---------- orders ----------

  // Stages from the server, in the order the owner thinks about them, with a pill colour each.
  const STAGES = [
    ["pending", "Pending", "tone-wait"], ["processing", "Processing", "tone-wait"], ["shipped", "On the way", "tone-info"],
    ["delivered", "Delivered", "tone-done"], ["cancelled", "Cancelled", "tone-off"], ["returned", "Returned", "tone-off"],
    ["refunded", "Refunded", "tone-off"], ["other", "Other", "tone-off"],
  ];
  const STAGE_TONE = Object.fromEntries(STAGES.map(([k, , tone]) => [k, tone]));

  function money(x) {
    if (x == null) return "–";
    const currency = state.overview.business.currency || "USD";
    try {
      return new Intl.NumberFormat(undefined, { style: "currency", currency, minimumFractionDigits: 0, maximumFractionDigits: 2 }).format(x);
    } catch { return `${currency} ${numFmt.format(x)}`; }
  }
  const shortDay = (iso) => (iso ? timeFmt.format(dayOf(iso)) : "–");

  async function renderOrders() {
    const q = state.orderQuery;
    const { ok, data } = await api(`/api/v1/setup/orders${q ? `?q=${encodeURIComponent(q)}` : ""}`);
    if (!ok) throw new Error("Couldn't load orders");
    if (!q) setCount(els.navOrders, data.total);
    const wrap = el("div", "orders");
    wrap.append(sectionHead("Orders",
      "Upload your orders so the assistant can tell customers where their order is, and customers can sign in with their order number. Upload again whenever statuses change: orders already here are updated, never doubled."));
    wrap.append(orderImportBox(!data.total));
    if (data.total) wrap.append(orderListBox(data));
    if (data.imports.length) wrap.append(importHistory(data.imports));
    els.main.append(wrap);
  }

  function orderImportBox(first) {
    const box = el("section", "words-box orders-import");
    box.setAttribute("aria-label", "Import orders");
    box.append(boxHead(first ? "Import your orders" : "Import or update orders", null),
      el("p", "field-hint", "A CSV or Excel (.xlsx) file: an export from Shopify or WooCommerce, or your own sheet. One row per order, or one row per item. You'll see exactly what changes before anything is saved."));
    const row = el("div", "docs-tools");
    const fileInput = el("input");
    fileInput.type = "file";
    fileInput.accept = ".csv,.xlsx,.xlsm,.tsv,.txt,text/csv,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";
    fileInput.className = "sr-only"; fileInput.id = "order-file";
    const choose = el("label", "btn-primary btn-inline btn-file", "Choose a file");
    choose.htmlFor = "order-file";
    choose.tabIndex = 0;
    choose.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); fileInput.click(); } });
    fileInput.addEventListener("change", () => {
      const file = fileInput.files[0];
      fileInput.value = "";
      if (!file) return;
      if (/\.xls$/i.test(file.name)) { notice(box, "That's an old Excel file (.xls). Open it in Excel, use Save As > Excel Workbook (.xlsx), and upload that.", "stop"); return; }
      if (file.size > MAX_ORDER_BYTES) { notice(box, "The file is too big (max 5 MB). Split it into smaller files.", "stop"); return; }
      state.orderFile = file;
      state.orderColumns = null;
      state.orderDateOrder = null;
      previewOrders();
    });
    const sample = el("a", "btn-quiet", "Download a sample file");
    sample.href = "/static/orders-sample.csv";
    sample.setAttribute("download", "orders-sample.csv");
    row.append(choose, fileInput, sample);
    const help = el("details", "built-in");
    help.append(el("summary", null, "Which columns can I use?"));
    const list = el("ul", "built-in-list");
    for (const [name, text] of [
      ["Order number", "required, as on the customer's receipt (#1001, 1001 or ORD-1001 all work)"],
      ["Email or phone", "needed for new orders; customers sign in with their email"],
      ["Order total", "needed for new orders"],
      ["Status", "in your own words: Processing, Dispatched, Delivered, Cancelled..."],
      ["Also", "order date, customer name, items, courier, tracking number, payment"]]) {
      const li = el("li");
      li.append(el("strong", null, name), `: ${text}`);
      list.append(li);
    }
    help.append(list, el("p", "field-hint", "Headings are matched however you write them (\u201cOrder #\u201d, \u201cCN number\u201d, \u201cMobile\u201d), and you can correct the match. Empty cells never wipe what's saved, so a file with just order numbers and new statuses is a fine update."));
    box.append(row, help);
    return box;
  }

  async function sendOrderFile(kind) {
    const file = state.orderFile;
    const params = new URLSearchParams({ filename: file.name });
    if (state.orderColumns) params.set("columns", JSON.stringify(state.orderColumns));
    if (state.orderDateOrder) params.set("date_order", state.orderDateOrder);
    let res;
    try {
      res = await fetch(`${API}/api/v1/setup/orders/${kind}?${params}`, {
        method: "POST", headers: { "Content-Type": "application/octet-stream" }, body: file,
      });
    } catch { return { ok: false, detail: "Can't reach the server. Check your connection and try again." }; }
    if (res.status === 401) { showLogin("Your session has ended. Sign in again to continue."); throw new SignedOut(); }
    let data = null;
    try { data = await res.json(); } catch { /* empty */ }
    return { ok: res.ok, data, detail: data && typeof data.detail === "string" ? data.detail : null };
  }

  async function previewOrders() {
    const file = state.orderFile;
    if (!file) return;
    const busy = els.main.querySelector(".order-preview");
    if (busy) busy.classList.add("is-busy");
    else els.main.replaceChildren(sectionHead("Checking the file", `Reading ${file.name}...`));
    let res;
    try { res = await sendOrderFile("preview"); } catch (err) { if (err instanceof SignedOut) return; throw err; }
    if (state.orderFile !== file) return;                   // the owner moved on meanwhile
    if (!res.ok) {
      go("orders");
      setTimeout(() => notice(els.main, `${file.name}: ${res.detail || "couldn't be read."}`, "stop"), 50);
      return;
    }
    state.orderColumns = res.data.columns;
    state.orderDateOrder = res.data.date_order;
    const y = els.main.scrollTop;
    els.main.replaceChildren(orderPreview(res.data));
    if (busy) els.main.scrollTop = y;
  }

  function orderPreview(p) {
    const wrap = el("div", "order-preview");
    wrap.append(sectionHead("Check before importing",
      `${p.file_name}${p.sheet ? `, sheet \u201c${p.sheet}\u201d` : ""}: ${plural(p.rows, "row")}. Nothing is saved until you press Import.`));
    const toSave = p.new_orders + p.updated_orders;

    const tiles = el("div", "import-tiles");
    tiles.append(tile("New orders", numFmt.format(p.new_orders)), tile("To update", numFmt.format(p.updated_orders)),
      tile("Already up to date", numFmt.format(p.unchanged_orders)), tile("New customers", numFmt.format(p.new_customers)));
    if (p.skipped) tiles.append(tile("Can't import", numFmt.format(p.skipped), "listed below"));
    wrap.append(tiles);

    if (p.notes.length) {
      const notes = el("ul", "import-notes");
      for (const n of p.notes) notes.append(el("li", null, n));
      wrap.append(notes);
    }
    wrap.append(columnChooser(p));
    if (p.sample.length) wrap.append(sampleTable(p.sample));
    if (p.problems.length) wrap.append(problemList(p));

    const actions = el("div", "editor-buttons import-actions");
    const go1 = button(toSave ? `Import ${plural(toSave, "order")}` : "Nothing to import", "btn-primary btn-inline", async () => {
      go1.disabled = true;
      go1.textContent = "Importing...";
      let res;
      try { res = await sendOrderFile("import"); } catch (err) { if (err instanceof SignedOut) return; throw err; }
      if (!res.ok) {
        go1.disabled = false;
        go1.textContent = `Import ${plural(toSave, "order")}`;
        notice(wrap, res.detail || "The import didn't work. Nothing was saved. Try again.", "stop");
        wrap.scrollIntoView({ block: "start" });
        return;
      }
      const r = res.data;
      const name = state.orderFile.name;
      await refreshOverview();
      go("orders", `Imported ${name}: ${plural(r.new_orders, "new order")}, ${plural(r.updated_orders, "update")}`
        + `${r.new_customers ? `, ${plural(r.new_customers, "new customer")}` : ""}. The assistant uses them straight away.`);
      if (r.skipped) setTimeout(() => notice(els.main, `${plural(r.skipped, "order")} couldn't be imported. Fix them in your file and import it again: orders already imported won't be doubled.`, "wait", { keep: true }), 60);
    });
    go1.disabled = !p.can_import;
    const other = el("label", "btn-quiet btn-file", "Choose another file");
    const again = el("input");
    again.type = "file"; again.className = "sr-only"; again.id = "order-file-again";
    again.accept = ".csv,.xlsx,.xlsm,.tsv,.txt";
    other.htmlFor = again.id;
    other.tabIndex = 0;
    other.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); again.click(); } });
    again.addEventListener("change", () => {
      const file = again.files[0];
      if (!file) return;
      state.orderFile = file; state.orderColumns = null; state.orderDateOrder = null;
      els.main.replaceChildren();
      previewOrders();
    });
    const cancel = button("Cancel", "btn-quiet", () => go("orders"));
    actions.append(go1, other, again, cancel);
    if (!p.can_import && p.orders && !p.skipped) actions.append(el("p", "field-hint", "Every order in this file is already up to date."));
    wrap.append(actions);
    return wrap;
  }

  function columnChooser(p) {
    const box = el("section", "words-box import-columns");
    box.setAttribute("aria-label", "Which column is which");
    box.append(boxHead("Which column is which", null),
      el("p", "field-hint", "Matched from your file's headings. Change any that are wrong and the check updates."));
    const options = [["", "Not in my file"], ...p.headers.map((h) => [h, h])];
    const make = (role) => {
      const s = select(`col-${role.key}`, options, p.columns[role.key] || "");
      s.addEventListener("change", () => {
        const cols = { ...state.orderColumns };
        if (s.value) {
          for (const [k, v] of Object.entries(cols)) if (v === s.value && k !== role.key) delete cols[k];  // one job per column
          cols[role.key] = s.value;
        } else delete cols[role.key];
        state.orderColumns = cols;
        previewOrders();
      });
      return field(role.label + (role.key === "number" ? " (required)" : ""), s, role.hint);
    };
    const grid = el("div", "column-grid");
    for (const role of p.roles.filter((r) => !r.more)) grid.append(make(role));
    box.append(grid);
    const moreRoles = p.roles.filter((r) => r.more);
    const more = el("details", "built-in");
    more.open = moreRoles.some((r) => p.columns[r.key]);
    more.append(el("summary", null, "More columns"));
    const moreGrid = el("div", "column-grid");
    for (const role of moreRoles) moreGrid.append(make(role));
    more.append(moreGrid);
    box.append(more);
    if (p.date_order_needed || p.columns.date) {
      const d = select("col-date-order", [["day_first", "Day first: 03/04/2026 is 3 April"], ["month_first", "Month first: 03/04/2026 is March 4"]], p.date_order);
      d.addEventListener("change", () => { state.orderDateOrder = d.value; previewOrders(); });
      const f = field("Dates like 03/04/2026", d, p.date_order_needed
        ? "Your file doesn't show which comes first. Check a date in the table below."
        : "Worked out from your file.");
      f.classList.add("date-order");
      box.append(f);
    }
    return box;
  }

  function changePill(o) {
    if (o.change === "new") return el("span", "pill tone-done", "New");
    if (o.change === "same") return el("span", "pill tone-off", "No change");
    const pill = el("span", "pill tone-info", "Update");
    pill.title = `Changes: ${o.changes.join(", ")}`;
    const wrap = el("span", "order-change");
    wrap.append(pill, el("span", "member-email", o.changes.join(", ")));
    return wrap;
  }

  function customerCell(name, email, phone) {
    const td = el("td");
    td.append(el("span", null, name || "–"));
    for (const line of [email, phone]) if (line) td.append(el("span", "member-email", line));
    return td;
  }

  function trackingCell(courier, tracking) {
    const td = el("td");
    if (!courier && !tracking) { td.textContent = "–"; return td; }
    if (courier) td.append(el("span", null, courier));
    if (tracking) td.append(el("span", "member-email mono", tracking));
    return td;
  }

  function statusCell(status, stage) {
    const td = el("td");
    td.append(el("span", `pill ${STAGE_TONE[stage] || "tone-off"}`, status || "–"));
    return td;
  }

  function sampleTable(sample) {
    const box = el("section", "import-sample");
    box.append(el("h2", "import-h2", "How they'll be saved"),
      el("p", "field-hint", "The first few new and updated orders, exactly as the assistant will see them."));
    const table = el("table", "docs-table orders-table");
    const hr = el("tr");
    for (const h of ["Order", "Customer", "Items", "Total", "Status", "Date", "Courier"]) hr.append(el("th", null, h));
    const head = el("thead");
    head.append(hr);
    const body = el("tbody");
    for (const o of sample) {
      const tr = el("tr");
      const number = el("td");
      const inner = el("div", "order-number");
      inner.append(el("span", "mono", o.number), changePill(o));       // what importing does to this order
      number.append(inner);
      tr.append(number, customerCell(o.name, o.email, o.phone), el("td", "order-items", o.items || "–"),
        el("td", "num", money(o.amount)), statusCell(o.status, o.stage), el("td", "doc-updated", shortDay(o.date)),
        trackingCell(o.courier, o.tracking_number));
      body.append(tr);
    }
    table.append(head, body);
    const scroll = el("div", "table-wrap");
    scroll.append(table);
    box.append(scroll);
    return box;
  }

  function problemList(p) {
    const box = el("section", "words-box import-problems");
    box.setAttribute("aria-label", "Orders that can't be imported");
    box.append(boxHead("Can't be imported", p.skipped),
      el("p", "field-hint", "Everything else is imported without these. Fix them in your file and import it again; orders already imported won't be doubled."));
    const list = el("ul", "problem-list");
    const shown = p.problems.slice(0, 12);
    const line = (x) => {
      const li = el("li");
      li.append(el("span", "problem-where", `Row ${x.row}${x.order ? ` · order ${x.order}` : ""}`), el("span", null, x.message));
      return li;
    };
    for (const x of shown) list.append(line(x));
    box.append(list);
    if (p.problems.length > shown.length || p.skipped > p.problems.length) {
      const more = el("details", "built-in");
      const rest = p.problems.slice(shown.length);
      more.append(el("summary", null, `${plural(p.skipped - shown.length, "more")}`));
      const ul = el("ul", "problem-list");
      for (const x of rest) ul.append(line(x));
      if (p.skipped > p.problems.length) ul.append(el("li", "field-hint", `...and ${numFmt.format(p.skipped - p.problems.length)} more.`));
      more.append(ul);
      box.append(more);
    }
    return box;
  }

  function orderListBox(data) {
    const box = el("section", "words-box orders-list");
    box.setAttribute("aria-label", "Your orders");
    box.append(boxHead("Your orders", data.total));
    const parts = STAGES.filter(([k]) => data.by_stage[k]).map(([k, name]) => `${numFmt.format(data.by_stage[k])} ${name.toLowerCase()}`);
    box.append(el("p", "field-hint", `${plural(data.total, "order")} from ${plural(data.customers, "customer")}${parts.length ? `: ${parts.join(", ")}` : ""}.`));

    const form = el("form", "search-row");
    form.noValidate = true;
    const q = input("order-q", data.query, { max: 100, placeholder: "Order number, name, email, phone or tracking number" });
    q.setAttribute("aria-label", "Find an order");
    const find = button("Find", "btn-quiet", null, "submit");
    form.append(q, find);
    if (data.query) form.append(button("Show all", "btn-quiet", () => { state.orderQuery = ""; go("orders"); }));
    form.addEventListener("submit", (e) => { e.preventDefault(); state.orderQuery = q.value.trim(); go("orders"); });
    box.append(form);

    if (!data.orders.length) {
      box.append(el("p", "words-empty", `No order matches \u201c${data.query}\u201d.`));
      return box;
    }
    const table = el("table", "docs-table orders-table");
    const hr = el("tr");
    for (const h of ["Order", "Customer", "Items", "Total", "Status", "Date", "Courier"]) hr.append(el("th", null, h));
    const head = el("thead");
    head.append(hr);
    const body = el("tbody");
    for (const o of data.orders) {
      const tr = el("tr");
      tr.append(el("td", "mono", o.number), customerCell(o.customer, o.email, o.phone), el("td", "order-items", o.items || "–"),
        el("td", "num", money(o.amount)), statusCell(o.status, o.stage), el("td", "doc-updated", shortDay(o.date)),
        trackingCell(o.courier, o.tracking_number));
      body.append(tr);
    }
    table.append(head, body);
    const scroll = el("div", "table-wrap");
    scroll.append(table);
    box.append(scroll);
    const shown = data.orders.length;
    box.append(el("p", "words-foot field-hint", data.query
      ? `${plural(data.matched, "match", "matches")}${data.matched > shown ? `; showing the newest ${shown}` : ""}.`
      : (data.total > shown ? `Showing the newest ${shown} of ${numFmt.format(data.total)}. Search to find any order.` : "All your orders.")));
    return box;
  }

  function importHistory(imports) {
    const box = el("section", "words-box");
    box.setAttribute("aria-label", "Recent imports");
    box.append(boxHead("Recent imports", null));
    const list = el("ul", "import-history");
    for (const i of imports) {
      const li = el("li");
      const bits = [plural(i.orders_added, "new order"), plural(i.orders_updated, "update")];
      if (i.customers_added) bits.push(plural(i.customers_added, "new customer"));
      if (i.skipped) bits.push(`${numFmt.format(i.skipped)} skipped`);
      li.append(el("strong", null, i.file_name), el("span", "field-hint", `${ago(i.created_at)}${i.created_by ? ` by ${i.created_by}` : ""} · ${bits.join(", ")}`));
      list.append(li);
    }
    box.append(list);
    return box;
  }

  // .md and .txt files are added straight away. PDF and Word files are read by the server first and shown
  // in the editor as a preview, one after another, so the owner can check the text before adding it.
  async function uploadFiles(files) {
    if (!files.length) return;
    let done = 0;
    const problems = [];
    const toCheck = [];
    for (const file of files) {
      if (/\.(pdf|docx)$/i.test(file.name)) {
        if (file.size > MAX_FILE_BYTES) { problems.push(`${file.name}: too big (max 10 MB)`); continue; }
        toCheck.push(file);
        continue;
      }
      if (/\.doc$/i.test(file.name)) { problems.push(`${file.name}: an old Word file. Open it in Word, use Save As > Word Document (.docx), then upload that`); continue; }
      if (!/\.(md|txt)$/i.test(file.name)) { problems.push(`${file.name}: only PDF, Word (.docx), .txt and .md files`); continue; }
      if (file.size > MAX_UPLOAD_BYTES) { problems.push(`${file.name}: too big (max 150 KB); split it`); continue; }
      const text = await file.text();
      const { ok, detail } = await api("/api/v1/setup/knowledge", { method: "POST", body: { title: "", body: text, source: file.name } });
      if (ok) done += 1; else problems.push(`${file.name}: ${detail || "couldn't be added"}`);
    }
    if (done) await refreshOverview();
    state.upload = { files: toCheck, index: 0, added: done, problems };
    nextUpload();
  }

  async function readFile(file) {
    const res = await fetch(`${API}/api/v1/setup/knowledge/extract?filename=${encodeURIComponent(file.name)}`, {
      method: "POST", headers: { "Content-Type": "application/octet-stream" }, body: file,
    });
    if (res.status === 401) { showLogin("Your session has ended. Sign in again to continue."); throw new SignedOut(); }
    let data = null;
    try { data = await res.json(); } catch { /* empty */ }
    return { ok: res.ok, data, detail: data && typeof data.detail === "string" ? data.detail : null };
  }

  // Shows the next PDF or Word file to check, or the summary when there are none left.
  async function nextUpload() {
    const up = state.upload;
    if (!up) return;
    while (up.index < up.files.length) {
      const file = up.files[up.index];
      els.main.replaceChildren(sectionHead("Reading the file", `Reading ${file.name}...`));
      let res;
      try { res = await readFile(file); } catch (err) {
        if (err instanceof SignedOut) return;
        res = { ok: false, detail: "Can't reach the server. Check your connection and try again." };
      }
      if (res.ok) { openEditor(null, res.data); return; }
      up.problems.push(`${file.name}: ${res.detail || "couldn't be read"}`);
      up.index += 1;
    }
    state.upload = null;
    go("knowledge");
    setTimeout(() => {
      if (up.added) notice(els.main, `Added ${up.added} document${up.added === 1 ? "" : "s"}. The assistant can use ${up.added === 1 ? "it" : "them"} straight away.`);
      if (up.problems.length) notice(els.main, up.problems.map((t) => (/[.!?]$/.test(t) ? t : `${t}.`)).join(" "), "stop", { keep: true });
    }, 50);
  }

  function uploadStep(added) {
    const up = state.upload;
    if (!up) return false;
    if (added) up.added += 1;
    up.index += 1;
    nextUpload();
    return true;
  }

  async function openEditor(docId, preview) {
    let doc = { title: "", category: "general", body: "" };
    if (preview) {
      doc = { title: preview.title, category: "general", body: preview.body };
    } else if (docId) {
      const { ok, data } = await api(`/api/v1/setup/knowledge/${encodeURIComponent(docId)}`);
      if (!ok) { notice(els.main, "That document no longer exists.", "stop"); return; }
      doc = data;
    }
    state.editing = docId;
    els.main.replaceChildren();
    const form = el("form", "setup-form doc-editor");
    form.noValidate = true;
    const title = input("doc-title", doc.title, { max: 120, placeholder: "Returns and exchanges" });
    const category = input("doc-category", doc.category, { max: 30 });
    const list = el("datalist");
    list.id = "doc-categories";
    for (const c of (state.docs && state.docs.categories) || []) { const o = el("option"); o.value = c; list.append(o); }
    category.setAttribute("list", list.id);
    const body = textarea("doc-body", doc.body, 18);
    body.classList.add("doc-body");
    body.placeholder = "# Returns and exchanges\n\n## Return window\nYou can return an item within 7 days of delivery...";
    const counter = el("p", "field-hint");
    const count = () => { counter.textContent = `${body.value.trim() ? body.value.trim().split(/\s+/).length : 0} words. Use "## Heading" lines to split topics: the assistant cites them.`; };
    body.addEventListener("input", count);
    count();

    const save = button(docId ? "Save changes" : "Add document", "btn-primary btn-inline", null, "submit");
    const up = preview ? state.upload : null;
    const more = up && up.files.length > up.index + 1;
    const cancel = up
      ? button(more ? "Skip this file" : "Don't add it", "btn-quiet", () => { up.problems.push(`${preview.source}: skipped`); uploadStep(false); })
      : button("Cancel", "btn-quiet", () => go("knowledge"));
    const buttons = el("div", "editor-buttons");
    buttons.append(save, cancel);
    if (docId) {
      const del = button("Delete", "btn-quiet btn-danger", async () => {
        if (del.dataset.armed !== "1") { del.dataset.armed = "1"; del.textContent = "Press again to delete"; return; }
        const { ok, detail } = await api(`/api/v1/setup/knowledge/${encodeURIComponent(docId)}`, { method: "DELETE" });
        if (!ok) { notice(form, detail || "Couldn't delete.", "stop"); return; }
        await refreshOverview();
        go("knowledge", `Deleted "${doc.title}". The assistant no longer uses it.`);
      });
      buttons.append(del);
    }
    const meta = docId ? el("p", "field-hint", `From ${doc.source === "editor" ? "the editor" : doc.source}. Last updated ${ago(doc.updated_at)}${doc.updated_by ? ` by ${doc.updated_by}` : ""}.`) : null;
    form.append(field("Title", title), field("Category", category, "Pick one or type your own."), list,
                field("Text", body), counter);
    if (meta) form.append(meta);
    form.append(buttons);
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!body.value.trim()) { notice(form, "The document is empty.", "stop"); body.focus(); return; }
      save.disabled = true;
      const payload = { title: title.value, category: category.value, body: body.value,
                        ...(preview ? { source: preview.source } : {}) };
      const { ok, detail } = await api(docId ? `/api/v1/setup/knowledge/${encodeURIComponent(docId)}` : "/api/v1/setup/knowledge",
        { method: docId ? "PUT" : "POST", body: payload }).finally(() => { save.disabled = false; });
      if (!ok) { notice(form, detail || "Couldn't save. Try again.", "stop"); return; }
      await refreshOverview();
      if (preview && uploadStep(true)) return;
      go("knowledge", docId ? "Saved. The assistant uses the new version from the next message." : "Added. The assistant can use it straight away.");
    });
    if (preview) {
      const count = up && up.files.length > 1 ? ` (file ${up.index + 1} of ${up.files.length})` : "";
      const what = [preview.pages ? `${preview.pages} page${preview.pages === 1 ? "" : "s"}` : null,
                    `${preview.words.toLocaleString()} words`].filter(Boolean).join(", ");
      els.main.append(sectionHead(`Check the text from ${preview.source}${count}`,
        `This is the text found in the file (${what}). Fix anything that came out wrong, then add it. Lines that start with "## " are sections: the assistant searches and quotes them by name.`));
      for (const w of preview.warnings) els.main.append(el("p", "setup-notice tone-wait preview-warning", w));
      const found = el("div", "preview-sections");
      found.append(el("span", "preview-label", preview.sections.length ? `Sections found (${preview.sections.length}):` : "Sections found: none"));
      for (const name of preview.sections.slice(0, 30)) found.append(el("span", "pill", name));
      if (preview.sections.length > 30) found.append(el("span", "muted", `and ${preview.sections.length - 30} more`));
      els.main.append(found, form);
      title.focus();
      return;
    }
    els.main.append(sectionHead(docId ? "Edit document" : "New document",
      "Write it the way you'd explain it to a new team member. Short sections with headings work best."), form);
    (docId ? body : title).focus();
  }

  // ---------- team ----------

  async function renderTeam() {
    const { ok, data } = await api("/api/v1/setup/team");
    if (!ok) throw new Error("team");
    state.team = data;
    setCount(els.navTeam, data.filter((m) => m.active).length);
    const wrap = el("div", "team");
    wrap.append(sectionHead("Team",
      "Support agents approve refunds and answer tickets in the console. Owners can also change this setup."));

    const table = el("table", "docs-table team-table");
    const head = el("thead");
    const hr = el("tr");
    for (const h of ["Name", "Role", "Last sign-in", ""]) hr.append(el("th", null, h));
    head.append(hr);
    const body = el("tbody");
    for (const m of data) {
      const tr = el("tr", m.active ? "" : "is-removed");
      const who = el("td");
      who.append(el("strong", null, m.name), m.is_you ? el("span", "you-tag", " (you)") : "",
                 m.status === "invited" ? el("span", "status-pill", "Invited") : "", el("span", "member-email", m.email));
      const role = el("td");
      if (m.is_you || m.status !== "active") {
        role.append(el("span", null, m.role_label));
      } else {
        const s = select(`role-${m.id}`, [["staff", "Support agent"], ["owner", "Owner"]], m.role);
        s.setAttribute("aria-label", `Role for ${m.name}`);
        s.addEventListener("change", async () => {
          const { ok: done, detail } = await api(`/api/v1/setup/team/${m.id}/role`, { method: "POST", body: { role: s.value } });
          if (!done) { s.value = m.role; notice(wrap, detail || "Couldn't change the role.", "stop"); return; }
          m.role = s.value;
          notice(wrap, `${m.name} is now ${s.value === "owner" ? "an owner" : "a support agent"}. They'll sign in again to get it.`);
        });
        role.append(s);
      }
      const lastText = { active: ago(m.last_sign_in), invited: "Hasn't joined yet", removed: "Access removed" }[m.status];
      const last = el("td", "doc-updated", lastText);
      const act = el("td", "row-actions");
      if (m.status === "invited") {
        act.append(button("New invite link", "btn-quiet", async () => {
          const { ok: done, data: res, detail } = await api(`/api/v1/setup/team/${m.id}/invite-link`, { method: "POST" });
          if (!done) { notice(wrap, detail || "Couldn't make a new link.", "stop"); return; }
          showInvite(wrap, m, res.invite_link, "We emailed a new invite link; the old one no longer works.");
        }), " ", button("Cancel invite", "btn-quiet btn-danger", async () => {
          const { ok: done, detail } = await api(`/api/v1/setup/team/${m.id}/disable`, { method: "POST" });
          if (!done) { notice(wrap, detail || "Couldn't cancel the invite.", "stop"); return; }
          await refreshOverview();
          go("team", `Invite for ${m.name} cancelled. The link no longer works.`);
        }));
      } else if (!m.is_you) {
        const toggle = button(m.active ? "Remove access" : "Restore access", m.active ? "btn-quiet btn-danger" : "btn-quiet", async () => {
          const { ok: done, detail } = await api(`/api/v1/setup/team/${m.id}/${m.active ? "disable" : "enable"}`, { method: "POST" });
          if (!done) { notice(wrap, detail || "Couldn't change access.", "stop"); return; }
          await refreshOverview();
          go("team", m.active ? `${m.name} can no longer sign in, and was signed out everywhere.` : `${m.name} can sign in again.`);
        });
        act.append(toggle);
      }
      tr.append(who, role, last, act);
      body.append(tr);
    }
    table.append(head, body);
    wrap.append(table, addMemberForm(wrap));
    els.main.append(wrap);
  }

  // The invite link, to copy and send another way (WhatsApp) if the email doesn't arrive.
  function showInvite(container, member, link, lead) {
    const n = notice(container, "", "done");
    n.classList.add("invite-box");
    n.append(el("span", null, `${lead} You can also send ${member.name} this link yourself (it works for 7 days):`));
    const row = el("div", "share-row");
    const code = el("code", "share-url", link);
    const copy = button("Copy link", "btn-quiet", async () => {
      try { await navigator.clipboard.writeText(link); copy.textContent = "Copied"; } catch { copy.textContent = "Select and copy"; }
    });
    row.append(code, copy);
    n.append(row);
    if (state.outbox) {
      const a = el("a", null, "test outbox");
      a.href = "/dev/outbox"; a.target = "_blank"; a.rel = "noopener";
      const hint = el("span", "field-hint");
      hint.append("Testing on your own computer? The email is in the ", a, ".");
      n.append(hint);
    }
  }

  function addMemberForm(wrap) {
    const form = el("form", "setup-form add-member");
    form.noValidate = true;
    form.append(el("h2", null, "Invite a team member"),
      el("p", "field-hint", "We email them a link to choose their own password and join. You never handle their password."));
    const name = input("tm-name", "", { max: 100 });
    const email = input("tm-email", "", { type: "email", max: 254 });
    const role = select("tm-role", [["staff", "Support agent"], ["owner", "Owner"]], "staff");
    const grid = el("div", "form-grid");
    grid.append(field("Name", name), field("Work email", email), field("Role", role));
    const add = button("Send invite", "btn-primary btn-inline", null, "submit");
    form.append(grid, add);
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!name.value.trim() || !EMAIL_RE.test(email.value.trim())) { notice(form, "Enter a name and an email address.", "stop"); return; }
      add.disabled = true;
      const { ok, data, detail } = await api("/api/v1/setup/team", { method: "POST", body: {
        name: name.value.trim(), email: email.value.trim(), role: role.value } }).finally(() => { add.disabled = false; });
      if (!ok) { notice(form, detail || "Couldn't invite them.", "stop"); return; }
      await refreshOverview();
      go("team");
      setTimeout(() => showInvite(els.main, data, data.invite_link, `Invite sent to ${data.email}.`), 50);
    });
    return form;
  }

  // ---------- events ----------

  els.loginForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const email = els.email.value.trim();
    if (!EMAIL_RE.test(email) || !els.password.value) {
      els.loginError.textContent = "Enter your email address and password.";
      els.loginError.hidden = false;
      return;
    }
    signIn(email, els.password.value);
  });
  els.toSignup.addEventListener("click", showSignup);
  els.toSignin.addEventListener("click", showSignin);
  els.signOut.addEventListener("click", signOut);
  els.signupForm.addEventListener("submit", (e) => { e.preventDefault(); createBusiness(); });
  els.suBusiness.addEventListener("input", () => { if (!state.slugEdited) els.suSlug.value = slugify(els.suBusiness.value); });
  els.suSlug.addEventListener("input", () => { state.slugEdited = !!els.suSlug.value; });
  for (const c of CURRENCIES) { const o = el("option", null, c); o.value = c; els.suCurrency.append(o); }
  els.slugPrefix.textContent = `${window.location.host}/b/`;
  window.addEventListener("hashchange", () => { if (state.me) go(sectionFromHash()); });

  // ---------- start ----------

  fetch(`${API}/api/v1/staff/me`)
    .then(async (res) => { if (res.ok) start(await res.json()); else showLogin(); })
    .catch(() => showLogin("Can't reach the server. Check that it's running, then reload the page."));
})();
