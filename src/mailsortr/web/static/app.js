"use strict";

// Local interface of MailSortr AI. / Interface locale de MailSortr AI.
// Emails are untrusted: their text is only inserted with textContent, never as HTML.
// Les e-mails ne sont pas fiables : leur texte n'est inséré qu'avec textContent, jamais en HTML.

const token = document.querySelector('meta[name="mailsortr-token"]').content;
const $ = (id) => document.getElementById(id);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const WITH_DETAIL = new Set(["config", "invalid", "provider", "ollama", "http"]);
const SUGGESTED_MODELS = ["qwen3:4b", "qwen3.5:9b", "gemma3:4b", "gpt-oss:20b"];

let strings = {};
let lang = "en";
let appState = null;
let busy = false;
let watching = false;
let activeTab = "home";
let lastRunId = null;
let progressStart = { id: null, time: 0 };

// Translations / Traductions

function t(key, values = {}) {
  let text = strings[key] || key;
  for (const [name, value] of Object.entries(values)) {
    text = text.replaceAll(`{${name}}`, String(value));
  }
  return text;
}

async function loadLanguage(code) {
  const response = await fetch(`/static/i18n/${code}.json`);
  strings = await response.json();
  lang = code;
  document.documentElement.lang = code;
  document.querySelectorAll("[data-i18n]").forEach((element) => {
    element.textContent = t(element.dataset.i18n);
  });
}

// Calls to the local API / Appels à l'API locale

async function api(path, options = {}) {
  const headers = { "X-MailSortr-Token": token };
  let body;
  if (options.form) {
    body = options.form;
  } else if (options.json !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(options.json);
  }
  let response;
  try {
    response = await fetch(path, {
      method: options.method || (body ? "POST" : "GET"),
      headers,
      body,
    });
  } catch (cause) {
    throw Object.assign(new Error(""), { code: "network" });
  }
  let data = null;
  try {
    data = await response.json();
  } catch (cause) {
    data = null;
  }
  if (!response.ok) {
    const info = (data && data.error) || { code: "http", message: response.statusText };
    throw Object.assign(new Error(info.message), { code: info.code });
  }
  return data;
}

// Messages / Messages

function errorText(error) {
  const key = `error.${error.code}`;
  const base = strings[key] ? t(key) : t("error.internal");
  return WITH_DETAIL.has(error.code) ? `${base} ${error.message || ""}`.trim() : base;
}

function showBanner(text, kind = "error") {
  const banner = $("banner");
  banner.textContent = text;
  banner.className = `banner ${kind}`;
  banner.hidden = false;
}

function hideBanner() {
  $("banner").hidden = true;
}

function handleError(error) {
  showBanner(errorText(error));
}

// Buttons and progress / Boutons et progression

function setBusy(value) {
  busy = value;
  updateButtons();
}

function updateButtons() {
  const ready = Boolean(appState && appState.ready);
  document.querySelectorAll(".needs-idle, .needs-ready").forEach((element) => {
    const waitsForIdle = element.classList.contains("needs-idle") && busy;
    const waitsForReady = element.classList.contains("needs-ready") && !ready;
    element.disabled = waitsForIdle || waitsForReady;
  });
}

function formatDuration(seconds) {
  return seconds < 90 ? `${Math.max(1, Math.round(seconds))} s` : `${Math.round(seconds / 60)} min`;
}

function updateProgress(job) {
  $("progress").hidden = false;
  if (progressStart.id !== job.id) progressStart = { id: job.id, time: Date.now() };

  const bar = $("progress-bar");
  if (job.total > 0) {
    bar.max = job.total;
    bar.value = job.done;
  } else {
    bar.removeAttribute("value");
  }

  let text = t(`job.${job.kind}`);
  if (job.kind === "pull") {
    // The download reports a thousandth of the total / Le téléchargement indique des millièmes du total
    if (job.total > 0) text += ` ${Math.round(job.done / 10)} %`;
    if (job.message) text += ` (${job.message})`;
  } else if (job.total > 0) {
    text += ` ${job.done}/${job.total}`;
    if (job.done > 0 && job.done < job.total) {
      const perItem = (Date.now() - progressStart.time) / 1000 / job.done;
      text += ` · ${t("progress.eta", { time: formatDuration(perItem * (job.total - job.done)) })}`;
    }
  }
  $("progress-text").textContent = text;
  $("cancel").disabled = job.cancel_requested;
}

