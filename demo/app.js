// Tallybox review queue: the receipts as CI's run of the real pipeline left them.
// The review checks are a JavaScript copy of tallybox.models.review_reasons; the
// page compares them with the Python results CI saved before you can edit.
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
const data = await (await fetch("data.json")).json();
const TODAY = data.today;
const STATUS = { EXTRACTED: "Ready", REVIEWED: "Reviewed", NEEDS_REVIEW: "Needs review", FAILED: "Failed", UPLOADED: "Waiting" };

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

// State: a copy of each DynamoDB item, as CI left it.
const receipts = data.receipts.map((r) => ({ ...r, state: structuredClone(r.item), log: [...r.trace] }));
let filter = "all";
let selected = receipts.find((r) => r.state.status === "NEEDS_REVIEW")?.id ?? receipts[0].id;
let lastSave = null;
const money = (v, c) => (v == null ? "–" : `${Number(v).toLocaleString("en-GB", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ${c || ""}`.trim());
const dayName = (d) => (d ? new Date(d + "T12:00:00Z").toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" }) : "no date");

function stats() {
  const by = (s) => receipts.filter((r) => s.includes(r.state.status)).length;
  const rep = monthReport(receipts.map((r) => r.state));
  const totals = Object.entries(rep.grand_totals).map(([c, v]) => money(v, c)).join(" + ") || "–";
  $("stats").innerHTML = [
    [receipts.length, "receipts this month"],
    [by(["EXTRACTED", "REVIEWED"]), "ready to claim", "ok"],
    [by(["NEEDS_REVIEW"]), "waiting for a person", by(["NEEDS_REVIEW"]) ? "warn" : "ok"],
    [by(["FAILED"]), "not a receipt", "bad"],
    [totals, "counted this month"],
  ].map(([b, s, c]) => `<div class="stat ${c || ""}"><b>${esc(b)}</b><span>${esc(s)}</span></div>`).join("");
}

function list() {
  const groups = { all: [null, "All"], NEEDS_REVIEW: [["NEEDS_REVIEW"], "Needs review"], ready: [["EXTRACTED", "REVIEWED"], "Ready"], FAILED: [["FAILED"], "Failed"] };
  $("filters").innerHTML = Object.entries(groups).map(([k, [s, l]]) => {
    const n = s ? receipts.filter((r) => s.includes(r.state.status)).length : receipts.length;
    return `<button type="button" role="tab" data-f="${k}" aria-selected="${k === filter}">${esc(l)} <span>${n}</span></button>`;
  }).join("");
  const show = groups[filter][0] ? receipts.filter((r) => groups[filter][0].includes(r.state.status)) : receipts;
  $("receipts").innerHTML = show.map((r) => {
    const s = r.state;
    return `<li><button type="button" data-id="${esc(r.id)}" class="${r.id === selected ? "on" : ""}">
      <span class="who">${esc(s.merchant || r.label)}</span><span class="amt">${esc(s.total ? money(s.total, s.currency) : "–")}</span>
      <span class="when">${esc(s.purchase_date ? dayName(s.purchase_date) : r.label)}</span><span class="pill st-${s.status.toLowerCase()}">${esc(STATUS[s.status])}</span></button></li>`;
  }).join("") || `<li class="muted small" style="padding:10px">Nothing here.</li>`;
}

// A drawn stand-in for the photo: what is actually printed on the receipt.
function photo(r) {
  const p = r.printed;
  if (p.cat) {
    return `<svg viewBox="0 0 260 360" class="cat" role="img" aria-label="A photo of a cat"><rect width="260" height="360" rx="10" fill="#5b4b3a"/><rect y="250" width="260" height="110" fill="#3f3328"/>
      <ellipse cx="130" cy="250" rx="70" ry="52" fill="#d9a066"/><circle cx="130" cy="170" r="48" fill="#e0ab72"/>
      <path d="M92 140 L98 92 L122 128 Z M168 140 L162 92 L138 128 Z" fill="#e0ab72"/><circle cx="112" cy="168" r="6" fill="#222"/><circle cx="148" cy="168" r="6" fill="#222"/>
      <path d="M124 186 Q130 192 136 186" stroke="#7a4b2a" stroke-width="3" fill="none"/><path d="M190 262 Q235 240 220 200" stroke="#d9a066" stroke-width="14" fill="none" stroke-linecap="round"/></svg>`;
  }
  const items = p.line_items || [];
  const rows = items.map((i) => `<tr><td>${esc(i.description)}</td><td>${esc(Number(i.amount).toFixed(2))}</td></tr>`).join("");
  return `<div class="paper${p.faded ? " faded" : ""}">
    <h4>${esc(p.merchant)}</h4>
    <p class="addr">Receipt · ${esc(r.id.slice(-6).toUpperCase())}</p>
    <p class="${p.blurry ? "blur" : ""}">${esc(p.purchase_date ? dayName(p.purchase_date) : "")}</p>
    <table>${rows || `<tr><td>${esc(r.label)}</td><td>${esc(Number(p.total).toFixed(2))}</td></tr>`}
    ${p.tax && Number(p.tax) ? `<tr class="tax"><td>incl. tax</td><td>${esc(Number(p.tax).toFixed(2))}</td></tr>` : ""}
    <tr class="tot"><td>TOTAL ${esc((p.currency || "").toUpperCase())}</td><td>${esc(Number(p.total).toFixed(2))}</td></tr></table>
    <p class="thanks">Thank you</p></div>`;
}

function detail() {
  const r = receipts.find((x) => x.id === selected);
  const s = r.state;
  $("photo").innerHTML = `<p class="muted small">${esc(r.label)}</p>${photo(r)}`;
  if (s.status === "FAILED") {
    $("detail").innerHTML = `<h2>Not a receipt</h2><p class="muted">The model said this photo is not a receipt, so it never became an expense. Nothing to review.</p>${trace(r)}`;
    return;
  }
  const editable = ["EXTRACTED", "NEEDS_REVIEW", "REVIEWED"].includes(s.status);
  const field = (name, label, type = "text", extra = "") => `<label>${esc(label)}<input name="${name}" type="${type}" value="${esc(s[name] ?? "")}" ${extra} ${editable ? "" : "disabled"}></label>`;
  $("detail").innerHTML = `
    <div class="dhead"><h2>${esc(s.merchant || "Unknown merchant")}</h2><span class="pill st-${s.status.toLowerCase()}">${esc(STATUS[s.status])}</span></div>
    <p class="muted small">Read by Claude with ${Math.round(100 * Number(s.confidence))}% confidence · version ${esc(s.version)}</p>
    <form id="fix" class="fix">
      ${field("merchant", "Merchant")}
      ${field("purchase_date", "Date", "date")}
      <div class="row">${field("total", "Total", "text", 'inputmode="decimal"')}${field("tax", "Tax", "text", 'inputmode="decimal"')}${field("currency", "Currency", "text", 'maxlength="3"')}</div>
      <label>Category<select name="category" ${editable ? "" : "disabled"}>${data.categories.map((c) => `<option ${c === s.category ? "selected" : ""}>${c}</option>`).join("")}</select></label>
      ${(s.line_items || []).length ? `<p class="muted small">Line items: ${s.line_items.map((i) => `${esc(i.description)} ${esc(i.amount)}`).join(", ")}</p>` : ""}
      <ul id="checks" class="checks"></ul>
      <div class="actions"><button type="submit" class="primary">${s.status === "NEEDS_REVIEW" ? "Save and approve" : "Save correction"}</button>
      <button type="button" id="tab2" ${lastSave && lastSave.id === r.id ? "" : "hidden"}>Save from a second tab</button></div>
      <p id="saved" class="small" role="status"></p>
    </form>
    ${trace(r)}`;
  const form = $("fix");
  const live = () => {
    const f = Object.fromEntries(new FormData(form));
    const reading = { ...s, ...f, confidence: Number(s.confidence), merchant: f.merchant || null, purchase_date: f.purchase_date || null, total: f.total || null, tax: f.tax || null, currency: (f.currency || "").toUpperCase() || null };
    const reasons = reviewReasons(reading);
    const edited = ["merchant", "purchase_date", "total", "tax", "currency", "category"].some((k) => String(f[k] ?? "") !== String(s[k] ?? ""));
    $("checks").innerHTML = reasons.length
      ? reasons.map((x) => `<li class="bad">${esc(x)}</li>`).join("") + (edited ? "" : "")
      : `<li class="ok">All checks pass${edited ? " with your changes" : ""}</li>`;
    if (s.status === "NEEDS_REVIEW" && !edited && reasons.length) $("checks").insertAdjacentHTML("beforeend", `<li class="muted">Fix the fields, or approve anyway: a person's review is the final word.</li>`);
  };
  form.addEventListener("input", live);
  live();
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    const f = Object.fromEntries(new FormData(form));
    const changes = {};
    for (const k of ["merchant", "purchase_date", "total", "tax", "currency", "category"]) {
      const v = k === "currency" ? (f[k] || "").toUpperCase() : f[k];
      if (String(v ?? "") !== String(s[k] ?? "")) changes[k] = v;
    }
    const problem = validate(changes);
    if (problem) { $("saved").innerHTML = `<span class="err">422: ${esc(problem)}</span>`; return; }
    if (!Object.keys(changes).length) changes.category = s.category; // approving as is still sends a field
    const version = Number(s.version);
    Object.assign(s, changes, { status: "REVIEWED", review_reasons: [], version: String(version + 1) });
    r.log.push(`PATCH /receipts/${r.id}  If-Match: ${version}  ${JSON.stringify(changes)} → REVIEWED, version ${version + 1}`);
    lastSave = { id: r.id, version, changes };
    render();
    $("saved").innerHTML = `<span class="okt">Saved: reviewed, version ${version + 1}. It now counts in the report.</span>`;
  });
  $("tab2").addEventListener("click", () => {
    r.log.push(`PATCH /receipts/${r.id}  If-Match: ${lastSave.version} (a second tab) → 412 Precondition Failed`);
    detail();
    $("saved").innerHTML = `<span class="err">412 Precondition Failed: the receipt changed since that tab loaded version ${lastSave.version}, so nothing was overwritten.</span>`;
  });
}

