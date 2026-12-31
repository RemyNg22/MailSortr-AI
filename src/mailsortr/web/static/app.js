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
  if (error.code === "project_deleted") {
    $("banner").append(" ", button(t("oauth.replace"), openReplacement, "small needs-idle"));
  }
}

// Buttons and progress / Boutons et progression

function setBusy(value) {
  busy = value;
  renderPage();
  updateButtons();
}

function updateButtons() {
  const ready = Boolean(appState && appState.ready);
  $("mailboxes").disabled = busy || correcting;
  $("all-mailboxes").disabled = busy || correcting;
  document.querySelectorAll(".needs-idle, .needs-ready").forEach((element) => {
    const waitsForIdle = element.classList.contains("needs-idle") && busy;
    const waitsForReady = element.classList.contains("needs-ready") && !ready;
    element.disabled = waitsForIdle || waitsForReady || (element.id === "sort" && !chosen.size)
      || (element.id === "markread" && !accounts.length);
  });
}

function formatDuration(seconds) {
  return seconds < 90 ? `${Math.max(1, Math.round(seconds))} s` : `${Math.round(seconds / 60)} min`;
}

let stoppingJob = null;

async function cancelJob() {
  const id = progressStart.id;
  stoppingJob = id;
  $("cancel").disabled = true;
  $("cancel").textContent = t("progress.stopping");
  try {
    const result = await api("/api/job/cancel", { json: { id } });
    if (!result.cancelled && stoppingJob === id) stoppingJob = null;
  } catch (error) {
    if (stoppingJob === id) stoppingJob = null;
    handleError(error);
  }
}

function updateProgress(job) {
  $("progress").hidden = false;
  if (progressStart.id !== job.id) progressStart = { id: job.id, time: Date.now(), initial: job.done };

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
    if (job.done > progressStart.initial && job.done < job.total) {
      const perItem = (Date.now() - progressStart.time) / 1000 / (job.done - progressStart.initial);
      if (job.kind === "sort") text += " · " + t("perf.speed", { seconds: secondsText(perItem) });
      text += ` · ${t("progress.eta", { time: formatDuration(perItem * (job.total - job.done)) })}`;
    }
  }
  progressByAccount(job);
  $("progress-text").textContent = text;
  const stopping = job.cancel_requested || stoppingJob === job.id;
  $("cancel").disabled = stopping;
  $("cancel").textContent = stopping ? t("progress.stopping")
    : job.kind === "sort" ? t("scan.pause")
    : job.kind === "authorize" ? t("progress.cancel") : t("progress.stop");
  $("progress-hint").textContent = job.kind === "authorize" ? t("login.hint")
    : job.kind === "benchmark" ? t("perf.stopHint")
    : job.kind === "sort" ? t("scan.hint") : t("progress.keepOpen");
}