// Follows the running job until it ends. / Suit la tâche en cours jusqu'à sa fin.
async function watchJob() {
  if (watching) return null;
  watching = true;
  setBusy(true);
  try {
    for (;;) {
      let data;
      try {
        data = await api("/api/job");
      } catch (error) {
        handleError(error);
        return null;
      }
      if (!data.job) return null;
      updateProgress(data.job);
      if (data.job.state !== "running") return data.job;
      await sleep(700);
    }
  } finally {
    watching = false;
    $("progress").hidden = true;
    setBusy(false);
  }
}

async function startJob(path, body) {
  hideBanner();
  setBusy(true);
  try {
    await api(path, { json: body || {} });
  } catch (error) {
    setBusy(false);
    handleError(error);
    return null;
  }
  return watchJob();
}

async function afterJob(job) {
  if (!job) return;
  if (job.state === "failed") {
    showBanner(errorText({ code: job.error_code, message: job.error }));
  } else if (job.state === "cancelled") {
    showBanner(t("job.cancelled"), "info");
  }

  const result = job.result || {};
  switch (job.kind) {
    case "sort":
      await loadProposals();
      if (job.state === "done" && result.count === 0) {
        showBanner(t("sort.none", { skipped: result.skipped }), "info");
      }
      break;
    case "apply":
    case "mark_read":
      if (job.state !== "failed") showResult(job);
      if (job.kind === "apply") await loadProposals();
      break;
    case "undo":
      if (job.state === "done") showBanner(t("undo.done", result), "info");
      $("undo-last").hidden = true;
      if (activeTab === "history") await loadHistory();
      break;
    case "authorize":
      if (job.state === "done") showBanner(t("setup.gmail.connected", { account: result.account }), "info");
      break;
    case "pull":
      if (job.state === "done") showBanner(t("models.pulled", { model: result.model }), "info");
      break;
    default:
      break;
  }
  await refreshState();
}

function showResult(job) {
  const result = job.result || {};
  const prefix = job.kind === "apply" ? "result.apply" : "result.markread";
  $("result-text").textContent = t(`${prefix}.${result.simulate ? "simulated" : "done"}`, result);
  lastRunId = result.simulate ? null : result.run_id;
  $("undo-last").hidden = lastRunId === null;
  $("result").hidden = false;
}

// State of the application / État de l'application

async function refreshState() {
  try {
    appState = await api("/api/state");
  } catch (error) {
    handleError(error);
    return;
  }
  await loadPreferences();
  if (activeTab === "home") await loadDashboard();
  const s = appState;
  s.ready = s.config.valid && s.ollama.running && s.ollama.model_installed && s.gmail.connected;
  renderStatus();
  renderSetup();
  renderModels();
  updateButtons();

  // The page was reloaded while a job was running / La page a été rechargée pendant une tâche
  if (s.job && s.job.state === "running" && !watching) {
    await afterJob(await watchJob());
  }
}

function renderStatus() {
  const s = appState;
  if (!s) return;

  const ollama = $("status-ollama");
  if (!s.ollama.running) {
    ollama.textContent = t("status.ollama.down");
  } else if (!s.ollama.model_installed) {
    ollama.textContent = t("status.ollama.nomodel", { model: s.ollama.model });
  } else {
    ollama.textContent = t("status.ollama.ok", { model: s.ollama.model });
  }
  ollama.className = `badge ${s.ollama.running && s.ollama.model_installed ? "ok" : "bad"}`;

  const gmail = $("status-gmail");
  if (!s.gmail.connected) {
    gmail.textContent = t("status.gmail.none");
  } else if (s.gmail.token_age_days === null) {
    gmail.textContent = t("status.gmail.ok");
  } else {
    gmail.textContent = t("status.gmail.age", { days: s.gmail.token_age_days });
  }
  gmail.className = `badge ${s.gmail.connected ? (s.gmail.token_warning ? "warn" : "ok") : "bad"}`;

  $("reconnect").hidden = !(s.gmail.connected && s.gmail.secret_imported);
  const warning = $("token-warning");
  warning.hidden = !s.gmail.token_warning;
  if (s.gmail.token_warning) warning.textContent = t("status.gmail.warning", { days: s.gmail.token_age_days });
}

