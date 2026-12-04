const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require('node:path').join(__dirname, '../api/static/miniapp-search.js'), 'utf8');

function fixture(config, api, feed = () => Promise.resolve({people:[],groups:[],channels:[]})) {
  const nodes = new Map(), timers = [];
  const $ = id => {
    if (!nodes.has(id)) nodes.set(id, {dataset: {}, setAttribute() {}, querySelector: () => null, querySelectorAll: () => []});
    return nodes.get(id);
  };
  const S = {tab: 'home', me: {channel: {status:'ready', kind:'topic',handle:'Разработка iOS'}, user: {id: 1}, search_flow: {free:true, goal:'Найти работодателей'}}};
  const ctx = {S, api: (path, ...args) => path === "search-feed" ? feed() : api(path, ...args), $, document:{getElementById:$}, ICON: {}, esc: String, fmt: String, initials: name => name?.[0] || '', syncBack() {}, toast() {},
    showTab(tab) { S.tab = tab; }, setTimeout(fn) { timers.push(fn); return fn; },
    clearTimeout(fn) { const i = timers.indexOf(fn); if (i !== -1) timers.splice(i, 1); },
    localStorage: {getItem: () => JSON.stringify(config)}};
  const flow = vm.runInNewContext(source + '\nSearchFlow', ctx);
  return {flow, $, S, timers, html: () => $('searchFlowScreen').innerHTML};
}

test('тап сразу открывает радар, затем видны очередь, поиск и фактические результаты', async () => {
  let accept;
  const states = [{status: 'queued'}, {status: 'running'}, {status: 'done', items: []}];
  const fx = fixture({kind: 'people'}, (path, method) => method === 'POST' ? new Promise(r => { accept = r; }) :
    Promise.resolve({items:[{kind:'people',count:0,...states.shift()}]}));
  fx.flow.renderHome();
  assert.match(fx.$('orb').innerHTML, /Начать поиск/);
  for (const name of ['Люди', 'Чаты', 'Каналы']) assert.match(fx.$('searchHomeTypes').innerHTML, new RegExp(name));
  const action = fx.flow.start();
  assert.equal(fx.S.tab, 'home');
  assert.equal(fx.$('homeSearchRadar').hidden, false);
  assert.equal(fx.$('orb').hidden, true);
  assert.equal(typeof accept, 'function');
  assert.doesNotMatch(fx.html() || "", /radarRun/);
  accept({id: 7}); await action;
  assert.match(fx.$('hint').textContent, /В очереди/);
  await fx.timers.shift()();
  assert.equal(fx.$('homeSearchRadar').dataset.phase, 'running');
  await fx.timers.shift()();
  assert.match(fx.$('hint').textContent, /Ничего не нашли/);
  assert.equal(fx.$('homeSearchRadar').hidden, true);
});

test('три счётчика обновляются по опубликованным карточкам до завершения поиска', async () => {
  let published = {people:[{}], groups:[{}], channels:[{}]};
  let progress = [0, 0, 0];
  const fx = fixture({kinds:['people','groups','channels']}, (_path, method) => Promise.resolve(method === 'POST' ? {id: 7} :
    {items:Object.keys(published).map((kind, i) => ({kind, count:progress[i], status:'running'}))}),
    () => Promise.resolve(published));
  fx.flow.renderHome();
  await fx.flow.start();
  published = {people:[{}, {}, {}], groups:[{}, {}], channels:[{}, {}, {}, {}]};
  progress = [2, 1, 3];
  await fx.timers.shift()();
  await new Promise(setImmediate);
  assert.equal(fx.$('home-count-people').textContent, '3 в базе');
  assert.equal(fx.$('home-count-groups').textContent, '2 в базе');
  assert.equal(fx.$('home-count-channels').textContent, '4 в базе');
  assert.match(fx.$('hint').textContent, /Уже найдено 6/);
});

test('результаты и главная используют один сетевой запрос при переключении', async () => {
  let calls = 0, resolve;
  const fx = fixture({kind:'people'}, () => assert.fail('только чтение ленты'), () => {
    calls++;
    return new Promise(r => { resolve = r; });
  });
  fx.flow.renderHome();
  fx.S.tab = 'collections';
  const open = fx.flow.collections();
  assert.equal(calls, 1);
  resolve({people:[],groups:[],channels:[]});
  await open;
  fx.S.tab = 'home';
  fx.flow.renderHome();
  assert.equal(fx.$('home-count-people').textContent, '0 в базе');
});

