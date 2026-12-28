/* Clinical Research Console client logic (safe DOM/SVG creation only, zero external JS deps) */

const SVG_NS = "http://www.w3.org/2000/svg";

function el(tag, attrs = {}, text = "") {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else node.setAttribute(k, String(v));
  }
  if (text !== "") node.textContent = String(text);
  return node;
}

function svgEl(tag, attrs = {}, text = "") {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    node.setAttribute(k, String(v));
  }
  if (text !== "") node.textContent = String(text);
  return node;
}

const fmt = (n) => (typeof n === "number" ? n.toLocaleString() : String(n ?? "—"));

let selectTabById = () => {};

function initTabs() {
  const tabs = Array.from(document.querySelectorAll('[role="tab"]'));
  const panels = Array.from(document.querySelectorAll('[role="tabpanel"]'));

  function select(tab, focus = false) {
    tabs.forEach((t, i) => {
      const active = t === tab;
      t.setAttribute("aria-selected", String(active));
      t.tabIndex = active ? 0 : -1;
      if (active) panels[i].removeAttribute("hidden");
      else panels[i].setAttribute("hidden", "until-found");
    });
    tab.scrollIntoView({ block: "nearest", inline: "nearest" });
    if (focus) tab.focus();
  }

  selectTabById = (tabId) => {
    const target = tabs.find((t) => t.id === tabId);
    if (target) select(target, false);
  };

  tabs.forEach((tab, i) => {
    tab.addEventListener("click", () => select(tab));
    tab.addEventListener("keydown", (e) => {
      if (e.key === "ArrowRight") { e.preventDefault(); select(tabs[(i + 1) % tabs.length], true); }
      if (e.key === "ArrowLeft") { e.preventDefault(); select(tabs[(i - 1 + tabs.length) % tabs.length], true); }
      if (e.key === "Home") { e.preventDefault(); select(tabs[0], true); }
      if (e.key === "End") { e.preventDefault(); select(tabs[tabs.length - 1], true); }
    });
  });
  panels.forEach((p, i) => p.addEventListener("beforematch", () => select(tabs[i])));
}

/* ---------- Reusable Renderers ---------- */

function renderQualityScore(ringTargetId, barsTargetId, formulaTargetId, dq) {
  const ringWrap = document.getElementById(ringTargetId);
  const barsWrap = document.getElementById(barsTargetId);
  const formulaEl = document.getElementById(formulaTargetId);
  ringWrap.replaceChildren();
  barsWrap.replaceChildren();

  if (!dq || typeof dq.overall_score !== "number") {
    ringWrap.appendChild(el("p", { class: "muted" }, "Not computed"));
    formulaEl.textContent = "";
    return;
  }

  const score = Math.max(0, Math.min(100, dq.overall_score));
  const r = 46;
  const circ = 2 * Math.PI * r;
  const dash = (score / 100) * circ;

  const svg = svgEl("svg", { width: 118, height: 118, viewBox: "0 0 118 118", role: "img", "aria-label": `Data quality score ${score} out of 100, grade ${dq.grade}` });
  svg.append(
    svgEl("circle", { cx: 59, cy: 59, r, fill: "none", stroke: "var(--inset)", "stroke-width": 10 }),
    svgEl("circle", {
      cx: 59, cy: 59, r, fill: "none",
      stroke: score >= 85 ? "var(--ok)" : score >= 70 ? "var(--warn)" : "var(--danger)",
      "stroke-width": 10,
      "stroke-dasharray": `${dash.toFixed(1)} ${circ.toFixed(1)}`,
      "stroke-linecap": "round",
      transform: "rotate(-90 59 59)",
    }),
    svgEl("text", { x: 59, y: 57, "text-anchor": "middle", fill: "var(--ink)", "font-size": "21", "font-weight": "800", "font-family": "var(--mono)" }, score.toFixed(1)),
    svgEl("text", { x: 59, y: 76, "text-anchor": "middle", fill: "var(--muted)", "font-size": "11", "font-weight": "700" }, `Grade ${dq.grade}`)
  );
  ringWrap.appendChild(svg);

  for (const c of dq.components || []) {
    const row = el("div");
    const head = el("div", { class: "score-row-head" });
    head.append(
      el("span", {}, `${c.name} (${Math.round(c.weight * 100)}%)`),
      el("strong", { class: "mono" }, `${c.score_pct}%`)
    );
    const track = el("div", { class: "score-track" });
    const fill = el("div", { class: "score-fill" });
    fill.style.inlineSize = `${Math.max(2, c.score_pct)}%`;
    track.appendChild(fill);
    row.append(head, track, el("span", { class: "muted", style: "font-size: 0.76rem;" }, c.detail));
    barsWrap.appendChild(row);
  }
  formulaEl.textContent = `Formula: ${dq.formula || ""}`;
}