function renderSetup() {
  const s = appState;
  if (!s) return;
  const configNeeded = !s.config.valid;
  const ollamaNeeded = !s.ollama.running || !s.ollama.model_installed;
  const gmailNeeded = !s.gmail.connected;

  $("setup").hidden = !(configNeeded || ollamaNeeded || gmailNeeded);
  $("setup-config").hidden = !configNeeded;
  $("setup-ollama").hidden = !ollamaNeeded;
  $("setup-gmail").hidden = !gmailNeeded;

  if (configNeeded) {
    $("setup-config-text").textContent = s.config.exists
      ? t("setup.config.invalid", { error: s.config.error || "" })
      : t("setup.config.missing");
  }
  if (ollamaNeeded) {
    const running = s.ollama.running;
    $("setup-ollama-text").textContent = running
      ? t("setup.ollama.nomodel", { model: s.ollama.model })
      : t("setup.ollama.down");
    $("setup-ollama-install").hidden = running;
    $("setup-model").hidden = !(running && s.config.valid);
    $("setup-installed").replaceChildren(...s.ollama.installed_models.map((name) => new Option(name, name)));
    $("setup-installed-row").hidden = s.ollama.installed_models.length === 0;
  }
  if (gmailNeeded) {
    $("setup-secret").hidden = s.gmail.secret_imported;
    $("setup-connect").hidden = !s.gmail.secret_imported;
  }
}

// Setup actions / Actions de configuration

async function createConfig() {
  if (appState.config.exists && !confirm(t("setup.config.overwrite"))) return;
  const code = $("setup-language").value;
  try {
    const { config } = await api(`/api/defaults?language=${code}`);
    await api("/api/config", { method: "PUT", json: config });
  } catch (error) {
    handleError(error);
    return;
  }
  const savedLanguage = localStorage.getItem("language");
  if (["en", "fr"].includes(savedLanguage)) code = savedLanguage;
  $("lang").value = code;
  await loadLanguage(code);
  await refreshState();
}

async function pullModel(name) {
  await afterJob(await startJob("/api/models/pull", { model: name }));
}

async function pullFromModels() {
  const name = $("models-name").value.trim();
  if (!name) {
    showBanner(t("models.noname"));
    return;
  }
  await pullModel(name);
}

async function useModel(model) {
  if (!model) return;
  if (appState.proposals > 0 && !confirm(t("models.confirmClear"))) return;
  try {
    const { config } = await api("/api/config");
    if (!config) {
      showBanner(t("setup.config.missing"));
      return;
    }
    config.llm.model = model;
    await api("/api/config", { method: "PUT", json: config });
  } catch (error) {
    handleError(error);
    return;
  }
  showBanner(t("models.changed", { model }), "info");
  await refreshState();
  await loadProposals();
}

function renderModels() {
  const s = appState;
  if (!s) return;
  const installed = s.ollama.installed_models;
  $("models-current").textContent = t("models.current", { model: s.ollama.model });
  $("models-installed").replaceChildren(
    ...installed.map((name) => new Option(name, name, false, name === s.ollama.model)),
  );
  $("models-installed-row").hidden = installed.length === 0;
  $("models-empty").hidden = installed.length > 0;
  $("models-empty").textContent = s.ollama.running ? t("models.empty") : t("setup.ollama.down");
}

async function importSecret() {
  const file = $("secret-file").files[0];
  if (!file) {
    showBanner(t("setup.gmail.nofile"));
    return;
  }
  const form = new FormData();
  form.append("file", file);
  try {
    await api("/api/gmail/secret", { method: "POST", form });
  } catch (error) {
    handleError(error);
    return;
  }
  await refreshState();
}

async function connectGmail() {
  await afterJob(await startJob("/api/gmail/authorize"));
}

// Building table rows / Construction des lignes de tableau

function cell(text) {
  const td = document.createElement("td");
  td.textContent = text;
  return td;
}

function button(text, onClick, classes = "small") {
  const element = document.createElement("button");
  element.textContent = text;
  element.className = classes;
  element.addEventListener("click", onClick);
  return element;
}

function categoryLabel(category) {
  return category.id === "UNSURE" ? t("category.unsure") : category.name;
}

// Review of the proposals / Revue des propositions

