const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../api/static/miniapp-search.js'), 'utf8');
function fixture(saved = {}) {
  const store = new Map(Object.entries(saved));
  const S = {me:{user:{id:1},channel:{kind:'topic',handle:'iOS'},search_flow:{}}};
  const flow = vm.runInNewContext(source.replace('return { renderHome,', 'return { configFor, weightFields, bindWeights, groupWeights, groupRank, sourceEvidence, sortGroups, filterSection, renderHome,') + '\nSearchFlow', {
    S, esc: x => String(x).replaceAll('<','&lt;').replaceAll('"','&quot;'), fmt:String,
    localStorage:{getItem:key => JSON.stringify(store.get(key) ?? null), setItem:(key,value)=>store.set(key,JSON.parse(value))}
  });
  return {flow,store};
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
test('legacy weights survive saving unrelated settings until explicit sort change', () => {
  const key = 'mini-search:1:groups:["topic","iOS","weights"]';
  const {flow,store} = fixture({[key]:[0,17,83]});
  const select = {value:'topic'};
  const save = flow.bindWeights({querySelector:()=>select,reportValidity:()=>true});
  assert.equal(save(),true);
  assert.deepEqual(store.get(key),[0,17,83]);
  select.value='fresh'; select.onchange(); save();
  assert.deepEqual(Array.from(flow.groupWeights()),[40,50,10]);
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
test('fresh and large sorts honor their labels with unknown values last', () => {
  const {flow} = fixture();
  const now = Date.parse('2026-01-05');
  const rows = [{name:'old',topic_score:1,members:100,last_activity:'2026-01-01'}, {name:'new',topic_score:.6,members:10,last_activity:'2026-01-04'}, {name:'unknown',topic_score:1}];
  const names = mode => Array.from(flow.sortGroups(rows,mode,[75,25,0],now),x=>x.name);
  assert.deepEqual(names('fresh'),['new','old','unknown']);
  assert.deepEqual(names('big'),['old','new','unknown']);
  assert.deepEqual(Array.from(rows,x=>x.name),['old','new','unknown']);
});
test('sorting presents plain choices, never a numeric weighting control', () => {
  const {flow} = fixture();
  const html = flow.weightFields();
  assert.match(html, /По соответствию/);
  assert.match(html, /Сначала свежие/);
  assert.match(html, /Сначала крупные/);
  assert.doesNotMatch(html, /data-group-weight|type="number"|Доли|Свой|%/);
});
