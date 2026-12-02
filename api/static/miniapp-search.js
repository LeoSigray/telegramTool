/* Новый сценарий подключается только для пользователей с search_flow в /api/me. */
const SearchFlow = (() => {
  const modes = {
    people: { title: "Поиск людей", result: "Найденные люди", note: "Потенциальные клиенты по вашей теме." },
    groups: { title: "Поиск чатов", result: "Найденные чаты", note: "Сообщества, где обсуждают вашу нишу." },
    channels: { title: "Поиск каналов", result: "Найденные каналы", note: "Каналы с близкой тематикой." },
  };
  const commonFilters = {
    keywords: ["Ключевые слова", "Ключевые слова"],
    language: ["Язык", "Язык"],
    days: ["Дни активности", "Активность за последние дни"],
  };
  const peopleFilters = {
    min_chats: ["Общие чаты", "Минимум общих чатов по теме"],
    requests_only: ["Целевой запрос", "Только люди с целевым запросом"],
  };
  let step = "";
  let projectFrom = "home";
  let detailId = null;
  let detailsFrom = "collections";
  let submitting = false;
  let homeJob = null;
  let homeNotice = "";
  let settings;
  let homeKind;
  let filtersFromHome = false;
  let feedKind = "people";
  let feedEpoch = 0;
  let detailEpoch = 0;
  const feedLabels = {people: "Люди", groups: "Чаты", channels: "Каналы"};

  function key(name) { return "mini-search:" + S.me.user.id + ":" + name; }
  function remember(name, value) {
    try { localStorage.setItem(key(name), JSON.stringify(value)); } catch { /* private mode */ }
  }
  function load(name) {
    try { return JSON.parse(localStorage.getItem(key(name))); } catch { return null; }
  }

  let homeCounts = null;
  let homeCountsKey = null;
  let homeCountsPending = null;

  function selectedKinds() {
    if (homeKind !== undefined) return homeKind;
    const saved = load("homeChoice");
    const defaults = [saved ? saved.kind : (settings || load("settings"))?.kind];
    return (Array.isArray(saved?.kinds) ? saved.kinds : defaults).filter(kind => Object.hasOwn(modes, kind));
  }

  const groupPresets = {topic:[75,25,0], fresh:[40,50,10], big:[40,20,40]};
  const groupKey = suffix => "groups:" + JSON.stringify([S.me.channel?.kind, S.me.channel?.handle, suffix]);
  function groupWeights() {
    const weights = load(groupKey("weights"));
    return Array.isArray(weights) && weights.length === 3 && weights.every(v => Number.isFinite(v) && v >= 0 && v <= 100) && weights.some(Boolean) ? weights : groupPresets.topic;
  }
  function sourceEvidence(item) {
    const date = item.last_activity ? new Date(item.last_activity) : null;
    const last = date && Number.isFinite(date.getTime()) ? date.toLocaleDateString("ru-RU") : "дата неизвестна";
    return `<details class="group-why"><summary>Почему в результатах</summary>
      <small>${item.topic_phrase ? `Совпадение по фразе «${esc(item.topic_phrase)}»` : "Фраза совпадения не сохранена"}</small>
      <small>Последняя активность: ${esc(last)}</small>
      <small>${item.members == null ? "Размер неизвестен" : `Участников / подписчиков: ${fmt(item.members)}`}</small></details>`;
  }
  function sortGroups(rows, mode, weights, now) {
    const value = item => {
      if (mode === "fresh") { const date = Date.parse(item.last_activity); return Number.isFinite(date) ? date : -Infinity; }
      if (mode === "big") return Number.isFinite(item.members) ? item.members : -Infinity;
      return groupRank(item, weights, now)?.score ?? -1;
    };
    return [...rows].sort((a,b) => value(b) - value(a));
  }
  function groupSort() {
    const saved = load(groupKey("sort"));
    return Object.hasOwn(groupPresets, saved) ? saved : "topic";
  }
  function weightFields() {
    return `<label class="search-field filter-block">Сортировка<select class="field" data-group-preset>
      ${Object.entries({topic:"По соответствию",fresh:"Сначала свежие",big:"Сначала крупные"}).map(([key, label]) => `<option value="${key}" ${key === groupSort() ? "selected" : ""}>${label}</option>`).join("")}</select><small>Меняет порядок, а не обязательные условия.</small></label>`;
  }
  function bindWeights(form) {
    const preset = form.querySelector("[data-group-preset]");
    let changed = false;
    if (preset) preset.onchange = () => { changed = true; };
    return () => {
      if (form.reportValidity && !form.reportValidity()) return false;
      // Сохранение других условий не должно стирать прежнюю ручную сортировку.
      if (preset && changed && Object.hasOwn(groupPresets, preset.value)) {
        remember(groupKey("sort"), preset.value);
        remember(groupKey("weights"), groupPresets[preset.value]);
      }
      return true;
    };
  }
  function groupRank(item, weights, now) {
    if (!Number.isFinite(item.topic_score)) return null;
    const date = item.last_activity ? Date.parse(item.last_activity) : NaN;
    const age = Number.isFinite(date) ? Math.max(0,(now-date)/86400000) : null;
    const size = item.members != null ? Math.min(1, Math.log1p(Math.max(0,item.members)) / Math.log(1001)) : 0;
    const total = weights.reduce((a,b) => a+b,0);
    const parts = [item.topic_score, age === null ? 0 : 2**(-age/7), size].map((v,i) => 100*v*weights[i]/total);
    return {age, parts, score:parts.reduce((a,b) => a+b,0)};
  }

  function configFor(kind) {
    const previous = settings || load("settings");
    if (kind === "groups") {
      const saved = load(groupKey("filters")) || {};
      const defaults = S.me.search_flow?.group_defaults || {};
      return {kind, keywords:saved.keywords || defaults.keywords || "", city:saved.city ?? (defaults.city || ""),
        source_days:saved.source_days ?? 7, min_members:saved.min_members || 0,
        match_min:saved.match_min ?? 100, exclude_keywords:saved.exclude_keywords || "",
        global_groups:saved.city === ""};
    }
    const saved = load("filters:" + kind) || (previous?.kind === kind ? previous : {});
    if (kind === "people") {
      const hours = saved.freshness_hours ?? 168;
      return {kind, freshness_hours:hours, days:hours ? Math.ceil(hours / 24) : 30, people_mode:saved.people_mode || (saved.requests_only ? "requests" : "mixed"), requests_only:!!saved.requests_only,
        language:saved.language || "ru", keywords:saved.keywords || "", min_chats:Number.isInteger(saved.min_chats) && saved.min_chats >= 0 && saved.min_chats <= 12 ? saved.min_chats : 0};
    }
    return {kind, keywords:saved.keywords || "", source_days:saved.source_days ?? (kind === "groups" ? 7 : 30),
      min_members:saved.source_days === undefined ? 0 : (saved.min_members || 0),
      city:kind === "groups" ? saved.city || "" : "", comments_only:kind === "channels" && !!saved.comments_only};
  }

  function updateHomeCounts(force = false) {
    const channel = S.me.channel;
    if (channel?.status !== "ready") return;
    const project = JSON.stringify([S.me.user.id, channel.kind, channel.handle, S.me.search_flow.goal]);
    if (!force && (homeCountsKey === project || homeCountsPending === project)) return;
    if (homeCountsKey !== project) homeCounts = null;
    const request = api("search-feed");
    homeCountsPending = project;
    homeCountsRequest = request;
    request.then(feed => {
      if (homeCountsRequest !== request) return;
      homeCounts = Object.fromEntries(Object.keys(modes).map(kind => [kind, (feed[kind] || []).length]));
      homeCountsKey = project;
      paintHomeCounts();
    }).catch(() => {}).finally(() => { if (homeCountsRequest === request) homeCountsPending = null; });
  }
  let homeCountsRequest;

  function paintHomeCounts() {
    for (const kind of Object.keys(modes)) {
      const label = document.getElementById("home-count-" + kind);
      if (label) label.textContent = homeCounts ? `${fmt(homeCounts[kind])} в базе` : "";
    }
    if (!homeJob && !homeNotice) {
      const kinds = selectedKinds();
      if (kinds.length && homeCounts) $("hint").textContent = `В базе: ${fmt(kinds.reduce((n, kind) => n + homeCounts[kind], 0))}`;
    }
  }

  function homeFilters() {
    filters(Object.keys(modes).filter(kind => selectedKinds().includes(kind)), null, true);
  }

  function renderHome() {
    const channel = S.me.channel;
    const ready = channel?.status === "ready";
    const building = channel?.status === "building";
    const orb = $("orb"), plaque = $("plaque");
    plaque.hidden = false;
    plaque.className = "plaque single search-status";
    plaque.innerHTML = `<div class="txt"><i class="search-online" aria-hidden="true"></i>${fmt(S.me.search_flow.online)} онлайн</div>`;
    const kinds = selectedKinds();
    orb.disabled = !ready || !kinds.length || submitting || !!homeJob;
    S.orbMode = "";
    orb.innerHTML = `<span class="orb-halo"></span><span class="orb ${orb.disabled ? "gray" : ""}"><span class="in">${ICON.send}<span class="lbl">Начать поиск</span></span></span>`;
    orb.setAttribute("aria-label", "Начать поиск");
    $("hint").textContent = building ? "Изучаем ваш канал или нишу…" : ready ?
      (kinds.length ? "Можно начать поиск" : "Выберите, что искать") :
      (channel?.error || "Укажите канал или нишу, чтобы начать");
    const types = $("searchHomeTypes");
    types.hidden = !ready;
    types.innerHTML = ready ? Object.entries(feedLabels).map(([id, label]) => `<button type="button" id="home-kind-${id}"
      class="${kinds.includes(id) ? "on" : ""}" aria-pressed="${kinds.includes(id)}" ${homeJob ? "disabled" : ""}><b>${label}</b><small id="home-count-${id}"></small></button>`).join("") : "";
    if (ready) for (const id of Object.keys(modes)) {
      $("home-kind-" + id).onclick = () => {
        const selected = selectedKinds();
        homeKind = selected.includes(id) ? selected.filter(k => k !== id) : [...selected, id];
        homeNotice = "";
        remember("homeChoice", {kinds:homeKind});
        renderHome();
        $("home-kind-" + id).focus?.({preventScroll:true});
      };
    }
    const setup = $("searchSetupBtn");
    setup.hidden = false;
    setup.disabled = !!homeJob;
    $("homeFilterSummary").textContent = kinds.map(id => {
      const f = configFor(id);
      const summary = id === "people" ? [f.freshness_hours ? (f.freshness_hours === 24 ? "за 24 часа" : `за ${Math.ceil(f.freshness_hours/24)} дн.`) : "без ограничения"] :
        [f.source_days ? `активность за ${f.source_days} дн.` : "любая активность"];
      if (id === "people") summary.unshift({mixed:"запросы и аудитория",requests:"прямые запросы",audience:"аудитория"}[f.people_mode]);
      if (f.min_chats) summary.push(`сообществ от ${fmt(f.min_chats)}`);
      if (f.city) summary.push(f.city);
      if (f.min_members) summary.push(`от ${fmt(f.min_members)}`);
      if (f.comments_only) summary.push("с комментариями");
      const restrictions = restrictionSummary(id, f);
      if (restrictions !== "Без дополнительных ограничений") summary.push(restrictions);
      return kinds.length > 1 ? `${feedLabels[id]}: ${summary.join(", ")}` : summary.join(" · ");
    }).join(" · ") || (ready ? "Канал или ниша" : "Укажите канал или нишу");
    setup.onclick = homeFilters;
    renderHomeSearch();
    if (ready) {
      updateHomeCounts();
      paintHomeCounts();
    }
  }

  function button(id, label, style = "primary") {
    return `<button type="button" class="btn ${style}" id="${id}">${esc(label)}</button>`;
  }

  function display(title, body, backButton = true, headerAction = "") {
    const area = $("searchFlowScreen");
    area.innerHTML = `<div class="search-stack"><header class="search-heading">${backButton ?
      `<button id="searchBack" class="backbtn" type="button" aria-label="Назад">${ICON.back}</button>` : ""}
      <h1 class="title">${esc(title)}</h1>${headerAction}</header>${body}</div>`;
    area.scrollTop = 0;
    if ($("searchBack")) $("searchBack").onclick = back;
    syncBack();
  }

  function open(name) {
    step = name;
    showTab("search");
  }

  function onboarding() {
    if (S.me.channel || load("onboarding")) return;
    open("intro");
    display("Как это работает", `<div class="card" style="padding:18px">
      <b>Укажите канал или нишу</b><p class="note">Мы изучим тему и поможем найти аудиторию.</p>
      <b>Запустите бесплатный поиск</b><p class="note">Результаты сохранятся в «Результатах».</p>
      <b>Напишите выбранному человеку</b><p class="note">${S.me.search_flow.free ?
        "Сообщения сейчас бесплатны." : "На первое сообщение расходуется одно оплаченное сообщение."}</p>
      </div>${button("introNext", "Продолжить")}${button("introSkip", "Пропустить", "soft")}`, false);
    $("introNext").onclick = () => { remember("onboarding", true); openProject("home"); };
    $("introSkip").onclick = () => { remember("onboarding", true); showTab("home"); };
  }

  function openProject(from) {
    projectFrom = from;
    open("project");
    const saved = S.me.channel;
    const draft = {
      kind: saved?.kind === "channel" ? "channel" : "topic",
      channel: saved?.kind === "channel" ? "@" + saved.handle : "",
      description: saved?.description || "",
      topic: saved?.kind === "topic" ? saved.handle : "",
    };
    function fields() {
      const channel = draft.kind === "channel";
      display("Что вы продвигаете?", `<div class="seg" role="group" aria-label="Канал или ниша">
        <button type="button" data-project-kind="channel" aria-pressed="${channel}" class="${channel ? "on" : ""}">Канал</button>
        <button type="button" data-project-kind="topic" aria-pressed="${!channel}" class="${channel ? "" : "on"}">Продукт или ниша</button></div>
        <form id="searchProjectForm" class="search-stack">
          ${channel ? `<label class="search-field">Ссылка или @имя<input class="field" name="channel" maxlength="400" required value="${esc(draft.channel)}" placeholder="t.me/название"></label>
            <label class="search-field">О чём канал?<textarea name="description" maxlength="300" placeholder="Необязательно. Мы сами изучим ваш канал.">${esc(draft.description)}</textarea></label>` :
            `<label class="search-field">Расскажите о продукте или нише<textarea name="topic" maxlength="300" minlength="3" required placeholder="Что вы предлагаете и кто ваша аудитория?">${esc(draft.topic)}</textarea></label>`}
          <p class="err" id="searchProjectError" role="alert" hidden></p>
          <button class="btn primary">Продолжить</button>
        </form>`);
      const form = $("searchProjectForm");
      form.oninput = (event) => { draft[event.target.name] = event.target.value; $("searchProjectError").hidden = true; };
      $("searchFlowScreen").querySelectorAll("[data-project-kind]").forEach(el => {
        el.onclick = () => { draft.kind = el.dataset.projectKind; fields(); };
      });
      form.onsubmit = async (event) => {
        event.preventDefault();
        const submit = form.querySelector("button");
        submit.disabled = true;
        try {
          const result = await api("channel", "POST", {
            kind: draft.kind, channel: channel ? draft.channel.trim() : draft.topic.trim(),
            description: channel ? draft.description.trim() : "",
          });
          S.me.channel = result.channel;
          S.me.search_flow.goal = (await api("search-goal")).goal;
          remember("onboarding", true);
          if (S.tab === "search" && step === "project") {
            if (from === "settings") homeFilters();
            else options();
          }
        } catch (error) {
          const element = form.querySelector("#searchProjectError");
          element.textContent = error.message;
          element.hidden = false;
        } finally { submit.disabled = false; }
      };
    }
    fields();
  }

  function options() {
    open("options");
    display("Что ищем для продвижения?", Object.entries(modes).map(([id, mode]) =>
      `<article class="card search-option ${id === "people" ? "featured" : ""}">
        <button class="search-choice" type="button" data-search-mode="${id}">
          <span><strong>${mode.title}</strong><span class="note">${mode.note}</span></span>
          <span aria-hidden="true">${ICON.chev}</span>
        </button>
        <div class="search-option-filters" role="group" aria-label="Фильтры · ${mode.title}">
          ${Object.entries(filterLabels(id)).map(([name, [short, label]]) =>
            `<button class="search-filter-chip" type="button" data-filter-mode="${id}" data-filter-name="${name}"
              aria-label="${label} · ${mode.title}">${short}</button>`).join("")}
        </div>
      </article>`).join("") + button("changeSearchProject", "Изменить канал или нишу", "soft"));
    $("changeSearchProject").onclick = () => openProject("home");
    $("searchFlowScreen").querySelectorAll("[data-search-mode]").forEach(el => {
      el.onclick = () => filters(el.dataset.searchMode);
    });
    $("searchFlowScreen").querySelectorAll("[data-filter-name]").forEach(el => {
      el.onclick = () => filters(el.dataset.filterMode, el.dataset.filterName);
    });
  }

  function filterLabels(mode) {
    if (mode === "people") return {freshness_hours:["Свежесть", "Свежесть запроса"], requests_only:["Прямые запросы", "Только прямые запросы"], min_chats:["Сообщества", "Минимум целевых сообществ"]};
    return mode === "groups" ? {keywords:["Ключевые слова", "Ключевые слова"],city:["Город", "Город"],source_days:["Активность", "Активность чата"]} :
      {keywords:["Ключевые слова", "Ключевые слова"],min_members:["Подписчики", "Минимум подписчиков"],source_days:["Активность", "Последняя публикация"]};
  }

  function restrictionSummary(mode, config) {
    const parts = [];
    if (config.keywords) parts.push(`фразы: ${config.keywords}`);
    if (mode === "people") {
      if (config.min_chats) parts.push(`сообществ от ${config.min_chats}`);
      parts.push(`язык: ${{ru:"русский",en:"английский","ru,en":"русский и английский"}[config.language] || config.language}`);
    }
    if (mode === "groups") {
      parts.push(config.match_min === 100 ? "все слова фразы" : config.match_min === 60 ? "часть слов фразы" : "сохранённое правило совпадения");
      if (config.exclude_keywords) parts.push(`исключить: ${config.exclude_keywords}`);
    }
    return parts.join(" · ") || "Без дополнительных ограничений";
  }

  function filterSection(mode, config) {
    const people = mode === "people", groups = mode === "groups";
    function choices(name, title, options, current, hint = "") {
      const vals = [...options];
      if (!vals.some(([v]) => v === current)) vals.splice(-1, 0, [current, String(current)]);
      return `<fieldset class="filter-block"><legend>${title}</legend>
        <div class="filter-chips" data-count="${vals.length}">${vals.map(([v,l]) => `<label><input type="radio" name="${mode}-${name}" value="${v}" ${v===current ? "checked" : ""}><span>${l}</span></label>`).join("")}</div>${hint ? `<small class="filter-period-note">${hint}</small>` : ""}</fieldset>`;
    }
    function toggle(name, title, description) {
      return `<label class="filter-toggle"><span><b>${title}</b><small>${description}</small></span><input name="${mode}-${name}" type="checkbox" ${config[name] ? "checked" : ""}></label>`;
    }
    const audience = choices("people_mode", "Кого искать", [["mixed","Запросы и аудитория"],["requests","Запросы"],["audience","Аудитория"]], config.people_mode) +
      choices("freshness_hours", "Давность прямых запросов", [[24,"24 часа"],[72,"3 дня"],[168,"7 дней"],[0,"Любая"]], config.freshness_hours, "Для прямых запросов. На аудиторию без запроса не влияет.");
    const communities = `<label class="search-field filter-block">Минимум целевых сообществ<input name="people-min_chats" class="field" type="number" inputmode="numeric" min="0" max="12" step="1" required value="${config.min_chats}"><small>Для аудитории. Прямые запросы проверяем по смыслу независимо от числа сообществ. 0 — без ограничения.</small></label>`;
    const language = `<label class="search-field filter-block">Язык<select name="people-language" class="field">${Object.entries({ru:"Русский",en:"Английский","ru,en":"Русский и английский"}).map(([v,label]) => `<option value="${v}" ${config.language === v ? "selected" : ""}>${label}</option>`).join("")}</select></label>`;
    const keywords = `<label class="search-field filter-block">Ключевые слова<input name="${mode}-keywords" class="field" maxlength="160" placeholder="Например: маникюр, нейл-дизайн" value="${esc(config.keywords || "")}"><small>Фразы через запятую. Пусто — используем вашу нишу.</small></label>`;
    const city = `<label class="search-field filter-block">Город<input name="${mode}-city" class="field" maxlength="80" placeholder="Например: Москва" value="${esc(config.city || "")}"><small>Пусто — искать без ограничения по городу.</small></label>`;
    const minimum = `<label class="search-field filter-block">${groups ? "Минимум участников" : "Минимум подписчиков"}<input name="${mode}-min_members" class="field" type="number" inputmode="numeric" min="0" max="500000" value="${config.min_members ?? 0}"><small>0 — без ограничения.</small></label>`;
    const last = choices("source_days", groups ? "Активность чата" : "Последняя публикация", [[7,"7 дней"],[30,"30 дней"],[0,"Любая"]], config.source_days,
      groups ? "Когда в чате последний раз писали." : "Когда в Telegram вышел последний пост.");
    const matching = groups ? `<label class="search-field filter-block">Правило совпадения<select name="groups-match_min" class="field">${[[100,"Все слова одной фразы"],[60,"Часть слов одной фразы"], ...([60,100].includes(config.match_min) ? [] : [[config.match_min,"Сохранённое правило"]])].map(([v,label]) => `<option value="${v}" ${v === config.match_min ? "selected" : ""}>${label}</option>`).join("")}</select><small>Слова могут идти в любом порядке. Это условие допуска, а не вероятность результата.</small></label>` : "";
    const exclusion = `<label class="search-field filter-block">Исключить фразы<input name="groups-exclude_keywords" class="field" maxlength="160" placeholder="Например: курсы, обучение" value="${esc(config.exclude_keywords || "")}"><small>Через запятую. Проверяем название, @имя и описание.</small></label>`;
    const advanced = `<details class="filter-more"><summary>Уточнить условия<small data-restriction-summary="${mode}">${esc(restrictionSummary(mode, config))}</small></summary>${keywords}${people ? communities + language : groups ? matching + exclusion : ""}</details>`;
    const sourceFields = (groups ? city : "") + minimum + last + (groups ? weightFields() :
      toggle("comments_only", "Есть комментарии", "Ищем каналы с комментариями под недавними постами."));
    return `<section class="card filter-section" data-filter-section="${mode}">
      <h2>${feedLabels[mode]}</h2>${people ? audience : sourceFields}${advanced}</section>`;
  }

  function filters(selection, focusName, fromHome = false) {
    const kinds = Array.isArray(selection) ? selection : [selection];
    const configs = kinds.map(configFor);
    filtersFromHome = fromHome;
    open("filters");
    const project = S.me.channel;
    const name = project?.handle ? (project.kind === "channel" ? "@" : "") + project.handle : "Не указана";
    const projectRow = fromHome ? `<button id="searchSettingsProject" class="card search-home-setup" type="button">
      <span><small>${project?.kind === "channel" ? "Ваш канал" : "Ваша ниша"}</small><b>${esc(name)}</b></span>
      <small>${project?.handle ? "Изменить" : "Указать"}</small></button>` : "";
    const body = configs.map(config => filterSection(config.kind, config)).join("");
    const goal = `<label class="search-field search-goal">Цель поиска<textarea name="search-goal" maxlength="600" placeholder="Например: найти работодателей, которым нужен iOS-разработчик">${esc(S.me.search_flow.goal || "")}</textarea><small>Кого и зачем хотите найти? Можно оставить пустым — тогда ищем по нише. У каждой цели своя выдача.</small></label>`;
    display(fromHome ? "Настройки поиска" : `Фильтры · ${feedLabels[selection]}`,
      `<form id="searchFilters" class="search-stack filter-form">${goal}${projectRow}<p class="note search-check-note">Показываем результаты после проверки. Обязательные условия не меняем.</p>${body}<p class="err" id="searchGoalError" role="alert"></p><button type="submit" class="btn primary filter-save">Сохранить настройки</button></form>`);
    if (fromHome) $("searchSettingsProject").onclick = () => openProject("settings");
    const form = $("searchFilters");
    const saveWeights = bindWeights(form);
    // Скрытые условия остаются действующими: сводка обновляется сразу при правке.
    form.oninput = () => {
      const data = new FormData(form);
      for (const config of configs) {
        const next = {...config};
        for (const field of ["keywords", "min_chats", "language", "match_min", "exclude_keywords"])
          if (data.has(`${config.kind}-${field}`)) next[field] = ["min_chats", "match_min"].includes(field) ? Number(data.get(`${config.kind}-${field}`)) : data.get(`${config.kind}-${field}`);
        const summary = form.querySelector(`[data-restriction-summary="${config.kind}"]`);
        if (summary) summary.textContent = restrictionSummary(config.kind, next);
      }
    };
    if (form.addEventListener) form.addEventListener("invalid", event => {
      const details = event.target.closest("details");
      if (details) details.open = true;
    }, true);
    if (focusName) {
      const field = form.elements.namedItem(`${selection}-${focusName}`);
      const details = field?.closest?.("details");
      if (details) details.open = true;
      field?.focus?.();
    }
    form.onsubmit = async event => {
      event.preventDefault();
      if (!saveWeights()) return;
      const data = new FormData(form);
      const goalValue = String(data.get("search-goal") || "").trim();
      if (goalValue !== (S.me.search_flow.goal || "")) {
        const submit = form.querySelector('[type="submit"]');
        submit.disabled = true;
        try {
          S.me.search_flow.goal = (await api("search-goal", "POST", {goal:goalValue})).goal;
          ++feedEpoch;
          homeCountsRequest = null; homeCountsKey = null; homeCountsPending = null; homeCounts = null;
        } catch (error) {
          $("searchGoalError").textContent = error.message;
          return;
        } finally { submit.disabled = false; }
      }
      for (const config of configs) {
        const mode = config.kind;
        const get = field => data.get(`${mode}-${field}`);
        const has = field => data.has(`${mode}-${field}`);
        const next = mode === "people" ? {...config, freshness_hours:Number(get("freshness_hours")), people_mode:get("people_mode") || "mixed", requests_only:get("people_mode") === "requests", min_chats:Number(get("min_chats")), keywords:String(get("keywords") || "").trim(), language:get("language") || config.language} :
          {...config, keywords:String(get("keywords") || "").trim(), city:String(get("city") || "").trim(),
            source_days:Number(get("source_days")), min_members:Number(get("min_members") || 0), comments_only:has("comments_only")};
        if (mode === "groups") {
          next.match_min = Number(get("match_min"));
          next.exclude_keywords = String(get("exclude_keywords") || "").trim();
          remember(groupKey("filters"), next);
        } else remember("filters:" + mode, next);
        if (!fromHome) {
          settings = next;
          remember("settings", next);
          homeKind = [mode];
          remember("homeChoice", {kinds:homeKind});
        }
      }
      showTab("home");
    };
  }

  function radar(phase, label, note, action = "") {
    return `<div class="search-radar-panel">
      <div class="search-radar" data-phase="${phase}" aria-hidden="true"><i></i><span>${ICON.inbox}</span></div>
      <div class="search-radar-copy" role="status"><strong>${esc(label)}</strong><p class="note">${esc(note)}</p></div>
      ${action}</div>`;
  }

  function renderHomeSearch() {
    const job = homeJob;
    $("orb").hidden = !!job;
    const figure = $("homeSearchRadar");
    figure.hidden = !job;
    if (job) {
      figure.dataset.phase = job.phase;
      const cancel = $("homeSearchCancel");
      cancel.disabled = !job.id || job.canceling;
      cancel.onclick = cancelHomeSearch;
      $("hint").textContent = job.error || (job.canceling ? "Отменяем поиск…" :
        job.phase === "running" ? (job.count ? `Уже найдено ${fmt(job.count)} · в «Результатах»` : "Идёт поиск") : job.phase === "queued" ? "В очереди" : "Запускаем поиск…");
    } else if (homeNotice) $("hint").textContent = homeNotice;
  }

  function endHomeSearch(job, message) {
    if (homeJob !== job) return;
    homeJob = null;
    homeNotice = message;
    renderHome();
    updateHomeCounts(true);
  }

  function completeHomeSearch(job, status, count) {
    endHomeSearch(job, status === "canceled" ? "Поиск отменён" : status === "failed" ? "Поиск не удался" :
      count === 0 ? "Ничего не нашли" : count ? `Найдено ${fmt(count)} · в «Результатах»` : "Поиск завершён · в «Результатах»");
  }

  function applyProgress(job, rows) {
    if (homeJob !== job) return false;
    const count = rows.reduce((sum, row) => sum + row.count, 0);
    const running = rows.some(row => row.status === "running");
    if (!running && !rows.some(row => row.status === "queued")) {
      const status = rows.some(row => row.status === "canceled") ? "canceled" :
        rows.every(row => row.status === "failed") ? "failed" : "done";
      if (rows.some(row => row.reason === "review_goal"))
        endHomeSearch(job, "Уточните цель и условия: прежние результаты не подошли. Найденное сохранено.");
      else completeHomeSearch(job, status, count);
      return false;
    }
    job.phase = running ? "running" : "queued";
    job.count = count;
    if (!job.canceling) job.error = "";
    return true;
  }

  async function pollHomeSearch(job) {
    if (homeJob !== job) return;
    try {
      const {items} = await api("search-batches/" + job.id);
      if (!applyProgress(job, items)) return;
    } catch {
      job.error = "Не удалось обновить статус. Повторяем…";
    }
    if (homeJob === job) {
      renderHomeSearch();
      setTimeout(() => pollHomeSearch(job), 2300);
    }
  }

  async function cancelHomeSearch() {
    const job = homeJob;
    if (!job?.id || job.canceling) return;
    job.canceling = true;
    job.error = "";
    renderHomeSearch();
    try {
      const {items} = await api("search-batches/" + job.id + "/cancel", "POST");
      applyProgress(job, items);
    } catch {
      if (homeJob === job) toast("Не удалось отменить поиск. Попробуйте ещё раз.");
    } finally {
      job.canceling = false;
      if (homeJob === job) renderHomeSearch();
    }
  }

  async function start() {
    const kinds = selectedKinds();
    if (S.tab !== "home" || S.me.channel?.status !== "ready" || submitting || homeJob || !kinds.length) return;
    homeNotice = "";
    const job = homeJob = {phase:"starting", id:null, canceling:false, error:""};
    submitting = true;
    renderHome();
    try {
      const {id} = await api("search-batches", "POST", {searches:kinds.map(configFor)});
      job.id = id;
      await pollHomeSearch(job);
    } catch (error) {
      endHomeSearch(job, "Не удалось запустить поиск");
      toast(error.message);
    } finally { submitting = false; renderHome(); }
  }

  function status(row) {
    if (row.status === "queued") return "В очереди";
    if (row.status === "running") return "Идёт поиск";
    if (row.status === "failed") return "Поиск не удался";
    if (row.status === "canceled") return "Поиск отменён";
    return "Найдено " + row.count;
  }

  async function exportResults(kind, items) {
    if (!items.length) return;
    const people = kind === "people";
    const columns = people ? ["Имя"] : ["Название", kind === "groups" ? "Участники" : "Подписчики", "Ссылка"];
    const rows = items.map(item => people ? [item.name] : [item.name, item.members, item.url]);
    const cell = value => {
      const text = String(value ?? "");
      // Значения из Telegram не должны запускать формулы в таблице.
      const safe = /^(?:\s*[=+\-@]|[\t\r\n])/.test(text) ? "'" + text : text;
      return '"' + safe.replace(/"/g, '""') + '"';
    };
    const csv = "\ufeff" + [columns, ...rows].map(row => row.map(cell).join(";")).join("\r\n") + "\r\n";
    const filename = feedLabels[kind].toLowerCase() + ".csv";
    const mime = "text/csv;charset=utf-8";
    if (typeof File === "function" && navigator.canShare && navigator.share) {
      const file = new File([csv], filename, {type:mime});
      try {
        if (navigator.canShare({files:[file]})) {
          await navigator.share({files:[file]});
          return;
        }
      } catch (error) { if (error.name === "AbortError") return; }
    }
    const url = URL.createObjectURL(new Blob([csv], {type:mime}));
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
  }

  function communityEvidence(evidence) {
    const validURL = url => /^https:\/\/t\.me\/[a-z][a-z0-9_]{3,31}$/i.test(url || "");
    if (!Array.isArray(evidence.communities)) {
      const count = evidence.target_communities || Math.max(evidence.confirmed_memberships || 0,
        (evidence.active_chats || 0) + (evidence.member_chats || 0));
      const saved = validURL(evidence.source_url) ? `<a href="${esc(evidence.source_url)}" target="_blank" rel="noopener noreferrer">${esc(evidence.source || "Источник")} ↗</a> · ` : "";
      return `<p class="person-source">${saved}${count ? `Целевых сообществ: <b>${fmt(count)}</b> · ` : ""}Список сообществ не сохранён</p>`;
    }
    const rows = evidence.communities.filter(row => row && validURL(row.url) && (row.activity === true || row.confirmed_membership === true));
    const missing = (Number.isInteger(evidence.communities_unavailable) ? Math.max(0, evidence.communities_unavailable) : 0) + evidence.communities.length - rows.length;
    const count = rows.length + missing;
    const list = rows.map(row => {
      const discussion = row.scope === "discussion";
      const labels = [row.activity === true ? (discussion ? "Писал в обсуждении" : "Писал") : "",
        row.confirmed_membership === true ? (discussion ? "Участие в обсуждении подтверждено" : "Участие подтверждено") : ""].filter(Boolean).join(" · ");
      return `<li><a href="${esc(row.url)}" target="_blank" rel="noopener noreferrer">${esc(row.title || "Источник")} ↗</a><span>${labels}</span></li>`;
    }).join("");
    const body = `${list ? `<ul>${list}</ul>` : ""}${missing ? `<p class="person-source">Закрытые или недоступные: ${fmt(missing)} · детали не показаны</p>` : ""}`;
    const summary = `Целевых сообществ: <b>${fmt(count)}</b>`;
    return count > 1 ? `<details class="person-communities"><summary>${summary}</summary>${body}</details>` :
      `<div class="person-communities">${body || '<p class="person-source">Подтверждённых источников нет</p>'}</div>`;
  }

  function personEvidence(evidence, index, open) {
    if (!evidence) return '<p class="note person-no-evidence">Контекст этого результата не сохранён</p>';
    if (evidence.kind !== "request") {
      return `<div class="person-evidence"><span class="person-tag">Активность в нише</span>${communityEvidence(evidence)}</div>`;
    }
    const request = evidence.kind === "request";
    const date = evidence.at && Number.isFinite(Date.parse(evidence.at)) ? when(evidence.at) : "";
    const source = [evidence.source, date].filter(Boolean).map(esc).join(" · ");
    const url = /^https:\/\/t\.me\/[a-z][a-z0-9_]{3,31}\/\d+(?:\?comment=\d+)?$/i.test(evidence.url || "") ? evidence.url : "";
    const counts = [[evidence.active_chats, "Писал в чатах ниши"], [evidence.confirmed_memberships, "Подтверждённых сообществ"], [evidence.confirmed_memberships ? 0 : evidence.member_chats, evidence.active_chats ? "Состоит ещё в чатах ниши" : "Состоит в чатах ниши"]]
      .filter(([n]) => Number.isInteger(n) && n > 0).map(([n, label]) => `<span>${label}: <b>${fmt(n)}</b></span>`).join("");
    return `<div class="person-evidence"><span class="person-tag ${request ? "request" : ""}">${request ? "Прямой запрос" : "Активность в нише"}</span>
      ${evidence.quote ? `<blockquote id="person-quote-${index}" class="person-quote${open ? " expanded" : ""}">${esc(evidence.quote)}</blockquote>
        <button type="button" class="person-expand" data-person-expand="${index}" aria-controls="person-quote-${index}" aria-expanded="${open}" ${open ? "" : "hidden"}>${open ? "Скрыть" : "…ещё"}</button>` : ""}
      ${source ? `<p class="person-source">${url ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${source} ↗</a>` : source}</p>` : ""}
      ${counts ? `<div class="person-counts">${counts}</div>` : ""}${communityEvidence(evidence)}</div>`;
  }

  function feedbackFields(item, index) {
    if (!item.result_key) return "";
    return `<details class="filter-more"><summary>Оценить результат${item.feedback ? (item.feedback.suitable ? " · подходит" : " · не подходит") : ""}</summary>
      <form data-feedback="${index}" class="search-stack"><label class="search-field">Причина<textarea name="reason" maxlength="400" placeholder="Что соответствует цели или мешает?">${esc(item.feedback?.reason || "")}</textarea></label>
      <div class="seg"><button type="submit" name="suitable" value="yes">Подходит</button><button type="submit" name="suitable" value="no">Не подходит</button></div><small role="status"></small></form></details>`;
  }

  async function collections() {
    step = "collections";
    const epoch = ++feedEpoch;
    const active = () => S.tab === "collections" && step === "collections" && epoch === feedEpoch;
    function paint(body, rows = []) {
      display("Результаты", body, false, `<button type="button" class="btn soft search-export" id="searchExport"
        ${rows.length ? "" : "disabled"}>Экспорт</button>`);
      const kind = feedKind;
      $("searchExport").onclick = () => exportResults(kind, rows).catch(() => toast("Не удалось экспортировать результаты"));
    }
    paint('<p class="note">Загружаем результаты…</p>');
    try {
      let feed = await api("search-feed");
      if (!active()) return;
      let selecting = false;
      const picked = new Set();
      const expanded = new Set();
      const limit = 10;
      function render() {
        const isGroup = feedKind === "groups";
        let rows = feed[feedKind] || [];
        if (isGroup) rows = sortGroups(rows, groupSort(), groupWeights(), Date.now());
        const groupStats = feed.group_stats;
        const reasonLabels = {topic:"тема", goal:"цель не подтверждена", excluded:"исключения", city:"город", size:"размер", activity:"давность", spam:"спам", access:"нет доступа"};
        const reasons = Object.entries(reasonLabels).filter(([k]) => groupStats?.misses?.[k]).map(([k,label]) => `${label} — ${fmt(groupStats.misses[k])}`).join(" · ");
        const ranking = isGroup ? `<details class="card filter-section group-rank" id="groupRank"><summary>Сортировка чатов</summary>
          <form id="groupRankForm">${weightFields()}<button class="btn primary" type="submit">Применить без нового поиска</button></form></details>
          ${groupStats?.failed ? '<p class="note">Последний поиск чатов не удалось выполнить.</p>' : groupStats ? `<p class="note">Последний поиск: кандидатов на проверку — ${fmt(groupStats.checked)}${reasons ? ` · Отсев: ${reasons}` : ""}${groupStats.search_errors ? ` · Ошибок запросов: ${fmt(groupStats.search_errors)}` : ""}</p>` : ""}` : "";
        const channel = S.me.channel;
        const title = channel?.kind === "channel" ? "@" + channel.handle : channel?.handle;
        const tabs = Object.entries(feedLabels).map(([kind, label]) => `
          <button type="button" data-feed-kind="${kind}" class="${kind === feedKind ? "on" : ""}"
            aria-pressed="${kind === feedKind}">${label} ${fmt((feed[kind] || []).length)}</button>`).join("");
        const eligible = rows.flatMap((item, i) => feedKind === "people" && !item.conversation_id && (!item.outreach || item.outreach === "new") ? [i] : []);
        const controls = eligible.length ? `<div class="people-toolbar"><span>${selecting ? "Кому написать" : "Люди по вашей нише"}</span>
          ${selecting ? (eligible.length <= limit ? `<button class="people-action" id="outreachAll" type="button">Выбрать всех</button>` : `<small>До ${limit} за раз</small>`) :
            '<button class="people-action" id="outreachSelect" type="button">Выбрать</button>'}</div>` : "";
        const cards = rows.map((item, idx) => {
          if (feedKind === "people") {
            const action = item.conversation_id ? `<button type="button" class="btn soft search-feed-person" data-outreach-chat="${idx}">Диалог</button>` :
              eligible.includes(idx) ? (selecting ? `<input type="checkbox" class="outreach-check" data-outreach-pick="${idx}" aria-label="Выбрать: ${esc(item.name)}" ${picked.has(idx) ? "checked" : ""}>` :
                `<button type="button" class="btn soft search-feed-person" data-feed-recipient="${idx}">Написать</button>`) :
              `<span class="note">${item.outreach === "reserved" ? "В очереди" : item.outreach === "sent" ? "Отправлено" : "Не отправлено"}</span>`;
            return `<article class="card search-person"><header><span class="ava" aria-hidden="true">${esc(initials(item.name))}</span><b>${esc(item.name)}</b>${action}</header>${personEvidence(item.evidence, idx, expanded.has(idx))}${feedbackFields(item, idx)}</article>`;
          }
          const link = /^https:\/\/t\.me\/[a-z0-9_]+$/i.test(item.url || "") ? item.url : "";
          const why = sourceEvidence(item) + feedbackFields(item, idx);
          return `<article class="card search-card"><span class="ava">${esc(initials(item.name))}</span>
            <div class="grow"><b>${esc(item.name)}</b><small>${item.members == null ? "Размер неизвестен" : `${fmt(item.members)} ${feedKind === "channels" ? "подписчиков" : "участников"}`}
              ${link ? ` · <a href="${esc(link)}" target="_blank" rel="noopener noreferrer">Открыть</a>` : ""}</small>${why}</div></article>`;
        }).join("");
        paint(`${title ? `<p class="note search-feed-meta">${esc(title)}${S.me.search_flow.goal ? ` · Цель: ${esc(S.me.search_flow.goal)}` : ""}</p>` : ""}
          <div class="seg search-result-types" role="group" aria-label="Тип результатов">${tabs}</div>
          ${ranking}${controls}${cards || `<div class="card empty"><b>Пока ничего не найдено</b>Результаты этого типа появятся после поиска.</div>`}
          ${selecting && feedKind === "people" ? `<div class="outreach-footer card" aria-label="Действия с выбранными людьми">
            <button class="people-action" id="outreachCancelSelection" type="button">Отмена</button>
            <span id="outreachPickedCount" aria-live="polite"></span>
            <button class="btn primary" id="outreachCompose" type="button">Написать</button></div>` : ""}`, rows);
        const area = $("searchFlowScreen");
        if (isGroup) {
          const form = $("groupRankForm"), save = bindWeights(form);
          form.onsubmit = event => {
            event.preventDefault();
            if (save()) { render(); $("groupRank").open = true; }
          };
        }
        area.querySelectorAll("[data-feedback]").forEach(form => {
          form.onsubmit = async event => {
            event.preventDefault();
            const item = rows[Number(form.dataset.feedback)];
            const payload = {result_key:item.result_key, suitable:event.submitter?.value === "yes", reason:new FormData(form).get("reason") || ""};
            const buttons = form.querySelectorAll("button");
            buttons.forEach(b => b.disabled = true);
            try {
              item.feedback = await api(`searches/${item.search_id}/feedback`, "POST", payload);
              form.querySelector('[role="status"]').textContent = "Оценка сохранена";
              form.closest("details").querySelector("summary").textContent = `Оценить результат · ${item.feedback.suitable ? "подходит" : "не подходит"}`;
            } catch (error) { form.querySelector('[role="status"]').textContent = error.message; }
            finally { buttons.forEach(b => b.disabled = false); }
          };
        });
        area.querySelectorAll("[data-person-expand]").forEach(el => {
          const index = Number(el.dataset.personExpand);
          const quote = $("person-quote-" + index);
          const sync = () => { el.hidden = !expanded.has(index) && quote.scrollHeight <= quote.clientHeight + 1; };
          sync();
          el.onclick = () => {
            const open = !expanded.has(index);
            if (open) expanded.add(index); else expanded.delete(index);
            quote.classList.toggle("expanded", open);
            el.setAttribute("aria-expanded", String(open));
            el.textContent = open ? "Скрыть" : "…ещё";
            if (!open && el.getBoundingClientRect().top < area.getBoundingClientRect().top + 16)
              quote.scrollIntoView({block:"center"});
            sync();
          };
        });
        function updateSelectionActions() {
          if (!selecting) return;
          $("outreachCompose").disabled = !picked.size;
          $("outreachPickedCount").textContent = `${picked.size} из ${Math.min(eligible.length, limit)}`;
          if ($("outreachAll")) $("outreachAll").textContent = eligible.every(i => picked.has(i)) ? "Снять выбор" : "Выбрать всех";
        }
        updateSelectionActions();
        area.querySelectorAll("[data-feed-kind]").forEach(el => el.onclick = () => {
          feedKind = el.dataset.feedKind; selecting = false; picked.clear(); render();
          area.querySelector(`[data-feed-kind="${feedKind}"]`)?.focus({preventScroll:true});
        });
        area.querySelectorAll("[data-feed-recipient]").forEach(el => el.onclick = () => {
          const item = rows[Number(el.dataset.feedRecipient)];
          composeRecipients([item]);
        });
        area.querySelectorAll("[data-outreach-chat]").forEach(el => el.onclick = () => {
          showTab("chats");
          openChat(rows[Number(el.dataset.outreachChat)].conversation_id);
        });
        area.querySelectorAll("[data-outreach-pick]").forEach(el => el.onchange = () => {
          const i = Number(el.dataset.outreachPick);
          if (el.checked && picked.size >= limit) {
            el.checked = false;
            toast(`Не больше ${limit} получателей за раз`);
            return;
          }
          if (el.checked) picked.add(i); else picked.delete(i);
          updateSelectionActions();
        });
        function updateSelection() {
          const scroll = area.scrollTop;
          render();
          area.scrollTop = scroll;
        }
        if ($("outreachSelect")) $("outreachSelect").onclick = () => { selecting = true; picked.clear(); updateSelection(); };
        if ($("outreachCancelSelection")) $("outreachCancelSelection").onclick = () => {
          selecting = false; picked.clear(); updateSelection();
          $("outreachSelect")?.focus({preventScroll:true});
        };
        if ($("outreachAll")) $("outreachAll").onclick = () => {
          if (eligible.length > limit) return;
          const clear = eligible.every(i => picked.has(i));
          picked.clear();
          if (!clear) eligible.forEach(i => picked.add(i));
          updateSelection();
        };
        if ($("outreachCompose")) $("outreachCompose").onclick = () => { if (picked.size) composeRecipients([...picked].map(i => rows[i])); };
      }
      render();
      async function refreshLiveFeed() {
        if (!active()) return;
        if (selecting || S.layer || document.activeElement?.closest?.('[data-feedback]')) { setTimeout(refreshLiveFeed, 2300); return; }
        try {
          const next = await api("search-feed");
          if (!active()) return;
          if (selecting || S.layer || document.activeElement?.closest?.('[data-feedback]')) { setTimeout(refreshLiveFeed, 2300); return; }
          if (JSON.stringify(next) !== JSON.stringify(feed)) {
            const area = $("searchFlowScreen"), scroll = area.scrollTop;
            const keys = new Set([...expanded].map(i => feed.people[i]).filter(Boolean).map(x => `${x.search_id}:${x.id}`));
            feed = next;
            expanded.clear();
            feed.people.forEach((x, i) => { if (keys.has(`${x.search_id}:${x.id}`)) expanded.add(i); });
            render(); area.scrollTop = scroll;
          }
        } catch { /* Следующий запрос: показываем уже полученную выдачу. */ }
        if (active() && feed.search_active) setTimeout(refreshLiveFeed, 2300);
      }
      if (feed.search_active) setTimeout(refreshLiveFeed, 2300);
    } catch (error) {
      if (active()) paint(`<p class="err" role="alert">${esc(error.message)}</p>${button("retrySearchFeed", "Повторить", "soft")}`);
      if (active()) $("retrySearchFeed").onclick = collections;
    }
  }

  async function details(id, from) {
    detailsFrom = from;
    detailId = id;
    open("details");
    const epoch = ++detailEpoch;
    let lastPhase;
    function paint(phase, label, note, action = "") {
      if (lastPhase === phase) return;
      lastPhase = phase;
      display("Радар", radar(phase, label, note, action));
      if (phase === "queued" || phase === "running") {
        $("pendingCollections").onclick = () => showTab("collections");
      }
      if (phase === "connection") $("radarRefresh").onclick = () => details(id, from);
    }
    paint("starting", "Проверяем статус", "Загружаем данные поиска.");
    const active = () => S.tab === "search" && step === "details" && detailId === id && epoch === detailEpoch;
    async function refresh() {
      try {
        const result = await api("searches/" + id);
        if (!active()) return;
        if (result.status === "running" || result.status === "queued") {
          paint(result.status, status(result), `${modes[result.kind].title}. Можно закрыть экран — поиск продолжится.`,
            button("pendingCollections", "К результатам", "soft"));
          setTimeout(() => active() ? refresh() : undefined, 2300);
          return;
        }
        const people = result.kind === "people";
        const cards = result.items.map(item => `<article class="card search-card"><span class="ava">${esc(initials(item.name))}</span>
          <div class="grow"><b>${esc(item.name)}</b>${people ? "" : `<small>${fmt(item.members)} участников · <a href="${esc(item.url)}" target="_blank" rel="noopener noreferrer">Открыть</a></small>`}</div>
          ${people ? `<button type="button" class="btn soft" style="width:auto;padding:0 12px;font-size:15px" data-recipient="${item.id}">Написать</button>` : ""}
        </article>`).join("");
        display(modes[result.kind].result, `<p class="note">${esc(result.project_kind === "channel" ? "@" + result.project : result.project)}</p>
          ${result.status === "failed" ? '<div class="card empty"><b>Поиск не удался</b>Попробуйте запустить его снова.</div>' :
            result.status === "canceled" ? '<div class="card empty"><b>Поиск отменён</b></div>' :
            cards ? `<p class="note">Найдено ${result.items.length}${people && !S.me.search_flow.free ? ' · первое сообщение платное' : ''}</p>${cards}` :
            '<div class="card empty"><b>Ничего не нашли</b>Попробуйте изменить фильтры.</div>'}`);
        $("searchFlowScreen").querySelectorAll("[data-recipient]").forEach(el => {
          const recipient = result.items.find(item => item.id === Number(el.dataset.recipient));
          el.onclick = () => composeRecipients([{...recipient, search_id:result.id}]);
        });
      } catch (error) {
        if (active()) paint("connection", "Не удалось обновить статус", error.message,
          button("radarRefresh", "Обновить статус", "soft"));
      }
    }
    await refresh();
  }

  function composeRecipients(recipients) {
    if (!recipients.length) return;
    const free = S.me.search_flow.free;
    const count = recipients.length;
    const last = load("outreach:last");
    const example = S.me.channel?.text || "Здравствуйте! Увидел ваш запрос в Telegram. Он ещё актуален? Если да, могу рассказать, чем помочь.";
    const sheet = $("sheetBody");
    openSheet("search-message");
    sheet.innerHTML = `<div class="outreach-editor-heading"><h2>${count === 1 ? "Первое сообщение" : `Сообщение · ${count} получателям`}</h2>
      <button class="btn soft" id="outreachCancel" type="button">Отмена</button></div>
      <details ${count === 1 ? "open" : ""}><summary>Получатели · ${count}</summary><ul>${recipients.map(r => `<li>${esc(r.name)}</li>`).join("")}</ul></details>
      <div class="outreach-tools"><button class="btn soft" id="outreachExample" type="button">${last ? "Последний текст" : "Вставить пример"}</button>
        <button class="btn soft" id="outreachClear" type="button">Написать с нуля</button></div>
      <label class="search-field">Текст сообщения<textarea id="outreachText" maxlength="1000" placeholder="Введите сообщение…"></textarea></label>
      ${count > 1 ? '<p class="note">Все получат один и тот же текст.</p>' : ""}
      ${free ? "" : `<p class="note">Будет списано сообщений: ${count}.</p>`}<p class="err" id="outreachError" role="alert" hidden></p>`;
    const field = $("outreachText"), err = $("outreachError");
    let sending = false;
    const confirm = () => setMain(`Отправить · ${count}`, send, {enabled: !sending && field.value.trim().length >= 10});
    async function send() {
      const text = field.value.trim();
      if (sending || text.length < 10) return;
      sending = true;
      field.readOnly = true;
      mainProgress(true);
      err.hidden = true;
      try {
        const result = await api("search-outreach", "POST", {recipients:recipients.map(r => ({search_id:r.search_id, id:r.id})), text});
        remember("outreach:last", text);
        if (S.me.search_flow) S.me.search_flow.balance = result.balance;
        if (field.isConnected && S.layer === "search-message") closeSheet();
        toast(`В очереди: ${result.queued}`);
        if (S.tab === "collections") collections();
        refreshMe();
      } catch (error) {
        if (field.isConnected && S.layer === "search-message") {
          err.textContent = error.message;
          err.hidden = false;
          mainProgress(false);
        }
      } finally {
        sending = false;
        field.readOnly = false;
        if (field.isConnected && S.layer === "search-message") confirm();
      }
    }
    $("outreachCancel").onclick = closeSheet;
    $("outreachExample").onclick = () => { if (!sending) { field.value = (last || example).slice(0, 1000); confirm(); } };
    $("outreachClear").onclick = () => { if (!sending) { field.value = ""; field.focus(); confirm(); } };
    field.oninput = confirm;
    confirm();
  }

  function canGoBack() { return S.tab === "search"; }
  function activeTab() {
    if (step === "details") return detailsFrom;
    return step === "project" && projectFrom === "profile" ? "profile" : "home";
  }
  function back() {
    if (step === "filters" && filtersFromHome) showTab("home");
    else if (step === "filters") options();
    else if (step === "details") showTab(detailsFrom);
    else if (step === "project" && projectFrom === "settings") homeFilters();
    else if (step === "project") showTab(projectFrom);
    else showTab("home");
  }

  return { renderHome, start, onboarding, openProject, collections, canGoBack, activeTab, back };
})();