function proposalRow(proposal, categories) {
  const row = document.createElement("tr");
  if (proposal.category_id === "UNSURE") row.className = "unsure";

  const archivable = cell(proposal.archivable ? t("review.archivable") : "");
  const select = document.createElement("select");
  for (const category of categories) {
    select.append(new Option(categoryLabel(category), category.id, false, category.id === proposal.category_id));
  }
  select.addEventListener("change", () => correct(proposal.id, select, archivable, row));

  const selectCell = document.createElement("td");
  selectCell.append(select);
  row.append(cell(proposal.sender), cell(proposal.subject), selectCell, archivable);
  return row;
}

async function correct(id, select, archivable, row) {
  select.disabled = true;
  try {
    const data = await api(`/api/proposals/${encodeURIComponent(id)}/correct`, {
      json: { category_id: select.value },
    });
    archivable.textContent = data.proposal.archivable ? t("review.archivable") : "";
    row.className = data.proposal.category_id === "UNSURE" ? "unsure" : "";
  } catch (error) {
    handleError(error);
    await loadProposals();
  } finally {
    select.disabled = false;
  }
}

async function loadProposals() {
  if (!appState || !appState.config.valid) return;
  let data;
  try {
    data = await api("/api/proposals");
  } catch (error) {
    handleError(error);
    return;
  }
  $("proposal-rows").replaceChildren(...data.proposals.map((p) => proposalRow(p, data.categories)));
  $("review").hidden = data.proposals.length === 0;
  $("review-count").textContent = t("review.count", { count: data.proposals.length });
}

async function onSort() {
  const raw = parseInt($("limit").value, 10);
  const limit = Number.isInteger(raw) && raw >= 1 && raw <= 1000 ? raw : null;
  $("result").hidden = true;
  const job = await startJob("/api/sort", {
    limit,
    unread_only: $("unread-only").checked,
    fresh: $("fresh").checked,
  });
  await afterJob(job);
}

async function onApply() {
  const simulate = $("simulate").checked;
  const count = $("proposal-rows").children.length;
  if (!simulate && !confirm(t("apply.confirm", { count }))) return;
  await afterJob(await startJob("/api/apply", { archive: $("archive").checked, simulate }));
}

async function onMarkRead() {
  const simulate = $("mr-simulate").checked;
  if (!simulate && !confirm(t("markread.confirm"))) return;
  $("result").hidden = true;
  await afterJob(await startJob("/api/mark-read", { simulate }));
}

// History / Historique

async function undoRun(id) {
  if (!confirm(t("undo.confirm", { id }))) return;
  await afterJob(await startJob("/api/undo", { run_id: id }));
}

function historyRow(run) {
  const row = document.createElement("tr");
  row.append(
    cell(`#${run.id}`),
    cell(new Date(run.started_at).toLocaleString(lang)),
    cell(t(`mode.${run.mode}`)),
    cell(run.simulate ? t("history.simulation") : t("history.real")),
    cell(t(`runstatus.${run.status}`)),
    cell(run.applied),
    cell(run.undone),
    cell(run.failed),
  );
  const actions = document.createElement("td");
  actions.append(button(t("history.details"), () => showDetails(run.id)));
  if (!run.simulate && run.applied > 0) {
    actions.append(button(t("history.undo"), () => undoRun(run.id), "small needs-idle"));
  }
  row.append(actions);
  return row;
}

async function loadHistory() {
  let data;
  try {
    data = await api("/api/history");
  } catch (error) {
    handleError(error);
    return;
  }
  $("history-empty").hidden = data.runs.length > 0;
  $("history-table").hidden = data.runs.length === 0;
  $("history-rows").replaceChildren(...data.runs.map(historyRow));
  updateButtons();
}

async function showDetails(id) {
  let data;
  try {
    data = await api(`/api/history/${id}`);
  } catch (error) {
    handleError(error);
    return;
  }
  $("details-title").textContent = t("history.detailsTitle", { id });
  const rows = data.actions.map((action) => {
    const row = document.createElement("tr");
    const detail = action.status === "FAILED" ? action.error : action.details || action.category_id;
    row.append(
      cell(t(`actionstatus.${action.status}`)),
      cell(t(`actiontype.${action.action_type}`)),
      cell(detail || ""),
      cell(action.subject || ""),
    );
    return row;
  });
  $("details-rows").replaceChildren(...rows);
  $("details").hidden = false;
}

