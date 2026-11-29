const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const code = fs.readFileSync(path.join(__dirname, '../api/static/miniapp-search.js'), 'utf8');
const esc = x => String(x).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;');
const flow = vm.runInNewContext(code.replace('return { renderHome,', 'return { personEvidence, feedbackFields, renderHome,') + '\nSearchFlow', {
  esc, fmt: String, when: () => 'сегодня', fetch: () => {throw Error('Unexpected network');}
});
const rows = [
  {title: '<Чат>', url: 'https://t.me/public_chat', activity: true, confirmed_membership: false, scope: 'source'},
  {title: 'Канал', url: 'https://t.me/public_channel', activity: false, confirmed_membership: true, scope: 'discussion'},
];
test('collapsed native details contain public links and truthful labels for requests and audience', () => {
  for (const kind of ['activity', 'request']) {
    const html = flow.personEvidence({kind, quote:'Не терять цитату', communities:rows, communities_unavailable:1}, 0, false);
    assert.match(html, /<details class="person-communities">/);
    assert.match(html, /Целевых сообществ: <b>3<\/b>/);
    assert.match(html, /&lt;Чат>/);
    assert.match(html, /Писал/);
    assert.match(html, /Участие в обсуждении подтверждено/);
    assert.match(html, /Закрытые или недоступные: 1/);
    if (kind === 'request') assert.match(html, /Не терять цитату/);
  }
});
test('single saved public source is visible immediately; legacy counters never create list', () => {
  const feedback = flow.feedbackFields({result_key:'abc',feedback:{suitable:false,reason:'<не подходит>'}}, 0);
  assert.match(feedback, /Подходит/);
  assert.match(feedback, /Не подходит/);
  assert.match(feedback, /&lt;не подходит>/);
  const html = flow.personEvidence({kind:'activity', communities:rows.slice(0,1), communities_unavailable:0}, 1, false);
  assert.doesNotMatch(html, /<details/);
  assert.match(html, /https:\/\/t.me\/public_chat/);
  assert.doesNotMatch(html, /Участие.*подтверждено/);
  const old = flow.personEvidence({kind:'activity', target_communities:5}, 2, false);
  assert.match(old, /Список сообществ не сохранён/);
  assert.doesNotMatch(old, /<a /);
});
test('private and unsafe URLs cannot create community links or leak titles', () => {
  const html = flow.personEvidence({kind:'activity', communities:[{title:'secret',url:'https://t.me/c/999',activity:true}, {title:'evil',url:'javascript:alert(1)',confirmed_membership:true}], communities_unavailable:0}, 0, false);
  assert.doesNotMatch(html, /secret|evil|javascript:|t.me\/c\//);
  assert.match(html, /Закрытые или недоступные: 2/);
});
if (process.env.COMMUNITY_PREVIEW) {
  const style = fs.readFileSync(path.join(__dirname, '../api/miniapp.html'), 'utf8').match(/<style>([\s\S]*?)<\/style>/)[1];
  fs.writeFileSync(process.env.COMMUNITY_PREVIEW, `<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><style>${style}</style><main style="max-width:390px;margin:auto;padding:16px"><h2>Демо · не реальные люди</h2>${['activity','request'].map(kind=>`<article class="card search-person">${flow.personEvidence({kind,quote:'Ищу специалиста для проекта',communities:rows,communities_unavailable:1},0,false)}</article>`).join('')}<article class="card">${flow.personEvidence({kind:'activity',target_communities:5},2,false)}</article></main>`);
}