// Follows the running job until it ends. / Suit la tâche en cours jusqu'à sa fin.
async function watchJob() {
  if (watching) return null;
  watching = true;
  setBusy(true);
  let lastCount = -1;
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
      if (data.job.kind === "sort" && data.job.done !== lastCount) {
        lastCount = data.job.done;
        await loadProposals(false, true);
      }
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
    handleError({ code: job.error_code, message: job.error });
  } else if (job.state === "cancelled") {
    const message = {
      sort: t("scan.stopped"), authorize: job.result?.timeout ? t("login.timeout") : t("login.cancelled"),
      pull: t("pull.stopped"), undo: t("undo.stopped"),
      benchmark: t("perf.stopped"),
    };
    showBanner(message[job.kind] || t("job.cancelled"), "info");
  }

  const result = job.result || {};
  switch (job.kind) {
    case "benchmark":
      if (job.state === "done") lastBenchmark = result;
      renderPerformance();
      if (activeTab === "models") await loadDiagnostic();
      return;
    case "sort":
      await loadProposals();
      if (job.state === "done" && result.count === 0 && !result.failed) {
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
      $("undo-last").hidden = job.state === "done" && !result.failed;
      if (lastRunId == null) $("undo-last").hidden = true;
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
  $("result-text").textContent = result.run_id === null ? t("accounts.applied", result)
    : t(`${prefix}.${result.simulate ? "simulated" : "done"}`, result);
  const changed = !result.simulate && (result.labeled || result.marked_read);
  if (job.state === "cancelled") {
    $("result-text").textContent = !changed ? t("result.unchanged")
      : job.kind === "mark_read" ? t("result.partialRead", result) : t("result.partialApply", result);
  }
  $("result-history").hidden = !changed;
  lastRunId = changed ? result.run_id : null;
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
  renderAccounts();
  await loadPreferences();
  await refreshScan();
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

  $("reconnect").hidden = !s.gmail.connected;
  $("reconnect").textContent = t("tab.accounts");
  if (accounts.length > 1) gmail.textContent = t("accounts.total", { count: accounts.length });
  if (s.gmail.connected && !accounts.length) gmail.textContent = t("accounts.unknown");
  const warning = $("token-warning");
  warning.hidden = !s.gmail.token_warning;
  if (s.gmail.token_warning) warning.textContent = t("status.gmail.warning", { days: s.gmail.token_age_days });
}

let setupStep = 0;
let setupInitialized = false;

function missingStep(s) {
  if (!s.config.valid) return 1;
  if (!s.ollama.running || !s.ollama.model_installed) return 2;
  if (!s.gmail.connected) return 3;
  return 0;
}

function goToStep(step) {
  setupStep = step;
  renderSetup();
  if (step) $("setup-title").focus();
  window.scrollTo(0, 0);
}

function renderSetup() {
  const s = appState;
  if (!s) return;
  const missing = missingStep(s);
  if (!setupInitialized) {
    setupInitialized = true;
    if (!s.job && (!s.config.valid || !s.gmail.connected)) setupStep = missing;
  }
  if (setupStep && !s.config.valid) setupStep = 1;
  const step = setupStep;
  document.body.classList.toggle("guided", !!step);
  $("setup").hidden = !step;
  $("setup-reminder").hidden = !!step || !missing;
  const titles = ["", "setup.config.title", "setup.ollama.title", "setup.gmail.title", "tab.categories"];
  $("setup-missing").textContent = missing ? t("setup.pending", { step: t(titles[missing]) }) : "";
  const categoryHost = step === 4 ? $("wizard-categories") : $("tab-categories");
  if ($("category-controls").parentElement !== categoryHost) categoryHost.append($("category-controls"));
  if (!step) {
    document.querySelector(".topbar").append(document.querySelector(".lang"));
    return;
  }
  $("wizard-language").append(document.querySelector(".lang"));
  $("step-label").textContent = t("setup.step", { n: step });
  $("steps").value = step;
  $("setup-title").textContent = t(titles[step]);
  $("setup-config").hidden = step !== 1;
  $("setup-ollama").hidden = step !== 2;
  $("setup-gmail").hidden = step !== 3;
  $("setup-categories").hidden = step !== 4;
  $("setup-back").hidden = step === 1;
  $("setup-later").hidden = step === 4;
  const aiReady = s.ollama.running && s.ollama.model_installed;
  $("setup-next").hidden = (step === 1 && !s.config.valid) || (step === 2 && !aiReady);
  $("setup-next").textContent = step === 4 ? t("setup.finish")
    : step === 3 && !s.gmail.connected ? t("setup.skip") : t("setup.next");

  if (step === 1) {
    $("setup-config-text").textContent = s.config.valid ? t("setup.exists")
      : s.config.exists ? t("setup.config.invalid", { error: s.config.error }) : t("setup.config.missing");
    $("setup-create").hidden = s.config.valid;
  }
  if (step === 2) {
    const model = s.ollama.model;
    $("setup-ollama-text").textContent = aiReady ? t("setup.ready", { model })
      : s.ollama.running ? t("setup.ollama.nomodel", { model }) : t("setup.ollama.down");
    $("setup-ollama-install").hidden = s.ollama.running;
    $("setup-model").hidden = !s.ollama.running || aiReady;
    $("setup-recheck").hidden = aiReady;
    $("setup-installed").replaceChildren(...s.ollama.installed_models.map(name => new Option(name, name)));
    $("setup-installed-row").hidden = !s.ollama.installed_models.length;
  }
  if (step === 3) {
    $("gmail-instructions").textContent = s.gmail.connected ? t("status.gmail.ok")
      : s.gmail.secret_imported ? t("setup.authorize") : t("setup.gmail.help");
    $("setup-secret").hidden = s.gmail.secret_imported;
    $("setup-connect").hidden = !s.gmail.secret_imported;
    $("setup-replace").hidden = !s.gmail.secret_imported;
    $("setup-connect").textContent = t(s.gmail.connected ? "accounts.add" : "setup.gmail.connect");
  }
}

function wireSetup() {
  $("setup-open").onclick = $("setup-reopen").onclick = () => goToStep(missingStep(appState) || 1);
  $("setup-back").onclick = () => goToStep(setupStep - 1);
  $("setup-later").onclick = () => goToStep(0);
  $("setup-next").onclick = () => {
    if (setupStep === 4) {
      goToStep(0);
      selectTab("home");
    } else {
      goToStep(setupStep + 1);
    }
  };
}

// Setup actions / Actions de configuration

async function createConfig() {
  if (appState.config.exists && !confirm(t("setup.config.overwrite"))) return;
  const code = lang;
  let configDefaults;
  try {
    const { config } = await api(`/api/defaults?language=${code}`);
    configDefaults = (await api("/api/config", { method: "PUT", json: config })).config;
  } catch (error) {
    handleError(error);
    return;
  }
  $("limit").value = configDefaults.max_mails;
  $("mr-simulate").checked = configDefaults.simulate;
  await refreshState();
  if (appState.config.valid) goToStep(2);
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

async function useModel(model, mode) {
  if (!model) return;
  try {
    const { config } = await api("/api/config");
    if (!config) {
      showBanner(t("setup.config.missing"));
      return;
    }
    config.llm.model = model;
    if (mode) config.llm.mode = mode;
    await api("/api/config", { method: "PUT", json: config });
  } catch (error) {
    handleError(error);
    return;
  }
  showBanner(t("models.changed", { model }), "info");
  await refreshState();
  await loadProposals();
}

let diagnostic = null;
let lastBenchmark = null;
let modelSelection = "";

function secondsText(seconds) {
  return seconds.toLocaleString(lang, { maximumFractionDigits: 2 }) + " s";
}

function runtimeText(runtime) {
  if (!runtime || runtime.placement === "unknown") return t("perf.unknown");
  return t("perf.memory", { device: runtime.placement,
    gpu: (runtime.gpu_bytes / 2 ** 30).toLocaleString(lang, { maximumFractionDigits: 2 }),
    total: (runtime.model_bytes / 2 ** 30).toLocaleString(lang, { maximumFractionDigits: 2 }) });
}

function renderPerformance() {
  const model = $("models-installed").value;
  const mode = $("model-mode").value;
  $("mode-help").textContent = model ? t(`perf.${mode}Help`) : "";
  $("benchmark-controls").hidden = !model || model.toLowerCase().includes("cloud");
  const result = lastBenchmark;
  $("benchmark-result").hidden = !result;
  if (result) {
    $("tested-model").textContent = [t("perf.last"), result.model, t(`perf.${result.mode}`),
      runtimeText(result.runtime)].join(" · ");
    $("benchmark-mean").textContent = secondsText(result.mean);
    $("benchmark-categories").textContent = result.correct + "/" + result.total;
    $("benchmark-importance").textContent = result.importance + "/" + result.total;
  }
  if (!diagnostic) return;
  const hw = diagnostic.hardware;
  $("machine").textContent = [hw.cpu || hw.os, hw.ram_bytes && t("perf.ram", {
    ram: Math.round(hw.ram_bytes / 2 ** 30) }), ...(hw.adapters || [])].filter(Boolean).join(" · ");
  $("placement").textContent = appState.ollama.model + " · " + runtimeText(diagnostic.runtime);
  const suggestion = result?.suggestion || diagnostic.suggestion;
  $("recommendation").textContent = t("perf.suggest", { model: suggestion });
  const available = appState.ollama.installed_models.includes(suggestion);
  const action = $("try-suggestion");
  action.hidden = model === suggestion;
  action.textContent = t(available ? "perf.select" : "perf.prepare");
  action.onclick = () => {
    if (available) {
      $("models-installed").value = suggestion;
      renderPerformance();
    } else {
      $("models-name").value = suggestion;
      $("models-name").focus();
    }
  };
}

async function loadDiagnostic() {
  try {
    diagnostic = await api("/api/models/diagnostic");
    renderPerformance();
  } catch (error) { handleError(error); }
}

function renderModels() {
  const s = appState;
  if (!s) return;
  const installed = s.ollama.installed_models;
  const mode = s.ollama.mode || "auto";
  $("models-current").textContent = t("models.current", { model: s.ollama.model }) + " · " + t(`perf.${mode}`);
  const version = JSON.stringify([installed, s.ollama.model, mode]);
  if (modelSelection !== version) {
    modelSelection = version;
    $("models-installed").replaceChildren(
      ...installed.map((name) => new Option(name, name, false, name === s.ollama.model)),
    );
    $("model-mode").value = mode;
  }
  $("models-installed-row").hidden = installed.length === 0;
  $("models-empty").hidden = installed.length > 0;
  $("models-empty").textContent = s.ollama.running ? t("models.empty") : t("setup.ollama.down");
  renderPerformance();
  if (activeTab === "models") loadDiagnostic();
}

function openReplacement() {
  $("replace-form").reset();
  $("replacement-error").textContent = "";
  $("replace-client").showModal();
}

async function replaceClient(event) {
  event.preventDefault();
  const form = new FormData();
  form.append("file", $("replacement-file").files[0]);
  form.append("replace", "true");
  $("replace-submit").disabled = $("replace-cancel").disabled = true;
  try {
    await api("/api/gmail/secret", { method: "POST", form });
  } catch (error) {
    $("replacement-error").textContent = errorText(error);
    return;
  } finally {
    $("replace-submit").disabled = $("replace-cancel").disabled = false;
  }
  $("replace-client").close();
  pendingConnection = null;
  proposals = [];
  chosen.clear();
  await refreshState();
  goToStep(3);
  showBanner(t("oauth.replaced"), "info");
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
    $("secret-file").value = "";
  } catch (error) {
    handleError(error);
    return;
  }
  await refreshState();
}

async function connectGmail() {
  const account = pendingConnection;
  pendingConnection = null;
  await afterJob(await startJob("/api/gmail/authorize", { account }));
  await loadProposals();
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

// Gmail accounts / Comptes Gmail
let accounts = [];
let chosen = new Set();
let pendingConnection = null;
let guideIndex = 0;
let extraAccount = false;
let accountVersion = "";

function openGuide() {
  const guide = $("gmail-guide");
  guide.classList.remove("zoom");
  $("guide-choice").hidden = false;
  $("guide-content").hidden = true;
  if (!guide.open) guide.showModal();
}

function showGuide(index, extra = extraAccount) {
  const guide = $("gmail-guide");
  const steps = guide.querySelectorAll("li");
  const total = extra ? 2 : 7;
  extraAccount = extra;
  guideIndex = index;
  guide.classList.remove("zoom");
  $("guide-choice").hidden = true;
  $("guide-content").hidden = false;
  steps.forEach((step, n) => step.hidden = n !== (extra ? 7 + index : index));
  $("guide-step").textContent = t("accounts.step", { n: index + 1, total });
  $("guide-progress").max = total;
  $("guide-progress").value = index + 1;
  $("guide-prev").textContent = index ? t("review.previous") : t("guide.paths");
  $("guide-next").textContent = index < total - 1 ? t("review.next")
    : !appState.gmail.secret_imported ? t("guide.import")
    : extra ? t("setup.gmail.connect") : t("oauth.replace");
  const imageIndex = extra ? [3, 7][index] : index;
  $("guide-app-info").hidden = extra || index !== 2;
  $("guide-test-users").hidden = extra || index !== 3;
  $("guide-scopes").hidden = extra || index !== 4;
  $("guide-client").hidden = extra || index !== 5;
  $("guide-import").hidden = extra || index !== 6;
  if (!$("guide-import").hidden) {
    $("guide-file-shot").src = `/static/guide/${lang}/07b.png`;
    $("guide-login-shot").src = `/static/guide/${lang}/07c.png`;
  }
  const shot = appState.gmail.guide?.[lang]?.[imageIndex];
  $("guide-image").hidden = !shot;
  if (shot) {
    $("guide-shot").src = shot;
    $("guide-shot").alt = steps[extra ? 7 + index : index].textContent.trim();
  }
  guide.scrollTop = 0;
}

function advanceGuide() {
  if (guideIndex < (extraAccount ? 1 : 6)) {
    showGuide(guideIndex + 1);
    return;
  }
  $("gmail-guide").close();
  if (!appState.gmail.secret_imported) goToStep(3);
  else if (extraAccount) beginConnection();
  else openReplacement();
}

function boxName(a) {
  const address = a.address || t("accounts.unknown");
  return a.name ? a.name + " · " + address : address;
}

function accountCell(address) {
  const a = accounts.find(item => item.address === address);
  const td = cell(a ? boxName(a) : address);
  td.className = "mailbox " + (a?.color || "");
  return td;
}

function selectedBoxes() {
  return accounts.filter(a => chosen.has(a.key));
}

function keys() {
  return selectedBoxes().map(a => a.key);
}

function filteredProposals() {
  const key = $("review-filter").value;
  const level = $("priority-filter").value;
  return proposals.filter(p => (!key || p.account === key) && (!level || p.importance === level));
}

function options(id, items, all, value) {
  const select = $(id);
  const previous = select.value;
  select.replaceChildren(...items.map(a => new Option(boxName(a), a[value])));
  if (all) select.prepend(new Option(t("accounts.all"), ""));
  select.value = items.some(a => a[value] === previous) ? previous : select.options[0]?.value || "";
}

async function changeSelection() {
  chosen = new Set([...$("mailbox-options").querySelectorAll(":checked")].map(el => el.value));
  page = 0;
  proposals = [];
  renderPage();
  syncSelection();
  await Promise.all([refreshScan(), loadProposals()]);
}

function syncSelection() {
  const all = $("all-mailboxes");
  all.checked = accounts.length > 0 && chosen.size === accounts.length;
  all.indeterminate = chosen.size > 0 && !all.checked;
  options("review-filter", selectedBoxes(), true, "key");
  $("sort").disabled = !chosen.size || busy || !appState.ready;
}

async function beginConnection(key = null) {
  pendingConnection = key;
  if (!appState.gmail.secret_imported) {
    goToStep(3);
    return;
  }
  await connectGmail();
}

function accountForm(a) {
  const form = document.createElement("form");
  form.className = "step";
  const title = document.createElement("strong");
  title.className = "mailbox " + a.color;
  title.textContent = a.address || t("accounts.unknown");
  const row = document.createElement("div");
  row.className = "row";
  const name = document.createElement("input");
  name.maxLength = 40;
  name.placeholder = t("accounts.name");
  name.value = a.name;
  name.setAttribute("aria-label", name.placeholder);
  const color = document.createElement("select");
  color.setAttribute("aria-label", t("accounts.color"));
  const colors = {
    teal: t("accounts.teal"), blue: t("accounts.blue"),
    amber: t("accounts.amber"), purple: t("accounts.purple"),
  };
  for (const [id, label] of Object.entries(colors)) {
    color.append(new Option(label, id, false, a.color === id));
  }
  const save = document.createElement("button");
  save.className = "small needs-idle";
  save.textContent = t("cat.save");
  form.onsubmit = async event => {
    event.preventDefault();
    try {
      await api("/api/gmail/profile", { method: "PUT", json: {
        account: a.key, name: name.value, color: color.value,
      }});
      await refreshState();
      renderPage();
    } catch (error) { handleError(error); }
  };
  const reconnect = button(t("status.reconnect"), () => beginConnection(a.key), "small needs-idle");
  const disconnect = button(t("accounts.disconnect"), async () => {
    if (!confirm(t("accounts.confirm", { account: boxName(a) }))) return;
    try {
      await api("/api/gmail/disconnect", { json: { account: a.key } });
      await refreshState();
      await loadProposals();
    } catch (error) { handleError(error); }
  }, "small danger needs-idle");
  reconnect.type = disconnect.type = "button";
  if (a.address) row.append(name, color, save, reconnect);
  else {
    const hint = document.createElement("span");
    hint.textContent = t("accounts.retry");
    row.append(hint);
  }
  row.append(disconnect);
  form.append(title, row);
  return form;
}

function renderAccounts() {
  const imported = appState.gmail.secret_imported;
  $("client-status").textContent = t(imported ? "oauth.saved" : "oauth.missing");
  $("manage-client").textContent = t(imported ? "oauth.replace" : "guide.import");
  const next = appState.gmail.accounts || [];
  const version = JSON.stringify([lang, next]);
  if (version !== accountVersion) {
    const old = accounts;
    accounts = next.filter(a => a.address);
    chosen = new Set(accounts.filter(a => chosen.has(a.key) || !old.some(b => b.key === a.key)).map(a => a.key));
    accountVersion = version;
    proposals = proposals.filter(p => next.some(a => a.key === p.account && a.address === p.address));
    $("account-list").replaceChildren(...next.map(accountForm));
    $("mailbox-options").replaceChildren(...accounts.map(a => {
      const label = document.createElement("label");
      const input = document.createElement("input");
      input.type = "checkbox";
      input.value = a.key;
      input.checked = chosen.has(a.key);
      input.onchange = changeSelection;
      const text = document.createElement("span");
      text.textContent = boxName(a);
      text.className = "mailbox " + a.color;
      label.append(input, " ", text);
      return label;
    }));
    options("account-filter", accounts.filter(a => a.address), true, "address");
    options("read-account", accounts, false, "key");
    syncSelection();
    renderPage();
  }
  $("mailboxes").hidden = !accounts.length;
  $("filter-row").hidden = !["history", "home"].includes(activeTab);
}

function wireAccounts() {
  $("manage-client").onclick = () => appState.gmail.secret_imported ? openReplacement() : goToStep(3);
  $("setup-replace").onclick = openReplacement;
  $("replace-form").onsubmit = replaceClient;
  $("replace-cancel").onclick = () => $("replace-client").close();
  $("replace-client").oncancel = event => {
    if ($("replace-submit").disabled) event.preventDefault();
  };
  $("replace-client").onclose = () => $("replace-form").reset();
  $("open-guide").onclick = $("setup-guide").onclick = openGuide;
  $("guide-first").onclick = () => showGuide(0, false);
  $("guide-extra").onclick = () => showGuide(0, true);
  $("guide-close").onclick = () => $("gmail-guide").close();
  $("guide-prev").onclick = () => guideIndex ? showGuide(guideIndex - 1) : openGuide();
  $("guide-next").onclick = advanceGuide;
  document.querySelectorAll("#guide-image, .guide-details button").forEach(image => {
    image.onclick = () => $("gmail-guide").classList.toggle("zoom");
  });
  $("add-account").onclick = () => beginConnection();
  $("account-filter").onchange = () => activeTab === "history" ? loadHistory() : loadDashboard();
  $("priority-filter").onchange = $("review-filter").onchange = () => { page = 0; renderPage(); };
  $("all-mailboxes").onchange = event => {
    $("mailbox-options").querySelectorAll("input").forEach(i => i.checked = event.target.checked);
    changeSelection();
  };
}

function accountQuery() {
  const value = $("account-filter").value;
  return value ? "?account=" + encodeURIComponent(value) : "";
}

function progressByAccount(job) {
  const area = $("mailbox-progress");
  area.replaceChildren();
  if (job.kind !== "sort" || !job.message) return;
  const counts = JSON.parse(job.message);
  for (const a of accounts) {
    if (!counts[a.key]) continue;
    const [done, total] = counts[a.key];
    const bar = document.createElement("progress");
    bar.max = total || 1;
    bar.value = done;
    area.append(boxName(a) + " · " + done + "/" + total, bar);
  }
}

// Review of the proposals / Revue des propositions

let proposals = [];
let categories = [];
let page = 0;
let correcting = false;
let savedScan = null;
const pageSize = 50;

function updateSelection() {
  const selected = filteredProposals().filter(p => p.selected);
  $("review-count").textContent = t("review.count", {
    count: filteredProposals().length, selected: selected.length,
    archived: selected.filter(p => p.archive).length,
  });
  $("mailboxes").disabled = busy || correcting;
  $("apply").disabled = busy || correcting || !selected.length;
  if (busy) $("saved-scan").hidden = true;
}

function checkCell(label, checked, disabled, change) {
  const td = cell("");
  const input = document.createElement("input");
  input.type = "checkbox";
  input.checked = checked;
  input.disabled = disabled;
  input.setAttribute("aria-label", label);
  input.addEventListener("change", () => {
    change(input.checked);
    updateSelection();
  });
  td.append(input);
  return td;
}

function proposalRow(p) {
  const row = document.createElement("tr");
  if (p.category_id === "UNSURE") row.className = "unsure";
  const select = document.createElement("select");
  select.disabled = busy || correcting;
  select.setAttribute("aria-label", t("review.category") + " · " + p.subject);
  for (const category of categories) {
    select.append(new Option(categoryLabel(category), category.id, false, category.id === p.category_id));
  }
  select.addEventListener("change", async () => {
    correcting = true;
    const id = select.value;
    renderPage();
    try {
      const data = await api(`/api/proposals/${encodeURIComponent(p.id)}/correct`, {
        json: { category_id: id, account: p.account },
      });
      Object.assign(p, data.proposal, { archive: data.proposal.archivable });
    } catch (error) {
      handleError(error);
    } finally {
      correcting = false;
      renderPage();
    }
  });
  const choice = cell("");
  choice.append(select);
  const priority = cell(t(`priority.${p.importance}`));
  priority.className = "priority-" + p.importance;
  row.append(
    checkCell(t("review.select") + " · " + p.subject, p.selected, false, value => p.selected = value),
    accountCell(p.address), cell(p.sender), cell(p.subject), choice, priority,
    checkCell(t("review.archiveCol") + " · " + p.subject, p.archive, !p.can_archive, value => {
      p.archive = value;
      if (value) p.selected = true;
      renderPage();
    }),
  );
  return row;
}

function renderPage() {
  const filtered = filteredProposals();
  const pages = Math.ceil(filtered.length / pageSize);
  page = Math.max(0, Math.min(page, pages - 1));
  $("previous").parentElement.hidden = pages <= 1;
  $("previous").disabled = page === 0;
  $("next").disabled = page + 1 >= pages;
  $("page").textContent = `${page + 1} / ${pages}`;
  const visible = filtered.slice(page * pageSize, (page + 1) * pageSize);
  $("proposal-rows").replaceChildren(...visible.map(proposalRow));
  $("review").hidden = !proposals.length;
  updateSelection();
}

let reviewRequest = 0;
async function loadProposals(reset = false, append = false) {
  if (!appState?.config.valid) return;
  const request = ++reviewRequest;
  try {
    const groups = await Promise.all(selectedBoxes().map(async a => {
      const offset = append ? proposals.filter(p => p.account === a.key).length : 0;
      const data = await api("/api/proposals?account=" + a.key + "&offset=" + offset);
      return { a, data };
    }));
    if (request !== reviewRequest) return;
    const previous = new Map(reset || append ? [] : proposals.map(p => [p.account + ":" + p.id, p]));
    const items = [];
    for (const {a, data} of groups) {
      categories = data.categories;
      for (const p of data.proposals) {
        const old = previous.get(a.key + ":" + p.id);
        p.account = a.key;
        p.address = a.address;
        p.selected = old?.selected ?? true;
        p.archive = p.can_archive && (old?.category_id === p.category_id && old.importance === p.importance &&
          old.archivable === p.archivable ? old.archive : p.archivable);
        items.push(p);
      }
    }
    proposals = append ? proposals.concat(items) : items;
    renderPage();
  } catch (error) { handleError(error); }
}

let scanRequest = 0;
async function refreshScan() {
  const request = ++scanRequest;
  savedScan = null;
  $("saved-scan").hidden = true;
  if (!chosen.size) return;
  try {
    const query = new URLSearchParams();
    keys().forEach(key => query.append("account", key));
    const { scans } = await api("/api/scan?" + query);
    if (request !== scanRequest || !Object.keys(scans).length) return;
    savedScan = scans;
    $("saved-scan").hidden = busy || appState?.job?.state === "running";
    const list = Object.values(scans);
    $("resume").hidden = !list.some(s => !s.listed || s.done < s.total);
    $("restore").hidden = !list.some(s => s.ready);
    $("scan-info").replaceChildren(...selectedBoxes().filter(a => scans[a.key]).map(a => {
      const item = scans[a.key];
      const key = !item.listed ? "scan.inventory" : item.done < item.total ? "scan.paused" : "scan.finished";
      const line = document.createElement("div");
      line.textContent = boxName(a) + " · " + t(key, item);
      return line;
    }));
  } catch (error) { handleError(error); }
}

async function onSort(resume = false) {
  const scope = $("scope").value;
  if (!resume && scope === "limited" && !$("limit").reportValidity()) return;
  if (!resume && (savedScan || proposals.length) &&
      !confirm(t("scan.replace") + "\n" + selectedBoxes().map(boxName).join("\n"))) return;
  $("result").hidden = true;
  $("saved-scan").hidden = true;
  if (!resume) {
    proposals = [];
    page = 0;
    renderPage();
  }
  const accounts = resume ? Object.keys(savedScan || {}) : keys();
  if (!accounts.length) return;
  const job = await startJob("/api/sort", resume ? { resume, accounts } : {
    accounts,
    scope, limit: scope === "limited" ? Number($("limit").value) : null,
    unread_only: $("unread-only").checked, fresh: $("fresh").checked,
  });
  await afterJob(job);
  if (!job) { await refreshScan(); await loadProposals(); }
}

async function onApply() {
  const batches = {};
  const selected = filteredProposals().filter(p => p.selected);
  for (const p of selected) {
    const batch = batches[p.account] ??= { ids: [], archive_ids: [], address: p.address };
    batch.ids.push(p.id);
    if (p.archive) batch.archive_ids.push(p.id);
  }
  const lines = selectedBoxes().filter(a => batches[a.key]).map(a => {
    const group = batches[a.key];
    return boxName(a) + " · " + t("accounts.counts", {
      count: group.ids.length, archived: group.archive_ids.length,
    });
  });
  const summary = t("apply.confirm", {
    count: selected.length, archived: selected.filter(p => p.archive).length,
  });
  if (!selected.length || !confirm(summary + "\n\n" + lines.join("\n"))) return;
  await afterJob(await startJob("/api/apply", { batches, simulate: false }));
}

function wireReview() {
  $("scope").onchange = () => $("limit-label").hidden = $("scope").value !== "limited";
  $("sort").onclick = () => onSort();
  $("resume").onclick = () => { selectTab("sort"); onSort(true); };
  $("restore").onclick = async () => {
    try {
      await api("/api/scan/restore", { json: { accounts: Object.keys(savedScan) } });
      await refreshScan();
      selectTab("sort");
      await loadProposals();
      $("review").scrollIntoView();
    } catch (error) { handleError(error); }
  };
  $("discard").onclick = async () => {
    if (!savedScan || !confirm(t("scan.confirmDiscard") + "\n" +
        selectedBoxes().filter(a => savedScan[a.key]).map(boxName).join("\n"))) return;
    try {
      await api("/api/scan/discard", { json: { accounts: Object.keys(savedScan) } });
      await loadProposals(true);
      await refreshScan();
    } catch (error) { handleError(error); }
  };
  $("previous").onclick = () => { page--; renderPage(); };
  $("next").onclick = () => { page++; renderPage(); };
  for (const id of ["select-all", "select-none", "archive-selected", "archive-none"]) {
    $(id).onclick = () => {
      for (const p of filteredProposals()) {
        if (id.startsWith("select")) p.selected = id === "select-all";
        else if (p.selected && p.can_archive) p.archive = id === "archive-selected";
      }
      renderPage();
    };
  }
}

async function onMarkRead() {
  const simulate = $("mr-simulate").checked;
  const account = $("read-account").value;
  if (!account || (!simulate && !confirm($("read-account").selectedOptions[0].text + "\n" + t("markread.confirm")))) return;
  $("result").hidden = true;
  await afterJob(await startJob("/api/mark-read", { simulate, account }));
}

// History / Historique

async function undoRun(id) {
  if (!confirm(t("undo.confirm", { id }))) return;
  await afterJob(await startJob("/api/undo", { run_id: id }));
}

function historyRow(run) {
  const row = document.createElement("tr");
  row.append(
    cell(`#${run.id}`), accountCell(run.account),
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
    const connected = accounts.some(a => a.address === run.account);
    actions.append(connected
      ? button(t("history.undo"), () => undoRun(run.id), "small needs-idle")
      : button(t("status.reconnect"), () => selectTab("accounts"), "small needs-idle"));
  }
  row.append(actions);
  return row;
}

async function loadHistory() {
  let data;
  try {
    data = await api("/api/history" + accountQuery());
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
  await loadProposals(true);
  await refreshScan();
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
    const dot = svg("circle", { cx: x(i), cy: y(value), r: count === 7 ? 5 : count === 30 ? 3 : 1.5 });
    dot.append(svg("title", {}, labels[i]));
    plot.append(dot);
    const stride = count === 7 ? 1 : Math.ceil(count * 54 / (width - left - 22));
    if ((count - 1 - i) % stride === 0) {
      const format = count === 7 ? { weekday: width < 400 ? "narrow" : "short" }
        : { day: "numeric", month: "numeric" };
      plot.append(svg("text", { x: x(i), y: height - 8, "text-anchor": "middle" },
        date.toLocaleDateString(lang, format)));
    }
  });
  chart.replaceChildren(plot);
}

let dashboardNames = new Map();
let dashboardRequest = 0;
let openingDashboard = false;

function dashboardBoxes() {
  const address = $("account-filter").value;
  return accounts.filter(a => !address || a.address === address);
}

async function openSort(boxes, action = "", level = "") {
  if (busy || correcting || openingDashboard) return;
  if (!boxes.length) return selectTab("accounts");
  openingDashboard = true;
  try {
    const ids = boxes.map(a => a.key);
    if (action === "review") {
      await api("/api/scan/restore", { json: { accounts: ids } });
    }
    chosen = new Set(ids);
    for (const input of $("mailbox-options").querySelectorAll("input")) {
      input.checked = chosen.has(input.value);
    }
    syncSelection();
    $("review-filter").value = "";
    $("priority-filter").value = level;
    page = 0;
    await Promise.all([refreshScan(), loadProposals()]);
    selectTab("sort");
    if (action === "review") $("review").scrollIntoView();
    if (action === "resume" && savedScan?.[ids[0]]) await onSort(true);
  } catch (error) {
    handleError(error);
  } finally {
    openingDashboard = false;
  }
}

function dashboardButton(label, callback) {
  const node = button(label, callback, "link needs-idle");
  node.disabled = busy || correcting;
  return node;
}

function meter(value, max, label) {
  const bar = document.createElement("progress");
  bar.max = max;
  bar.value = value;
  bar.setAttribute("aria-label", label);
  return bar;
}

function dashboardRow(label, color = "") {
  const row = document.createElement("div");
  const name = document.createElement("strong");
  name.textContent = label;
  if (color) name.className = "mailbox " + color;
  row.append(name);
  return row;
}

function renderOverview() {
  const boxes = dashboardBoxes();
  const scans = summary.scans;
  const count = key => boxes.reduce((sum, a) => sum + (scans[a.address]?.[key] || 0), 0);
  const review = (key, label) => dashboardButton(label, () =>
    openSort(boxes.filter(a => scans[a.address]?.[key]), "review", key === "ready" ? "" : key.toUpperCase()));
  const pending = count("ready");
  $("pending-count").textContent = pending.toLocaleString(lang);
  $("pending-link").replaceChildren(pending ? review("ready", t("home.pending")) : t("home.pending"));
  $("priority-links").replaceChildren();
  for (const key of ["critical", "important"]) {
    if (count(key)) $("priority-links").append(review(key,
      (key === "critical" ? t("priority.CRITICAL") : t("priority.IMPORTANT")) + " · " + count(key).toLocaleString(lang)));
  }
  $("priorities").hidden = !$("priority-links").childElementCount;
  $("go-sort").textContent = t(boxes.length ? "tab.sort" : "tab.accounts");
  $("welcome").hidden = boxes.length && (summary.recent.length || boxes.some(a => scans[a.address]));
  $("welcome").textContent = t(boxes.length ? "home.start" : "home.connect");
  $("overview-boxes").hidden = !boxes.length;
  $("box-stats").replaceChildren(...boxes.map(a => {
    const row = dashboardRow(boxName(a), a.color || "teal");
    const stats = summary.accounts[a.address];
    const scan = scans[a.address];
    const info = document.createElement("span");
    info.textContent = ["sorted", "archived"].map(k =>
      (k === "sorted" ? t("home.sorted") : t("home.archived")) + " " + (stats?.[k] || 0).toLocaleString(lang)).join(" · ");
    row.append(info);
    const status = document.createElement("small");
    const paused = scan && (!scan.listed || scan.done < scan.total);
    status.textContent = !scan ? t("home.connected") :
      t(!scan.listed ? "scan.inventory" : paused ? "scan.paused" : "scan.finished", scan);
    if (scan?.total && paused) status.append(meter(scan.done, scan.total, boxName(a)));
    row.append(status);
    if (paused) row.append(dashboardButton(t("scan.resume"), () => openSort([a], "resume")));
    if (scan?.ready) row.append(dashboardButton(t("scan.review") + " (" + scan.ready + ")",
      () => openSort([a], "review")));
    return row;
  }));
  const counts = Object.entries(summary.categories).sort((a, b) => b[1] - a[1]);
  $("distribution").hidden = !counts.length;
  $("category-stats").replaceChildren(...counts.map(([id, n]) => {
    const label = id === "UNSURE" ? t("category.unsure") : dashboardNames.get(id) || id;
    const row = dashboardRow(label);
    row.append(meter(n, summary.sorted, label), n.toLocaleString(lang));
    return row;
  }));
}

async function loadDashboard() {
  const request = ++dashboardRequest;
  try {
    const data = await api("/api/dashboard" + accountQuery());
    if (request !== dashboardRequest) return;
    summary = data;
    renderOverview();
    $("sorted").textContent = summary.sorted.toLocaleString(lang);
    $("archived").textContent = summary.archived.toLocaleString(lang);
    drawActivity();
    $("no-recent").hidden = !!summary.recent.length;
    $("recent").hidden = !summary.recent.length;
    $("recent-rows").replaceChildren(...summary.recent.map(run => {
      const row = document.createElement("tr");
      const status = cell(t(`runstatus.${run.status}`));
      if (run.status === "FINISHED") status.className = "finished";
      row.append(accountCell(run.account), cell(new Date(run.started_at).toLocaleString(lang, {
        dateStyle: "medium", timeStyle: "short",
      })), cell(t(`mode.${run.mode}`)), cell(run.emails.toLocaleString(lang)), status);
      return row;
    }));
  } catch (error) {
    handleError(error);
  }
}

let editingId = null;

function editCategory(category = null) {
  editingId = category?.id || null;
  $("editor-title").textContent = t(category ? "cat.edit" : "cat.add");
  $("category-name").value = category?.name || "";
  $("category-description").value = category?.description || "";
  $("category-include").value = category?.include || "";
  $("category-exclude").value = category?.exclude || "";
  $("category-archive").checked = category?.archive || false;
  $("category-error").textContent = "";
  $("category-editor").showModal();
}

async function changeCategory(removeId = null) {
  if (removeId && !confirm(t("cat.confirm"))) return;
  try {
    const { config } = await api("/api/config");
    if (!config) throw new Error(t("setup.config.missing"));
    const list = config.categories;
    if (removeId) {
      if (list.length <= 2) throw new Error(t("cat.help"));
      config.categories = list.filter(c => c.id !== removeId);
    } else {
      const name = $("category-name").value.trim();
      const description = $("category-description").value.trim();
      if (!name || name.includes("/") || description.length < 5 ||
          ["unsure", t("category.unsure").toLowerCase()].includes(name.toLowerCase()) ||
          list.some(c => c.id !== editingId && c.name.toLowerCase() === name.toLowerCase())) {
        throw new Error(t("cat.invalid"));
      }
      const category = { name, description, archive: $("category-archive").checked,
        include: $("category-include").value.trim(), exclude: $("category-exclude").value.trim() };
      if (editingId) {
        const current = list.find(c => c.id === editingId);
        if (!current) throw new Error(t("cat.invalid"));
        Object.assign(current, category);
      } else {
        if (list.length >= 30) throw new Error(t("cat.help"));
        const id = "CAT_" + crypto.randomUUID().slice(0, 8).toUpperCase();
        list.push({ id, ...category });
      }
    }
    await api("/api/config", { method: "PUT", json: config });
    $("category-editor").close();
    await loadPreferences();
    await loadProposals();
  } catch (error) {
    const text = error.code ? errorText(error) : error.message;
    if (removeId) showBanner(text);
    else $("category-error").textContent = text;
  }
}

function wireCategories() {
  $("add-category").onclick = $("review-add").onclick = () => editCategory();
  $("close-category").onclick = () => $("category-editor").close();
  $("category-form").onsubmit = async event => {
    event.preventDefault();
    const submit = event.submitter;
    if (submit) submit.disabled = true;
    try { await changeCategory(); }
    finally { if (submit) submit.disabled = false; }
  };
}

function missingCategories(config, defaults) {
  return defaults.categories.filter(item => !config.categories.some(c =>
    c.id === item.id || c.name.toLowerCase() === item.name.toLowerCase()
  )).slice(0, 30 - config.categories.length);
}

async function suggestCategories() {
  try {
    const { config } = await api("/api/config");
    const defaults = await api("/api/defaults?language=" + config.language);
    const additions = missingCategories(config, defaults.config);
    if (!additions.length || !confirm(t("cat.confirmDefaults") + "\n\n" +
        additions.map(c => c.name).join(", "))) return;
    config.categories.push(...additions);
    await api("/api/config", { method: "PUT", json: config });
    await loadPreferences();
    showBanner(t("cat.updated"), "info");
  } catch (error) { handleError(error); }
}

async function loadPreferences() {
  $("suggest-categories").hidden = true;
  if (!appState?.config.valid) {
    $("add-category").hidden = true;
    dashboardNames.clear();
    $("category-list").replaceChildren();
    $("preferences").replaceChildren();
    return;
  }
  try {
    const { config } = await api("/api/config");
    dashboardNames = new Map(config.categories.map(c => [c.id, categoryLabel(c)]));
    $("add-category").hidden = $("review-add").hidden = config.categories.length >= 30;
    const defaults = await api("/api/defaults?language=" + config.language);
    $("suggest-categories").hidden = !missingCategories(config, defaults.config).length;
    $("suggest-categories").onclick = suggestCategories;
    $("category-list").replaceChildren(...config.categories.map(category => {
      const item = document.createElement("div");
      item.className = "step";
      const title = document.createElement("strong");
      title.textContent = category.name;
      const description = document.createElement("p");
      description.textContent = category.description;
      const controls = document.createElement("div");
      controls.className = "row";
      controls.append(title, button(t("cat.edit"), () => editCategory(category), "small needs-idle"));
      if (config.categories.length > 2) {
        controls.append(button(t("cat.delete"), () => changeCategory(category.id), "small danger needs-idle"));
      }
      item.append(controls, description);
      if (category.archive) item.append(t("cat.archive"));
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
  if (name === "models") loadDiagnostic();
  $("filter-row").hidden = !["history", "home"].includes(name);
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
  $("go-sort").addEventListener("click", () => openSort(dashboardBoxes()));
  $("result-history").onclick = () => {
    $("account-filter").value = "";
    selectTab("history");
  };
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
    renderAccounts();
    await loadPreferences();
    await refreshScan();
    if (activeTab === "home") await loadDashboard();
    renderStatus();
    renderSetup();
    renderModels();
    await loadProposals();
    if (activeTab === "history") await loadHistory();
  });
  document.querySelectorAll(".tab").forEach((tab) => {
    tab.addEventListener("click", () => selectTab(tab.dataset.tab));
  });
  wireAccounts();
  wireReview();
  wireCategories();
  wireSetup();
  $("apply").addEventListener("click", onApply);
  $("markread").addEventListener("click", onMarkRead);
  $("undo-last").addEventListener("click", () => undoRun(lastRunId));
  $("purge").addEventListener("click", purgeHistory);
  $("cancel").addEventListener("click", cancelJob);
  $("reconnect").addEventListener("click", () => selectTab("accounts"));
  $("setup-create").addEventListener("click", async () => {
    $("setup-create").disabled = true;
    try { await createConfig(); }
    finally { $("setup-create").disabled = false; }
  });
  $("setup-pull").addEventListener("click", () => pullModel(appState.ollama.model));
  $("setup-use").addEventListener("click", () => useModel($("setup-installed").value));
  $("models-installed").classList.add("needs-idle");
  $("models-installed").onchange = $("model-mode").onchange = renderPerformance;
  $("models-use").addEventListener("click", () => useModel($("models-installed").value, $("model-mode").value));
  $("benchmark").onclick = async () => {
    lastBenchmark = null;
    renderPerformance();
    await afterJob(await startJob("/api/models/benchmark", {
      model: $("models-installed").value, mode: $("model-mode").value, language: lang,
    }));
  };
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
      $("mr-simulate").checked = config.simulate;
    }
  } catch (error) {
    // An invalid configuration is explained by the setup panel.
    // Une configuration invalide est expliquée par le panneau de configuration.
  }
  const savedLanguage = localStorage.getItem("language");
  if (["en", "fr"].includes(savedLanguage)) code = savedLanguage;
  $("lang").value = code;
  await loadLanguage(code);
  wire();
  await refreshState();
  await loadProposals();
}

init();