async function purgeHistory() {
  if (!confirm(t("history.purgeConfirm"))) return;
  try {
    await api("/api/history/purge", { json: {} });
  } catch (error) {
    handleError(error);
    return;
  }
  $("details").hidden = true;
  await loadHistory();
}

// Start-up / Démarrage

let summary = null;

function drawActivity() {
  const chart = $("chart");
  if (!summary) return;
  const count = Number($("period").value);
  const days = Array.from({ length: count }, (_, i) => {
    const date = new Date();
    date.setDate(date.getDate() - count + i + 1);
    const key = [date.getFullYear(), date.getMonth() + 1, date.getDate()]
      .map(n => String(n).padStart(2, "0")).join("-");
    return { date, value: summary.daily[key] || 0 };
  });
  const peak = Math.max(...days.map(day => day.value));
  if (!peak) {
    chart.textContent = t("home.noData");
    return;
  }
  const width = Math.max(280, chart.clientWidth);
  const height = 220;
  const step = Math.ceil(peak / 5);
  const ticks = Math.ceil(peak / step);
  const left = 20 + String(step * ticks).length * 9;
  const x = i => left + i * (width - left - 22) / (count - 1);
  const y = n => height - 38 - n * 164 / (ticks * step);
  function svg(tag, attrs, text) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
    if (text !== undefined) node.textContent = text;
    return node;
  }
  const plot = svg("svg", { viewBox: `0 0 ${width} ${height}`, role: "img" });
  const labels = days.map(d => d.date.toLocaleDateString(lang) + " · " + d.value);
  plot.setAttribute("aria-label", t("home.sorted") + " — " + labels.join(", "));
  for (let i = 0; i <= ticks; i++) {
    const row = y(i * step);
    plot.append(svg("line", { x1: left, x2: width - 18, y1: row, y2: row }),
      svg("text", { x: left - 10, y: row + 4, "text-anchor": "end" }, i * step));
  }
  plot.append(svg("polyline", { points: days.map((d, i) => [x(i), y(d.value)].join(",")).join(" ") }));
  days.forEach(({ date, value }, i) => {
    const dot = svg("circle", { cx: x(i), cy: y(value), r: count === 7 ? 5 : 3 });
    dot.append(svg("title", {}, labels[i]));
    plot.append(dot);
    const stride = count === 7 ? 1 : width < 500 ? 8 : 5;
    if ((count - 1 - i) % stride === 0) {
      const format = count === 7 ? { weekday: width < 400 ? "narrow" : "short" }
        : { day: "numeric", month: "numeric" };
      plot.append(svg("text", { x: x(i), y: height - 8, "text-anchor": "middle" },
        date.toLocaleDateString(lang, format)));
    }
  });
  chart.replaceChildren(plot);
}

async function loadDashboard() {
  try {
    summary = await api("/api/dashboard");
    $("sorted").textContent = summary.sorted.toLocaleString(lang);
    $("archived").textContent = summary.archived.toLocaleString(lang);
    drawActivity();
    $("no-recent").hidden = !!summary.recent.length;
    $("recent").hidden = !summary.recent.length;
    $("recent-rows").replaceChildren(...summary.recent.map(run => {
      const row = document.createElement("tr");
      const status = cell(t(`runstatus.${run.status}`));
      if (run.status === "FINISHED") status.className = "finished";
      row.append(cell(new Date(run.started_at).toLocaleString(lang, {
        dateStyle: "medium", timeStyle: "short",
      })), cell(t(`mode.${run.mode}`)), cell(run.emails.toLocaleString(lang)), status);
      return row;
    }));
  } catch (error) {
    handleError(error);
  }
}

async function loadPreferences() {
  if (!appState?.config.valid) {
    $("category-count").textContent = "—";
    $("category-list").replaceChildren();
    $("preferences").replaceChildren();
    return;
  }
  try {
    const { config } = await api("/api/config");
    $("category-count").textContent = config.categories.length;
    $("category-list").replaceChildren(...config.categories.map(category => {
      const item = document.createElement("div");
      item.className = "step";
      const title = document.createElement("strong");
      title.textContent = category.name;
      const description = document.createElement("p");
      description.textContent = category.description;
      item.append(title, description);
      if (category.archive) item.append(t("review.archiveCol"));
      return item;
    }));
    $("preferences").replaceChildren(...[
      [t("settings.limit"), config.max_mails], [t("settings.prefix"), config.label_prefix],
      [t("tab.models"), config.llm.model],
    ].map(([label, value]) => {
      const line = document.createElement("p");
      line.className = "step";
      line.textContent = label + " · " + value;
      return line;
    }));
  } catch (error) {
    handleError(error);
  }
}

