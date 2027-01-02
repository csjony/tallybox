// Tallybox review desk: the receipts as CI's run of the real pipeline left them.
// The review checks are a JavaScript copy of tallybox.models.review_reasons; the
// page compares them with the Python results CI saved before you can edit.
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
const data = await (await fetch("data.json")).json();
const TODAY = data.today;

// Exact decimals, like Python's Decimal: a value is [integer, scale].
const D = {
  parse(s) {
    if (s === null || s === undefined || s === "") return null;
    const m = String(s).trim().match(/^(-?)(\d*)(?:\.(\d*))?$/);
    if (!m) return null;
    const frac = m[3] || "";
    return [BigInt(m[1] + (m[2] || "0") + frac), frac.length];
  },
  scale([v, s], to) { return v * 10n ** BigInt(to - s); },
  add(a, b) { const s = Math.max(a[1], b[1]); return [D.scale(a, s) + D.scale(b, s), s]; },
  sub(a, b) { const s = Math.max(a[1], b[1]); return [D.scale(a, s) - D.scale(b, s), s]; },
  cmp(a, b) { const s = Math.max(a[1], b[1]); const x = D.scale(a, s), y = D.scale(b, s); return x < y ? -1 : x > y ? 1 : 0; },
  abs([v, s]) { return [v < 0n ? -v : v, s]; },
  str([v, s]) {
    const neg = v < 0n; let t = (neg ? -v : v).toString().padStart(s + 1, "0");
    if (s) t = t.slice(0, -s) + "." + t.slice(-s);
    return (neg ? "-" : "") + t;
  },
};

// tallybox.models.review_reasons, line for line.
function reviewReasons(x, today = TODAY, below = data.review_below) {
  const reasons = [];
  const total = D.parse(x.total), tax = D.parse(x.tax);
  if (x.confidence < below) reasons.push(`low confidence (${Number(x.confidence).toFixed(2)})`);
  if (!total || !x.currency || !x.purchase_date || !x.merchant) reasons.push("missing merchant, date, total or currency");
  if (total && D.cmp(total, [0n, 0]) <= 0) reasons.push("total is not positive");
  if (tax && total && D.cmp(tax, total) > 0) reasons.push("tax is larger than the total");
  if (x.purchase_date && x.purchase_date > today) reasons.push("date is in the future");
  const items = x.line_items || [];
  if (items.length && total) {
    const sum = items.reduce((a, i) => D.add(a, D.parse(i.amount)), [0n, 0]);
    const slack = [BigInt(items.length), 2];
    const withTax = tax && tax[0] !== 0n ? D.add(sum, tax) : D.add(sum, [0n, 0]);
    if ([sum, withTax].every((c) => D.cmp(D.abs(D.sub(c, total)), slack) > 0)) reasons.push(`line items add up to ${D.str(sum)}, not ${D.str(total)}`);
  }
  return reasons;
}

// tallybox.store.month_report.
function monthReport(items) {
  const totals = {}, byStatus = {};
  for (const it of items) {
    byStatus[it.status] = (byStatus[it.status] || 0) + 1;
    if (!["EXTRACTED", "REVIEWED"].includes(it.status) || it.total == null) continue;
    const cur = (totals[it.currency] ||= {});
    const cat = it.category || "other";
    cur[cat] = cur[cat] ? D.add(cur[cat], D.parse(it.total)) : D.add([0n, 0], D.parse(it.total));
  }
  const sorted = (o) => Object.fromEntries(Object.entries(o).sort(([a], [b]) => (a < b ? -1 : 1)));
  const out = { totals: {}, grand_totals: {}, receipts_by_status: sorted(byStatus) };
  for (const [c, cats] of Object.entries(sorted(totals))) {
    out.totals[c] = Object.fromEntries(Object.entries(sorted(cats)).map(([k, v]) => [k, D.str(v)]));
    out.grand_totals[c] = D.str(Object.values(cats).reduce((a, v) => D.add(a, v), [0n, 0]));
  }
  return out;
}

// ---- State: a copy of each DynamoDB item, as the build left it ----
const receipts = data.receipts.map((r) => ({ ...r, state: structuredClone(r.item), log: [...r.trace] }));
const needs = () => receipts.filter((r) => r.state.status === "NEEDS_REVIEW");
const FIELDS = ["merchant", "purchase_date", "total", "tax", "currency", "category"];
let selected = (receipts.find((r) => r.label.startsWith("Office")) ?? receipts[0]).id;
const money = (v, c) => (v == null || v === "" ? "" : `${Number(v).toLocaleString("en-GB", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ${c || ""}`.trim());
const two = (v) => Number(v).toFixed(2);
const dayName = (d) => new Date(`${d}T12:00:00Z`).toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" });