test('один ответ обновляет счётчики главной и результатов даже при открытой форме', async () => {
  const make = (n, kind) => Array.from({length:n}, (_, i) => ({name:`${kind} ${i}`, outreach:'reserved'}));
  const first = {people:make(36,'people'), groups:[], channels:make(5,'channels'), search_active:true};
  const latest = {...first, groups:make(2,'groups'), channels:make(6,'channels')};
  let requests = 0, release;
  const fx = fixture({kinds:['people','groups','channels']}, () => assert.fail('без запуска поиска'), () =>
    ++requests === 1 ? Promise.resolve(first) : new Promise(resolve => { release = resolve; }));
  fx.flow.renderHome();
  await new Promise(setImmediate);
  assert.equal(fx.$('home-count-groups').textContent, '0 в базе');
  const tabs = Object.keys(latest).slice(0, 3).map(feedKind => ({dataset:{feedKind}}));
  fx.$('searchFlowScreen').querySelectorAll = selector => selector === '[data-feed-kind]' ? tabs : [];
  fx.S.tab = 'collections';
  await fx.flow.collections();
  fx.S.layer = 'search-message';
  release(latest);
  await new Promise(setImmediate);
  assert.deepEqual(tabs.map(tab => tab.textContent), ['Люди 36','Чаты 2','Каналы 6']);
  assert.equal(fx.$('home-count-groups').textContent, '2 в базе');
  assert.equal(fx.$('home-count-channels').textContent, '6 в базе');
  assert.match(fx.html(), /Люди 36/);
});

test('если результат опубликовали во время старого GET, сразу запрашивается новая лента', async () => {
  const first = {people:[],groups:[],channels:[]};
  let count = 0, fetches = 0, release;
  const fx = fixture({kind:'groups'}, (_path, method) => Promise.resolve(method === 'POST' ? {id:7} :
    {items:[{kind:'groups',count,status:'running'}]}), () => {
    fetches++;
    if (fetches === 1) return new Promise(resolve => { release = resolve; });
    return Promise.resolve({...first,groups:[{}, {}]});
  });
  fx.flow.renderHome();
  await fx.flow.start();
  count = 2;
  await fx.timers.shift()();
  assert.equal(fetches, 1);
  release(first);
  await new Promise(setImmediate);
  assert.equal(fetches, 2);
  assert.equal(fx.$('home-count-groups').textContent, '2 в базе');
});

test('можно выбрать больше десяти, а выбрать всех отмечает только доступных людей', async () => {
  const people = Array.from({length: 70}, (_,id) => ({id, search_id: 7, name:`Человек ${id}`, outreach:'new'}));
  people[0].outreach = 'sent';
  people[1].outreach = 'reserved';
  people[2].outreach = 'failed';
  people[3].conversation_id = 42;
  const fx = fixture({kind:'people'}, () => assert.fail('выбор не отправляет сообщение'),
    () => Promise.resolve({people, groups:[], channels:[]}));
  fx.S.tab = 'collections';
  await fx.flow.collections();
  fx.$('outreachSelect').onclick();
  assert.match(fx.html(), /id="outreachAll"[^>]*>Выбрать всех/);
  assert.equal(fx.$('outreachPickedCount').textContent, '0 из 66');
  const checks = [...fx.html().matchAll(/data-outreach-pick="(\d+)"/g)].map(m => ({dataset:{outreachPick:m[1]}, checked:false}));
  fx.$('searchFlowScreen').querySelectorAll = selector => selector === '[data-outreach-pick]' ? checks : [];
  fx.$('outreachAll').onclick();
  assert.equal(fx.$('outreachPickedCount').textContent, '66 из 66');
  assert.deepEqual(checks.filter(c => c.checked).map(c => Number(c.dataset.outreachPick)), Array.from({length:66}, (_,i) => i+4));
  fx.$('outreachAll').onclick();
  assert.equal(fx.$('outreachPickedCount').textContent, '0 из 66');
  assert.equal(fx.$('outreachCompose').disabled, true);
});

test('скрытый радар не меняет фазу на каждом ответе, а дома показывает свежий статус', async () => {
  const phases = ['running', 'queued'];
  const fx = fixture({kind:'people'}, (_path, method) => Promise.resolve(method === 'POST' ? {id:7} :
    {items:[{kind:'people',status:phases.shift(),count:1}]}));
  await fx.flow.start();
  fx.S.tab = 'collections';
  const phase = fx.$('homeSearchRadar').dataset.phase;
  await fx.timers.shift()();
  assert.equal(fx.$('homeSearchRadar').dataset.phase, phase);
  fx.S.tab = 'home'; fx.flow.renderHome();
  assert.match(fx.$('hint').textContent, /следующий раунд/);
});

test('остановка по качеству объясняет необходимость уточнить цель', async () => {
  const fx = fixture({kind:'people'}, (path, method) => Promise.resolve(method === 'POST' ? {id:7} :
    {items:[{kind:'people',status:'failed',count:0,reason:'review_goal'}]}));
  await fx.flow.start();
  assert.match(fx.$('hint').textContent, /Уточните цель/);
});