function selectTab(name) {
  activeTab = name;
  document.querySelectorAll(".tab").forEach(tab => {
    const selected = tab.dataset.tab === name;
    tab.classList.toggle("active", selected);
    if (selected) tab.setAttribute("aria-current", "page");
    else tab.removeAttribute("aria-current");
    $("tab-" + tab.dataset.tab).hidden = !selected;
  });
  if (name === "history") loadHistory();
  if (name === "home") loadDashboard();
  window.scrollTo(0, 0);
}

function wire() {
  $("go-sort").addEventListener("click", () => selectTab("sort"));
  $("go-history").addEventListener("click", () => selectTab("history"));
  $("period").addEventListener("change", drawActivity);
  new ResizeObserver(drawActivity).observe($("chart"));
  $("theme").value = localStorage.getItem("theme") || "auto";
  document.documentElement.dataset.theme = $("theme").value;
  $("theme").addEventListener("change", () => {
    document.documentElement.dataset.theme = $("theme").value;
    localStorage.setItem("theme", $("theme").value);
  });
  $("lang").addEventListener("change", async (event) => {
    await loadLanguage(event.target.value);
    localStorage.setItem("language", lang);
    await loadPreferences();
    if (activeTab === "home") await loadDashboard();
    $("setup-language").value = lang;
    renderStatus();
    renderSetup();
    renderModels();
    await loadProposals();
    if (activeTab === "history") await loadHistory();
  });
  document.querySelectorAll(".tab").forEach((tab) => {
    tab.addEventListener("click", () => selectTab(tab.dataset.tab));
  });
  $("sort").addEventListener("click", onSort);
  $("apply").addEventListener("click", onApply);
  $("markread").addEventListener("click", onMarkRead);
  $("undo-last").addEventListener("click", () => undoRun(lastRunId));
  $("purge").addEventListener("click", purgeHistory);
  $("cancel").addEventListener("click", () => api("/api/job/cancel", { json: {} }).catch(handleError));
  $("reconnect").addEventListener("click", connectGmail);
  $("setup-create").addEventListener("click", createConfig);
  $("setup-pull").addEventListener("click", () => pullModel(appState.ollama.model));
  $("setup-use").addEventListener("click", () => useModel($("setup-installed").value));
  $("models-use").addEventListener("click", () => useModel($("models-installed").value));
  $("models-pull").addEventListener("click", pullFromModels);
  for (const name of SUGGESTED_MODELS) {
    const option = document.createElement("option");
    option.value = name;
    $("models-suggestions").append(option);
  }
  $("setup-recheck").addEventListener("click", refreshState);
  $("secret-import").addEventListener("click", importSecret);
  $("setup-connect").addEventListener("click", connectGmail);
  // After installing Ollama in another window, coming back checks again.
  // Après l'installation d'Ollama dans une autre fenêtre, le retour ici revérifie.
  window.addEventListener("focus", () => {
    if (!busy) refreshState();
  });
}

async function init() {
  // The token stays in the cookie: the address bar can be cleaned.
  // Le jeton reste dans le cookie : la barre d'adresse peut être nettoyée.
  if (location.search) history.replaceState(null, "", location.pathname);

  let code = (navigator.language || "en").toLowerCase().startsWith("fr") ? "fr" : "en";
  try {
    const { config } = await api("/api/config");
    if (config) {
      if (config.language === "fr" || config.language === "en") code = config.language;
      $("limit").value = config.max_mails;
      $("simulate").checked = config.simulate;
      $("mr-simulate").checked = config.simulate;
    }
  } catch (error) {
    // An invalid configuration is explained by the setup panel.
    // Une configuration invalide est expliquée par le panneau de configuration.
  }
  const savedLanguage = localStorage.getItem("language");
  if (["en", "fr"].includes(savedLanguage)) code = savedLanguage;
  $("lang").value = code;
  $("setup-language").value = code;
  await loadLanguage(code);
  wire();
  await refreshState();
  await loadProposals();
}

init();