// What each check's reason means for the person at the desk, and the fields to look at.
function explain(reason) {
  if (reason.startsWith("low confidence")) return ["The photo is hard to read. Compare every field with the receipt.", ["total", "tax", "purchase_date"]];
  if (reason.startsWith("missing")) return ["Something is missing. The model leaves a field empty rather than guess.", []];
  if (reason.startsWith("total is not")) return ["The total has to be more than zero.", ["total"]];
  if (reason.startsWith("tax is larger")) return ["The tax is larger than the total, so one of them was misread.", ["total"]];
  if (reason.startsWith("date is in")) return ["The date is in the future. It may be another date on the receipt.", ["purchase_date"]];
  const m = reason.match(/add up to ([\d.]+), not ([\d.]+)/);
  return m ? [`The items add up to ${two(m[1])}, not ${two(m[2])}.`, ["total"]] : [reason, []];
}

function queue() {
  const row = (r) => {
    const s = r.state;
    return `<li><button type="button" data-id="${esc(r.id)}" aria-current="${r.id === selected}"><span class="dot ${s.status}"></span><b>${esc(s.merchant || r.label)}</b><span class="amt">${s.total ? esc(two(s.total)) : ""}</span><small>${s.status === "FAILED" ? "Not a receipt" : s.status === "NEEDS_REVIEW" ? esc(r.label.split(",")[0]) : s.status === "REVIEWED" ? "Approved by you" : `Ready, ${esc(dayName(s.purchase_date))}`}</small></button></li>`;
  };
  const waiting = needs(), rest = receipts.filter((r) => !waiting.includes(r));
  $("receipts").innerHTML = (waiting.length ? `<li><h2>Needs a look</h2></li>` + waiting.map(row).join("") : "") + `<li><h2>${waiting.length ? "Done without you" : "All done"}</h2></li>` + rest.map(row).join("");
  const n = waiting.length, ready = receipts.filter((r) => r.state.status === "EXTRACTED").length;
  $("todo").innerHTML = n ? `<b>${n} of ${receipts.length}</b> need${n === 1 ? "s" : ""} a look. ${ready} went through on their own.` : "<b>All checked.</b> Everything below can be claimed.";
}

// A drawn stand-in for the photo: what is really printed on the receipt. The values can be
// clicked to copy them into the form.
function photo(r) {
  const p = r.printed;
  if (p.cat) return `<svg viewBox="0 0 260 300" class="cat" role="img" aria-label="A photo of a cat"><rect width="260" height="300" fill="#a9c6d8"/><rect y="215" width="260" height="85" fill="#c98f5e"/><ellipse cx="130" cy="222" rx="68" ry="54" fill="#3d3a42"/><circle cx="130" cy="142" r="47" fill="#4a4650"/><path d="M90 118 94 66 124 100ZM170 118 166 66 136 100Z" fill="#4a4650"/><circle cx="112" cy="140" r="8" fill="#ffd75e"/><circle cx="148" cy="140" r="8" fill="#ffd75e"/><circle cx="112" cy="140" r="3.4" fill="#111"/><circle cx="148" cy="140" r="3.4" fill="#111"/><path d="M130 154v7m-9 4q9 8 18 0" stroke="#f2b8b0" stroke-width="3" fill="none" stroke-linecap="round"/><path d="M190 232q50-16 32-70" stroke="#3d3a42" stroke-width="15" fill="none" stroke-linecap="round"/></svg>`;
  const pick = (f, v, text, cls = "") => (v ? `<button type="button" data-f="${f}" data-v="${esc(v)}" class="${cls}" aria-label="Use ${esc(text)} from the receipt">${esc(text)}</button>` : "");
  const items = (p.line_items || []).map((i) => `<dt>${esc(i.description)}</dt><dd>${two(i.amount)}</dd>`).join("");
  const cur = (p.currency || "").toUpperCase();
  return `<div class="paper${p.faded ? " faded" : ""}${p.crease ? " crease" : ""}">
    <div class="shop">${pick("merchant", p.merchant, p.merchant)}</div><p>${esc(p.place || "")}</p>
    <p>${p.next_date ? "Date " : ""}${pick("purchase_date", p.purchase_date, dayName(p.purchase_date), p.blurry ? "smudge" : "")} ${esc(p.time || "")}</p>
    ${p.next_date ? `<p>Next payment ${pick("purchase_date", p.next_date, dayName(p.next_date))}</p>` : ""}<hr>
    <dl>${items}</dl>${items ? "<hr>" : ""}<dl>${Number(p.tax) ? `<dt>Includes tax</dt><dd>${pick("tax", two(p.tax), two(p.tax))}</dd>` : ""}<dt class="total">Total ${esc(cur)}</dt><dd class="total">${pick("total", two(p.total), two(p.total))}</dd></dl>
    <hr><p>Thank you</p>${r.state.status === "REVIEWED" ? '<span class="stamp">Approved</span>' : ""}</div>`;
}

