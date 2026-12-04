const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../api/static/miniapp-search.js'), 'utf8');
function fixture(saved = {}, people = []) {
  const store = new Map(Object.entries(saved));
  const S = {tab:"collections",me:{user:{id:1},channel:{kind:'topic',handle:'iOS'},search_flow:{online:3, demo_online:168}}};
  const nodes = new Map(), groups = {dataset:{feedKind:'groups'}};
  const $ = id => {
    if (!nodes.has(id)) nodes.set(id, {dataset:{}, setAttribute(){}, querySelector:()=>null,
      querySelectorAll: selector => selector === '[data-feed-kind]' ? [groups] : []});
    return nodes.get(id);
  };
  const flow = vm.runInNewContext(source.replace('return { renderHome,', 'return { configFor, sourceEvidence, filterSection, renderHome,') + '\nSearchFlow', {
    S, $, document:{getElementById:$}, ICON:{}, syncBack(){}, setTimeout(){}, initials:s=>s[0],
    api:async()=>({people,channels:[],groups:[{name:'Маленький',members:10},{name:'Большой',members:500}],group_stats:{checked:2}}),
    esc: x => String(x).replaceAll('<','&lt;').replaceAll('"','&quot;'), fmt:String,
    localStorage:{getItem:key => JSON.stringify(store.get(key) ?? null), setItem:(key,value)=>store.set(key,JSON.parse(value))}
  });
  return {flow,store,groups,area:$("searchFlowScreen"), $};
}
test('advanced restrictions are collapsed, summarized and retain saved values', () => {
  const {flow} = fixture({'mini-search:1:filters:people':{requests_only:true,min_chats:4,keywords:'iOS',language:'en'}, 'mini-search:1:groups:["topic","iOS","filters"]':{keywords:'iOS',match_min:73,exclude_keywords:'курсы',city:'Казань'}});
  const people = flow.filterSection('people',flow.configFor('people'));
  assert.match(people, /<details class="filter-more">[\s\S]*name="people-min_chats"/);
  assert.match(people, /<summary>Уточнить условия[\s\S]*сообществ от 4/);
  assert.match(people, /name="people-keywords"[^>]*value="iOS"/);
  assert.match(people, /name="people-language"[\s\S]*value="en" selected/);
  assert.equal(flow.configFor('people').people_mode,'requests');
  assert.equal(fixture().flow.configFor('people').people_mode,'mixed');
  const group = flow.filterSection('groups',flow.configFor('groups'));
  assert.match(group, /<details class="filter-more">[\s\S]*name="groups-match_min"[\s\S]*value="73" selected/);
  assert.match(group, /исключить: курсы/);
  assert.doesNotMatch(group, /60%/);
});
test('source evidence contains facts and no numerical relevance score', () => {
  const {flow} = fixture();
  const html = flow.sourceEvidence({topic_score:.83, topic_phrase:'iOS <developer>', last_activity:'2026-01-01T00:00:00Z', members:240});
  assert.match(html,/Почему в результатах/);
  assert.match(html,/iOS &lt;developer>/);
  assert.match(html,/240/);
  assert.match(html,/2026/);
  assert.doesNotMatch(html,/из 100|%|балл|вероятност/);
  assert.match(flow.sourceEvidence({}),/не сохранена|неизвестна/);
});
test('online badge shows only the real count and the online label', () => {
  const {flow,$} = fixture();
  flow.renderHome();
  const text = $('plaque').innerHTML.replace(/<[^>]+>/g, '');
  assert.equal(text, '3 онлайн');
});
test('secondary result actions use compact buttons and keep the original targets', async () => {
  const {flow, area} = fixture({}, [{name:'Первый',outreach:'new'}, {name:'Второй',conversation_id:22}]);
  await flow.collections();
  for (const [target,label] of [['id="searchExport"','Экспорт'],['data-feed-recipient="0"','Написать'],['data-outreach-chat="1"','Диалог']]) {
    assert.match(area.innerHTML, new RegExp(`<button[^>]*class="search-action(?: [^"]*)?"[^>]*${target}[^>]*>\\s*<span>${label}</span></button>`));
  }
  assert.doesNotMatch(area.innerHTML, /class="btn soft search-(?:export|feed-person)"/);
});
test('chat filters have no sorting control', () => {
  const {flow} = fixture();
  const html = flow.filterSection('groups',flow.configFor('groups'));
  assert.doesNotMatch(html, /Сортировка|data-group-preset/);
  assert.match(html, /name="groups-match_min"/);
});
test('chat cards stay in API order even with a legacy sort preset', async () => {
  const {flow, area, groups, store} = fixture({'mini-search:1:groups:["topic","iOS","sort"]':'big'});
  await flow.collections();
  groups.onclick();
  assert.doesNotMatch(area.innerHTML, /Сортировка|data-group-preset/);
  assert.ok(area.innerHTML.indexOf('<b>Маленький</b>') >= 0);
  assert.ok(area.innerHTML.indexOf('<b>Маленький</b>') < area.innerHTML.indexOf('<b>Большой</b>'));
  assert.match(area.innerHTML, /Последний поиск: кандидатов на проверку/);
  assert.match(area.innerHTML, /Почему в результатах/);
  assert.equal(store.get('mini-search:1:groups:["topic","iOS","sort"]'),'big');
});