function renderHorizontalBarChart(containerId, items, labelKey, valueKey, subtitleFn) {
  const box = document.getElementById(containerId);
  box.replaceChildren();
  if (!items || !items.length) {
    box.appendChild(el("div", { class: "empty-state" }, "No cohorts with k ≥ 10 distinct patients available."));
    return;
  }

  const rowH = 34;
  const padTop = 8;
  const width = 540;
  const labelW = 215;
  const barMaxW = 225;
  const height = padTop + items.length * rowH + 8;
  const maxVal = Math.max(...items.map((d) => d[valueKey] || 0), 1);

  const svg = svgEl("svg", { class: "svg-chart", viewBox: `0 0 ${width} ${height}`, role: "img", "aria-label": "Horizontal distribution chart" });
  items.forEach((item, idx) => {
    const y = padTop + idx * rowH;
    const rawLabel = String(item[labelKey] || "");
    const label = rawLabel.length > 29 ? rawLabel.slice(0, 28) + "…" : rawLabel;
    const val = item[valueKey] || 0;
    const bw = Math.max(4, (val / maxVal) * barMaxW);

    svg.append(
      svgEl("text", { x: 0, y: y + 17, fill: "var(--ink)", "font-size": "11.5", "font-weight": "600" }, label),
      svgEl("rect", { x: labelW, y: y + 6, width: barMaxW, height: 14, rx: 7, fill: "var(--inset)" }),
      svgEl("rect", { x: labelW, y: y + 6, width: bw.toFixed(1), height: 14, rx: 7, fill: idx === 0 ? "var(--accent)" : "var(--bar-muted)" }),
      svgEl("text", { x: width - 4, y: y + 17, "text-anchor": "end", fill: "var(--ink)", "font-size": "11", "font-weight": "700", "font-family": "var(--mono)" }, subtitleFn(item))
    );
  });
  box.appendChild(svg);
}

function renderLabHistogram(lab) {
  document.getElementById("lab-chart-title").textContent = lab.description
    ? `${lab.description} (${lab.loinc_code})`
    : `Lab ${lab.loinc_code}`;
  const metaEl = document.getElementById("lab-chart-meta");
  const histBox = document.getElementById("chart-lab-hist");
  const qBox = document.getElementById("lab-quantiles");
  histBox.replaceChildren();
  qBox.replaceChildren();

  if (!lab.allowed) {
    metaEl.textContent = lab.message || "Distribution suppressed (k < 10).";
    histBox.appendChild(el("div", { class: "empty-state" }, "Suppressed to protect small cohorts."));
    return;
  }

  metaEl.textContent = `${fmt(lab.patient_count)} distinct patients · ${fmt(lab.observation_rows)} rows · Canonical unit: ${lab.canonical_unit || "none"}`;

  const bins = lab.bins || [];
  const width = 520;
  const height = 210;
  const padL = 36;
  const padR = 14;
  const padT = 22;
  const padB = 38;
  const plotW = width - padL - padR;
  const plotH = height - padT - padB;
  const maxCnt = Math.max(...bins.map((b) => b.patient_count || 0), 1);
  const slotW = plotW / Math.max(bins.length, 1);

  const svg = svgEl("svg", { class: "svg-chart", viewBox: `0 0 ${width} ${height}`, role: "img", "aria-label": `Lab distribution histogram for ${lab.loinc_code}` });
  svg.appendChild(svgEl("line", { x1: padL, y1: padT + plotH, x2: width - padR, y2: padT + plotH, stroke: "var(--border)" }));

  bins.forEach((b, i) => {
    const x = padL + i * slotW + slotW * 0.14;
    const bw = Math.max(18, slotW * 0.72);
    const cx = x + bw / 2;

    if (b.suppressed) {
      svg.append(
        svgEl("rect", { x, y: padT + plotH - 22, width: bw, height: 22, rx: 4, fill: "var(--warn-soft)", stroke: "var(--warn)", "stroke-dasharray": "3 2" }),
        svgEl("text", { x: cx, y: padT + plotH - 8, "text-anchor": "middle", fill: "var(--warn)", "font-size": "9.5", "font-weight": "700", "font-family": "var(--mono)" }, "<10")
      );
    } else {
      const cnt = b.patient_count || 0;
      const bh = cnt > 0 ? Math.max(4, (cnt / maxCnt) * (plotH - 8)) : 0;
      const y = padT + plotH - bh;
      svg.append(
        svgEl("rect", { x, y, width: bw, height: bh, rx: 4, fill: "var(--accent)" }),
        svgEl("text", { x: cx, y: Math.max(12, y - 5), "text-anchor": "middle", fill: "var(--ink)", "font-size": "10.5", "font-weight": "700", "font-family": "var(--mono)" }, fmt(cnt))
      );
    }
    svg.appendChild(
      svgEl("text", { x: cx, y: padT + plotH + 17, "text-anchor": "middle", fill: "var(--muted)", "font-size": "10" }, b.label)
    );
  });
  histBox.appendChild(svg);

  if (lab.percentiles) {
    const p = lab.percentiles;
    for (const [k, v] of [["P10", p.p10], ["P25", p.p25], ["Median", p.p50_median], ["P75", p.p75], ["P90", p.p90]]) {
      const c = el("div", { class: "quantile-cell" });
      c.append(el("span", {}, k), el("strong", {}, `${v} ${lab.canonical_unit || ""}`.trim()));
      qBox.appendChild(c);
    }
  }
}

