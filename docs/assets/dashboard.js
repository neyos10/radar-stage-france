(() => {
  "use strict";

  const configNode = document.getElementById("radarConfig");
  const CONFIG = configNode ? JSON.parse(configNode.textContent) : {};

  // Clés historiques conservées : les statuts déjà enregistrés restent valables.
  // ?storageNamespace=test isole les tests (aucune donnée réelle touchée).
  const NAMESPACE = new URLSearchParams(window.location.search).get("storageNamespace") || "";
  const storageKey = name => (NAMESPACE ? `${NAMESPACE}:${name}` : name);
  const APPLIED_STORAGE_KEY = storageKey("stage-radar-applied-v1");
  // Empreintes « entreprise + intitulé » → villes : le statut suit le même
  // stage publié sur plusieurs sites ou republié avec un nouveau lien.
  const APPLIED_FP_STORAGE_KEY = storageKey("stage-radar-applied-fp-v1");
  const CONTACTED_STORAGE_KEY = storageKey("stage-radar-contacted-v1");
  const FILTERS_SESSION_KEY = storageKey("stage-radar-filters-v1");

  const STATUS_LABELS = {todo: "Pas encore postulé", applied: "Déjà postulé", all: "Toutes"};
  const CONTACT_LABELS = {"*": "Tous", todo: "Non contacté", done: "Contacté"};
  const OPENING_LABELS = {active: "ouvertes ou non vérifiées", verified: "ouvertes vérifiées", closed: "fermées (archives)"};
  const AGE_LABELS = {"12": "12 h", "24": "24 h", "72": "3 jours", "168": "7 jours", "720": "30 jours"};
  const SORT_LABELS = {desc: "plus récentes d’abord", asc: "plus anciennes d’abord", score: "meilleure note d’abord"};
  const VIEW_LABELS = {all: "toutes les opportunités compatibles", best: "meilleures correspondances"};
  const HOUR_MS = 60 * 60 * 1000;
  const DAY_MS = 24 * HOUR_MS;
  // Fenêtres strictes : une date sans heure ne permet pas de confirmer
  // l'appartenance à 12 h / 24 h.
  const STRICT_WINDOW_HOURS = 24;

  const DEFAULT_STATE = Object.freeze({
    source: "*", domain: "*", region: CONFIG.defaultRegion || "*",
    view: "all", status: "todo", contact: "*", opening: "active", age: "*", includeUnknown: false,
    sort: "desc", highlight: false, search: ""
  });
  let state = {...DEFAULT_STATE};

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

  const elements = {
    refreshButton: $("#refreshBtn"),
    searchInput: $("#searchInput"),
    visibleCount: $("#visibleCount"),
    activeFilters: $("#activeFilters"),
    resetButton: $("#resetBtn"),
    highlightFilter: $("#highlightFilter"),
    unknownToggle: $("#unknownDateToggle"),
    emptyState: $("#emptyState"),
    toast: $("#toast"),
    toastMessage: $("#toastMessage"),
    toastUndo: $("#toastUndo"),
    toastClose: $("#toastClose")
  };

  // ---------------------------------------------------------------- stockage

  function readSet(key) {
    try {
      const value = JSON.parse(localStorage.getItem(key) || "[]");
      return new Set(Array.isArray(value) ? value.map(String) : []);
    } catch (_error) {
      return new Set();
    }
  }

  function writeSet(key, set) {
    try {
      localStorage.setItem(key, JSON.stringify([...set]));
      return true;
    } catch (_error) {
      return false;
    }
  }

  function readMap(key) {
    try {
      const value = JSON.parse(localStorage.getItem(key) || "{}");
      return value && typeof value === "object" && !Array.isArray(value) ? value : {};
    } catch (_error) {
      return {};
    }
  }

  function writeMap(key, map) {
    try {
      localStorage.setItem(key, JSON.stringify(map));
      return true;
    } catch (_error) {
      return false;
    }
  }

  function storageWorks() {
    try {
      const probe = storageKey("stage-radar-probe");
      localStorage.setItem(probe, "1");
      localStorage.removeItem(probe);
      return true;
    } catch (_error) {
      return false;
    }
  }

  let applied = readSet(APPLIED_STORAGE_KEY);
  let appliedFp = readMap(APPLIED_FP_STORAGE_KEY);
  let contacted = readSet(CONTACTED_STORAGE_KEY);

  // Même stage : même empreinte, et même ville quand les deux la précisent.
  function fpMatches(job) {
    const cities = appliedFp[job.dataset.fp || ""];
    if (!Array.isArray(cities)) return false;
    const city = job.dataset.city || "";
    return city === "" || cities.includes("") || cities.includes(city);
  }

  function isApplied(job) {
    return applied.has(job.dataset.id) || fpMatches(job);
  }

  function rememberFingerprint(job) {
    const fp = job.dataset.fp;
    if (!fp) return;
    const city = job.dataset.city || "";
    const cities = Array.isArray(appliedFp[fp]) ? appliedFp[fp] : [];
    if (!cities.includes(city)) appliedFp[fp] = [...cities, city];
  }

  // Statuts enregistrés avant les empreintes : propagés aux doublons connus.
  function migrateLegacyStatuses() {
    let changed = false;
    $$("#jobs .job").forEach(job => {
      if (applied.has(job.dataset.id) && job.dataset.fp && !fpMatches(job)) {
        rememberFingerprint(job);
        changed = true;
      }
    });
    if (changed) writeMap(APPLIED_FP_STORAGE_KEY, appliedFp);
  }

  function saveFilters() {
    try {
      sessionStorage.setItem(FILTERS_SESSION_KEY, JSON.stringify(state));
    } catch (_error) { /* navigation privée : filtres non mémorisés */ }
  }

  function restoreFilters() {
    try {
      const saved = JSON.parse(sessionStorage.getItem(FILTERS_SESSION_KEY) || "null");
      if (saved && typeof saved === "object") {
        state = {...DEFAULT_STATE};
        for (const key of Object.keys(DEFAULT_STATE)) {
          if (key in saved && typeof saved[key] === typeof DEFAULT_STATE[key]) state[key] = saved[key];
        }
      }
    } catch (_error) { state = {...DEFAULT_STATE}; }
  }

  // Un autre onglet modifie le suivi : on suit sans recharger.
  window.addEventListener("storage", event => {
    if (event.key === APPLIED_STORAGE_KEY) applied = readSet(APPLIED_STORAGE_KEY);
    if (event.key === APPLIED_FP_STORAGE_KEY) appliedFp = readMap(APPLIED_FP_STORAGE_KEY);
    if (event.key === CONTACTED_STORAGE_KEY) contacted = readSet(CONTACTED_STORAGE_KEY);
    if ([APPLIED_STORAGE_KEY, APPLIED_FP_STORAGE_KEY, CONTACTED_STORAGE_KEY].includes(event.key)) refreshOffers();
  });

  // ---------------------------------------------------------------- dates

  function normalizeText(value) {
    return String(value || "")
      .normalize("NFD")
      .replace(/[̀-ͯ]/g, "")
      .toLowerCase()
      .trim();
  }

  function timestamp(value) {
    const parsed = Date.parse(value || "");
    return Number.isNaN(parsed) ? null : parsed;
  }

  const dayFormat = new Intl.DateTimeFormat("fr-FR", {day: "2-digit", month: "2-digit", year: "numeric", timeZone: "UTC"});
  const dateTimeFormat = new Intl.DateTimeFormat("fr-FR", {day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit"});

  function relativeLabel(ts, now) {
    const delta = now - ts;
    if (delta < 0) return "";
    if (delta < HOUR_MS) return "il y a moins d’une heure";
    if (delta < DAY_MS) return `il y a ${Math.floor(delta / HOUR_MS)} h`;
    const days = Math.floor(delta / DAY_MS);
    return days === 1 ? "hier" : `il y a ${days} jours`;
  }

  // Jour seul : affiché en UTC (date calendaire de la source), jamais décalé
  // par le fuseau ni complété d'une heure. Date et heure : fuseau du navigateur.
  function formatDates(root = document) {
    const now = Date.now();
    $$("time.js-date", root).forEach(node => {
      const ts = timestamp(node.getAttribute("datetime"));
      if (ts === null) return;
      const precision = node.dataset.precision;
      const absolute = precision === "day" ? dayFormat.format(ts) : dateTimeFormat.format(ts);
      const relative = precision === "day" ? "" : relativeLabel(ts, now);
      node.textContent = relative && node.closest(".job") ? `${absolute} · ${relative}` : absolute;
      node.title = precision === "day"
        ? "Date publiée sans heure par la source"
        : `Heure locale (${Intl.DateTimeFormat().resolvedOptions().timeZone || "navigateur"})`;
    });
  }

  function utcDayStart(ts) {
    const date = new Date(ts);
    return Date.UTC(date.getUTCFullYear(), date.getUTCMonth(), date.getUTCDate());
  }

  // Appartenance d'une offre à la fenêtre « publiée depuis N heures ».
  function inPublicationWindow(job, hours, now, includeUnknown) {
    const ts = timestamp(job.dataset.published);
    const precision = job.dataset.precision;
    if (ts === null || !precision) return includeUnknown;
    if (precision === "datetime") return now - ts <= hours * HOUR_MS && ts <= now + HOUR_MS;
    if (hours <= STRICT_WINDOW_HOURS) return false;          // jour seul : non confirmable
    return ts >= utcDayStart(now - hours * HOUR_MS) && ts <= now;
  }

  // ---------------------------------------------------------------- filtres

  function recruiterIds(job) {
    return (job.dataset.recruiters || "").split(",").filter(Boolean);
  }

  function matches(job, now, ignore = "") {
    const isAppliedJob = isApplied(job);
    const domains = (job.dataset.domains || "").split(",").filter(Boolean);
    const regions = (job.dataset.regions || "").split(",").filter(Boolean);
    const people = recruiterIds(job);
    const sourceMatches = state.source === "*" || job.dataset.src === state.source;
    const domainMatches = state.domain === "*" || domains.includes(state.domain);
    const regionMatches = state.region === "*" || regions.includes(state.region);
    const statusMatches = ignore === "status" || state.status === "all" ||
      (state.status === "applied" ? isAppliedJob : !isAppliedJob);
    const contactMatches = ignore === "contact" || state.contact === "*" ||
      (state.contact === "done" ? people.some(id => contacted.has(id))
        : people.some(id => !contacted.has(id)));
    // Ouverture des candidatures (source/ATS) : indépendante du suivi
    // personnel « Déjà postulé ». Les offres fermées ne sortent qu'en archives.
    const appStatus = job.dataset.appStatus || "unknown";
    const openingMatches = ignore === "opening" ||
      (state.opening === "closed" ? appStatus === "closed"
        : state.opening === "verified" ? appStatus === "open" : appStatus !== "closed");
    const ageMatches = ignore === "age" || state.age === "*" ||
      inPublicationWindow(job, Number(state.age), now, state.includeUnknown);
    const highlightMatches = !state.highlight || job.dataset.highlight === "1";
    const viewMatches = ignore === "view" || state.view === "all" || job.dataset.best === "1";
    const searchMatches = !state.search || normalizeText(job.dataset.search).includes(state.search);
    return sourceMatches && domainMatches && regionMatches && statusMatches &&
      contactMatches && openingMatches && ageMatches && highlightMatches && searchMatches && viewMatches;
  }

  function setCount(selector, value) {
    const node = typeof selector === "string" ? $(selector) : selector;
    if (node) node.textContent = `(${value})`;
  }

  function updateCounters(jobs, now) {
    const forStatus = jobs.filter(job => matches(job, now, "status"));
    const appliedCount = forStatus.filter(isApplied).length;
    setCount("#todoCount", forStatus.length - appliedCount);
    setCount("#appliedCount", appliedCount);
    setCount("#allStatusCount", forStatus.length);

    const forContact = jobs.filter(job => matches(job, now, "contact"));
    const withPeople = forContact.filter(job => recruiterIds(job).length);
    setCount("#contactAllCount", forContact.length);
    setCount("#contactTodoCount", withPeople.filter(job => recruiterIds(job).some(id => !contacted.has(id))).length);
    setCount("#contactDoneCount", withPeople.filter(job => recruiterIds(job).some(id => contacted.has(id))).length);

    const forView = jobs.filter(job => matches(job, now, "view"));
    setCount("#viewAllCount", forView.length);
    setCount("#viewBestCount", forView.filter(job => job.dataset.best === "1").length);

    const forOpening = jobs.filter(job => matches(job, now, "opening"));
    setCount("#openingActiveCount", forOpening.filter(job => job.dataset.appStatus !== "closed").length);
    setCount("#openingVerifiedCount", forOpening.filter(job => job.dataset.appStatus === "open").length);
    setCount("#openingClosedCount", forOpening.filter(job => job.dataset.appStatus === "closed").length);

    const forAge = jobs.filter(job => matches(job, now, "age"));
    $$("[data-age-count]").forEach(node => {
      const hours = Number(node.dataset.ageCount);
      setCount(node, forAge.filter(job => inPublicationWindow(job, hours, now, state.includeUnknown)).length);
    });
  }

  function updateCardState(job) {
    const appliedNow = isApplied(job);
    job.classList.toggle("applied", appliedNow);
    const action = $(".apply-btn", job);
    if (action) {
      action.textContent = appliedNow ? "↩ Remettre en « Pas encore postulé »" : "✓ Marquer comme postulé";
      action.classList.toggle("undo", appliedNow);
      action.setAttribute("aria-pressed", appliedNow ? "true" : "false");
    }
    const badge = $("[data-role='apply-state']", job);
    if (badge) {
      badge.textContent = appliedNow ? "Déjà postulé" : "Pas encore postulé";
      badge.classList.toggle("done", appliedNow);
    }
    let contactedHere = 0;
    $$(".recruiter", job).forEach(item => {
      const done = contacted.has(item.dataset.recruiterId);
      if (done) contactedHere++;
      item.classList.toggle("contacted", done);
      const label = $("[data-role='contact-state']", item);
      if (label) label.textContent = done ? "Contacté" : "Non contacté";
      const button = $(".contact-btn", item);
      if (button) {
        button.textContent = done ? "↩ Marquer non contacté" : "Marquer contacté";
        button.setAttribute("aria-pressed", done ? "true" : "false");
      }
    });
    const summary = $("[data-role='contacted-count']", job);
    if (summary) summary.textContent = contactedHere ? ` · ${contactedHere} contacté${contactedHere > 1 ? "s" : ""}` : "";
  }

  function sortValue(job) {
    return timestamp(job.dataset.published);
  }

  // Dates connues d'abord (ordre demandé), puis dates inconnues classées par
  // première détection : l'heure du scan n'est jamais présentée comme une
  // date de publication.
  function sortJobs() {
    const container = $("#jobs");
    if (!container) return;
    const jobs = $$(".job", container);
    const title = job => ($("h3", job) || job).textContent || "";
    jobs.sort((a, b) => {
      if (state.sort === "score") {
        const diff = Number(b.dataset.score || 0) - Number(a.dataset.score || 0);
        if (diff) return diff;
      }
      const ta = sortValue(a);
      const tb = sortValue(b);
      if (ta !== null || tb !== null) {
        if (ta === null) return 1;
        if (tb === null) return -1;
        const diff = state.sort === "asc" ? ta - tb : tb - ta;
        if (diff) return diff;
      } else {
        const fa = timestamp(a.dataset.firstSeen) || 0;
        const fb = timestamp(b.dataset.firstSeen) || 0;
        if (fa !== fb) return fb - fa;
      }
      return title(a).localeCompare(title(b), "fr");
    });
    jobs.forEach(job => container.appendChild(job));
  }

  function labelFor(mapping, value, allLabel) {
    return value === "*" ? allLabel : (mapping[value] || value);
  }

  function updateActiveFilters() {
    const parts = [
      `Vue : ${VIEW_LABELS[state.view] || state.view}`,
      `Candidature : ${STATUS_LABELS[state.status]}`,
      `Recruteurs : ${CONTACT_LABELS[state.contact]}`,
      `Offres : ${OPENING_LABELS[state.opening] || state.opening}`,
      `Publication : ${state.age === "*" ? "toutes" : AGE_LABELS[state.age]}`,
      `Pays : ${labelFor(CONFIG.regionLabels || {}, state.region, "Tous")}`,
      `Source : ${state.source === "*" ? "Toutes" : state.source}`,
      `Domaine : ${labelFor(CONFIG.domainLabels || {}, state.domain, "Tous")}`,
      `Tri : ${SORT_LABELS[state.sort]}`
    ];
    if (state.age !== "*" && state.includeUnknown) parts.push("dates inconnues incluses");
    if (state.highlight) parts.push(`${CONFIG.highlightLabel || "Sélection"} uniquement`);
    if (state.search && elements.searchInput) parts.push(`Recherche : “${elements.searchInput.value.trim()}”`);
    if (elements.activeFilters) elements.activeFilters.textContent = parts.join(" · ");
    const isDefault = Object.keys(DEFAULT_STATE).every(key => state[key] === DEFAULT_STATE[key]);
    if (elements.resetButton) elements.resetButton.disabled = isDefault;
  }

  function syncControls() {
    const pick = (selector, attribute, value) => $$(selector).forEach(button => {
      const on = button.dataset[attribute] === value;
      button.classList.toggle("on", on);
      button.setAttribute("aria-pressed", on ? "true" : "false");
    });
    if (!$(`.source-chip[data-src="${CSS.escape(state.source)}"]`)) state.source = "*";
    if (!$(`.region-chip[data-region="${CSS.escape(state.region)}"]`)) state.region = DEFAULT_STATE.region;
    pick(".source-chip", "src", state.source);
    pick(".domain-chip", "domain", state.domain);
    pick(".region-chip", "region", state.region);
    pick(".status-chip", "status", state.status);
    pick(".contact-chip", "contact", state.contact);
    pick(".opening-chip", "opening", state.opening);
    pick(".view-chip", "view", state.view);
    pick(".age-chip", "age", state.age);
    pick(".sort-chip", "sort", state.sort);
    if (elements.highlightFilter) {
      elements.highlightFilter.classList.toggle("on", state.highlight);
      elements.highlightFilter.setAttribute("aria-pressed", state.highlight ? "true" : "false");
    }
    if (elements.unknownToggle) {
      elements.unknownToggle.disabled = state.age === "*";
      elements.unknownToggle.classList.toggle("on", state.includeUnknown);
      elements.unknownToggle.setAttribute("aria-pressed", state.includeUnknown ? "true" : "false");
    }
    if (elements.searchInput && normalizeText(elements.searchInput.value) !== state.search) {
      elements.searchInput.value = state.search;
    }
  }

  function refreshOffers() {
    const now = Date.now();
    const jobs = $$("#jobs .job");
    let visible = 0;
    jobs.forEach(job => {
      updateCardState(job);
      const show = matches(job, now);
      job.hidden = !show;
      if (show) visible++;
    });
    updateCounters(jobs, now);
    if (elements.visibleCount) {
      elements.visibleCount.textContent = `${visible} offre${visible > 1 ? "s" : ""} affichée${visible > 1 ? "s" : ""}`;
    }
    if (elements.emptyState) {
      if (visible === 0) {
        elements.emptyState.textContent = state.search
          ? "Aucune offre ne correspond à cette recherche et à ces filtres."
          : (state.age !== "*" && !state.includeUnknown
            ? "Aucune offre datée ne correspond à ces filtres. Les offres sans date de publication sont exclues : activez « Inclure les dates inconnues » pour les voir."
            : "Aucune offre ne correspond à ces filtres.");
      }
      elements.emptyState.hidden = visible !== 0;
    }
    updateActiveFilters();
    saveFilters();
  }

  function applyState() {
    syncControls();
    sortJobs();
    refreshOffers();
  }

  function setFilter(key, value) {
    state[key] = value;
    applyState();
  }

  function resetFilters() {
    state = {...DEFAULT_STATE};
    applyState();
  }

  // ---------------------------------------------------------------- suivi

  let toastTimer = null;
  let undoAction = null;

  function hideToast() {
    if (elements.toast) elements.toast.hidden = true;
    undoAction = null;
    clearTimeout(toastTimer);
  }

  function showToast(message, undo) {
    if (!elements.toast) return;
    elements.toastMessage.textContent = message;
    undoAction = undo || null;
    elements.toastUndo.hidden = !undo;
    elements.toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(hideToast, 8000);
  }

  function jobsById(id) {
    return $$(`.job[data-id="${CSS.escape(id)}"]`);
  }

  function warnStorage(ok) {
    if (!ok) {
      showToast("Votre navigateur n’enregistre pas le suivi (navigation privée ou stockage bloqué) : "
        + "il sera perdu à la fermeture. Utilisez « Exporter mon suivi » pour le sauvegarder.");
    }
    return ok;
  }

  // Renvoie le nombre d'autres exemplaires (autres sites, republications)
  // dont le statut change avec celui-ci.
  function setApplied(id, value) {
    const cards = jobsById(id);
    if (value) {
      applied.add(id);
      cards.forEach(rememberFingerprint);
    } else {
      // Retour à « Pas encore postulé » : toutes les copies du même stage
      // (une ville générique, « France », est compatible avec toutes).
      const compatible = (a, b) => a === "" || b === "" || a === b;
      $$("#jobs .job").forEach(job => {
        const sameStage = cards.some(card => card.dataset.fp && card.dataset.fp === job.dataset.fp
          && compatible(card.dataset.city || "", job.dataset.city || ""));
        if (sameStage || job.dataset.id === id) applied.delete(job.dataset.id);
      });
      cards.forEach(job => {
        const cities = appliedFp[job.dataset.fp];
        if (!Array.isArray(cities)) return;
        const city = job.dataset.city || "";
        const rest = city === "" ? [] : cities.filter(c => c !== city && c !== "");
        if (rest.length) appliedFp[job.dataset.fp] = rest; else delete appliedFp[job.dataset.fp];
      });
    }
    warnStorage(writeSet(APPLIED_STORAGE_KEY, applied) && writeMap(APPLIED_FP_STORAGE_KEY, appliedFp));
    refreshOffers();
    const fp = cards[0] && cards[0].dataset.fp;
    return fp ? $$("#jobs .job").filter(job => job.dataset.fp === fp && job.dataset.id !== id && isApplied(job)).length : 0;
  }

  function setContacted(id, value) {
    value ? contacted.add(id) : contacted.delete(id);
    warnStorage(writeSet(CONTACTED_STORAGE_KEY, contacted));
    refreshOffers();
  }

  function offerTitle(id) {
    const job = $(`.job[data-id="${CSS.escape(id)}"]`);
    const link = job && $(".job-title", job);
    return link ? link.textContent.trim() : "l’offre";
  }

  function recruiterName(id) {
    const item = $(`.recruiter[data-recruiter-id="${CSS.escape(id)}"]`);
    const name = item && $(".recruiter-name", item);
    return name ? name.textContent.trim() : "le recruteur";
  }

  // Ouverture d'une annonce : le lien s'ouvre normalement (nouvel onglet,
  // clic molette, Ctrl/Cmd+clic, clavier) et le suivi est mis à jour.
  function onOfferOpened(id) {
    const card = jobsById(id)[0];
    if (card ? isApplied(card) : applied.has(id)) return;
    const copies = setApplied(id, true);
    const extra = copies ? ` (et ${copies} autre${copies > 1 ? "s" : ""} exemplaire${copies > 1 ? "s" : ""} du même stage)` : "";
    showToast(`« ${offerTitle(id)} » marquée comme « Déjà postulé »${extra}.`, () => setApplied(id, false));
  }

  function onProfileOpened(id) {
    if (contacted.has(id)) return;
    setContacted(id, true);
    showToast(`${recruiterName(id)} marqué(e) comme « Contacté ».`, () => setContacted(id, false));
  }

  function handleLinkActivation(event) {
    if (event.type === "auxclick" && event.button !== 1) return;
    if (event.type === "click" && event.button !== 0) return;
    const offerLink = event.target.closest("a.offer-link");
    if (offerLink && offerLink.dataset.offerId) {
      onOfferOpened(offerLink.dataset.offerId);
      return;
    }
    const profileLink = event.target.closest("a.profile-link");
    if (profileLink && profileLink.dataset.recruiterId) {
      onProfileOpened(profileLink.dataset.recruiterId);
    }
  }

  // ---------------------------------------------------------------- événements

  document.addEventListener("click", event => {
    const target = event.target;
    if (target.closest("a")) {
      handleLinkActivation(event);
      return;
    }
    const chip = target.closest("button");
    if (!chip) return;
    if (chip.classList.contains("source-chip")) return setFilter("source", chip.dataset.src);
    if (chip.classList.contains("status-chip")) return setFilter("status", chip.dataset.status);
    if (chip.classList.contains("contact-chip")) return setFilter("contact", chip.dataset.contact);
    if (chip.classList.contains("opening-chip")) return setFilter("opening", chip.dataset.opening);
    if (chip.classList.contains("view-chip")) return setFilter("view", chip.dataset.view);
    if (chip.classList.contains("domain-chip")) return setFilter("domain", chip.dataset.domain);
    if (chip.classList.contains("region-chip")) return setFilter("region", chip.dataset.region);
    if (chip.classList.contains("age-chip")) return setFilter("age", chip.dataset.age);
    if (chip.classList.contains("sort-chip")) return setFilter("sort", chip.dataset.sort);
    if (chip.classList.contains("apply-btn")) {
      const id = chip.dataset.offerId;
      const card = jobsById(id)[0];
      setApplied(id, !(card ? isApplied(card) : applied.has(id)));
      return;
    }
    if (chip.classList.contains("contact-btn")) {
      const id = chip.dataset.recruiterId;
      return setContacted(id, !contacted.has(id));
    }
  });
  document.addEventListener("auxclick", handleLinkActivation);

  if (elements.highlightFilter) {
    elements.highlightFilter.addEventListener("click", () => setFilter("highlight", !state.highlight));
  }
  if (elements.unknownToggle) {
    elements.unknownToggle.addEventListener("click", () => setFilter("includeUnknown", !state.includeUnknown));
  }
  if (elements.searchInput) {
    elements.searchInput.addEventListener("input", event => setFilter("search", normalizeText(event.target.value)));
  }
  if (elements.resetButton) elements.resetButton.addEventListener("click", resetFilters);

  const exportButton = $("#exportTracking");
  const importInput = $("#importTracking");
  if (exportButton) {
    exportButton.addEventListener("click", () => {
      const payload = {format: "radar-stage-suivi", version: 1, exportedAt: new Date().toISOString(),
        applied: [...applied], appliedFingerprints: appliedFp, contacted: [...contacted]};
      const blob = new Blob([JSON.stringify(payload, null, 1)], {type: "application/json"});
      const link = document.createElement("a");
      link.href = URL.createObjectURL(blob);
      link.download = `suivi-radar-stage-${new Date().toISOString().slice(0, 10)}.json`;
      document.body.appendChild(link);
      link.click();
      setTimeout(() => { URL.revokeObjectURL(link.href); link.remove(); }, 0);
      showToast("Suivi exporté : gardez ce fichier pour le restaurer sur un autre navigateur.");
    });
  }
  if (importInput) {
    importInput.addEventListener("change", () => {
      const file = importInput.files && importInput.files[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = () => {
        try {
          const data = JSON.parse(String(reader.result));
          if (data.format !== "radar-stage-suivi") throw new Error("format");
          (data.applied || []).forEach(id => applied.add(String(id)));
          (data.contacted || []).forEach(id => contacted.add(String(id)));
          Object.entries(data.appliedFingerprints || {}).forEach(([fp, cities]) => {
            const merged = new Set([...(appliedFp[fp] || []), ...(Array.isArray(cities) ? cities : [])]);
            appliedFp[fp] = [...merged];
          });
          warnStorage(writeSet(APPLIED_STORAGE_KEY, applied) && writeMap(APPLIED_FP_STORAGE_KEY, appliedFp)
            && writeSet(CONTACTED_STORAGE_KEY, contacted));
          refreshOffers();
          showToast("Suivi importé et fusionné avec le suivi existant.");
        } catch (_error) {
          showToast("Fichier non reconnu : choisissez un export « suivi-radar-stage-….json ».");
        }
        importInput.value = "";
      };
      reader.readAsText(file);
    });
  }
  if (elements.refreshButton) elements.refreshButton.addEventListener("click", () => checkForUpdates({manual: true}));
  if (elements.toastUndo) {
    elements.toastUndo.addEventListener("click", () => {
      const undo = undoAction;
      hideToast();
      if (undo) undo();
    });
  }
  if (elements.toastClose) elements.toastClose.addEventListener("click", hideToast);

  // ---------------------------------------------------------------- état du scan

  function nextScheduledRun(now) {
    const schedule = CONFIG.schedule || {minute: 17, hoursUtc: [0, 12]};
    const base = new Date(now);
    for (let offset = 0; offset < 3; offset++) {
      for (const hour of schedule.hoursUtc) {
        const candidate = Date.UTC(base.getUTCFullYear(), base.getUTCMonth(), base.getUTCDate() + offset, hour, schedule.minute);
        if (candidate > now) return candidate;
      }
    }
    return now + (schedule.intervalHours || 12) * HOUR_MS;
  }

  function setTime(role, iso) {
    const holder = $(`[data-role='${role}']`);
    if (!holder) return;
    const ts = timestamp(iso);
    holder.textContent = "";
    if (ts === null) {
      holder.textContent = "—";
      return;
    }
    const node = document.createElement("time");
    node.className = "js-date";
    node.dataset.precision = "datetime";
    node.setAttribute("datetime", new Date(ts).toISOString());
    holder.appendChild(node);
    formatDates(holder);
  }

  function renderScanState(scanState) {
    const block = $("#scanStatus");
    if (!block || !scanState) return;
    const status = scanState.last_attempt_status || "success";
    block.dataset.state = status;
    const label = $("[data-role='last-state']");
    if (label) {
      label.className = `state state-${status}`;
      label.textContent = (CONFIG.stateLabels || {})[status] || status;
      label.title = scanState.last_attempt_message || "";
    }
    setTime("last-success", scanState.last_success_at);
    // Estimation recalculée à partir de l'horloge courante : jamais garantie.
    setTime("next-run", new Date(nextScheduledRun(Date.now())).toISOString());
  }

  // Les cartes, compteurs et puces sont remplacés en place à partir de la page
  // republiée : filtres et statuts (localStorage) restent intacts.
  async function loadPublishedPage() {
    const response = await fetch(`index.html?v=${Date.now()}`, {cache: "no-store"});
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const parsed = new DOMParser().parseFromString(await response.text(), "text/html");
    $$("[data-live]").forEach(node => {
      const fresh = $(`[data-live="${node.dataset.live}"]`, parsed);
      if (fresh && node.dataset.live !== "scan-status") node.replaceWith(fresh);
    });
    const freshVersion = $("meta[name='radar-data-version']", parsed);
    const meta = $("meta[name='radar-data-version']");
    if (freshVersion && meta) meta.setAttribute("content", freshVersion.getAttribute("content"));
    formatDates();
    migrateLegacyStatuses();
    applyState();
    return $$("#jobs .job").length;
  }

  let checking = false;
  async function checkForUpdates(options = {}) {
    if (checking) return;
    checking = true;
    try {
      const response = await fetch(`scan_state.json?v=${Date.now()}`, {cache: "no-store"});
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const scanState = await response.json();
      renderScanState(scanState);
      const meta = $("meta[name='radar-data-version']");
      const current = meta ? meta.getAttribute("content") : CONFIG.dataVersion;
      if (scanState.data_version && scanState.data_version !== current) {
        const count = await loadPublishedPage();
        showToast(`Données mises à jour : ${count} offres. Vos filtres et statuts sont conservés.`);
      } else if (options.manual) {
        showToast("Déjà à jour : aucune nouvelle publication depuis le dernier scan.");
      }
    } catch (_error) {
      if (options.manual) window.location.reload();
    } finally {
      checking = false;
    }
  }

  // ---------------------------------------------------------------- démarrage

  restoreFilters();
  formatDates();
  migrateLegacyStatuses();
  applyState();
  if (!storageWorks()) {
    const warning = $("#storageWarning");
    if (warning) warning.hidden = false;
  }
  setTime("next-run", new Date(nextScheduledRun(Date.now())).toISOString());
  const pollMs = Math.max(1, Number(CONFIG.pollMinutes || 5)) * 60 * 1000;
  setInterval(() => { if (!document.hidden) checkForUpdates(); }, pollMs);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) checkForUpdates(); });
  setInterval(() => formatDates(), 60 * 1000);

  window.radarDashboard = {checkForUpdates, storageKeys: {applied: APPLIED_STORAGE_KEY, appliedFingerprints: APPLIED_FP_STORAGE_KEY, contacted: CONTACTED_STORAGE_KEY}};
})();