test('без настроек радар предлагает выбор, не отправляя запрос', async () => {
  const fx = fixture(null, () => assert.fail('не должен запускать поиск'));
  fx.flow.renderHome();
  assert.equal(fx.$('orb').disabled, true);
  await fx.flow.start();
  assert.equal(fx.S.tab, 'home');
  fx.$('home-kind-channels').onclick();
  assert.equal(fx.$('orb').disabled, false);
  fx.$('searchSetupBtn').onclick();
  assert.match(fx.html(), /Минимум подписчиков/);
  assert.match(fx.html(), /Цель поиска/);
  fx.flow.back();
  assert.equal(fx.S.tab, 'home');
  assert.match(fx.$('searchHomeTypes').innerHTML, /id="home-kind-channels"[^>]+aria-pressed="true"/);
  fx.$('home-kind-channels').onclick();
  assert.equal(fx.$('orb').disabled, true);
});

test('ответ на запуск не возвращает пользователя на радар после ухода', async () => {
  let accept;
  const fx = fixture({kind: 'people'}, (path, method) => {
    if (method === 'POST') return new Promise(r => { accept = r; });
    return Promise.resolve({items:[{kind:'people',status:'queued',count:0}]});
  });
  const action = fx.flow.start();
  fx.S.tab = 'collections';
  accept({id: 7}); await action;
  assert.equal(fx.S.tab, 'collections');
  assert.equal(fx.timers.length, 1);
});

test('несколько типов уходят одной задачей, отмена остаётся на главной', async () => {
  let request;
  const fx = fixture(null, (path, method, body) => {
    if (path === 'search-batches') { request = body; return Promise.resolve({id: 7}); }
    const status = path.endsWith('/cancel') ? 'canceled' : 'running';
    return Promise.resolve({items:[{kind:'people',status,count:0},{kind:'channels',status,count:0}]});
  });
  fx.flow.renderHome();
  fx.$('home-kind-people').onclick();
  fx.$('home-kind-channels').onclick();
  await fx.flow.start();
  assert.equal(JSON.stringify(request.searches.map(x=>x.kind)), '["people","channels"]');
  assert.equal(fx.S.tab,'home');
  assert.equal(fx.$('homeSearchRadar').hidden,false);
  await fx.$('homeSearchCancel').onclick();
  assert.equal(fx.$('homeSearchRadar').hidden,true);
  assert.match(fx.$('hint').textContent,/Поиск отменён/);
});


test('главная показывает онлайн, настройки открывают все выбранные блоки сразу', () => {
  const fx = fixture({kinds:['channels','groups','people']}, () => assert.fail('не должен запускать поиск'));
  fx.flow.renderHome();
  assert.match(fx.$('plaque').innerHTML, /онлайн/);
  assert.equal(fx.$('plaque').hidden, false);
  fx.$('searchSetupBtn').onclick();
  assert.match(fx.html(), /data-filter-section="people"[\s\S]*data-filter-section="groups"[\s\S]*data-filter-section="channels"/);
  assert.doesNotMatch(fx.html(), /id="searchSettingsProject"/);
  assert.match(fx.html(), /<textarea name="search-niche"[^>]*required[^>]*>Разработка iOS/);
  assert.ok(fx.html().indexOf('name="search-goal"') < fx.html().indexOf('name="search-niche"'));
  assert.match(fx.html(), /name="people-people_mode"[\s\S]*<b>Запросы<\/b>[\s\S]*<b>Аудитория<\/b>[\s\S]*Давность прямых запросов/);
  assert.match(fx.html(), /Показываем результаты после проверки\. Обязательные условия не меняем\./);
  assert.match(fx.html(), /name="search-goal"[^>]*required/);
  assert.doesNotMatch(fx.html(), /id="home-filter-/);
});


test('без сохранённой цели поиск не ставится в очередь', async () => {
  const fx = fixture({kind:'people'}, () => assert.fail('не должен запускать поиск'));
  fx.S.me.search_flow.goal = '';
  fx.flow.renderHome();
  assert.equal(fx.$('orb').disabled,true);
  await fx.flow.start();
  assert.match(fx.$('hint').textContent,/цель и описание ниши/);
});

test('любая свежесть не сужает окно чтения до одного дня', async () => {
  let sent;
  const fx = fixture({kind: 'people', freshness_hours: 0}, (path, method, payload) => {
    if (method === 'POST') { sent = payload.searches[0]; return Promise.resolve({id: 7}); }
    return Promise.resolve({items:[{kind:'people', status:'done', count:0}]});
  });
  await fx.flow.start();
  assert.equal(sent.freshness_hours, 0);
  assert.equal(sent.days, 30);
});