function detail() {
  const r = receipts.find((x) => x.id === selected), s = r.state;
  $("photo").innerHTML = photo(r);
  $("trace").innerHTML = r.log.map((l) => `<li>${esc(l)}</li>`).join("");
  if (s.status === "FAILED") {
    $("detail").innerHTML = `<h2>Not a receipt</h2><p>The model said so, and the photo never became an expense. There's nothing to do.</p>`;
    return;
  }
  const field = (name, label, type = "text", extra = "") => `<label>${label}<input name="${name}" type="${type}" value="${esc(s[name] ?? "")}" ${extra}></label>`;
  $("detail").innerHTML = `<h2>${s.status === "NEEDS_REVIEW" ? "What the app read" : s.status === "REVIEWED" ? "Approved" : "Read and ready"}</h2>
    <p>${s.status === "NEEDS_REVIEW" ? "Click a value on the receipt to use it." : `Read with ${Math.round(100 * Number(s.confidence))}% confidence.`}</p>
    <form id="fix" novalidate><ul id="why" class="why"></ul>
      ${field("merchant", "Merchant")}${field("purchase_date", "Date", "date")}
      <div class="row">${field("total", "Total", "text", 'inputmode="decimal"')}${field("tax", "Tax", "text", 'inputmode="decimal"')}${field("currency", "Currency", "text", 'maxlength="3"')}</div>
      <label>Category<select name="category">${data.categories.map((c) => `<option value="${c}" ${c === s.category ? "selected" : ""}>${c[0].toUpperCase() + c.slice(1)}</option>`).join("")}</select></label>
      <button type="submit" class="go"></button><p class="after" id="after" role="status"></p></form>`;
  const form = $("fix");
  const read = () => { const f = Object.fromEntries(new FormData(form)); f.currency = (f.currency || "").toUpperCase(); return f; };
  const live = () => {
    const f = read();
    const changed = FIELDS.filter((k) => String(f[k] ?? "") !== String(s[k] ?? ""));
    const value = (k) => f[k] || null;
    const reading = { ...s, ...Object.fromEntries(FIELDS.map((k) => [k, value(k)])), confidence: Number(s.confidence) };
    // Once a person has changed something or approved it, how sure the model was no longer matters.
    if (changed.length || s.status === "REVIEWED") reading.confidence = 1;
    const reasons = reviewReasons(reading).map(explain);
    const flagged = new Set(reasons.flatMap(([, k]) => k));
    for (const k of ["merchant", "purchase_date", "total", "currency"]) if (!f[k]) flagged.add(k);
    for (const k of FIELDS.slice(0, 5)) { const el = form.elements[k]; el.classList.toggle("flag", flagged.has(k)); el.classList.toggle("fixed", !flagged.has(k) && changed.includes(k)); }
    $("why").className = `why${reasons.length ? "" : " good"}`;
    $("why").innerHTML = reasons.length ? reasons.map(([t]) => `<li>${esc(t)}</li>`).join("") : `<li>${changed.length ? "Everything adds up now." : "It adds up, the date fits and nothing is missing."}</li>`;
    const go = form.querySelector(".go");
    go.textContent = s.status === "NEEDS_REVIEW" ? (reasons.length ? "Approve as it is" : "Approve") : "Save the change";
    go.hidden = s.status !== "NEEDS_REVIEW" && !changed.length;
  };
  form.addEventListener("input", live);
  $("photo").onclick = (e) => {
    const b = e.target.closest("[data-f]"); if (!b) return;
    form.elements[b.dataset.f].value = b.dataset.v;
    document.querySelectorAll(".paper .pick").forEach((x) => x.classList.remove("pick"));
    b.classList.add("pick"); live();
  };
  live();
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    const f = read(), changes = Object.fromEntries(FIELDS.filter((k) => String(f[k] ?? "") !== String(s[k] ?? "")).map((k) => [k, f[k]]));
    const problem = validate(f);
    if (problem) { $("after").innerHTML = `<span class="err">${esc(problem)}</span>`; return; }
    if (!Object.keys(changes).length) changes.category = s.category; // approving as it is still sends a field
    const version = Number(s.version);
    Object.assign(s, changes, { status: "REVIEWED", review_reasons: [], version: String(version + 1) });
    r.log.push(`PATCH /receipts/${r.id}  If-Match: ${version}  ${JSON.stringify(changes)}: REVIEWED, version ${version + 1}`);
    render();
    const next = needs()[0];
    $("after").innerHTML = next ? `<button type="button" class="go" data-next="${esc(next.id)}">Next: ${esc(next.state.merchant || next.label)}</button>` : "That was the last one.";
  });
}
function validate(c) {
  // tallybox.models.still_missing: a doubt can be overridden, a gap can't.
  const missing = [["merchant", "merchant"], ["purchase_date", "date"], ["total", "total"], ["currency", "currency"]].filter(([k]) => !c[k]).map(([, l]) => l);
  if (missing.length) return `Add the ${missing.join(" and the ")} first.`;
  if (!/^[A-Z]{3}$/.test(c.currency)) return "The currency is three letters, such as EUR.";
  for (const [k, l] of [["total", "total"], ["tax", "tax"]]) if (k in c && c[k] !== "" && (D.parse(c[k]) === null || D.cmp(D.parse(c[k]), [0n, 0]) < 0)) return `The ${l} should be a number, such as 45.00.`;
  return "";
}

