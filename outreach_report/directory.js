(() => {
  "use strict";

  const byId = id => document.getElementById(id);
  const rows = JSON.parse(byId("report-data").textContent);
  const meta = JSON.parse(byId("report-meta").textContent);
  const jobs = meta.job_mode;
  const pageSize = 50;
  const format = n => n.toLocaleString("en-US");
  const ref = r => jobs ? r.source_table + "/" + r.job_id : r.domain;
  const readable = s => String(s || "").replaceAll("_", " ");
  const targetLabels = {founder: "Founder", hiring_manager: "Hiring manager",
    hiring_manager_or_ta: "Hiring manager", unknown: "Size unknown"};
  const mailboxLabels = {verified: "Verified address", mx_valid: "Domain only",
    invalid: "Invalid", unverified: "Unverified", unknown: "Unchecked"};
  const own = (obj, key) => obj != null && Object.hasOwn(obj, key) ? obj[key] : undefined;
  const target = r => own(targetLabels, r.target_role) || "Size unknown";
  const mailbox = r => own(mailboxLabels, r.primary_email_verified) || "Unchecked";
  const reasons = {
    missing_headcount: "Company size unknown",
    missing_domain: "Employer domain missing",
    missing_contact: "No matching contact",
    job_lead: "Job contact, role unconfirmed",
    department_lead: "Department lead only",
    verify_email: "Mailbox unconfirmed",
  };
  const reason = status => own(reasons, status) || "";
  const state = {queue: "", page: 0, sort: "", order: 1, open: null, focused: -1, results: []};
  const filters = jobs ? {
    "All results": () => true,
    "Matched addresses": r => r.match_status === "matched" && !!r.primary_email,
    "Unconfirmed leads": r => !!r.review_email,
    "Missing headcount": r => r.match_status === "missing_headcount",
    "Missing domain": r => r.match_status === "missing_domain",
    "No matching contact": r => r.match_status === "missing_contact",
  } : {
    "All results": () => true, "Direct email": r => r.is_direct_email,
    "LinkedIn only": r => r.is_linkedin_only, "High confidence": r => r.confidence === "high",
    "Needs review": r => r.needs_review,
  };
  const columns = [
    [jobs ? "Opening" : "Company", jobs ? "job_title" : "company_name"],
    [jobs ? "Employer" : "Jobs in 30 days", jobs ? "company_name" : "jobs_30d"],
    ["Target", "employee_count"], ["Contact", "primary_name"], ["Next step", "queue"],
    [jobs ? "Published" : "Confidence", jobs ? "published_at" : "confidence"], ["", ""],
  ];
  const searchIndex = new Map(rows.map(r => [r, [
    ref(r), r.company_name, r.domain, r.job_title, r.department, r.location, r.primary_name,
    r.primary_email, r.review_email, r.primary_title, r.source_label, r.notes, r.match_evidence,
    r.match_status, target(r), ...r.alt_contacts.map(c => [c.name, c.title, c.email].join(" ")),
  ].join(" ").toLowerCase()]));
  const addresses = new Map();
  for (const r of rows) {
    if (r.primary_email) {
      const address = r.primary_email.toLowerCase();
      addresses.set(address, 1 + (addresses.get(address) || 0));
    }
  }

  function el(tag, text, cls) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }
  function button(text, handler, cls) {
    const node = el("button", text, cls);
    node.addEventListener("click", handler);
    return node;
  }
  function link(url, text) {
    // The generator validates the URL. Check again before creating a clickable link.
    if (!/^https?:\/\//i.test(url)) return el("span", text);
    const a = el("a", text);
    a.href = url;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    return a;
  }

  for (const name of Object.keys(filters)) byId("status").add(new Option(name, name));
  for (const [key, name] of Object.entries({"": jobs ? "All jobs" : "All companies", ...meta.queues})) {
    const tab = button(name, () => { state.queue = key; filter(); });
    tab.dataset.queue = key;
    tab.append(el("span"));
    byId("queues").append(tab);
  }
  for (const [label, key] of columns) {
    const th = el("th");
    th.scope = "col";
    if (key) {
      th.dataset.key = key;
      th.append(button(label, () => {
        state.order = state.sort === key ? -state.order : (["jobs_30d", "published_at"].includes(key) ? -1 : 1);
        state.sort = key;
        filter();
      }));
    } else th.setAttribute("aria-label", "Details");
    byId("columns").append(th);
  }

  function filter() {
    const query = byId("search").value.toLowerCase().trim();
    const role = byId("role").value;
    const narrow = byId("status").value;
    const matched = rows.filter(r => (!role || role === r.target_role ||
      (role === "hiring_manager" && r.target_role === "hiring_manager_or_ta")) &&
      (own(filters, narrow) || filters["All results"])(r) && searchIndex.get(r).includes(query));
    for (const tab of byId("queues").children) {
      const key = tab.dataset.queue;
      tab.setAttribute("aria-pressed", key === state.queue);
      tab.lastChild.textContent = format(key ? matched.filter(r => r.queue === key).length : matched.length);
    }
    byId("reset").hidden = !(role || query || state.queue || narrow !== "All results" || state.sort);
    state.results = matched.filter(r => !state.queue || state.queue === r.queue);
    const key = state.sort;
    function sortValue(r) {
      if (key === "queue") return Object.keys(meta.queues).indexOf(r.queue);
      if (key === "confidence") return ["high", "medium", "low", "none"].indexOf(r.confidence);
      return r[key];
    }
    if (key) state.results.sort((a, b) => {
      const x = sortValue(a), y = sortValue(b);
      if (x == null || x === "") return y == null || y === "" ? 0 : 1;
      if (y == null || y === "") return -1;
      return state.order * (typeof x === "number" ? x - y : x.localeCompare(y));
    });
    for (const th of document.querySelectorAll("th[data-key]")) {
      th.setAttribute("aria-sort", th.dataset.key !== key ? "none" : state.order > 0 ? "ascending" : "descending");
    }
    gotoPage(0);
  }

  function detailRow(r) {
    const row = el("tr", null, "detail");
    const block = el("td");
    block.colSpan = columns.length;
    const grid = el("div", null, "evidence");
    function section(name, ...lines) {
      const box = el("div");
      box.append(el("strong", name));
      for (const text of lines.filter(Boolean)) box.append(el("p", text));
      grid.append(box);
      return box;
    }
    const source = section(jobs ? "Listing" : "Company", ref(r), r.department,
      r.expiry_date && "Expires " + r.expiry_date);
    if (r.job_url) source.append(link(r.job_url, "Open listing"));
    if (r.company_website) source.append(link(r.company_website, "Company site"));
    if (r.company_linkedin_url) source.append(link(r.company_linkedin_url, "Company profile"));
    const decisions = section("Why this contact", r.match_evidence || reason(r.match_status) || r.primary_title,
      r.source_provider && "Source: " + r.source_label,
      r.headcount_source && "Company size from " + readable(r.headcount_source),
      r.last_error && "Last check: " + r.last_error);
    if (r.primary_linkedin_url) decisions.append(link(r.primary_linkedin_url, "Contact profile"));
    const address = r.primary_email || r.review_email;
    const uses = r.primary_email && addresses.get(r.primary_email.toLowerCase());
    const checks = section("Contact checks", r.primary_title, address && mailbox(r),
      r.primary_email_verified === "mx_valid" && "The domain accepts mail. This individual mailbox still needs verification.",
      jobs && uses > 1 && "This address appears on " + uses + " jobs.",
      r.restricted ? "The listing contains a contact restriction. Read it before taking any action." :
        r.recipient_restricted && "Another listing restricts outreach to this address.",
      !jobs && r.notes);
    const reviewVerified = (r.review_email_verified ? r.review_email_verified : r.primary_email_verified) === "verified";
    if (isSafeEmail(address) && !r.restricted && !r.recipient_restricted && r.queue !== "research") {
      checks.append(button("Copy address", () => copy(address, "Address copied")));
      if (r.is_actionable || (r.queue === "review_role" && reviewVerified) || r.queue === "check_mailbox") {
        checks.append(button("Draft email", () => draft(r), "primary"));
      }
    }
    if (r.alt_contacts.length) {
      const other = section("Other company contacts");
      for (const c of r.alt_contacts) {
        const line = el("p", [c.name, c.title, c.email, c.email_status].filter(Boolean).join(", "));
        if (c.linkedin_url) line.append(" ", link(c.linkedin_url, "Profile"));
        other.append(line);
      }
    }
    block.append(grid);
    row.append(block);
    return row;
  }

  function listing(r, idx) {
    const tr = el("tr", null, "listing");
    const opened = state.open === r;
    tr.classList.toggle("open", opened);
    tr.classList.toggle("focused", state.focused === idx);
    const cell = (title, sub, cls) => {
      const td = el("td", null, cls);
      td.append(el("span", title || "—"));
      if (sub) td.append(el("small", sub));
      tr.append(td);
    };
    if (jobs) cell(r.job_title || ref(r), r.location || r.department, "opening");
    cell(r.company_name, r.domain, "company");
    if (!jobs) cell(format(r.jobs_30d));
    const band = r.employee_min && r.employee_max
      ? format(r.employee_min) + (r.employee_max === 5000000 ? "+" : "–" + format(r.employee_max)) : "";
    cell(target(r), r.employee_count ? format(r.employee_count) + " people" : band || "Check headcount", "target");
    const address = r.primary_email || r.review_email;
    const contact = r.primary_name || address || (jobs ? "No address" : r.primary_title);
    cell(contact, r.primary_name && address || (address && r.primary_title) || "", "person");
    cell(own(meta.queues, r.queue) || "", r.restricted || r.recipient_restricted ? "See restriction" :
      reason(r.match_status) || (address ? mailbox(r) : r.source_label), "queue " + r.queue);
    cell(jobs ? r.published_at : r.confidence, null, "date");
    const toggle = button(opened ? "−" : "+", () => expand(idx), "toggle");
    toggle.setAttribute("aria-label", "Details for " + (r.job_title || r.company_name) + " " + ref(r));
    toggle.setAttribute("aria-expanded", opened);
    const last = el("td");
    last.append(toggle);
    tr.append(last);
    tr.addEventListener("click", e => {
      if (!e.target.closest("button, a") && !window.getSelection().toString()) expand(idx);
    });
    return tr;
  }

  function expand(idx) {
    const r = state.results[idx];
    state.open = state.open === r ? null : r;
    state.focused = idx;
    render();
    focusRow(idx);
  }
  function focusRow(idx) {
    const row = byId("results").querySelectorAll(".listing")[idx % pageSize];
    row?.querySelector(".toggle").focus({preventScroll: true});
    row?.scrollIntoView({block: "nearest"});
  }
  function gotoPage(number) {
    state.focused = -1;
    state.open = null;
    state.page = number;
    render();
  }
  function render(printAll = false) {
    const n = state.results.length;
    const start = printAll ? 0 : state.page * pageSize;
    const end = printAll ? n : Math.min(start + pageSize, n);
    byId("prev").disabled = start === 0;
    byId("next").disabled = end >= n;
    byId("export").disabled = n === 0;
    byId("empty").hidden = n > 0;
    byId("count").textContent = n ? format(start + 1) + "–" + format(end) + " of " + format(n) : "0 results";
    const frag = document.createDocumentFragment();
    for (let i = start; i < end; i++) {
      const row = state.results[i];
      frag.append(listing(row, i));
      if (state.open === row) frag.append(detailRow(row));
    }
    byId("results").replaceChildren(frag);
  }

  function isSafeEmail(text) {
    return /^[A-Za-z0-9._+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,63}$/.test(text);
  }
  function buildMailtoUrl(address, subject, message) {
    if (!isSafeEmail(address)) return "";
    return "mailto:" + address + "?subject=" + encodeURIComponent(subject.replace(/[\r\n]/g, " ")) +
      "&body=" + encodeURIComponent(message);
  }
  function draft(r) {
    const email = r.primary_email || r.review_email || "";
    const reviewVerified = (r.review_email_verified ? r.review_email_verified : r.primary_email_verified) === "verified";
    const allowed = !r.restricted && !r.recipient_restricted && isSafeEmail(email) &&
      (r.is_actionable || (r.queue === "review_role" && reviewVerified) || r.queue === "check_mailbox");
    if (!allowed) return;
    const rawName = String(r.primary_name || r.review_name || "").trim();
    const name = rawName ? rawName.split(/\s+/)[0] : "";
    const position = r.job_title || "open positions";
    byId("recipient").textContent = "To " + email;
    byId("subject").value = position + " at " + r.company_name;
    byId("message").value = (name ? "Hi " + name + "," : "Hello,") + "\n\n" +
      "We’re featuring " + position + " at " + r.company_name + " on Growth For Impact.\n\n" +
      "What would you like candidates to know about the team before they apply?\n\nBest,";
    function sync() {
      byId("mailto").href = buildMailtoUrl(email, byId("subject").value, byId("message").value);
    }
    byId("subject").oninput = byId("message").oninput = sync;
    sync();
    byId("draft").showModal();
  }
  let timer;
  async function copy(value, success) {
    const notice = byId("notice");
    (byId("draft").open ? byId("draft") : document.body).append(notice);
    try {
      await navigator.clipboard.writeText(value);
      notice.textContent = success;
    } catch {
      notice.textContent = "Clipboard access unavailable. Select the text to copy it.";
    }
    notice.hidden = false;
    clearTimeout(timer);
    timer = setTimeout(() => { notice.hidden = true; }, 3000);
  }
  function csvCell(value) {
    let text = String(value ?? "");
    if (/^[\t\r]|^\s*[=+\-@]/.test(text)) text = "'" + text;
    return '"' + text.replaceAll('"', '""') + '"';
  }
  function download() {
    const lines = [meta.fields.join(",")];
    for (const row of state.results) lines.push(meta.fields.map(key => csvCell(
      key === "alt_contacts_json" ? JSON.stringify(row.alt_contacts) : row[key]
    )).join(","));
    const url = URL.createObjectURL(new Blob(["\uFEFF" + lines.join("\r\n")], {type: "text/csv;charset=utf-8"}));
    const a = el("a");
    a.href = url;
    a.download = "outreach_filtered.csv";
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  byId("print").onclick = () => window.print();
  window.addEventListener("beforeprint", () => render(true));
  window.addEventListener("afterprint", () => render());
  byId("export").onclick = download;
  byId("close").onclick = () => byId("draft").close();
  byId("copy").onclick = () => copy(byId("subject").value + "\n\n" + byId("message").value, "Draft copied");
  byId("search").oninput = filter;
  byId("role").onchange = byId("status").onchange = filter;
  byId("prev").onclick = () => gotoPage(state.page - 1);
  byId("next").onclick = () => gotoPage(state.page + 1);
  byId("reset").onclick = () => {
    state.queue = state.sort = byId("search").value = "";
    byId("role").selectedIndex = byId("status").selectedIndex = 0;
    filter();
  };
  document.addEventListener("keydown", e => {
    if (e.altKey || e.ctrlKey || e.metaKey || byId("draft").open || e.target.matches("input,textarea,select")) return;
    if (e.key === "/") {
      e.preventDefault();
      byId("search").focus();
    } else if (state.results.length && (e.key === "j" || e.key === "k")) {
      state.focused = Math.max(0, Math.min(state.results.length - 1, state.focused + (e.key === "j" ? 1 : -1)));
      state.page = Math.floor(state.focused / pageSize);
      state.open = null;
      render();
      focusRow(state.focused);
    } else if (e.key === "Escape" && state.open) {
      expand(state.focused);
    }
  });
  filter();
})();
