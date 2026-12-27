/* Mini Clinical Data Platform — Lean Client Logic (safe DOM creation only) */

function el(tag, attrs = {}, text = "") {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else node.setAttribute(k, String(v));
  }
  if (text !== "") node.textContent = String(text);
  return node;
}

const fmt = (n) => (typeof n === "number" ? n.toLocaleString() : String(n ?? "—"));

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
    if (focus) tab.focus();
  }
  tabs.forEach((tab, i) => {
    tab.addEventListener("click", () => select(tab));
    tab.addEventListener("keydown", (e) => {
      if (e.key === "ArrowRight") { e.preventDefault(); select(tabs[(i + 1) % tabs.length], true); }
      if (e.key === "ArrowLeft") { e.preventDefault(); select(tabs[(i - 1 + tabs.length) % tabs.length], true); }
    });
  });
  panels.forEach((p, i) => p.addEventListener("beforematch", () => select(tabs[i])));
}

function setForm(vals) {
  document.getElementById("f-snomed").value = vals.snomed ?? "";
  document.getElementById("f-cond").value = vals.cond ?? "";
  document.getElementById("f-drug").value = vals.drug ?? "";
  document.getElementById("f-min-age").value = vals.min_age ?? "";
  document.getElementById("f-loinc").value = vals.loinc ?? "";
  document.getElementById("f-op").value = vals.op ?? ">";
  document.getElementById("f-val").value = vals.val ?? "";
  document.getElementById("f-timing").value = vals.timing ?? "any";
}

