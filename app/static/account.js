/* /account: forgot password, choose a new password, confirm an email, accept a team invite, change password.

   What to show comes after the # in the address, which browsers never send to the server:
     #forgot=customer&business=<slug>   #forgot=team
     #reset=<secret>   #verify=<secret>   #invite=<secret>
     #change=customer  #change=team   #account=customer (password, download my data, delete my account)
   Secrets are removed from the address bar straight away, and kept in this tab's sessionStorage so a
   reload still works. */
(() => {
  "use strict";

  const API = window.ACME_API_BASE || "";
  const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
  const panel = document.getElementById("panel");
  const params = new URLSearchParams(window.location.hash.slice(1));
  const LINK_KINDS = ["reset", "verify", "invite"];
  const saved = {      // sessionStorage can be blocked: never let that break the page
    get() { try { return JSON.parse(sessionStorage.getItem("account-link")); } catch { return null; } },
    set(v) { try { sessionStorage.setItem("account-link", JSON.stringify(v)); } catch { /* ignore */ } },
    clear() { try { sessionStorage.removeItem("account-link"); } catch { /* ignore */ } },
  };
  let emailLink = null;
  const kindInAddress = LINK_KINDS.find((k) => params.has(k));
  if (kindInAddress) {
    emailLink = { kind: kindInAddress, token: params.get(kindInAddress) };
    saved.set(emailLink);
    history.replaceState(null, "", "/account");
  } else if (!window.location.hash) {
    emailLink = saved.get();          // the page was reloaded after the address bar was cleaned
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }

  function ready() { document.body.classList.remove("is-loading"); }

  function view(title, text) {
    panel.replaceChildren(el("h1", "login-title", title));
    if (text) panel.append(el("p", "login-text", text));
    ready();
  }

  function linkLine(prefix, label, href) {
    const p = el("p", "switch-line");
    const a = el("a", null, label);
    a.href = href;
    p.append(prefix, a);
    return p;
  }

  function button(text) {
    const b = el("button", "btn-primary", text);
    b.type = "submit";
    return b;
  }

  function passwordField(id, label, autocomplete, hint) {
    const frag = document.createDocumentFragment();
    const l = el("label", null, label);
    l.htmlFor = id;
    const i = el("input");
    i.id = id; i.type = "password"; i.autocomplete = autocomplete; i.required = true;
    frag.append(l, i);
    if (hint) {
      const h = el("p", "field-hint", hint);
      h.id = `${id}-hint`;
      i.setAttribute("aria-describedby", h.id);
      frag.append(h);
    }
    return [frag, i];
  }

  function errorLine() {
    const e = el("p", "form-error");
    e.setAttribute("role", "alert");
    e.hidden = true;
    return e;
  }

  function showError(node, text) { node.textContent = text; node.hidden = false; }

  async function post(path, body) {
    const res = await fetch(`${API}${path}`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    let data = null;
    try { data = await res.json(); } catch { /* empty */ }
    const detail = data && typeof data.detail === "string" ? data.detail : null;
    return { ok: res.ok, status: res.status, data, detail };
  }

  function done(title, text, href, label) {
    saved.clear();
    view(title, text);
    const go = el("a", "btn-primary btn-link", label);
    go.href = href;
    panel.append(go);
    go.focus();
  }

  // A link that doesn't work: say why, and offer a fresh one by email when we can.
  function linkProblem(title, dead, token, purpose) {
    view(title, (dead && dead.detail) || "This link doesn't work any more.");
    if (dead && dead.can_renew) {
      const again = el("button", "btn-primary", "Email me a new link");
      again.type = "button";
      const note = el("p", "login-text");
      note.setAttribute("role", "status");
      again.addEventListener("click", async () => {
        again.disabled = true;
        try {
          const res = await post("/api/v1/account/links/renew", { token, purpose });
          note.textContent = (res.data && res.data.detail) || res.detail || "That didn't work. Try again.";
          if (res.ok && res.data.sent) { again.textContent = "Sent"; saved.clear(); return; }
        } catch { note.textContent = "Can't reach the server. Check your connection and try again."; }
        again.disabled = false;
      });
      panel.append(again, note);
      again.focus();
    }
    if (dead && dead.sign_in) {
      panel.append(linkLine("", "Go to sign-in", dead.sign_in));
    } else {
      panel.append(el("p", "switch-line", "Customers: open your shop's help page and press \"Forgot password?\"."),
        linkLine("Support teams: ", "team sign-in", "/staff"));
    }
  }

  // A choose-a-password form used by reset and invite.
  function newPasswordForm(submitLabel, onSubmit) {
    const form = el("form", "login-form");
    form.noValidate = true;
    const [f1, pw] = passwordField("new-password", "New password", "new-password", "At least 8 characters. Avoid common passwords.");
    const [f2, again] = passwordField("repeat-password", "Repeat it", "new-password");
    const err = errorLine();
    const submit = button(submitLabel);
    form.append(f1, f2, err, submit);
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      err.hidden = true;
      if (pw.value.length < 8) { showError(err, "Use at least 8 characters."); pw.focus(); return; }
      if (pw.value !== again.value) { showError(err, "The two passwords don't match."); again.focus(); return; }
      submit.disabled = true;
      try { await onSubmit(pw.value, err); }
      catch { showError(err, "Can't reach the server. Check your connection and try again."); }
      finally { submit.disabled = false; }
    });
    return [form, pw];
  }

  async function checkLink(token, purpose) {
    const res = await post("/api/v1/account/links/check", { token, purpose });
    return res.ok ? res.data : { problem: true, dead: res.data };
  }

  // ---------- forgot password ----------

  async function forgot(kind, business) {
    const team = kind === "team";
    const back = team ? "/staff" : (business ? `/b/${business}` : "/");
    view("Forgot your password?", "Enter your email and we'll send you a link to choose a new one.");
    document.getElementById("brand").href = back;
    const form = el("form", "login-form");
    form.noValidate = true;
    const label = el("label", null, "Email");
    label.htmlFor = "forgot-email";
    const input = el("input");
    input.id = "forgot-email"; input.type = "email"; input.autocomplete = "username"; input.spellcheck = false;
    const err = errorLine();
    const submit = button("Send me a link");
    form.append(label, input, err, submit);
    panel.append(form, linkLine("Remembered it? ", "Back to sign-in", back));
    input.focus();
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      err.hidden = true;
      const email = input.value.trim();
      if (!EMAIL_RE.test(email)) { showError(err, "Enter an email address like name@example.com."); return; }
      submit.disabled = true;
      try {
        const res = await post("/api/v1/account/forgot-password", { email, team, business: team ? null : business });
        if (!res.ok) { showError(err, res.detail || "That didn't work. Try again in a moment."); return; }
        view("Check your email", res.data.detail);
        await outboxHint();
        panel.append(linkLine("", "Back to sign-in", back));
      } catch {
        showError(err, "Can't reach the server. Check your connection and try again.");
      } finally { submit.disabled = false; }
    });
  }

  // Running locally without a mail server: emails land in the test outbox instead.
  async function outboxHint() {
    try {
      const res = await fetch(`${API}/api/v1/dev/outbox`);
      if (!res.ok) return;
      const p = el("p", "login-notice");
      const a = el("a", null, "test outbox");
      a.href = "/dev/outbox"; a.target = "_blank"; a.rel = "noopener";
      p.append("Testing on your own computer? Emails aren't really sent: open the ", a, " to see them.");
      panel.append(p);
    } catch { /* not in demo mode */ }
  }

  // ---------- links from emails ----------

  async function reset(token) {
    const info = await checkLink(token, "reset_password");
    if (info.problem) { linkProblem("This link doesn't work any more", info.dead, token, "reset_password"); return; }
    view("Choose a new password", `For ${info.name} (${info.email_hint}) at ${info.business_name}. `
      + "This also signs you out everywhere else.");
    const [form, pw] = newPasswordForm("Save new password", async (password, err) => {
      const res = await post("/api/v1/account/reset-password", { token, password });
      if (res.status === 410) { reset(token); return; }
      if (!res.ok) { showError(err, res.detail || "That didn't work. Try again."); return; }
      done("Password changed", res.data.detail, res.data.redirect, "Continue");
    });
    panel.append(form);
    pw.focus();
  }

  async function verify(token) {
    const info = await checkLink(token, "verify_email");
    if (info.problem) { linkProblem("This link doesn't work any more", info.dead, token, "verify_email"); return; }
    view(`Confirm your email for ${info.business_name}`,
      `Press the button to confirm ${info.email_hint} and open your help page to customers.`);
    const form = el("form", "login-form");
    const err = errorLine();
    const submit = button("Confirm my email");
    form.append(err, submit);
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      submit.disabled = true;
      try {
        const res = await post("/api/v1/account/verify-email", { token });
        if (res.status === 410) { verify(token); return; }
        if (!res.ok) { showError(err, res.detail || "That didn't work. Try again."); return; }
        done("Email confirmed", res.data.detail, res.data.redirect, "Back to setup");
      } catch { showError(err, "Can't reach the server. Check your connection and try again."); }
      finally { submit.disabled = false; }
    });
    panel.append(form);
    submit.focus();
  }

  async function invite(token) {
    const info = await checkLink(token, "invite");
    if (info.problem) { linkProblem("This invite doesn't work any more", info.dead, token, "invite"); return; }
    const role = info.role === "owner" ? "an owner" : "a support agent";
    view(`Join ${info.business_name}`, `Hi ${info.name}. You've been invited as ${role}. Choose a password for `
      + `${info.email_hint}; you'll use it to sign in to the support console.`);
    const [form, pw] = newPasswordForm("Join the team", async (password, err) => {
      const res = await post("/api/v1/account/accept-invite", { token, password });
      if (res.status === 410) { invite(token); return; }
      if (!res.ok) { showError(err, res.detail || "That didn't work. Try again."); return; }
      done("You're in", res.data.detail, res.data.redirect, "Open the support console");
    });
    panel.append(form);
    pw.focus();
  }

  // ---------- change password (signed in) ----------

  async function change(kind) {
    const team = kind === "team";
    const me = await fetch(`${API}${team ? "/api/v1/staff/me" : "/api/v1/auth/me"}`);
    if (!me.ok) {
      view("Sign in first", "You need to be signed in to change your password.");
      const a = el("a", "btn-primary btn-link", "Go to sign-in");
      a.href = team ? "/staff" : "/";
      panel.append(a);
      return;
    }
    const account = await me.json();
    const back = team ? "/staff" : (account.business ? `/b/${account.business.slug}` : "/");
    document.getElementById("brand").href = back;
    view("Change your password", `Signed in as ${account.name} (${account.email}). Your other devices will be signed out.`);
    const form = el("form", "login-form");
    form.noValidate = true;
    const [f0, current] = passwordField("current-password", "Current password", "current-password");
    const [f1, pw] = passwordField("new-password", "New password", "new-password", "At least 8 characters. Avoid common passwords.");
    const [f2, again] = passwordField("repeat-password", "Repeat the new password", "new-password");
    const err = errorLine();
    const submit = button("Change password");
    form.append(f0, f1, f2, err, submit);
    panel.append(form, linkLine("", "Cancel", back));
    current.focus();
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      err.hidden = true;
      if (!current.value) { showError(err, "Enter your current password."); current.focus(); return; }
      if (pw.value.length < 8) { showError(err, "Use at least 8 characters for the new password."); pw.focus(); return; }
      if (pw.value !== again.value) { showError(err, "The two new passwords don't match."); again.focus(); return; }
      submit.disabled = true;
      try {
        const res = await post(team ? "/api/v1/staff/change-password" : "/api/v1/auth/change-password",
          { current_password: current.value, new_password: pw.value });
        if (!res.ok) { showError(err, res.detail || "That didn't work. Try again."); return; }
        done("Password changed", res.data.detail, back, "Back");
      } catch { showError(err, "Can't reach the server. Check your connection and try again."); }
      finally { submit.disabled = false; }
    });
  }

  // ---------- your account: password, download my data, delete my account ----------

  function section(title, text) {
    const box = el("section", "account-section");
    box.append(el("h2", "account-section-title", title));
    if (text) box.append(el("p", "login-text", text));
    return box;
  }

  async function myAccount() {
    const me = await fetch(`${API}/api/v1/auth/me`);
    if (!me.ok) {
      view("Sign in first", "Sign in on your shop's help page, then open Account again.");
      return;
    }
    const account = await me.json();
    const back = account.business ? `/b/${account.business.slug}` : "/";
    const shop = account.business ? account.business.name : "this business";
    document.getElementById("brand").href = back;
    let keepDays = 0;
    try { keepDays = (await (await fetch(`${API}/api/v1/auth/options`)).json()).chat_retention_days || 0; } catch { /* fine */ }
    view("Your account", `${account.name} (${account.email}) at ${shop}.`);

    const pw = section("Password", "Change the password you sign in with.");
    const change = el("a", "btn-quiet btn-link", "Change my password");
    change.href = "/account#change=customer";
    pw.append(change);

    const dl = section("Download my data", "A file with your account details, orders, payments, tickets, "
      + "requests and chats." + (keepDays ? ` Chats are deleted automatically ${keepDays} days after the last message.` : ""));
    const get = el("a", "btn-quiet btn-link", "Download my data");
    get.href = `${API}/api/v1/auth/my-data`;
    get.setAttribute("download", "");
    dl.append(get);

    const del = section("Delete my account", `This deletes your account, your chats, your tickets and any `
      + `requests still waiting. ${shop} keeps records of past orders and payments for its accounts, without `
      + "your name or email. This can't be undone.");
    const form = el("form", "login-form");
    form.noValidate = true;
    const [f1, password] = passwordField("delete-password", "Your password", "current-password");
    const sure = el("label", "check-line");
    const box = el("input");
    box.type = "checkbox"; box.id = "delete-sure";
    sure.append(box, " I understand this can't be undone");
    const err = errorLine();
    const go = button("Delete my account");
    go.classList.add("btn-danger");
    form.append(f1, sure, err, go);
    del.append(form);
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      err.hidden = true;
      if (!password.value) { showError(err, "Enter your password."); password.focus(); return; }
      if (!box.checked) { showError(err, "Tick the box to confirm."); box.focus(); return; }
      go.disabled = true;
      try {
        const res = await post("/api/v1/auth/delete-account", { password: password.value });
        if (!res.ok) { showError(err, res.detail || "That didn't work. Try again."); return; }
        done("Account deleted", res.data.detail, res.data.redirect, "Back to the help page");
      } catch { showError(err, "Can't reach the server. Check your connection and try again."); }
      finally { go.disabled = false; }
    });

    panel.append(pw, dl, del, linkLine("", "Back to the chat", back));
  }

  // ---------- start ----------

  const start = () => {
    if (emailLink && emailLink.kind === "reset") return reset(emailLink.token);
    if (emailLink && emailLink.kind === "verify") return verify(emailLink.token);
    if (emailLink && emailLink.kind === "invite") return invite(emailLink.token);
    if (params.has("change")) return change(params.get("change"));
    if (params.has("account")) return myAccount();
    if (params.has("forgot")) return forgot(params.get("forgot"), params.get("business"));
    view("Nothing to do here", "This page opens from a link in an email, or from the sign-in pages.");
    panel.append(linkLine("", "Go to the help page", "/"));
  };
  // A new link opened in a tab that already shows this page only changes the part after the #, which doesn't
  // reload the page by itself: start again so the new link is used.
  window.addEventListener("hashchange", () => window.location.reload());
  Promise.resolve(start()).catch(() => view("Something went wrong", "Can't reach the server. Check your connection and reload the page."));
})();
