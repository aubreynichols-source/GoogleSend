/* GoogleSend dashboard. Vanilla JS, no build step. All user/contact data is set via textContent. */
(() => {
  "use strict";
  const $ = (s, el = document) => el.querySelector(s);
  const view = $("#view");
  let status = null, pollTimer = null;

  // ---------- tiny DOM helper ----------
  function h(tag, attrs, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v == null || v === false) continue;
      if (k === "class") el.className = v;
      else if (k === "style") el.style.cssText = v;
      else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
      else if (k === "html") throw new Error("no html");
      else el.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids.flat()) {
      if (kid == null || kid === false) continue;
      el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    }
    return el;
  }

  // ---------- API ----------
  async function api(path, opts = {}) {
    const res = await fetch("/api/" + path, {
      method: opts.method || (opts.body ? "POST" : "GET"),
      headers: { "Content-Type": "application/json" },
      body: opts.body ? JSON.stringify(opts.body) : undefined,
      credentials: "same-origin",
    });
    if (res.status === 401) { showLogin(); throw new Error("Please sign in"); }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || res.statusText);
    return data;
  }

  // ---------- feedback ----------
  function toast(msg, kind = "ok") {
    const t = h("div", { class: "toast " + kind }, h("span", {}, msg));
    $("#toasts").append(t);
    setTimeout(() => { t.classList.add("out"); setTimeout(() => t.remove(), 400); }, 4200);
  }
  async function busy(btn, fn) {
    btn.classList.add("loading"); btn.disabled = true;
    try { return await fn(); } catch (e) { toast(e.message, "bad"); } finally { btn.classList.remove("loading"); btn.disabled = false; }
  }
  document.addEventListener("pointerdown", (e) => {
    const b = e.target.closest(".btn"); if (!b) return;
    const r = b.getBoundingClientRect(), d = Math.max(r.width, r.height);
    const s = h("span", { class: "ripple", style: `width:${d}px;height:${d}px;left:${e.clientX - r.left - d / 2}px;top:${e.clientY - r.top - d / 2}px` });
    b.append(s); setTimeout(() => s.remove(), 600);
  });
  document.addEventListener("pointermove", (e) => {
    const c = e.target.closest(".card"); if (!c) return;
    const r = c.getBoundingClientRect();
    c.style.setProperty("--mx", e.clientX - r.left + "px"); c.style.setProperty("--my", e.clientY - r.top + "px");
  });
  function countUp(el, to, dur = 1100) {
    const from = Number(el.dataset.v || 0); el.dataset.v = to;
    if (from === to) { el.textContent = fmt(to); return; }
    const t0 = performance.now();
    const step = (t) => {
      const p = Math.min(1, (t - t0) / dur), e = 1 - Math.pow(1 - p, 4);
      el.textContent = fmt(Math.round(from + (to - from) * e));
      if (p < 1) requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  }
  const fmt = (n) => Number(n).toLocaleString();
  const ago = (iso) => {
    if (!iso) return "never";
    const s = (Date.now() - new Date(iso)) / 1000;
    if (s < 0) return "in " + dur(-s);
    return dur(s) + " ago";
  };
  const dur = (s) => s < 60 ? Math.round(s) + "s" : s < 3600 ? Math.round(s / 60) + "m" : s < 86400 ? Math.round(s / 3600) + "h" : Math.round(s / 86400) + "d";
  const clock = (iso) => new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });

  function modal(build) {
    const m = $("#modal"), card = $("#modalCard");
    card.replaceChildren(); m.classList.remove("hidden");
    const close = () => m.classList.add("hidden");
    m.onclick = (e) => { if (e.target === m) close(); };
    build(card, close);
    const first = card.querySelector("input,textarea"); if (first) first.focus();
    return close;
  }
  function empty(title, text, action) {
    return h("div", { class: "card glass empty" }, h("div", { class: "orb" }), h("h4", {}, title), h("p", {}, text),
      action ? h("div", { style: "margin-top:18px" }, action) : null);
  }
  function page(title, subtitle, actions, ...body) {
    return h("div", { class: "page" },
      h("div", { class: "head" }, h("div", {}, h("h1", { class: "grad-text" }, title), h("p", {}, subtitle)), h("div", { class: "row" }, actions || [])),
      ...body);
  }
  function readFile(file) {
    return new Promise((ok, bad) => { const r = new FileReader(); r.onload = () => ok(r.result); r.onerror = bad; r.readAsText(file); });
  }
  function dropzone(label, onText) {
    const input = h("input", { type: "file", accept: ".csv,text/csv", class: "hidden" });
    const z = h("div", { class: "drop" }, h("div", { class: "ic-up" }, h("i", { class: "ic ic-upl" })),
      h("div", { class: "big" }, label), h("div", { class: "muted small" }, "Drop a CSV here or click to choose"), input);
    const take = async (f) => { if (!f) return; z.classList.add("over"); try { await onText(await readFile(f), f.name); } finally { z.classList.remove("over"); input.value = ""; } };
    z.addEventListener("click", () => input.click());
    input.addEventListener("change", () => take(input.files[0]));
    z.addEventListener("dragover", (e) => { e.preventDefault(); z.classList.add("over"); });
    z.addEventListener("dragleave", () => z.classList.remove("over"));
    z.addEventListener("drop", (e) => { e.preventDefault(); take(e.dataTransfer.files[0]); });
    return z;
  }

  // ---------- auth ----------
  function showLogin() {
    clearInterval(pollTimer);
    $("#app").classList.add("hidden"); $("#login").classList.remove("hidden");
  }
  $("#loginForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = e.target, btn = f.querySelector("button");
    btn.classList.add("loading");
    try {
      const res = await fetch("/api/login", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ user: f.user.value, password: f.password.value }) });
      const d = await res.json();
      if (!res.ok) throw new Error(d.error);
      $("#login").classList.add("hidden"); boot();
    } catch (err) {
      $("#loginErr").textContent = err.message; f.classList.remove("shake"); void f.offsetWidth; f.classList.add("shake");
    } finally { btn.classList.remove("loading"); }
  });

  // ---------- routing ----------
  const routes = { overview, inboxes, campaigns, campaign, activity, suppression, settings };
  function parseHash() {
    const raw = location.hash.slice(1) || "overview";
    const [path, query] = raw.split("?");
    const [name, ...rest] = path.split("/");
    return { name: routes[name] ? name : "overview", arg: rest.map(decodeURIComponent).join("/"), q: new URLSearchParams(query || "") };
  }
  async function render() {
    const r = parseHash();
    const navName = r.name === "campaign" ? "campaigns" : r.name;
    document.querySelectorAll("#nav a").forEach((a) => a.classList.toggle("on", a.dataset.r === navName));
    const on = $("#nav a.on"), glow = $("#navGlow");
    if (on) { glow.style.transform = `translateY(${on.offsetTop}px)`; glow.style.opacity = 1; }
    try { view.replaceChildren(await routes[r.name](r)); window.scrollTo({ top: 0, behavior: "smooth" }); }
    catch (e) { if (e.message !== "Please sign in") view.replaceChildren(page("Something went wrong", e.message)); }
  }
  window.addEventListener("hashchange", render);

  async function refreshStatus() {
    try {
      status = await api("status");
      const p = $("#engine .pulse");
      p.className = "pulse" + (status.dry_run ? " dry" : "");
      $("#engineText").textContent = status.dry_run ? "Dry run · nothing really sends" : "Live · checked " + ago(status.last_tick);
      if (parseHash().name === "overview") updateOverview();
    } catch (_) {}
  }

  // ---------- Overview ----------
  async function overview() {
    status = await api("status");
    const s = status.stats;
    const stat = (id, label, sub) => h("div", { class: "card glass stat" }, h("div", { class: "spot" }), h("h3", {}, label),
      h("div", { class: "num", id }, "0"), h("div", { class: "sub", id: id + "Sub" }, sub || ""));
    const cap = h("div", { class: "card glass span2" }, h("div", { class: "spot" }),
      h("h3", {}, "Sending capacity, last 24 hours", h("span", { id: "capTxt" }, "")),
      h("div", { class: "meter" }, h("i", { id: "capBar" })),
      h("p", { class: "muted small", style: "margin-top:12px" }, "Each inbox has its own daily cap and a random pause between emails, so nothing goes out in bursts."));
    const chart = h("div", { class: "card glass span2" }, h("h3", {}, "Emails sent per hour"), h("div", { class: "chart", id: "chart" }),
      h("div", { class: "axis" }, h("span", {}, "24h ago"), h("span", {}, "12h"), h("span", {}, "now")));
    const feed = h("div", { class: "card glass span2" }, h("h3", {}, "Live engine log"), h("div", { class: "feed", id: "feed" }));
    const el = page("Overview", "Your sending engine at a glance.",
      [h("a", { class: "btn", href: "#inboxes" }, "Add inbox"), h("a", { class: "btn primary", href: "#campaigns" }, h("span", {}, "New campaign"))],
      h("div", { class: "grid g4 stagger" },
        stat("stSent", "Sent (24h)"), stat("stQueued", "Queued contacts"), stat("stReplied", "Replies"), stat("stInboxes", "Active inboxes"),
        cap, h("div", { class: "card glass span2 stat" }, h("div", { class: "spot" }), h("h3", {}, "Health"),
          h("div", { class: "grid g3" },
            h("div", {}, h("div", { class: "num", id: "stBounced", style: "font-size:24px" }, "0"), h("div", { class: "sub" }, "Bounced")),
            h("div", {}, h("div", { class: "num", id: "stUnsub", style: "font-size:24px" }, "0"), h("div", { class: "sub" }, "Unsubscribed")),
            h("div", {}, h("div", { class: "num", id: "stErr", style: "font-size:24px" }, "0"), h("div", { class: "sub" }, "Errors (24h)")))),
        chart, feed));
    setTimeout(updateOverview, 30);
    return el;
  }
  function updateOverview() {
    if (!status || !$("#stSent")) return;
    const s = status.stats;
    countUp($("#stSent"), s.sent_24h); countUp($("#stQueued"), s.queued); countUp($("#stReplied"), s.replied);
    countUp($("#stInboxes"), s.inboxes_active); countUp($("#stBounced"), s.bounced); countUp($("#stUnsub"), s.unsubscribed); countUp($("#stErr"), s.errors_24h);
    $("#stSentSub").textContent = fmt(s.sent_total) + " all time";
    $("#stQueuedSub").textContent = fmt(s.contacts) + " contacts total";
    const pct = s.capacity_24h ? Math.min(100, (100 * s.sent_24h) / s.capacity_24h) : 0;
    $("#capBar").style.width = pct + "%";
    $("#capTxt").textContent = `${fmt(s.sent_24h)} / ${fmt(s.capacity_24h)}`;
    const chart = $("#chart");
    if (chart.dataset.sig !== s.hourly.join(",")) {
      chart.dataset.sig = s.hourly.join(",");
      const max = Math.max(1, ...s.hourly);
      chart.replaceChildren(...s.hourly.map((v, i) => h("div", {
        class: "bar" + (v ? "" : " zero"), "data-tip": `${v} sent · ${23 - i}h ago`,
        style: `height:${Math.max(2, (100 * v) / max)}%;animation-delay:${i * 25}ms` })));
    }
    const feed = $("#feed");
    const log = status.log || [];
    feed.replaceChildren(...(log.length ? log.slice(0, 30).map((l) => h("div", {}, h("span", { class: "dot " + l.kind }), h("time", {}, clock(l.at)), h("span", {}, l.text)))
      : [h("p", { class: "muted small" }, "Nothing yet. Start a campaign and sends will stream in here.")]));
  }

  // ---------- Inboxes ----------
  async function inboxes(r) {
    if (r.q.get("connected")) toast("Connected " + r.q.get("connected"));
    if (r.q.get("error")) toast(r.q.get("error"), "bad");
    if (r.q.toString()) history.replaceState(null, "", "#inboxes");
    const [list, st] = await Promise.all([api("inboxes"), api("status")]);
    const connectBtn = h("a", { class: "btn primary", href: "/oauth/start" }, h("i", { class: "ic-g" }), h("span", {}, "Connect Google inbox"));
    if (!st.oauth_ready) connectBtn.addEventListener("click", (e) => { e.preventDefault(); toast("Add GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET to .env, then restart.", "bad"); });
    const cards = list.map((ib) => {
      const pct = Math.round((100 * ib.sent_24h) / Math.max(1, ib.daily_limit));
      const ring = h("div", { class: "ring" }, h("span", {}, `${ib.sent_24h}/${ib.daily_limit}`));
      setTimeout(() => ring.style.setProperty("--p", pct), 60);
      const resting = ib.next_allowed_at && new Date(ib.next_allowed_at) > new Date();
      return h("div", { class: "card glass inbox" }, h("div", { class: "spot" }), ring,
        h("div", { class: "meta" },
          h("div", { class: "em", title: ib.email }, ib.email),
          h("div", { class: "row small muted", style: "margin-top:6px" },
            h("span", { class: "pill " + (ib.active ? "ok" : "bad") }, ib.active ? (resting ? "pausing" : "ready") : "off"),
            h("span", { class: "pill info" }, ib.auth_type === "oauth" ? "Gmail API" : "App password"),
            ib.from_name ? h("span", {}, ib.from_name) : null),
          h("div", { class: "actions" },
            h("button", { class: "btn sm", onclick: (e) => busy(e.currentTarget, async () => {
              const t = await api(`inboxes/${encodeURIComponent(ib.email)}/test`, { method: "POST" });
              t.ok ? toast(ib.email + " is connected") : toast(t.error, "bad"); }) }, h("span", {}, "Test")),
            h("button", { class: "btn sm", onclick: () => limitModal(ib) }, "Limit"),
            h("button", { class: "btn sm", onclick: (e) => busy(e.currentTarget, async () => { await api(`inboxes/${encodeURIComponent(ib.email)}/toggle`, { method: "POST" }); render(); }) },
              h("span", {}, ib.active ? "Turn off" : "Turn on")),
            ib.auth_type === "oauth" ? h("a", { class: "btn sm ghost", href: "/oauth/start?hint=" + encodeURIComponent(ib.email) }, "Reconnect") : null,
            h("button", { class: "btn sm ghost danger", onclick: async () => {
              if (!confirm("Remove " + ib.email + "?")) return;
              await api(`inboxes/${encodeURIComponent(ib.email)}`, { method: "DELETE" }); toast("Removed"); render(); } }, "Remove"))));
    });
    return page("Inboxes", "Your Inbox Kit Google inboxes. Each one sends on its own schedule and cap.",
      [h("button", { class: "btn", onclick: addInboxModal }, "Add with app password"), connectBtn],
      list.length ? h("div", { class: "grid g3 stagger" }, cards)
        : empty("No inboxes yet", "Connect an inbox with Google sign-in, or import a CSV of inboxes with app passwords.", connectBtn.cloneNode(true)),
      h("div", { class: "card glass", style: "margin-top:16px" }, h("h3", {}, "Bulk import inboxes (app passwords)"),
        dropzone("Import inboxes CSV", async (text) => {
          const r = await api("inboxes/import", { body: { csv: text } });
          toast(`Imported ${r.imported} inboxes` + (r.errors.length ? `, ${r.errors.length} rows skipped` : ""), r.errors.length ? "bad" : "ok");
          render();
        }),
        h("p", { class: "muted small", style: "margin-top:10px" }, "Columns: email, app_password, name (optional), daily_limit (optional, default 30).")));
  }
  function addInboxModal() {
    modal((card, close) => {
      const f = h("form", {},
        h("label", {}, "Email", h("input", { name: "email", type: "email", required: true })),
        h("label", {}, "App password", h("input", { name: "password", type: "password", required: true })),
        h("label", {}, "Sender name", h("input", { name: "from_name", placeholder: "Jane from Acme" })),
        h("label", {}, "Daily limit", h("input", { name: "daily_limit", type: "number", min: 1, max: 200, value: 30 })),
        h("div", { class: "row", style: "justify-content:flex-end" }, h("button", { class: "btn ghost", type: "button", onclick: close }, "Cancel"),
          h("button", { class: "btn primary", type: "submit" }, h("span", {}, "Save inbox"))));
      f.addEventListener("submit", (e) => { e.preventDefault(); busy(f.querySelector("[type=submit]"), async () => {
        await api("inboxes", { body: Object.fromEntries(new FormData(f)) }); close(); toast("Inbox saved"); render(); }); });
      card.append(h("h2", {}, "Add inbox"), h("p", { class: "muted" }, "Needs 2-Step Verification on the Google account, then an app password from myaccount.google.com/apppasswords."), f);
    });
  }
  function limitModal(ib) {
    modal((card, close) => {
      const f = h("form", {}, h("label", {}, "Emails per 24 hours", h("input", { name: "daily_limit", type: "number", min: 1, max: 200, value: ib.daily_limit })),
        h("p", { class: "muted small" }, "For cold outreach, 20 to 40 per inbox per day is a safe range. The hard maximum here is 200."),
        h("div", { class: "row", style: "justify-content:flex-end" }, h("button", { class: "btn primary", type: "submit" }, h("span", {}, "Save"))));
      f.addEventListener("submit", (e) => { e.preventDefault(); busy(f.querySelector("button"), async () => {
        await api(`inboxes/${encodeURIComponent(ib.email)}/limit`, { body: { daily_limit: f.daily_limit.value } }); close(); render(); }); });
      card.append(h("h2", {}, "Daily limit"), h("p", { class: "muted" }, ib.email), f);
    });
  }

  // ---------- Campaigns ----------
  async function campaigns() {
    const list = await api("campaigns");
    const newBtn = h("button", { class: "btn primary", onclick: newCampaignModal }, h("span", {}, "New campaign"));
    return page("Campaigns", "Each campaign is a sequence: a first email plus optional follow-ups.", [newBtn],
      list.length ? h("div", { class: "grid g3 stagger" }, list.map((c) => {
        const s = c.summary;
        return h("div", { class: "card glass camp", onclick: () => (location.hash = "campaign/" + encodeURIComponent(c.name)) },
          h("div", { class: "spot" }),
          h("div", { class: "row", style: "justify-content:space-between" }, h("h4", {}, c.name), h("span", { class: "pill " + c.status }, c.status)),
          h("div", { class: "muted small" }, `${c.config.steps.length} step${c.config.steps.length > 1 ? "s" : ""} · ${c.config.window_start}–${c.config.window_end} ${c.config.timezone}`),
          h("div", { class: "kpis" },
            h("div", {}, h("b", {}, fmt(s.total)), h("small", {}, "contacts")),
            h("div", {}, h("b", {}, fmt(s.sent)), h("small", {}, "sent")),
            h("div", {}, h("b", {}, fmt(s.replied || 0)), h("small", {}, "replies")),
            h("div", {}, h("b", {}, s.reply_rate + "%"), h("small", {}, "reply rate"))),
          h("div", { class: "meter" }, h("i", { style: `width:${s.total ? (100 * (s.total - (s.active || 0))) / s.total : 0}%` })));
      })) : empty("No campaigns yet", "Create one, paste your template, drop in a CSV, and press start.", newBtn.cloneNode(true)));
  }
  function newCampaignModal() {
    modal((card, close) => {
      const f = h("form", {}, h("label", {}, "Campaign name", h("input", { name: "name", required: true, placeholder: "Q1 outreach" })),
        h("div", { class: "row", style: "justify-content:flex-end" }, h("button", { class: "btn primary", type: "submit" }, h("span", {}, "Create"))));
      f.addEventListener("submit", (e) => { e.preventDefault(); busy(f.querySelector("button"), async () => {
        const name = f.name.value.trim();
        await api("campaigns", { body: { name, config: { steps: [{ subject: "Quick question, {first_name|there}", body: "Hi {first_name|there},\n\n", delay_days: 0 }] } } });
        close(); location.hash = "campaign/" + encodeURIComponent(name); }); });
      card.append(h("h2", {}, "New campaign"), f);
    });
  }

  async function campaign(r) {
    const all = await api("campaigns");
    const c = all.find((x) => x.name === r.arg);
    if (!c) return page("Not found", "That campaign doesn't exist.");
    const cfg = structuredClone(c.config);
    const tabs = ["Sequence", "Contacts", "Schedule"];
    let tab = r.q.get("tab") || "Sequence";
    const body = h("div", {});
    const tabBar = h("div", { class: "tabs" }, tabs.map((t) => h("button", { class: t === tab ? "on" : "", onclick: (e) => {
      tab = t; tabBar.querySelectorAll("button").forEach((b) => b.classList.toggle("on", b === e.currentTarget)); draw(); } }, t)));
    const save = async (quiet) => { await api("campaigns", { body: { name: c.name, config: cfg } }); if (!quiet) toast("Saved"); };
    const running = c.status === "running";
    const startBtn = h("button", { class: "btn " + (running ? "" : "primary"), onclick: (e) => busy(e.currentTarget, async () => {
      if (!running) await save(true);
      await api(`campaigns/${encodeURIComponent(c.name)}/${running ? "pause" : "start"}`, { method: "POST" });
      toast(running ? "Paused" : "Campaign is live"); render(); }) }, h("span", {}, running ? "Pause" : "Start sending"));
    const s = c.summary;

    function draw() {
      if (tab === "Sequence") body.replaceChildren(sequenceTab());
      if (tab === "Contacts") contactsTab().then((x) => body.replaceChildren(x));
      if (tab === "Schedule") body.replaceChildren(scheduleTab());
    }

    function sequenceTab() {
      const prev = h("div", { class: "preview" }, h("div", { class: "subj" }, "Preview"), "…");
      let prevStep = 0, t;
      const refresh = () => { clearTimeout(t); t = setTimeout(async () => {
        try {
          const p = await api(`campaigns/${encodeURIComponent(c.name)}/preview`, { body: { config: cfg } });
          const st = p.steps[Math.min(prevStep, p.steps.length - 1)];
          prev.replaceChildren(...(st.error ? [h("div", { class: "subj", style: "color:#c0264b" }, st.error)]
            : [h("div", { class: "subj" }, st.subject), st.body]));
        } catch (e) { prev.replaceChildren(h("div", { class: "subj", style: "color:#c0264b" }, e.message)); }
      }, 250); };
      const list = h("div", { class: "steps" });
      const drawSteps = () => {
        list.replaceChildren();
        cfg.steps.forEach((st, i) => {
          if (i) list.append(h("div", { class: "connector" }));
          const subj = h("input", { value: st.subject || "", placeholder: i ? "Leave empty to reply in the same thread" : "Subject" });
          const delay = h("input", { type: "number", min: i ? 1 : 0, step: "1", value: st.delay_days || (i ? 3 : 0), disabled: i === 0 });
          const bodyEl = h("textarea", {}, st.body || "");
          subj.addEventListener("input", () => { st.subject = subj.value; prevStep = i; refresh(); });
          bodyEl.addEventListener("input", () => { st.body = bodyEl.value; prevStep = i; refresh(); });
          delay.addEventListener("input", () => { st.delay_days = Number(delay.value); });
          [subj, bodyEl].forEach((x) => x.addEventListener("focus", () => { prevStep = i; refresh(); }));
          list.append(h("div", { class: "step", style: `animation-delay:${i * 60}ms` }, h("span", { class: "tag" }, i ? `Follow-up ${i}` : "First email"),
            h("div", { class: "step-grid" }, h("label", {}, "Subject", subj), h("label", {}, i ? "Days after previous" : "Send", i ? delay : h("input", { value: "Immediately", disabled: true }))),
            h("label", { style: "margin-top:12px" }, "Body", bodyEl),
            i ? h("div", { class: "row", style: "justify-content:flex-end;margin-top:10px" },
              h("button", { class: "btn sm ghost danger", onclick: () => { cfg.steps.splice(i, 1); drawSteps(); refresh(); } }, "Remove step")) : null));
        });
      };
      drawSteps(); refresh();
      const footer = h("textarea", { style: "min-height:80px", placeholder: "Acme Inc · 123 Main St, City, ST · Reply \"stop\" and we won't email you again." }, cfg.footer || "");
      footer.addEventListener("input", () => { cfg.footer = footer.value; refresh(); });
      return h("div", { class: "grid g2", style: "align-items:start" },
        h("div", { class: "stagger" }, list,
          h("div", { class: "row", style: "margin-top:14px" },
            h("button", { class: "btn", onclick: () => { cfg.steps.push({ subject: "", body: "", delay_days: 3 }); drawSteps(); } }, "+ Add follow-up"),
            h("button", { class: "btn primary", onclick: (e) => busy(e.currentTarget, () => save()) }, h("span", {}, "Save sequence"))),
          h("div", { class: "card glass", style: "margin-top:16px" }, h("h3", {}, "Footer (added to every email)"), footer,
            h("p", { class: "muted small", style: "margin-top:10px" }, "US law (CAN-SPAM) requires your business address and a way to opt out. Replies saying stop or unsubscribe are handled automatically."))),
        h("div", { style: "position:sticky;top:18px" }, h("div", { class: "card glass" },
          h("h3", {}, "Live preview", h("span", { class: "small" }, "uses your first contact")), prev,
          h("p", { class: "muted small", style: "margin-top:12px" }, "Merge fields come from your CSV columns: {first_name}, {company}, any column. Add a fallback with {first_name|there}."))));
    }

    async function contactsTab() {
      const rows = await api(`campaigns/${encodeURIComponent(c.name)}/contacts`);
      const result = h("div", {});
      return h("div", { class: "stagger" },
        h("div", { class: "card glass" }, dropzone("Import contacts CSV", async (text, fname) => {
          const res = await api(`campaigns/${encodeURIComponent(c.name)}/import`, { body: { csv: text } });
          result.replaceChildren(h("div", { class: "row", style: "margin-top:14px" },
            h("span", { class: "pill ok" }, `${res.enrolled} queued`), h("span", { class: "pill info" }, `${res.duplicates} duplicates`),
            h("span", { class: "pill warn" }, `${res.skipped_invalid} invalid`), h("span", { class: "pill bad" }, `${res.skipped_suppressed} on do-not-email`)));
          toast(`${fname}: ${res.enrolled} contacts queued`);
          setTimeout(() => { tab = "Contacts"; draw(); }, 1400);
        }), result, h("p", { class: "muted small", style: "margin-top:10px" }, "Needs an email column. Every other column becomes a merge field. Duplicates and do-not-email addresses are skipped.")),
        rows.length ? h("div", { class: "card glass", style: "margin-top:16px;overflow:auto" }, h("table", { class: "table" },
          h("thead", {}, h("tr", {}, ["Email", "Name", "Status", "Step", "Next", "Inbox"].map((x) => h("th", {}, x)))),
          h("tbody", {}, rows.map((x, i) => h("tr", { style: `animation-delay:${Math.min(i, 20) * 20}ms` },
            h("td", {}, x.email), h("td", {}, [x.fields.first_name, x.fields.last_name].filter(Boolean).join(" ")),
            h("td", {}, h("span", { class: "pill " + x.status }, x.status)), h("td", {}, x.step),
            h("td", { class: "muted" }, x.status === "active" ? ago(x.next_at) : "—"), h("td", { class: "muted small" }, x.inbox_email || "—"))))))
          : null);
    }

    function scheduleTab() {
      const dayNames = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
      const days = h("div", { class: "days" }, dayNames.map((d, i) => {
        const b = h("button", { class: cfg.days.includes(i) ? "on" : "", type: "button" }, d);
        b.addEventListener("click", () => { cfg.days = cfg.days.includes(i) ? cfg.days.filter((x) => x !== i) : [...cfg.days, i].sort(); b.classList.toggle("on"); });
        return b;
      }));
      const inp = (key, type = "text", extra = {}) => { const e = h("input", { type, value: cfg[key], ...extra }); e.addEventListener("input", () => (cfg[key] = type === "number" ? Number(e.value) : e.value)); return e; };
      const zones = Intl.supportedValuesOf ? Intl.supportedValuesOf("timeZone") : [cfg.timezone];
      const tz = h("select", {}, zones.map((z) => h("option", { value: z, selected: z === cfg.timezone }, z)));
      tz.addEventListener("change", () => (cfg.timezone = tz.value));
      return h("div", { class: "grid g2 stagger" },
        h("div", { class: "card glass" }, h("h3", {}, "When to send"),
          h("label", {}, "Days", days),
          h("div", { class: "grid g2", style: "margin-top:14px" }, h("label", {}, "From", inp("window_start", "time")), h("label", {}, "Until", inp("window_end", "time"))),
          h("label", { style: "margin-top:14px" }, "Timezone", tz)),
        h("div", { class: "card glass" }, h("h3", {}, "Pacing"),
          h("div", { class: "grid g2" }, h("label", {}, "Min minutes between emails (per inbox)", inp("min_gap_minutes", "number", { min: 1 })),
            h("label", {}, "Max minutes between emails", inp("max_gap_minutes", "number", { min: 1 }))),
          h("label", { style: "margin-top:14px" }, "Max new contacts per day for this campaign (0 = no limit)", inp("daily_new_limit", "number", { min: 0 })),
          h("p", { class: "muted small", style: "margin-top:12px" }, "Each inbox also has its own 24-hour cap on the Inboxes page. Follow-ups are always sent from the same inbox, in the same thread.")),
        h("div", { class: "row span2" }, h("button", { class: "btn primary", onclick: (e) => busy(e.currentTarget, () => save()) }, h("span", {}, "Save schedule")),
          h("button", { class: "btn ghost danger", onclick: async () => {
            if (!confirm(`Delete campaign "${c.name}" and its send history? Contacts stay in your list.`)) return;
            await api(`campaigns/${encodeURIComponent(c.name)}`, { method: "DELETE" }); location.hash = "campaigns"; } }, "Delete campaign")));
    }

    draw();
    return page(c.name, `${fmt(s.total)} contacts · ${fmt(s.sent)} sent · ${fmt(s.replied || 0)} replies · ${s.reply_rate}% reply rate`,
      [h("span", { class: "pill " + c.status }, c.status), h("button", { class: "btn", onclick: () => testSendModal(cfg) }, "Send test"), startBtn],
      h("div", { style: "margin-bottom:18px" }, tabBar), body);
  }

  async function testSendModal(cfg) {
    const ibs = await api("inboxes");
    if (!ibs.length) return toast("Add an inbox first", "bad");
    modal((card, close) => {
      const sel = h("select", { name: "from" }, ibs.map((i) => h("option", { value: i.email }, i.email)));
      const f = h("form", {}, h("label", {}, "From inbox", sel), h("label", {}, "Send to", h("input", { name: "to", type: "email", required: true, placeholder: "you@yourcompany.com" })),
        h("div", { class: "row", style: "justify-content:flex-end" }, h("button", { class: "btn primary", type: "submit" }, h("span", {}, "Send test"))));
      f.addEventListener("submit", (e) => { e.preventDefault(); busy(f.querySelector("button"), async () => {
        const st = cfg && cfg.steps[0];
        const r = await api("send-test", { body: { from: sel.value, to: f.to.value, subject: st ? "[TEST] " + st.subject : undefined,
          body: st ? st.body + (cfg.footer ? "\n\n" + cfg.footer : "") : undefined } });
        r.ok ? (toast("Test sent to " + f.to.value), close()) : toast(r.error, "bad"); }); });
      card.append(h("h2", {}, "Send a test email"), h("p", { class: "muted" }, "Sends the first step to yourself, with merge fields left as written."), f);
    });
  }

  // ---------- Activity ----------
  async function activity() {
    const rows = await api("activity");
    return page("Activity", "Every send attempt, newest first.", [h("button", { class: "btn", onclick: render }, "Refresh")],
      rows.length ? h("div", { class: "card glass", style: "overflow:auto" }, h("table", { class: "table" },
        h("thead", {}, h("tr", {}, ["Time", "To", "From inbox", "Campaign", "Step", "Status"].map((x) => h("th", {}, x)))),
        h("tbody", {}, rows.map((x, i) => h("tr", { style: `animation-delay:${Math.min(i, 25) * 18}ms` },
          h("td", { class: "muted" }, new Date(x.sent_at).toLocaleString()), h("td", {}, x.to_email), h("td", { class: "muted small" }, x.inbox_email),
          h("td", {}, x.campaign), h("td", {}, x.step + 1),
          h("td", { title: x.error || "" }, h("span", { class: "pill " + x.status }, x.status), x.error ? h("div", { class: "small muted", style: "margin-top:4px;max-width:340px" }, x.error) : null))))))
        : empty("No sends yet", "Once a campaign is running, every email shows up here."));
  }

  // ---------- Suppression ----------
  async function suppression() {
    const rows = await api("suppression");
    const ta = h("textarea", { placeholder: "one email per line", style: "min-height:100px" });
    return page("Do-not-email list", "Bounces, unsubscribes and anyone you add here are never emailed again, in any campaign.", [],
      h("div", { class: "grid g2 stagger", style: "align-items:start" },
        h("div", { class: "card glass" }, h("h3", {}, "Add addresses"), ta,
          h("div", { class: "row", style: "margin-top:12px" }, h("button", { class: "btn primary", onclick: (e) => busy(e.currentTarget, async () => {
            const emails = ta.value.split(/[\s,;]+/).filter(Boolean);
            const r = await api("suppression", { body: { emails } }); toast(`Added ${r.count}`); render(); }) }, h("span", {}, "Add"))),
          h("div", { style: "margin-top:16px" }, dropzone("Import do-not-email CSV", async (text) => {
            const emails = (text.match(/[^\s,;"<>]+@[^\s,;"<>]+\.[A-Za-z]{2,}/g) || []);
            const r = await api("suppression", { body: { emails } }); toast(`Added ${r.count}`); render(); }))),
        h("div", { class: "card glass", style: "overflow:auto;max-height:70vh" }, h("h3", {}, `${fmt(rows.length)} addresses`),
          rows.length ? h("table", { class: "table" }, h("tbody", {}, rows.map((x) => h("tr", {}, h("td", {}, x.email),
            h("td", {}, h("span", { class: "pill " + x.reason }, x.reason)), h("td", { class: "muted small" }, ago(x.created_at))))))
            : h("p", { class: "muted" }, "Empty. Nice."))));
  }

  // ---------- Settings ----------
  async function settings() {
    const st = await api("status");
    const copy = (txt) => h("button", { class: "btn sm", onclick: () => { navigator.clipboard.writeText(txt); toast("Copied"); } }, "Copy");
    return page("Settings", "Connection details and how the engine behaves.", [],
      h("div", { class: "grid g2 stagger" },
        h("div", { class: "card glass" }, h("h3", {}, "Google OAuth"),
          h("p", {}, st.oauth_ready ? h("span", { class: "pill ok" }, "Client configured") : h("span", { class: "pill bad" }, "Missing GOOGLE_CLIENT_ID / SECRET in .env")),
          h("p", { class: "muted small", style: "margin:14px 0 6px" }, "Authorized redirect URI to add in Google Cloud Console:"),
          h("div", { class: "row" }, h("code", { style: "background:rgba(0,0,0,.35);padding:8px 10px;border-radius:10px;word-break:break-all" }, st.redirect_uri), copy(st.redirect_uri))),
        h("div", { class: "card glass" }, h("h3", {}, "Engine"),
          h("p", {}, st.dry_run ? h("span", { class: "pill warn" }, "Dry run: emails are written to files, not sent") : h("span", { class: "pill ok" }, "Live sending")),
          h("p", { class: "muted small", style: "margin-top:12px" }, `Last scheduler run: ${ago(st.last_tick)}. Last reply/bounce check: ${ago(st.last_check)}.`),
          h("p", { class: "muted small", style: "margin-top:8px" }, "The scheduler runs every 20 seconds. Inboxes are checked for replies, bounces and unsubscribes every 5 minutes.")),
        h("div", { class: "card glass span2" }, h("h3", {}, "API"),
          h("p", { class: "muted small" }, "Add contacts from other tools with an API key (set GOOGLESEND_API_KEY in .env):"),
          h("pre", { style: "margin-top:10px;background:rgba(0,0,0,.35);padding:14px;border-radius:12px;overflow:auto;font-size:12px" },
            `curl -X POST ${location.origin}/api/campaigns/<campaign>/contacts \\\n  -H "X-API-Key: $GOOGLESEND_API_KEY" -H "Content-Type: application/json" \\\n  -d '{"contacts":[{"email":"ann@acme.com","first_name":"Ann","company":"Acme"}]}'`))));
  }

  // ---------- boot ----------
  async function boot() {
    try { await api("status"); } catch (_) { return; }
    $("#login").classList.add("hidden"); $("#app").classList.remove("hidden");
    await render(); refreshStatus();
    clearInterval(pollTimer); pollTimer = setInterval(refreshStatus, 5000);
  }
  boot();
})();