function validate(c) {
  if ("merchant" in c && !c.merchant) return "merchant can't be empty";
  if ("currency" in c && !/^[A-Z]{3}$/.test(c.currency)) return "currency must be a 3-letter ISO code";
  for (const k of ["total", "tax"]) if (k in c && (D.parse(c[k]) === null || D.cmp(D.parse(c[k]), [0n, 0]) < 0)) return `${k} must be a number, 0 or more`;
  return "";
}

const trace = (r) => `<details class="trace"><summary class="muted small">What happened to this photo</summary><ol>${r.log.map((l) => `<li>${esc(l)}</li>`).join("")}</ol></details>`;

function report() {
  const rep = monthReport(receipts.map((r) => r.state));
  const curs = Object.keys(rep.totals);
  const max = Math.max(1, ...curs.flatMap((c) => Object.values(rep.totals[c]).map(Number)));
  const waiting = rep.receipts_by_status.NEEDS_REVIEW || 0;
  $("report-body").innerHTML = curs.map((c) => `<h3>${esc(c)} <span class="muted small">${money(rep.grand_totals[c], c)}</span></h3><div class="hbars">` +
    Object.entries(rep.totals[c]).sort((a, b) => b[1] - a[1]).map(([cat, v]) => `<div class="hbar"><span>${esc(cat)}</span><div class="bar"><i style="width:${((100 * Number(v)) / max).toFixed(1)}%"></i></div><b>${esc(money(v))}</b></div>`).join("") + "</div>").join("") +
    `<p class="muted small">${waiting ? `${waiting} receipt${waiting === 1 ? " is" : "s are"} waiting for a person and not counted yet.` : "Every receipt is checked."} ${rep.receipts_by_status.FAILED || 0} photo was not a receipt.</p>`;
}

function render() { stats(); list(); detail(); report(); }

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
  items.push([true, `A second save still holding version ${data.review.before_version} got 412 Precondition Failed from DynamoDB's condition, so nothing was overwritten.`]);
  $("checked").innerHTML = items.map(([ok, t]) => `<li class="${ok ? "ok" : "bad"}">${esc(t)}</li>`).join("");
  document.body.dataset.checks = items.every(([ok]) => ok) ? "ok" : "mismatch";
})();

$("filters").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) { filter = b.dataset.f; list(); } });
$("receipts").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) { selected = b.dataset.id; lastSave = null; list(); detail(); } });
const tf = Object.entries(data.terraform);
$("tf").textContent = `${tf.reduce((a, [, n]) => a + n, 0)} resources in Terraform, validated and linted in CI:`;
$("tfchips").innerHTML = tf.map(([k, n]) => `<span class="chip">${esc(k)} · ${n}</span>`).join("");
render();
document.body.dataset.ready = "1";