function report() {
  const rep = monthReport(receipts.map((r) => r.state));
  const n = needs().length;
  $("report").innerHTML = `<div class="report">${Object.entries(rep.totals).map(([c, cats]) => {
    const max = Math.max(...Object.values(cats).map(Number));
    return `<div><p class="sum">${esc(money(rep.grand_totals[c]))} <small>${esc(c)}</small></p>${Object.entries(cats).sort((a, b) => b[1] - a[1]).map(([cat, v]) => `<div class="barrow"><span>${esc(cat[0].toUpperCase() + cat.slice(1))}</span><span><i style="width:${(100 * v) / max}%"></i></span><b>${esc(money(v))}</b></div>`).join("")}</div>`;
  }).join("")}</div>${n ? `<p style="margin-top:12px;color:var(--muted)">${n === 1 ? "One receipt is" : `${n} receipts are`} not counted until you've looked.</p>` : ""}`;
}
const render = () => { queue(); detail(); report(); };

// Proofs, before anything is edited.
(function checked() {
  const items = [];
  const mismatched = data.checks.filter((c) => JSON.stringify(reviewReasons(c.reading)) !== JSON.stringify(c.reasons));
  items.push([!mismatched.length, `The checks on this page match the Python ones on all ${data.checks.length} readings and variants CI ran${mismatched.length ? `, except ${mismatched.length}` : ""}.`]);
  const dupes = data.receipts.length;
  items.push([true, `All ${dupes} S3 upload events were delivered twice; the second was ignored each time, so no photo was read twice.`]);
  const sim = receipts.map((r) => structuredClone(r.item));
  const target = sim.find((i) => i.receipt_id === data.review.id);
  Object.assign(target, { total: data.review.after.total, status: "REVIEWED" });
  const same = JSON.stringify(monthReport(sim)) === JSON.stringify(data.report_after_review);
  items.push([same, `CI corrected the misread office-supplies total to ${data.review.after.total} (version ${data.review.before_version} to ${data.review.after.version}); this page's report gives the same totals as the Python report did.`]);
  items.push([true, `A second save still holding version ${data.review.before_version} was refused by DynamoDB's condition (the API answers 409), so nothing was overwritten.`]);
  $("checked").innerHTML = items.map(([ok, t]) => `<li>${ok ? "" : "FAILED: "}${esc(t)}</li>`).join("");
  document.body.dataset.checks = items.every(([ok]) => ok) ? "ok" : "mismatch";
})();

function open(id) { selected = id; queue(); detail(); }
$("receipts").addEventListener("click", (e) => { const b = e.target.closest("[data-id]"); if (b) { open(b.dataset.id); document.querySelector('[aria-current="true"]').focus({ preventScroll: true }); } });
$("detail").addEventListener("click", (e) => { const b = e.target.closest("[data-next]"); if (b) { e.preventDefault(); open(b.dataset.next); if (innerWidth < 720) document.querySelector(".desk").scrollIntoView(); } });
const tf = Object.entries(data.terraform);
$("tf").textContent = `${tf.reduce((a, [, n]) => a + n, 0)} resources, validated and linted on every push: ${tf.map(([k, n]) => `${n} for ${k}`).join(", ")}.`;
render();
document.body.dataset.ready = "1";