function renderYearlyTrendsChart(trends) {
  const box = document.getElementById("chart-trends");
  box.replaceChildren();
  if (!trends || trends.length < 2) {
    box.appendChild(el("div", { class: "empty-state" }, "Not enough qualifying years (k ≥ 10) to render a trend chart."));
    return;
  }

  const width = 520;
  const height = 240;
  const padL = 46;
  const padR = 18;
  const padT = 26;
  const padB = 34;
  const plotW = width - padL - padR;
  const plotH = height - padT - padB;
  const maxVal = Math.max(
    ...trends.flatMap((t) => [t.observation_patients || 0, t.medication_patients || 0, t.condition_patients || 0]),
    1
  );

  const svg = svgEl("svg", { class: "svg-chart", viewBox: `0 0 ${width} ${height}`, role: "img", "aria-label": "De-identified yearly patient activity trends" });

  // Grid lines
  for (let g = 0; g <= 4; g++) {
    const y = padT + (plotH * g) / 4;
    const val = Math.round(maxVal * (1 - g / 4));
    svg.append(
      svgEl("line", { x1: padL, y1: y, x2: width - padR, y2: y, stroke: "var(--border)", "stroke-dasharray": g === 4 ? "" : "2 3" }),
      svgEl("text", { x: padL - 6, y: y + 4, "text-anchor": "end", fill: "var(--muted)", "font-size": "9.5", "font-family": "var(--mono)" }, fmt(val))
    );
  }

  const xAt = (i) => padL + (i / (trends.length - 1)) * plotW;
  const yAt = (v) => padT + plotH - (v / maxVal) * plotH;

  const series = [
    { key: "observation_patients", color: "var(--accent)", label: "Observations" },
    { key: "medication_patients", color: "var(--ok)", label: "Medications" },
    { key: "condition_patients", color: "var(--warn)", label: "Conditions" },
  ];

  // Legend
  series.forEach((s, idx) => {
    const lx = padL + idx * 125;
    svg.append(
      svgEl("rect", { x: lx, y: 6, width: 10, height: 10, rx: 2, fill: s.color }),
      svgEl("text", { x: lx + 15, y: 15, fill: "var(--muted)", "font-size": "10.5", "font-weight": "600" }, s.label)
    );
  });

  series.forEach((s) => {
    const pts = [];
    trends.forEach((t, i) => {
      if (typeof t[s.key] === "number") {
        pts.push([xAt(i), yAt(t[s.key])]);
      }
    });
    if (pts.length >= 2) {
      const d = pts.map(([x, y], idx) => `${idx === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
      svg.appendChild(svgEl("path", { d, fill: "none", stroke: s.color, "stroke-width": 2.2 }));
    }
    pts.forEach(([x, y]) => {
      svg.appendChild(svgEl("circle", { cx: x.toFixed(1), cy: y.toFixed(1), r: 3, fill: s.color }));
    });
  });

  const labelStep = Math.max(1, Math.ceil(trends.length / 6));
  trends.forEach((t, i) => {
    if (i % labelStep === 0 || i === trends.length - 1) {
      svg.appendChild(
        svgEl("text", { x: xAt(i).toFixed(1), y: padT + plotH + 18, "text-anchor": "middle", fill: "var(--muted)", "font-size": "10", "font-family": "var(--mono)" }, String(t.year))
      );
    }
  });
  box.appendChild(svg);
}

/* ---------- Form & Query Helpers ---------- */

function setForm(vals) {
  document.getElementById("f-snomed").value = vals.snomed ?? "";
  document.getElementById("f-cond").value = vals.cond ?? "";
  document.getElementById("f-drug").value = vals.drug ?? "";
  document.getElementById("f-min-age").value = vals.min_age ?? "";
  document.getElementById("f-max-age").value = vals.max_age ?? "";
  document.getElementById("f-loinc").value = vals.loinc ?? "";
  document.getElementById("f-op").value = vals.op ?? ">";
  document.getElementById("f-val").value = vals.val ?? "";
  document.getElementById("f-timing").value = vals.timing ?? "any";
  updateFilterPreview();
}

function setFormFromQueryObject(q) {
  setForm({
    snomed: q.diagnosis?.snomed_code ?? "",
    cond: q.diagnosis?.description_contains ?? "",
    drug: q.medication?.generic_name ?? "",
    min_age: q.medication?.min_age_at_first_start ?? "",
    max_age: q.medication?.max_age_at_first_start ?? "",
    loinc: q.lab?.loinc_code ?? "",
    op: q.lab?.operator ?? ">",
    val: q.lab?.value ?? "",
    timing: q.lab?.relative_to_first_medication ?? "any",
  });
}

function buildPayload() {
  const p = {};
  const snomed = document.getElementById("f-snomed").value.trim();
  const cond = document.getElementById("f-cond").value.trim();
  if (snomed || cond) p.diagnosis = { ...(snomed && { snomed_code: snomed }), ...(cond && { description_contains: cond }) };

  const drug = document.getElementById("f-drug").value.trim();
  const minAge = document.getElementById("f-min-age").value.trim();
  const maxAge = document.getElementById("f-max-age").value.trim();
  if (drug) {
    p.medication = {
      generic_name: drug,
      ...(minAge !== "" && { min_age_at_first_start: Number(minAge) }),
      ...(maxAge !== "" && { max_age_at_first_start: Number(maxAge) }),
    };
  }

  const loinc = document.getElementById("f-loinc").value.trim();
  const val = document.getElementById("f-val").value.trim();
  if (loinc && val !== "") {
    p.lab = {
      loinc_code: loinc,
      operator: document.getElementById("f-op").value,
      value: Number(val),
      relative_to_first_medication: document.getElementById("f-timing").value,
    };
  }
  return p;
}

function formatApiError(data, fallback = "Validation error") {
  if (!data) return fallback;
  if (typeof data.message === "string" && data.message) return data.message;
  if (typeof data.detail === "string" && data.detail) return data.detail;
  if (Array.isArray(data.detail) && data.detail.length) {
    return data.detail
      .map((item) => {
        const loc = Array.isArray(item.loc) ? item.loc.slice(1).join(".") : "";
        return loc ? `${loc}: ${item.msg}` : item.msg || String(item);
      })
      .join("; ");
  }
  return fallback;
}

async function fetchJson(url) {
  const resp = await fetch(url);
  if (!resp.ok) {
    let msg = `HTTP ${resp.status}`;
    try {
      const errBody = await resp.json();
      msg = formatApiError(errBody, msg);
    } catch {}
    throw new Error(`${url}: ${msg}`);
  }
  return resp.json();
}

const INITIAL_BREAK_SCENARIOS = [
  { title: "1. Incompatible Lab Unit & IFCC Conversion", attack_injected: "Injects HbA1c in mg/dL (quarantined) alongside IFCC mmol/mol (converted to % NGSP)." },
  { title: "2. Impossible Dates & STOP < START Repair", attack_injected: "Injects 2020-02-30, pre-birth, post-death, and inverted STOP < START on metformin." },
  { title: "3. Orphan / Unknown Patient References", attack_injected: "Injects condition, medication, and observation rows referencing an unknown patient UUID." },
  { title: "4. Singling-Out Clinical Query (k < 10)", attack_injected: "Queries synthetic rare (n=1) and empty (n=0) cohorts to verify SUPPRESSED_SMALL_CELL." },
  { title: "5. Global Multi-Query Differencing Attack", attack_injected: "Queries HbA1c > 5.7% then >= 5.7% isolating 1 synthetic patient across the global guard." },
  { title: "6. Complement-to-Universe Attack (N - 1)", attack_injected: "Queries a synthetic finding covering 37 of 38 patients to test BLOCKED_COMPLEMENT_DISCLOSURE." },
  { title: "7. Leap-Year Date Shift & Zero-PII Scan", attack_injected: "Verifies exact 18th-birthday preservation across shift and 0 PII leaks across all tables." },
];

function updateFilterPreview() {
  const p = buildPayload();
  const parts = [];
  if (p.diagnosis) {
    const bits = [];
    if (p.diagnosis.snomed_code) bits.push(`SNOMED ${p.diagnosis.snomed_code}`);
    if (p.diagnosis.description_contains) bits.push(`contains '${p.diagnosis.description_contains}'`);
    parts.push(`Diagnosis(${bits.join(", ")})`);
  }
  if (p.medication) {
    const bits = [p.medication.generic_name];
    if (p.medication.min_age_at_first_start !== undefined) bits.push(`age >= ${p.medication.min_age_at_first_start}`);
    if (p.medication.max_age_at_first_start !== undefined) bits.push(`age <= ${p.medication.max_age_at_first_start}`);
    parts.push(`Medication(${bits.join(", ")})`);
  }
  if (p.lab) {
    const timing = p.lab.relative_to_first_medication !== "any" ? `, ${p.lab.relative_to_first_medication} 1st med` : "";
    parts.push(`Lab(${p.lab.loinc_code} ${p.lab.operator} ${p.lab.value}${timing})`);
  }
  const hasAgeNoDrug =
    !document.getElementById("f-drug").value.trim() &&
    (document.getElementById("f-min-age").value.trim() !== "" || document.getElementById("f-max-age").value.trim() !== "");
  const suffix = hasAgeNoDrug ? "  [Note: enter a Generic Drug to apply Min/Max Age filter]" : "";
  document.getElementById("filter-preview").textContent =
    "Active query: " + (parts.length ? parts.join(" AND ") : "All admitted patients") + suffix;
}

function renderBreakCards(scenarios, done = false) {
  const box = document.getElementById("break-scenarios");
  box.replaceChildren();
  for (const sc of scenarios) {
    const card = el("div", { class: "break-card" });
    const head = el("div", { class: "row-between", style: "margin-block-end: 0.35rem;" });
    head.appendChild(el("h3", {}, sc.title));
    head.appendChild(
      el("span", { class: `pill ${done ? (sc.passed ? "ok" : "danger") : "neutral"}` }, done ? (sc.passed ? "PASS" : "FAIL") : "READY")
    );
    card.appendChild(head);
    card.appendChild(el("p", { class: "muted" }, sc.attack_injected));
    if (done && sc.pipeline_response) card.appendChild(el("p", { style: "margin: 0.4rem 0 0;" }, sc.pipeline_response));
    box.appendChild(card);
  }
}

function renderPrivacyAuditLog(qa) {
  const pills = document.getElementById("priv-blocked-pills");
  pills.replaceChildren();
  pills.append(
    el("span", { class: "pill neutral" }, `Total audited: ${fmt(qa.total_queries)}`),
    el("span", { class: "pill ok" }, `Allowed: ${fmt(qa.allowed_count)}`),
    el("span", { class: qa.blocked_count > 0 ? "pill danger" : "pill neutral" }, `Blocked: ${fmt(qa.blocked_count)}`)
  );
  for (const [st, cnt] of Object.entries(qa.blocked_by_status || {})) {
    pills.appendChild(el("span", { class: "pill warn" }, `${st}: ${cnt}`));
  }

  const tbody = document.getElementById("tbl-qaudit");
  tbody.replaceChildren();
  const events = qa.recent_events || [];
  if (!events.length) {
    const tr = el("tr");
    tr.appendChild(el("td", { colspan: 5, class: "empty-state" }, "No ad-hoc cohort queries logged yet. Run a query in Clinical Research to see live audit records."));
    tbody.appendChild(tr);
    return;
  }
  for (const ev of events) {
    const tr = el("tr");
    const statusCell = el("td", { "data-label": "Status" });
    statusCell.appendChild(el("span", { class: `pill ${ev.allowed ? "ok" : "danger"}` }, ev.status));
    const ts = (ev.timestamp_utc || "—").replace("T", " ").replace("+00:00", "Z");
    tr.append(
      el("th", { scope: "row", class: "mono nowrap" }, ts),
      el("td", { class: "mono", "data-label": "Source" }, ev.source || "—"),
      statusCell,
      el("td", { class: "num", "data-label": "Disclosed" }, ev.allowed ? fmt(ev.disclosed_count) : "SUPPRESSED"),
      el("td", { "data-label": "Filter Summary" }, ev.filter_summary || "—")
    );
    tbody.appendChild(tr);
  }
}

/* ---------- Main Bootstrap ---------- */

async function refreshPrivacyCenter() {
  const priv = await fetchJson("/api/v1/privacy/center");
  const deid = priv.deidentification || {};
  const ds = priv.date_shift_proof || {};
  const fw = priv.firewall || {};
  const qa = priv.query_audit || {};

  const kpis = document.getElementById("priv-kpis");
  kpis.replaceChildren();
  for (const [k, v, s] of [
    ["PII Audit", deid.passed ? "PASSED" : "FAILED", `${fmt(deid.probes_checked)} probes · ${deid.leaks_found ?? 0} leaks`],
    ["Columns Stripped", fmt((deid.stripped_pii_columns || []).length), "Direct & quasi-identifiers"],
    ["Date Shifting", ds.enabled ? "ACTIVE" : "OFF", `Invariance: ${ds.invariance_verified ? "VERIFIED" : "FAILED"}`],
    ["Recorded Cohorts", `${fmt(fw.history_entries_recorded)} / ${fmt(fw.history_capacity)}`, "Persisted, fail-closed"],
    ["Blocked Attempts", fmt(qa.blocked_count || 0), `${fmt(qa.total_queries || 0)} total audited queries`],
  ]) {
    const card = el("div", { class: "kpi-card" });
    card.append(el("span", { class: "k" }, k), el("span", { class: "v" }, v), el("span", { class: "s" }, s));
    kpis.appendChild(card);
  }

  const checks = document.getElementById("priv-checks");
  checks.replaceChildren();
  for (const [label, ok, badge] of [
    ["Schema check (0 prohibited PII columns)", deid.schema_check_passed, deid.schema_check_passed ? "PASS" : "FAIL"],
    ["Case-insensitive raw identifier probe scan", (deid.leak_details || []).length === 0, `${fmt(deid.probes_checked)} probes`],
    ["Regex SSN, UUID & email scan across tables", deid.regex_pattern_scan_passed, deid.regex_pattern_scan_passed ? "PASS" : "FAIL"],
    ["HMAC salt never persisted in DuckDB", deid.salt_persisted_in_db === false, deid.salt_source || "ephemeral"],
    ["Birth & death date shifts verified (MD5 digest)", ds.birth_date_shift_verified, ds.birth_date_shift_verified ? "VERIFIED" : "FAIL"],
    ["Cross-table & stop-date intervals verified", ds.intra_patient_intervals_preserved, ds.intra_patient_intervals_preserved ? "VERIFIED" : "FAIL"],
    ["Pre-shift exact ages preserved (leap-year safe)", ds.leap_year_age_preserved, ds.leap_year_age_preserved ? "VERIFIED" : "FAIL"],
  ]) {
    const li = el("li");
    li.append(el("span", {}, label), el("span", { class: `pill ${ok ? "ok" : "danger"}` }, badge));
    checks.appendChild(li);
  }
  document.getElementById("priv-stripped-cols").textContent =
    "Stripped columns: " + (deid.stripped_pii_columns || []).join(", ");

  const gList = document.getElementById("priv-guardrails");
  gList.replaceChildren();
  for (const g of fw.guardrails || []) {
    const li = el("li");
    li.append(el("span", {}, g), el("span", { class: "pill ok" }, "ACTIVE"));
    gList.appendChild(li);
  }
  document.getElementById("priv-limits").textContent = "Documented limits: " + (fw.limitations || []).join(" ");
  renderPrivacyAuditLog(qa);
}

let eventsWired = false;

async function bootstrap() {
  const errBanner = document.getElementById("bootstrap-error");
  errBanner.hidden = true;
  errBanner.replaceChildren();

  if (!eventsWired) {
    initTabs();
    renderBreakCards(INITIAL_BREAK_SCENARIOS, false);
  }

  const [ov, cat, dqCenter, insights] = await Promise.all([
    fetchJson("/api/v1/overview"),
    fetchJson("/api/v1/catalog?limit=8"),
    fetchJson("/api/v1/quality/center"),
    fetchJson("/api/v1/insights?lab_loinc=4548-4&top_n=10"),
  ]);
  await refreshPrivacyCenter();

  // Header telemetry
  const kpis = ov.kpis || {};
  const ps = ov.privacy_summary || {};
  const dqScore = ov.data_quality_score || {};
  document.getElementById("tel-rows").textContent = fmt(kpis.total_rows_read);
  document.getElementById("tel-quar").textContent = `${fmt(kpis.total_rows_quarantined)} / ${fmt(kpis.total_rows_flagged)}`;
  document.getElementById("tel-dq").textContent = dqScore.overall_score !== undefined ? `${dqScore.overall_score} (${dqScore.grade})` : "—";
  const piiEl = document.getElementById("tel-pii");
  piiEl.textContent = ps.pii_audit_passed ? `0 leaks (${fmt(ps.pii_probes_checked)} probes)` : "FAILED";
  piiEl.className = ps.pii_audit_passed ? "ok-text" : "danger-text";
  document.getElementById("tel-shift").textContent = ps.date_shift_enabled ? "ON (±180d)" : "OFF";

  // Overview KPIs
  const ovKpis = document.getElementById("ov-kpis");
  ovKpis.replaceChildren();
  for (const [k, v, s] of [
    ["Patients Processed", fmt(kpis.patients_processed), "Pseudonymized & date-shifted"],
    ["Conditions Recorded", fmt(kpis.conditions_recorded), "SNOMED-coded diagnoses"],
    ["Medication Records", fmt(kpis.medication_records), `${fmt(kpis.total_rows_flagged)} date flags repaired`],
    ["Lab Observations", fmt(kpis.laboratory_observations), "One canonical unit per LOINC"],
    ["Accepted / Quarantined", `${fmt(kpis.total_rows_admitted)}`, `${fmt(kpis.total_rows_quarantined)} rejected to quarantine_log`],
  ]) {
    const card = el("div", { class: "kpi-card" });
    card.append(el("span", { class: "k" }, k), el("span", { class: "v" }, v), el("span", { class: "s" }, s));
    ovKpis.appendChild(card);
  }

  // Headline Research Question + Funnel
  const rq = ov.research_question || {};
  document.getElementById("rq-text").textContent = rq.question || "";
  document.getElementById("rq-answer").textContent = rq.allowed ? fmt(rq.answer) : "Suppressed";
  document.getElementById("rq-meta").textContent = `status=${rq.status} · k ≥ ${rq.privacy_threshold}`;

  const ds = rq.date_shift_proof || {};
  const proofEl = document.getElementById("date-shift-proof");
  proofEl.replaceChildren();
  for (const [k, v] of [
    ["Unshifted vs Shifted", `${fmt(ds.unshifted_headline_answer)} == ${fmt(ds.shifted_headline_answer)}`],
    ["Invariance Check", ds.invariance_verified ? "VERIFIED" : "FAILED"],
    ["Intervals / Ages", `${ds.intra_patient_intervals_preserved ? "OK" : "FAIL"} / ${ds.leap_year_age_preserved ? "OK" : "FAIL"}`],
    ["Mean |Offset|", `${ds.mean_abs_shift_days ?? 0} days`],
  ]) {
    const cell = el("div");
    cell.append(el("span", {}, k), el("strong", {}, v));
    proofEl.appendChild(cell);
  }

  const funnelEl = document.getElementById("rq-funnel");
  funnelEl.replaceChildren();
  const funnel = rq.funnel || [];
  const maxN = Math.max(...funnel.map((s) => s.patient_count || 0), 1);
  funnel.forEach((step, idx) => {
    const row = el("div", { class: `funnel-row ${idx === funnel.length - 1 ? "final" : ""}` });
    const head = el("div", { class: "funnel-head" });
    head.append(el("span", {}, step.label), el("strong", { class: "mono" }, step.allowed ? fmt(step.patient_count) : "SUPPRESSED"));
    const track = el("div", { class: "funnel-track" });
    const fill = el("div", { class: "funnel-fill" });
    fill.style.inlineSize = `${Math.max(2, ((step.patient_count || 0) / maxN) * 100)}%`;
    track.appendChild(fill);
    row.append(head, track);
    funnelEl.appendChild(row);
  });

  // Quality score in Overview & Data Quality Center
  renderQualityScore("ov-score-ring", "ov-score-bars", "ov-score-formula", dqScore);
  renderQualityScore("dq-score-ring", "dq-score-bars", "dq-score-formula", dqCenter.data_quality_score);

  // Example research questions
  const exBox = document.getElementById("ov-examples");
  exBox.replaceChildren();
  for (const ex of ov.example_questions || []) {
    const b = el("button", { type: "button", class: "example-btn" });
    b.append(el("strong", {}, ex.title), el("span", {}, ex.description));
    b.addEventListener("click", () => {
      setFormFromQueryObject(ex.query || {});
      selectTabById("tab-research");
    });
    exBox.appendChild(b);
  }

  // Catalog chips in Clinical Research
  const chips = document.getElementById("cat-chips");
  chips.replaceChildren();
  for (const d of (cat.diagnoses || []).slice(0, 6)) {
    const b = el("button", { type: "button", class: "chip" }, `Dx: ${d.description} (${d.snomed_code})`);
    b.addEventListener("click", () => { document.getElementById("f-snomed").value = d.snomed_code; updateFilterPreview(); });
    chips.appendChild(b);
  }
  for (const m of (cat.medications || []).slice(0, 6)) {
    const b = el("button", { type: "button", class: "chip" }, `Drug: ${m.generic_name}`);
    b.addEventListener("click", () => { document.getElementById("f-drug").value = m.generic_name; updateFilterPreview(); });
    chips.appendChild(b);
  }
  for (const l of (cat.labs || []).slice(0, 6)) {
    const b = el("button", { type: "button", class: "chip" }, `Lab: ${l.loinc_code} (${l.canonical_unit})`);
    b.addEventListener("click", () => { document.getElementById("f-loinc").value = l.loinc_code; updateFilterPreview(); });
    chips.appendChild(b);
  }

  // Data Quality Center tables & warnings
  const warnBox = document.getElementById("dq-warnings");
  warnBox.replaceChildren();
  for (const w of dqCenter.data_quality_warnings || []) {
    warnBox.appendChild(el("div", { class: "warning" }, `[${w.warning_code}] ${w.detail}`));
  }

  const tIng = document.getElementById("tbl-ing");
  tIng.replaceChildren();
  const dqTables = dqCenter.tables || {};
  for (const name of ["patients", "conditions", "medications", "observations"]) {
    const s = dqTables[name];
    if (!s) continue;
    const ruleParts = [
      ...Object.entries(s.quarantine_by_rule || {}).map(([k, v]) => `${k}=${v} (rejected)`),
      ...Object.entries(s.flagged_by_rule || {}).map(([k, v]) => `${k}=${v} (flagged)`),
    ];
    const tr = el("tr");
    tr.append(
      el("th", { scope: "row" }, name),
      el("td", { class: "num", "data-label": "Read" }, fmt(s.rows_read)),
      el("td", { class: "num", "data-label": "Admitted" }, fmt(s.rows_admitted)),
      el("td", { class: "num", "data-label": "Quarantined" }, fmt(s.rows_quarantined)),
      el("td", { class: "num", "data-label": "Flagged" }, fmt(s.rows_flagged || 0)),
      el("td", { class: "mono", "data-label": "Rule Breakdown" }, ruleParts.join(", ") || "none")
    );
    tIng.appendChild(tr);
  }

  const tMiss = document.getElementById("tbl-miss");
  tMiss.replaceChildren();
  const missRows = dqCenter.missing_values || [];
  if (!missRows.length) {
    const tr = el("tr");
    tr.appendChild(el("td", { colspan: 4, class: "empty-state" }, "No blank values recorded in tracked clinical columns."));
    tMiss.appendChild(tr);
  } else {
    for (const m of missRows) {
      const tr = el("tr");
      tr.append(
        el("th", { scope: "row" }, m.table),
        el("td", { class: "mono", "data-label": "Column" }, m.column),
        el("td", { class: "num", "data-label": "Missing" }, m.suppressed || m.missing_count === null ? "Suppressed" : fmt(m.missing_count)),
        el("td", { class: "num", "data-label": "Share" }, m.suppressed || m.missing_pct === null ? "—" : `${m.missing_pct}%`)
      );
      tMiss.appendChild(tr);
    }
  }

  const tUnits = document.getElementById("tbl-units");
  tUnits.replaceChildren();
  for (const u of dqCenter.canonical_lab_units || []) {
    const tr = el("tr");
    tr.append(
      el("th", { scope: "row", class: "mono" }, u.loinc_code),
      el("td", { "data-label": "Lab" }, u.description),
      el("td", { class: "mono", "data-label": "Unit" }, u.canonical_unit),
      el("td", { class: "num", "data-label": "Units" }, fmt(u.distinct_units)),
      el("td", { class: "num", "data-label": "Patients" }, u.patient_count_suppressed ? "Suppressed" : fmt(u.patient_count))
    );
    tUnits.appendChild(tr);
  }

  const tNorm = document.getElementById("tbl-norm");
  tNorm.replaceChildren();
  for (const r of dqCenter.normalization_rules || []) {
    const tr = el("tr");
    tr.append(
      el("th", { scope: "row" }, r.table_name),
      el("td", { class: "mono", "data-label": "Rule" }, r.rule_name),
      el("td", { "data-label": "Action" }, r.action),
      el("td", { class: "num", "data-label": "Rows" }, r.suppressed || r.rows_affected === null ? "Suppressed" : fmt(r.rows_affected)),
      el("td", { "data-label": "Description" }, r.description)
    );
    tNorm.appendChild(tr);
  }

  // Research Insights charts
  document.getElementById("ins-disclaimer").textContent =
    `Privacy policy: All distributions enforce k ≥ ${insights.privacy_threshold} distinct patients under the global firewall (no raw MIN/MAX extremes). ${insights.date_shift_disclaimer || ""}`;
  renderHorizontalBarChart(
    "chart-conditions",
    insights.condition_distribution,
    "description",
    "patient_count",
    (d) => `${fmt(d.patient_count)} (${d.prevalence_pct}%)`
  );
  renderHorizontalBarChart(
    "chart-medications",
    insights.medication_distribution,
    "generic_name",
    "patient_count",
    (m) => `${fmt(m.patient_count)} (${m.prevalence_pct}%)`
  );

  const labSelect = document.getElementById("ins-lab-select");
  labSelect.replaceChildren();
  for (const l of insights.available_labs || []) {
    const opt = el("option", { value: l.loinc_code }, `${l.loinc_code} — ${l.description.slice(0, 34)} (${l.canonical_unit})`);
    if (insights.lab_distribution && l.loinc_code === insights.lab_distribution.loinc_code) opt.selected = true;
    labSelect.appendChild(opt);
  }
  if (insights.lab_distribution) renderLabHistogram(insights.lab_distribution);
  renderYearlyTrendsChart(insights.yearly_trends || []);

  if (eventsWired) return;
  eventsWired = true;

  labSelect.addEventListener("change", async () => {
    const code = labSelect.value;
    try {
      const updated = await fetchJson(`/api/v1/insights?lab_loinc=${encodeURIComponent(code)}&top_n=10`);
      if (updated.lab_distribution) renderLabHistogram(updated.lab_distribution);
    } catch {
      // Keep current chart visible if transient network failure occurs
    }
  });

  // Theme toggle (Auto / Dark / Light using CSS color-scheme + light-dark())
  const themeBtn = document.getElementById("btn-theme");
  if (themeBtn) {
    const order = ["auto", "dark", "light"];
    const applyTheme = (mode) => {
      if (mode === "auto") {
        document.documentElement.removeAttribute("data-theme");
      } else {
        document.documentElement.dataset.theme = mode;
      }
      themeBtn.textContent = `Theme: ${mode[0].toUpperCase()}${mode.slice(1)}`;
      try { localStorage.setItem("mcdp_theme", mode); } catch {}
    };
    let saved = "auto";
    try { saved = localStorage.getItem("mcdp_theme") || "auto"; } catch {}
    applyTheme(order.includes(saved) ? saved : "auto");
    themeBtn.addEventListener("click", () => {
      const curr = document.documentElement.dataset.theme || "auto";
      const next = order[(order.indexOf(curr) + 1) % order.length];
      applyTheme(next);
    });
  }

  // Event listeners for Cohort Builder, Comparison, Audit refresh, and Break Tests
  document.getElementById("cohort-form").addEventListener("input", updateFilterPreview);
  document.getElementById("cohort-form").addEventListener("change", updateFilterPreview);
  document.getElementById("btn-preset-rq").addEventListener("click", () => {
    setForm({ snomed: "44054006", drug: "metformin", min_age: "18", loinc: "4548-4", op: ">", val: "5.7", timing: "after" });
  });
  document.getElementById("btn-preset-empty").addEventListener("click", () => setForm({ snomed: "000000000" }));
  document.getElementById("btn-clear").addEventListener("click", () => setForm({}));

  document.getElementById("cohort-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const out = document.getElementById("query-result");
    out.className = "outcome";
    out.replaceChildren(el("p", { class: "muted" }, "Running aggregate query…"));
    try {
      const resp = await fetch("/api/v1/query/cohort", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(buildPayload()),
      });
      const data = await resp.json();
      out.replaceChildren();
      if (resp.ok && data.allowed) {
        out.className = "outcome ok";
        out.append(
          el("span", { class: "pill ok" }, `HTTP ${resp.status} · ALLOWED`),
          el("div", { class: "big" }, `${fmt(data.patient_count)} patients`),
          el("p", { class: "mono", style: "margin: 0.2rem 0;" }, data.explainable_summary || ""),
          el("p", { class: "muted" }, data.message)
        );
      } else {
        out.className = "outcome blocked";
        out.append(
          el("span", { class: "pill danger" }, `HTTP ${resp.status} · ${data.status || "VALIDATION_ERROR"}`),
          el("p", { style: "margin: 0.5rem 0 0;" }, formatApiError(data, "Query refused."))
        );
      }
      refreshPrivacyCenter().catch(() => {});
    } catch (err) {
      out.className = "outcome blocked";
      out.replaceChildren(el("strong", {}, "Request Error"), el("p", { class: "muted" }, err.message));
    }
  });

  document.getElementById("btn-compare-preset").addEventListener("click", () => {
    document.getElementById("cmp-la").value = "Type 2 Diabetes (Metformin)";
    document.getElementById("cmp-a-dx").value = "44054006";
    document.getElementById("cmp-a-drug").value = "metformin";
    document.getElementById("cmp-lb").value = "Hypertension (Lisinopril)";
    document.getElementById("cmp-b-dx").value = "59621000";
    document.getElementById("cmp-b-drug").value = "lisinopril";
  });

  document.getElementById("compare-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const out = document.getElementById("compare-output");
    out.replaceChildren(el("p", { class: "muted", style: "margin-block-start: 0.75rem;" }, "Running guarded comparison…"));
    const mkCohort = (dxId, drugId) => {
      const c = {};
      const dx = document.getElementById(dxId).value.trim();
      const drug = document.getElementById(drugId).value.trim();
      if (dx) c.diagnosis = { snomed_code: dx };
      if (drug) c.medication = { generic_name: drug };
      return c;
    };
    try {
      const resp = await fetch("/api/v1/query/compare", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          label_a: document.getElementById("cmp-la").value.trim() || "Cohort A",
          cohort_a: mkCohort("cmp-a-dx", "cmp-a-drug"),
          label_b: document.getElementById("cmp-lb").value.trim() || "Cohort B",
          cohort_b: mkCohort("cmp-b-dx", "cmp-b-drug"),
        }),
      });
      const data = await resp.json();
      out.replaceChildren();
      if (!resp.ok) {
        out.appendChild(el("div", { class: "warning", style: "margin-block-start: 0.75rem;" }, formatApiError(data)));
        return;
      }
      const grid = el("div", { class: "compare-result-grid" });
      for (const side of [data.cohort_a, data.cohort_b]) {
        const box = el("div", { class: `outcome ${side.allowed ? "ok" : "blocked"}` });
        box.append(
          el("span", { class: `pill ${side.allowed ? "ok" : "danger"}` }, side.status),
          el("h3", { style: "margin: 0.4rem 0 0.1rem;" }, side.label),
          el("div", { class: "big" }, side.allowed ? `${fmt(side.patient_count)} patients` : "SUPPRESSED"),
          el("p", { class: "muted" }, side.allowed ? side.explainable_summary : side.message)
        );
        grid.appendChild(box);
      }
      out.append(
        grid,
        el("p", { class: "muted", style: "margin-block-start: 0.65rem;" },
          (data.ratio_b_to_a !== null ? `Relative ratio (B / A): ${data.ratio_b_to_a}x · ` : "") + (data.privacy_note || ""))
      );
      refreshPrivacyCenter().catch(() => {});
    } catch (err) {
      out.replaceChildren(el("div", { class: "warning" }, err.message));
    }
  });

  document.getElementById("btn-refresh-audit").addEventListener("click", () => refreshPrivacyCenter().catch(() => {}));

  document.getElementById("btn-run-break").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    btn.textContent = "Running tests…";
    try {
      const resp = await fetch("/api/v1/break-tests/run", { method: "POST" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const res = await resp.json();
      const sum = document.getElementById("break-summary");
      sum.replaceChildren(el("span", { class: `pill ${res.all_passed ? "ok" : "danger"}` }, `${res.passed_count}/${res.total_scenarios} Passed`));
      renderBreakCards(res.scenarios || [], true);
    } catch (err) {
      document.getElementById("break-summary").replaceChildren(el("span", { class: "pill danger" }, err.message));
    } finally {
      btn.disabled = false;
      btn.textContent = "Run All 7 Tests";
    }
  });
}

function startConsole() {
  bootstrap().catch((err) => {
    const errBanner = document.getElementById("bootstrap-error");
    errBanner.replaceChildren(
      el("span", {}, `Could not load clinical console API: ${err.message} `),
      (() => {
        const retry = el("button", { type: "button", class: "btn", style: "margin-inline-start: 0.6rem;" }, "Retry");
        retry.addEventListener("click", startConsole);
        return retry;
      })()
    );
    errBanner.hidden = false;
    document.getElementById("rq-text").textContent = "API unavailable — see banner above.";
  });
}

startConsole();
