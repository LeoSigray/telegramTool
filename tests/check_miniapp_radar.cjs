const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require('node:path').join(__dirname, '../api/static/miniapp-search.js'), 'utf8');

function fixture(config, api) {
  const nodes = new Map(), timers = [];
  const $ = id => {
    if (!nodes.has(id)) nodes.set(id, {setAttribute() {}, querySelectorAll: () => []});
    return nodes.get(id);
  };
  const S = {tab: 'home', me: {channel: {status: 'ready'}, user: {id: 1}, search_flow: {free: true}}};
  const ctx = {S, api, $, ICON: {}, esc: String, fmt: String, syncBack() {}, toast() {},
    showTab(tab) { S.tab = tab; }, setTimeout(fn) { timers.push(fn); },
    localStorage: {getItem: () => JSON.stringify(config)}};
  const flow = vm.runInNewContext(source + '\nSearchFlow', ctx);
  return {flow, $, S, timers, html: () => $('searchFlowScreen').innerHTML};
}

test('тап сразу открывает радар, затем видны очередь, поиск и фактические результаты', async () => {
  let accept;
  const states = [{status: 'queued'}, {status: 'running'}, {status: 'done', items: []}];
  const fx = fixture({kind: 'people'}, (path, method) => method === 'POST' ? new Promise(r => { accept = r; }) :
    Promise.resolve({id: 7, kind: 'people', ...states.shift()}));
  fx.flow.renderHome();
  assert.match(fx.$('orb').innerHTML, /Начать поиск/);
  const action = fx.flow.start();
  assert.equal(fx.S.tab, 'search');
  assert.match(fx.html(), /search-radar/);
  accept({id: 7}); await action;
  assert.match(fx.html(), /В очереди/);
  await fx.timers.shift()();
  assert.match(fx.html(), /data-phase="running"/);
  await fx.timers.shift()();
  assert.match(fx.html(), /Ничего не нашли/);
  assert.doesNotMatch(fx.html(), /data-phase="running"/);
});

test('без настроек радар предлагает выбор, не отправляя запрос', async () => {
  const fx = fixture(null, () => assert.fail('не должен запускать поиск'));
  await fx.flow.start();
  assert.match(fx.html(), /search-radar/);
  assert.match(fx.html(), /Выбрать, что искать/);
});

test('ответ на запуск не возвращает пользователя на радар после ухода', async () => {
  let accept;
  const fx = fixture({kind: 'people'}, (path, method) => {
    assert.equal(method, 'POST'); return new Promise(r => { accept = r; });
  });
  const action = fx.flow.start();
  fx.S.tab = 'collections';
  accept({id: 7}); await action;
  assert.equal(fx.S.tab, 'collections');
  assert.equal(fx.timers.length, 0);
});
