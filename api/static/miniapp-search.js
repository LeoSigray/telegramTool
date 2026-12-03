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

  let feedState = null;
  const FEED_MAX_AGE = 5000;
  const SEARCH_POLL_MS = 2300;

  function selectedKinds() {
    if (homeKind !== undefined) return homeKind;
    const saved = load("homeChoice");
    const defaults = [saved ? saved.kind : (settings || load("settings"))?.kind];
    return (Array.isArray(saved?.kinds) ? saved.kinds : defaults).filter(kind => Object.hasOwn(modes, kind));
  }

  const groupKey = suffix => "groups:" + JSON.stringify([S.me.channel?.kind, S.me.channel?.handle, suffix]);
  function sourceEvidence(item) {
    const date = item.last_activity ? new Date(item.last_activity) : null;
    const last = date && Number.isFinite(date.getTime()) ? date.toLocaleDateString("ru-RU") : "дата неизвестна";
    return `<details class="group-why"><summary>Почему в результатах</summary>
      <small>${item.topic_phrase ? `Совпадение по фразе «${esc(item.topic_phrase)}»` : "Фраза совпадения не сохранена"}</small>
      <small>Последняя активность: ${esc(last)}</small>
      <small>${item.members == null ? "Размер неизвестен" : `Участников / подписчиков: ${fmt(item.members)}`}</small></details>`;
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

  function currentFeed() {
    const channel = S.me.channel;
    const key = JSON.stringify([S.me.user.id, channel?.kind, channel?.handle, S.me.search_flow.goal]);
    if (feedState?.key !== key) feedState = {key, snapshot:null, at:0, request:null};
    return feedState;
  }

  function readFeed(force = false, afterPending = false) {
    const state = currentFeed();
    if (state.request) {
      // Запрос, начатый до новой публикации, может вернуть предыдущий снимок.
      if (afterPending) state.refreshAgain = true;
      return state.request;
    }
    if (!force && state.snapshot && Date.now() - state.at < FEED_MAX_AGE) return Promise.resolve(state.snapshot);
    // Главная и результаты используют один запрос; ответ старой ниши не меняет счётчики.
    state.request = api("search-feed").then(feed => {
      state.snapshot = feed;
      state.at = Date.now();
      if (currentFeed() === state) {
        paintHomeCounts();
        state.onSnapshot?.(feed);
      }
      return feed;
    }).finally(() => {
      state.request = null;
      if (state.refreshAgain) {
        state.refreshAgain = false;
        if (!document.hidden && currentFeed() === state) readFeed(true).catch(() => {});
      }
    });
    return state.request;
  }

  function updateHomeCounts(force = false, afterPending = false) {
    if (S.me.channel?.status === "ready" && !document.hidden) readFeed(force, afterPending).catch(() => {});
  }

  function paintHomeCounts() {
    const feed = currentFeed().snapshot;
    const homeCounts = feed && Object.fromEntries(Object.keys(modes).map(kind => [kind, (feed[kind] || []).length]));
    for (const kind of Object.keys(modes)) {
      const label = document.getElementById("home-count-" + kind);
      const text = homeCounts ? `${fmt(homeCounts[kind])} в базе` : "";
      if (label && label.textContent !== text) label.textContent = text;
    }
    if (S.tab === "home" && !homeJob && !homeNotice && hasSearchSetup()) {
      const kinds = selectedKinds();
      if (kinds.length && homeCounts) $("hint").textContent = `В базе: ${fmt(kinds.reduce((n, kind) => n + homeCounts[kind], 0))}`;
    }
  }

  function homeFilters() {
    filters(Object.keys(modes).filter(kind => selectedKinds().includes(kind)), null, true);
  }

  function nicheText() {
    const project = S.me.channel;
    return project?.kind === "topic" ? project.handle || "" : project?.description || "";
  }

  function hasSearchSetup() {
    return !!S.me.search_flow.goal?.trim() && nicheText().trim().length >= 3;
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
    orb.disabled = !ready || !hasSearchSetup() || !kinds.length || submitting || !!homeJob;
    S.orbMode = "";
    orb.innerHTML = `<span class="orb-halo"></span><span class="orb ${orb.disabled ? "gray" : ""}"><span class="in">${ICON.send}<span class="lbl">Начать поиск</span></span></span>`;
    orb.setAttribute("aria-label", "Начать поиск");
    $("hint").textContent = building ? "Изучаем ваш канал или нишу…" : ready ?
      (!hasSearchSetup() ? "Заполните цель и описание ниши в настройках" : kinds.length ? "Можно начать поиск" : "Выберите, что искать") :
      (channel?.error || "Заполните цель и описание ниши в настройках");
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
      <b>Укажите цель и опишите нишу</b><p class="note">Так мы поймём, кого искать и что вы предлагаете.</p>
      <b>Запустите бесплатный поиск</b><p class="note">Результаты сохранятся в «Результатах».</p>
      <b>Напишите выбранному человеку</b><p class="note">${S.me.search_flow.free ?
        "Сообщения сейчас бесплатны." : "На первое сообщение расходуется одно оплаченное сообщение."}</p>
      </div>${button("introNext", "Продолжить")}${button("introSkip", "Пропустить", "soft")}`, false);
    $("introNext").onclick = () => { remember("onboarding", true); homeFilters(); };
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
    const audience = choices("people_mode", "Кого искать", [["mixed","Запросы и аудитория"],["requests","Запросы"],["audience","Аудитория"]], config.people_mode,
      '<b>Запросы</b> — люди, которые прямо написали, что им нужно что-то подходящее под вашу цель. Например: «Ищу iOS-разработчика».<br><b>Аудитория</b> — люди, которые пишут в тематических сообществах или состоят в них, но не публиковали подходящего запроса.') +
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
    const sourceFields = (groups ? city : "") + minimum + last + (groups ? "" :
      toggle("comments_only", "Есть комментарии", "Ищем каналы с комментариями под недавними постами."));
    return `<section class="card filter-section" data-filter-section="${mode}">
      <h2>${feedLabels[mode]}</h2>${people ? audience : sourceFields}${advanced}</section>`;
  }

  function filters(selection, focusName, fromHome = false) {
    const kinds = Array.isArray(selection) ? selection : [selection];
    const configs = kinds.map(configFor);
    filtersFromHome = fromHome;
    open("filters");
    const body = configs.map(config => filterSection(config.kind, config)).join("");
    const goal = `<label class="search-field search-goal">Цель поиска<textarea name="search-goal" maxlength="600" required rows="3" placeholder="Например: найти компании, которые ищут разработчика приложения">${esc(S.me.search_flow.goal || "")}</textarea><small>Кого хотите найти и зачем?</small></label>`;
    const niche = `<label class="search-field search-goal">Описание ниши<textarea name="search-niche" maxlength="300" minlength="3" required rows="3" placeholder="Например: разрабатываю iOS-приложения для малого бизнеса">${esc(nicheText())}</textarea><small>Чем вы занимаетесь или что предлагаете?</small></label>`;
    display(fromHome ? "Настройки поиска" : `Фильтры · ${feedLabels[selection]}`,
      `<form id="searchFilters" class="search-stack filter-form">${goal}${niche}<p class="note search-check-note">Показываем результаты после проверки. Обязательные условия не меняем.</p>${body}<p class="err" id="searchGoalError" role="alert"></p><button type="submit" class="btn primary filter-save">Сохранить настройки</button></form>`);
    const form = $("searchFilters");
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
      if (form.reportValidity && !form.reportValidity()) return;
      const data = new FormData(form);
      const goalValue = String(data.get("search-goal") || "").trim();
      const nicheValue = String(data.get("search-niche") || "").trim();
      const errorBox = $("searchGoalError");
      errorBox.textContent = "";
      if (!goalValue || nicheValue.length < 3) {
        errorBox.textContent = "Заполните цель поиска и описание ниши";
        form.elements.namedItem(!goalValue ? "search-goal" : "search-niche")?.focus();
        return;
      }
      if (goalValue !== (S.me.search_flow.goal || "") || nicheValue !== nicheText()) {
        const submit = form.querySelector('[type="submit"]');
        if (submit.disabled) return;
        submit.disabled = true;
        try {
          const saved = await api("search-setup", "POST", {goal:goalValue, niche:nicheValue});
          S.me.channel = saved.channel;
          Object.assign(S.me.search_flow, {goal:saved.goal, group_defaults:saved.group_defaults});
          homeNotice = "";
          ++feedEpoch;
          homeCountsRequest = null; homeCountsKey = null; homeCountsPending = null; homeCounts = null;
        } catch (error) {
          errorBox.textContent = error.message;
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
    if (S.tab !== "home") return;
    const job = homeJob;
    $("orb").hidden = !!job;
    const figure = $("homeSearchRadar");
    figure.hidden = !job;
    if (job) {
      // Не перезапускаем вращение от опроса или паузы между проходами.
      const visualPhase = job.phase === "waiting" ? "running" : job.phase;
      if (figure.dataset.phase !== visualPhase) figure.dataset.phase = visualPhase;
      const cancel = $("homeSearchCancel");
      cancel.disabled = !job.id || job.canceling;
      cancel.onclick = cancelHomeSearch;
      const message = job.error || (job.canceling ? "Отменяем поиск…" : job.phase === "waiting" ?
        (job.count ? `Ожидаем следующий раунд · найдено ${fmt(job.count)}` : "Ожидаем следующий раунд") :
        job.phase === "running" ? (job.count ? `Уже найдено ${fmt(job.count)} · в «Результатах»` : "Идёт поиск") :
        job.phase === "queued" ? "В очереди" : "Запускаем поиск…");
      if ($("hint").textContent !== message) $("hint").textContent = message;
    } else if (homeNotice) $("hint").textContent = homeNotice;
  }

  function endHomeSearch(job, message) {
    if (homeJob !== job) return;
    clearTimeout(job.timer);
    homeJob = null;
    homeNotice = message;
    if (S.tab === "home") renderHome();
    updateHomeCounts(true, true);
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
    job.hasRun ||= running || count > 0;
    job.phase = running ? "running" : job.hasRun ? "waiting" : "queued";
    job.count = count;
    const revision = rows.map(r => `${r.kind}:${r.count}`).sort().join(";");
    if (job.revision !== revision) {
      const alreadyFound = count > 0 || job.revision !== undefined;
      job.revision = revision;
      updateHomeCounts(true, alreadyFound);
    } else if (S.tab === "home") updateHomeCounts();
    if (!job.canceling) job.error = "";
    return true;
  }

  async function pollHomeSearch(job) {
    if (homeJob !== job || !job.id || job.polling || document.hidden) return;
    clearTimeout(job.timer);
    job.polling = true;
    try {
      const {items} = await api("search-batches/" + job.id);
      applyProgress(job, items);
    } catch {
      job.error = "Не удалось обновить статус. Повторяем…";
    } finally {
      job.polling = false;
      if (homeJob === job) {
        renderHomeSearch();
        if (!document.hidden) job.timer = setTimeout(() => pollHomeSearch(job), SEARCH_POLL_MS);
      }
    }
  }

  function onTabChanged(previous) {
    if (!S.me?.search_flow || document.hidden || previous === S.tab) return;
    if (S.tab === "home") updateHomeCounts(true);
    if (homeJob) pollHomeSearch(homeJob);
  }

  if (typeof document !== "undefined") document.addEventListener?.("visibilitychange", () => {
    if (!S.me?.search_flow) return;
    if (document.hidden) {
      if (homeJob) clearTimeout(homeJob.timer);
    } else onTabChanged();
  });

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
    if (S.tab !== "home" || S.me.channel?.status !== "ready" || !hasSearchSetup() || submitting || homeJob || !kinds.length) return;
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
    } finally { submitting = false; if (S.tab === "home") renderHome(); }
  }

  function status(row) {
    if (row.status === "queued") return "В очереди";
    if (row.status === "running") return "Идёт поиск";
    if (row.status === "failed") return "Поиск не удался";
    if (row.status === "canceled") return "Поиск отменён";
    return "Найдено " + row.count;
  }

  async function exportResults(kind, visible) {
    if (!visible.length) return;
    const {items} = await api("search-export/" + kind);
    if (!items.length) { toast("Нет результатов для экспорта"); return; }
    const people = kind === "people";
    const columns = [people ? "Имя" : "Название", "Ник", "Описание"];
    if (!people) columns.push(kind === "groups" ? "Участники" : "Подписчики");
    columns.push("Ссылка");
    const rows = items.map(item => [item.name, item.username, item.description,
      ...(people ? [] : [item.members]), item.url]);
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
    const state = currentFeed();
    const active = () => S.tab === "collections" && step === "collections" && epoch === feedEpoch && currentFeed() === state;
    function paint(body, rows = []) {
      display("Результаты", body, false, `<button type="button" class="search-action search-export" id="searchExport"
        ${rows.length ? "" : "disabled"}><span>Экспорт</span></button>`);
      const kind = feedKind;
      $("searchExport").onclick = () => exportResults(kind, rows).catch(() => toast("Не удалось экспортировать результаты"));
    }
    const cached = state.snapshot;
    if (!cached) paint('<p class="note">Загружаем результаты…</p>');
    try {
      let feed = cached || await readFeed();
      if (!active()) return;
      let selecting = false;
      const picked = new Set();
      const expanded = new Set();
      const limit = 10;
      function render() {
        const isGroup = feedKind === "groups";
        const rows = feed[feedKind] || [];
        const groupStats = feed.group_stats;
        const reasonLabels = {topic:"тема", goal:"цель не подтверждена", excluded:"исключения", city:"город", size:"размер", activity:"давность", spam:"спам", access:"нет доступа"};
        const reasons = Object.entries(reasonLabels).filter(([k]) => groupStats?.misses?.[k]).map(([k,label]) => `${label} — ${fmt(groupStats.misses[k])}`).join(" · ");
        const statsNote = isGroup ? `${groupStats?.failed ? '<p class="note">Последний поиск чатов не удалось выполнить.</p>' : groupStats ? `<p class="note">Последний поиск: кандидатов на проверку — ${fmt(groupStats.checked)}${reasons ? ` · Отсев: ${reasons}` : ""}${groupStats.search_errors ? ` · Ошибок запросов: ${fmt(groupStats.search_errors)}` : ""}</p>` : ""}` : "";
        const channel = S.me.channel;
        const title = channel?.kind === "channel" ? "@" + channel.handle : channel?.handle;
        const tabs = Object.entries(feedLabels).map(([kind, label]) => `
          <button type="button" data-feed-kind="${kind}" class="${kind === feedKind ? "on" : ""}"
            aria-pressed="${kind === feedKind}">${label} ${fmt(((state.snapshot || feed)[kind] || []).length)}</button>`).join("");
        const eligible = rows.flatMap((item, i) => feedKind === "people" && !item.conversation_id && (!item.outreach || item.outreach === "new") ? [i] : []);
        const controls = eligible.length ? `<div class="people-toolbar"><span>${selecting ? "Кому написать" : "Люди по вашей нише"}</span>
          ${selecting ? (eligible.length <= limit ? `<button class="people-action" id="outreachAll" type="button">Выбрать всех</button>` : `<small>До ${limit} за раз</small>`) :
            '<button class="people-action" id="outreachSelect" type="button">Выбрать</button>'}</div>` : "";
        const cards = rows.map((item, idx) => {
          if (feedKind === "people") {
            const action = item.conversation_id ? `<button type="button" class="search-action" data-outreach-chat="${idx}"><span>Диалог</span></button>` :
              eligible.includes(idx) ? (selecting ? `<input type="checkbox" class="outreach-check" data-outreach-pick="${idx}" aria-label="Выбрать: ${esc(item.name)}" ${picked.has(idx) ? "checked" : ""}>` :
                `<button type="button" class="search-action" data-feed-recipient="${idx}"><span>Написать</span></button>`) :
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
          ${statsNote}${controls}${cards || `<div class="card empty"><b>Пока ничего не найдено</b>Результаты этого типа появятся после поиска.</div>`}
          ${selecting && feedKind === "people" ? `<div class="outreach-footer card" aria-label="Действия с выбранными людьми">
            <button class="people-action" id="outreachCancelSelection" type="button">Отмена</button>
            <span id="outreachPickedCount" aria-live="polite"></span>
            <button class="btn primary" id="outreachCompose" type="button">Написать</button></div>` : ""}`, rows);
        const area = $("searchFlowScreen");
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
      function applySnapshot(next) {
        if (!active()) return;
        const area = $("searchFlowScreen");
        // Номера на вкладках обновляются даже когда нельзя менять карточки под открытой формой.
        area.querySelectorAll("[data-feed-kind]").forEach(el => {
          const kind = el.dataset.feedKind;
          const text = `${feedLabels[kind]} ${fmt((next[kind] || []).length)}`;
          if (el.textContent !== text) el.textContent = text;
        });
        if (selecting || S.layer || document.activeElement?.closest?.('[data-feedback]')) return;
        const changed = JSON.stringify(next[feedKind]) !== JSON.stringify(feed[feedKind]) ||
          (feedKind === "groups" && JSON.stringify(next.group_stats) !== JSON.stringify(feed.group_stats));
        const keys = new Set([...expanded].map(i => feed.people[i]).filter(Boolean).map(x => `${x.search_id}:${x.id}`));
        feed = next;
        expanded.clear();
        feed.people.forEach((x, i) => { if (keys.has(`${x.search_id}:${x.id}`)) expanded.add(i); });
        if (changed) { const scroll = area.scrollTop; render(); area.scrollTop = scroll; }
      }
      render();
      state.onSnapshot = applySnapshot;
      async function refreshLiveFeed() {
        if (!active()) return;
        if (!document.hidden) {
          if (state.snapshot !== feed) applySnapshot(state.snapshot);
          if (state.snapshot.search_active || homeJob || initialRefresh) {
            initialRefresh = false;
            try { await readFeed(true); } catch { /* Оставляем последний успешный снимок. */ }
          }
        }
        if (active() && (state.snapshot.search_active || homeJob || state.snapshot !== feed || initialRefresh)) {
          setTimeout(refreshLiveFeed, SEARCH_POLL_MS);
        }
      }
      let initialRefresh = !!cached;
      if (cached) void refreshLiveFeed();
      else if (feed.search_active || homeJob) setTimeout(refreshLiveFeed, SEARCH_POLL_MS);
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
          ${people ? `<button type="button" class="search-action" data-recipient="${item.id}"><span>Написать</span></button>` : ""}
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

  function composeRecipients(recipients, draft = "") {
    if (!recipients.length) return;
    const free = S.me.search_flow.free;
    const count = recipients.length;
    const last = load("outreach:last");
    const example = S.me.channel?.text || "Здравствуйте! Увидел ваш запрос в Telegram. Он ещё актуален? Если да, могу рассказать, чем помочь.";
    const sheet = $("sheetBody");
    openSheet("search-message");
    const names = count === 1
      ? `<p class="outreach-recipient">Кому <strong>${esc(recipients[0].name)}</strong></p>`
      : `<details class="outreach-recipients"><summary>${count} получател${count < 5 ? "я" : "ей"}</summary>
        <ul>${recipients.map(r => `<li>${esc(r.name)}</li>`).join("")}</ul></details>`;
    sheet.innerHTML = `<section class="outreach-editor" aria-labelledby="outreachTitle">
      <header class="outreach-editor-heading"><h2 id="outreachTitle">${count === 1 ? "Первое сообщение" : "Новое сообщение"}</h2>
        <button class="search-action" id="outreachCancel" type="button" aria-label="Закрыть редактор"><span aria-hidden="true">×</span></button></header>
      ${names}
      <label class="outreach-label" for="outreachText">Сообщение</label>
      <textarea id="outreachText" maxlength="1000" rows="4" aria-describedby="outreachTextHint" placeholder="Напишите сообщение…"></textarea>
      <div class="outreach-tools"><span id="outreachTextHint">Минимум 10 символов</span>
        <button class="people-action" id="outreachExample" type="button">${last ? "Вставить прошлый текст" : "Вставить пример"}</button>
        <button class="people-action" id="outreachClear" type="button" hidden>Очистить</button></div>
      ${count > 1 ? '<p class="note">Один и тот же текст для всех получателей.</p>' : ""}
      ${free ? "" : `<p class="note">Нужно отправок: ${count}. <span id="outreachBalance">Доступно: ${Number(S.me.search_flow.balance) || 0}</span>. Если сообщение не уйдёт, отправка вернётся на баланс.</p>`}
      <p class="err" id="outreachError" role="alert" hidden></p></section>`;
    const field = $("outreachText"), err = $("outreachError");
    const insert = $("outreachExample"), clear = $("outreachClear");
    field.value = draft;
    let sending = false;
    const shortage = () => free ? 0 : Math.max(0, count - (Number(S.me.search_flow.balance) || 0));
    const topup = () => {
      const saved = field.value;
      return openTopup({minimum: shortage(), resume: () => composeRecipients(recipients, saved),
        active: () => field.isConnected && S.layer === "search-message"});
    };
    const confirm = () => {
      const length = field.value.trim().length;
      insert.hidden = !!field.value;
      clear.hidden = !field.value;
      $("outreachTextHint").textContent = length < 10 ? "Минимум 10 символов" : `${field.value.length} / 1000`;
      if (!free) $("outreachBalance").textContent = `Доступно: ${Number(S.me.search_flow.balance) || 0}`;
      if (shortage()) setMain("Пополнить баланс", topup, {enabled: !sending});
      else setMain(count === 1 ? "Отправить" : count === 2 ? "Отправить двоим" : `Отправить ${count} получателям`, send,
        {enabled: !sending && length >= 10});
    };
    async function send() {
      const text = field.value.trim();
      if (sending || text.length < 10 || shortage()) return;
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
        if (!free && error.status === 402) {
          S.me.search_flow.balance = Number.isSafeInteger(error.data?.balance) ? error.data.balance : 0;
        }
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
    insert.onclick = () => { if (!sending && !field.value) { field.value = (last || example).slice(0, 1000); field.focus(); confirm(); } };
    clear.onclick = () => { if (!sending) { field.value = ""; field.focus(); confirm(); } };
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

  return { renderHome, start, onboarding, openProject, collections, canGoBack, activeTab, back, onTabChanged };
})();