function buildPayload() {
  const p = {};
  const snomed = document.getElementById("f-snomed").value.trim();
  const cond = document.getElementById("f-cond").value.trim();
  if (snomed || cond) p.diagnosis = { ...(snomed && { snomed_code: snomed }), ...(cond && { description_contains: cond }) };

  const drug = document.getElementById("f-drug").value.trim();
  const minAge = document.getElementById("f-min-age").value.trim();
  if (drug) p.medication = { generic_name: drug, ...(minAge !== "" && { min_age_at_first_start: Number(minAge) }) };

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

function renderBreakCards(scenarios, done = false) {
  const box = document.getElementById("break-scenarios");
  box.replaceChildren();
  for (const sc of scenarios) {
    const card = el("div", { class: "break-card" });
    const head = el("div", { class: "row-between", style: "margin-block-end: 0.4rem;" });
    head.appendChild(el("h3", {}, sc.title));
    head.appendChild(
      el("span", { class: `pill ${done ? (sc.passed ? "ok" : "danger") : "neutral"}` }, done ? (sc.passed ? "PASS" : "FAIL") : "READY")
    );
    card.appendChild(head);
    card.appendChild(el("p", { class: "muted" }, sc.attack_injected));
    if (done && sc.pipeline_response) card.appendChild(el("p", { style: "margin: 0.45rem 0 0;" }, sc.pipeline_response));
    box.appendChild(card);
  }
}

async function bootstrap() {
  initTabs();
  const [rq, audit, cat] = await Promise.all([
    fetch("/api/v1/research-question").then((r) => r.json()),
    fetch("/api/v1/audit/summary").then((r) => r.json()),
    fetch("/api/v1/catalog?limit=8").then((r) => r.json()),
  ]);

  // Telemetry
  const tables = audit.tables || {};
  const totalRead = Object.values(tables).reduce((a, t) => a + (t.rows_read || 0), 0);
  const totalQuar = Object.values(tables).reduce((a, t) => a + (t.rows_quarantined || 0), 0);
  const totalFlagged = Object.values(tables).reduce((a, t) => a + (t.rows_flagged || 0), 0);
  const pa = audit.privacy_audit || {};
  document.getElementById("tel-rows").textContent = fmt(totalRead);
  document.getElementById("tel-quar").textContent = `${fmt(totalQuar)} / ${fmt(totalFlagged)}`;
  const pii = document.getElementById("tel-pii");
  pii.textContent = pa.passed ? `0 leaks (${pa.probes_checked} probes)` : "FAILED";
  pii.className = pa.passed ? "ok-text" : "danger-text";
  document.getElementById("tel-shift").textContent = audit.date_shift_enabled ? "ON (±180d)" : "OFF";

  // Research Question + Date-Shift Proof + Funnel
  document.getElementById("rq-text").textContent = rq.question;
  document.getElementById("rq-answer").textContent = rq.allowed ? fmt(rq.answer) : "Suppressed";
  document.getElementById("rq-meta").textContent = `status=${rq.status} · k ≥ ${rq.privacy_threshold}`;

  const ds = rq.date_shift_proof || {};
  const proofEl = document.getElementById("date-shift-proof");
  proofEl.replaceChildren();
  for (const [k, v] of [
    ["Unshifted vs Shifted", `${fmt(ds.unshifted_headline_answer)} == ${fmt(ds.shifted_headline_answer)}`],
    ["Invariance Verified", ds.invariance_verified ? "YES" : "NO"],
    ["Patients Shifted", `${fmt(ds.patients_shifted_nonzero)} / ${fmt(ds.patients_total)}`],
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

  // Safe Catalog chips
  const chips = document.getElementById("cat-chips");
  chips.replaceChildren();
  for (const d of (cat.diagnoses || []).slice(0, 5)) {
    const b = el("button", { type: "button", class: "chip" }, `Dx: ${d.description} (${d.snomed_code})`);
    b.addEventListener("click", () => { document.getElementById("f-snomed").value = d.snomed_code; });
    chips.appendChild(b);
  }
  for (const m of (cat.medications || []).slice(0, 5)) {
    const b = el("button", { type: "button", class: "chip" }, `Drug: ${m.generic_name}`);
    b.addEventListener("click", () => { document.getElementById("f-drug").value = m.generic_name; });
    chips.appendChild(b);
  }
  for (const l of (cat.labs || []).slice(0, 5)) {
    const b = el("button", { type: "button", class: "chip" }, `Lab: ${l.loinc_code} (${l.canonical_unit})`);
    b.addEventListener("click", () => { document.getElementById("f-loinc").value = l.loinc_code; });
    chips.appendChild(b);
  }

  // Warnings & Audit tables
  const warnBox = document.getElementById("audit-warnings");
  warnBox.replaceChildren();
  for (const w of audit.data_quality_warnings || []) {
    warnBox.appendChild(el("div", { class: "warning" }, `[${w.warning_code}] ${w.detail}`));
  }

  const tIng = document.getElementById("tbl-ing");
  tIng.replaceChildren();
  for (const name of ["patients", "conditions", "medications", "observations"]) {
    const s = tables[name];
    if (!s) continue;
    const ruleParts = [
      ...Object.entries(s.quarantine_by_rule || {}).map(([k, v]) => `${k}=${v} (quarantined)`),
      ...Object.entries(s.flagged_by_rule || {}).map(([k, v]) => `${k}=${v} (flagged)`),
    ];
    const tr = el("tr");
    tr.append(
      el("th", { scope: "row" }, name),
      el("td", { class: "num", "data-label": "Read" }, fmt(s.rows_read)),
      el("td", { class: "num", "data-label": "Admitted" }, fmt(s.rows_admitted)),
      el("td", { class: "num", "data-label": "Quarantined" }, fmt(s.rows_quarantined)),
      el("td", { class: "num", "data-label": "Flagged" }, fmt(s.rows_flagged || 0)),
      el("td", { class: "mono", "data-label": "Rules" }, ruleParts.join(", ") || "none")
    );
    tIng.appendChild(tr);
  }

  const tNorm = document.getElementById("tbl-norm");
  tNorm.replaceChildren();
  for (const r of audit.normalization_rules || []) {
    const tr = el("tr");
    tr.append(
      el("th", { scope: "row" }, r.table_name),
      el("td", { class: "mono", "data-label": "Rule" }, r.rule_name),
      el("td", { "data-label": "Action" }, r.action),
      el("td", { class: "num", "data-label": "Rows" }, fmt(r.rows_affected)),
      el("td", { "data-label": "Description" }, r.description)
    );
    tNorm.appendChild(tr);
  }

  // Query Form & Presets
  document.getElementById("btn-preset-rq").addEventListener("click", () => {
    setForm({ snomed: "44054006", drug: "metformin", min_age: "18", loinc: "4548-4", op: ">", val: "5.7", timing: "after" });
  });
  document.getElementById("btn-preset-empty").addEventListener("click", () => {
    setForm({ snomed: "000000000" });
  });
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
      const text = await resp.text();
      let data = {};
      try { data = JSON.parse(text); } catch { data = { message: text || resp.statusText }; }
      out.replaceChildren();
      if (resp.ok && data.allowed) {
        out.className = "outcome ok";
        out.append(el("span", { class: "pill ok" }, `HTTP ${resp.status} · ALLOWED`), el("div", { class: "big" }, `${fmt(data.patient_count)} patients`), el("p", { class: "muted" }, data.message));
      } else {
        out.className = "outcome blocked";
        out.append(el("span", { class: "pill danger" }, `HTTP ${resp.status} · ${data.status || "BLOCKED"}`), el("p", { style: "margin: 0.5rem 0 0;" }, data.message || JSON.stringify(data.detail)));
      }
    } catch (err) {
      out.className = "outcome blocked";
      out.replaceChildren(el("strong", {}, "Request Error"), el("p", { class: "muted" }, err.message));
    }
  });

  document.getElementById("btn-run-break").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    btn.textContent = "Running 7 synthetic tests…";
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
      btn.textContent = "Run All 7 Synthetic Tests";
    }
  });
}

bootstrap().catch((err) => {
  document.getElementById("rq-text").textContent = "Failed to load API: " + err.message;
});
