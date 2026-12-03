const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../api/static/miniapp-search.js'), 'utf8');
const people = [{id:0,search_id:1,name:'Первый'},{id:1,search_id:1,name:'Второй'}];
const html = fs.readFileSync(path.join(__dirname, '../api/miniapp.html'), 'utf8');
const checkoutCode = html.slice(html.indexOf('async function openTopup('), html.indexOf('/* ── Чаты'));

const dismissCode = html.slice(html.indexOf('function dismissSheet()'), html.indexOf('$("scrim").addEventListener'));

function checkoutFixture(terms, free = false, storage = new Map(), userId = 1) {
  const state = {me:{user:{id:userId},search_flow:{free,balance:0}},tab:'collections'};
  const nodes = {sheetBody:{querySelectorAll:()=>[]},topupReturn:{},topupClose:{},paymentTerms:terms ? {} : null};
  const calls = [];
  let main, callback, status = 'pending', resumed = 0;
  const app = vm.runInNewContext(dismissCode + checkoutCode + '\n({openTopup,pay,dismissSheet})', {
    localStorage:{getItem:k=>storage.get(k)??null,setItem:(k,v)=>storage.set(k,v),removeItem:k=>storage.delete(k)},
    S:state, $:id=>nodes[id], esc:String, fmt:String, plural:()=>'', t:(s, vars={})=>s.replace(/\{(\w+)\}/g, (_,k)=>vars[k] ?? ''), STAR:'', STARS:[], MSG:[], ATTEMPTS:[],
    DEMO:false, ICON:{}, METHOD_ICON:{}, syncBack(){}, toast(){}, hap(){}, mainProgress(){},
    reportPaymentEvent(){}, openSheet:layer=>{state.layer=layer;}, closeSheet:()=>{state.layer=null;},
    setMain:(label, run, opts)=>{main={label,run,opts};}, refreshMe:async()=>{}, setTimeout:fn=>fn(),
    tg:{openInvoice:(link,done)=>{callback=done;}},
    api:async (route, method, body)=>{
      calls.push({route,method,body});
      if (route === 'packs') return {packs:[{id:'p100',messages:100,stars:240},{id:'small',messages:5,stars:20}],methods:[],terms_url:terms};
      if (route === 'invoice') return {link:'test-invoice',payload:'fixture'};
      if (route === 'invoice/fixture') return {status,search_balance:5};
      throw Error(`Неожиданный запрос: ${route}`);
    },
    fetch:()=>Promise.resolve(), AbortController, clearTimeout(){},
  });
  return {app,state,nodes,calls,main:()=>main,resumed:()=>resumed,
    open:()=>app.openTopup({minimum:2,resume:()=>{resumed++;state.layer='search-message';}}),
    setReceipt:server=>{status=server;},
    complete:async (client,server)=>{status=server;callback(client);await new Promise(setImmediate);}};
}

test('чекаут требует согласия и возвращает к черновику только после подтверждения сервера', async () => {
  const terms = 'https://example.test/terms-v1';
  const f = checkoutFixture(terms);
  await f.open();
  assert.equal(f.state.topup.pack,'small');
  assert.equal(f.main().opts.enabled,false);
  await f.app.pay();
  assert.deepEqual(f.calls.map(x=>x.route),['packs']);
  f.nodes.paymentTerms.onchange({target:{checked:true}});
  assert.equal(f.main().opts.enabled,true);
  await f.main().run();
  assert.equal(f.calls[1].body.accepted_terms,terms);
  await f.complete('paid','pending');
  assert.equal(f.resumed(),0);
  assert.equal(f.main().label,'Проверить оплату');
  f.setReceipt('paid');
  await f.main().run();
  assert.equal(f.calls.filter(x=>x.route==='invoice').length,1);
  assert.equal(f.resumed(),1);
  assert.equal(f.state.me.search_flow.balance,5);
  assert.ok(f.calls.every(x=>!x.route.includes('search-outreach')));
});

test('ожидающий счёт закреплён за пользователем после повторного открытия приложения', async () => {
  const terms = 'https://example.test/terms-v1', storage = new Map();
  const first = checkoutFixture(terms, false, storage);
  await first.open();
  first.nodes.paymentTerms.onchange({target:{checked:true}});
  await first.main().run();
  await first.complete('pending','pending');
  assert.match(first.nodes.sheetBody.innerHTML, /Повторно платить не нужно/);
  first.nodes.topupReturn.onclick();
  assert.equal(first.state.layer, 'search-message');
  const other = checkoutFixture(terms, false, storage, 2);
  await other.app.openTopup();
  assert.notEqual(other.main().label, 'Проверить оплату');
  const reopen = checkoutFixture(terms, false, storage);
  await reopen.app.openTopup();
  assert.equal(reopen.main().label, 'Проверить оплату');
  await reopen.main().run();
  assert.equal(reopen.calls.some(x=>x.route==='invoice'), false);
  reopen.setReceipt('paid');
  await reopen.main().run();
  assert.equal(reopen.state.layer, null);
  assert.equal(storage.size, 0);
});

test('отмена счёта позволяет начать новую покупку', async () => {
  const f = checkoutFixture('https://example.test/terms-v1');
  await f.open();
  f.nodes.paymentTerms.onchange({target:{checked:true}});
  await f.main().run();
  await f.complete('cancelled','pending');
  assert.match(f.main().label, /Оплатить/);
  await f.main().run();
  assert.equal(f.calls.filter(x=>x.route==='invoice').length,2);
});

test('без опубликованных условий выставить счёт нельзя', async () => {
  const f = checkoutFixture(null);
  await f.open();
  assert.equal(f.main().opts.enabled,false);
  await f.app.pay();
  assert.deepEqual(f.calls.map(x=>x.route),['packs']);
});

test('в профиле можно сравнить пакеты даже до включения покупки', async () => {
  const f = checkoutFixture('https://example.test/terms-v1', true);
  await f.app.openTopup();
  const html = f.nodes.sheetBody.innerHTML;
  assert.match(html, /Купить попытки/);
  assert.match(html, /одно сообщение одному получателю/);
  assert.match(html, /data-pack="p100"/);
  assert.match(html, /data-pack="small"/);
  assert.match(html, /Telegram Stars/);
  assert.match(html, /Сейчас отправки бесплатны/);
  assert.equal(f.main().opts.enabled, false);
  await f.app.pay();
  assert.deepEqual(f.calls.map(x=>x.route), ['packs']);
});

test('в оплаченном режиме покупки из профиля показывают цену выбранного пакета', async () => {
  const f = checkoutFixture('https://example.test/terms-v1');
  await f.app.openTopup();
  assert.match(f.nodes.sheetBody.innerHTML, /data-pack="small"[^>]+aria-pressed="true"/);
  assert.match(f.main().label, /20/);
  assert.equal(f.main().opts.enabled, false);
  f.nodes.paymentTerms.onchange({target:{checked:true}});
  await f.main().run();
  assert.equal(f.calls[1].body.pack_id, 'small');
  assert.equal(f.calls[1].body.method, 'stars');
});

function fixture({balance=0, free=false, api, recipients=people, last=null, type=true} = {}) {
  const nodes = new Map(), posts = [];
  const $ = id => {
    if (!nodes.has(id)) nodes.set(id, {isConnected:true, focus(){}, value:''});
    return nodes.get(id);
  };
  const S = {me:{user:{id:1},search_flow:{free,balance}},tab:'home'};
  let main, checkout;
  const flow = vm.runInNewContext(source.replace('return { renderHome,', 'return { composeRecipients, renderHome,') + '\nSearchFlow', {
    S, $, esc:String, setMain:(label, run, opts)=>{main={label,run,opts};},
    openSheet:layer=>{S.layer=layer;}, closeSheet:()=>{S.layer=null;},
    openTopup:options=>{checkout=options;}, refreshMe(){}, mainProgress(){}, toast(){},
    localStorage:{getItem:()=>JSON.stringify(last),setItem(){}},
    api:async (route, method, body)=>{posts.push({route,method,body});return api ? api() : {queued:2,balance:0};}
  });
  flow.composeRecipients(recipients);
  const text = 'Здравствуйте! Мой черновик.';
  if (type) {
    $('outreachText').value = text;
    $('outreachText').oninput();
  }
  return {S,$,text,posts,main:()=>main,checkout:()=>checkout};
}

test('у одного получателя видна строка «Кому», а пустой текст нельзя отправить', async () => {
  const f = fixture({free:true, recipients:[people[0]], type:false});
  assert.match(f.$('sheetBody').innerHTML, /Кому[^]*Первый/);
  assert.doesNotMatch(f.$('sheetBody').innerHTML, /<details|Написать с нуля/);
  assert.equal(f.main().label, 'Отправить');
  assert.equal(f.main().opts.enabled, false);
  await f.main().run();
  assert.equal(f.posts.length, 0);
});

test('подстановка не затирает черновик, очистка снова отключает отправку', () => {
  const f = fixture({free:true, last:'Текст прошлого сообщения', type:false});
  assert.match(f.$('sheetBody').innerHTML, /<summary>[^]*2 получателя/);
  assert.equal(f.main().label, 'Отправить двоим');
  f.$('outreachExample').onclick();
  assert.equal(f.$('outreachText').value, 'Текст прошлого сообщения');
  f.$('outreachText').value = f.text;
  f.$('outreachText').oninput();
  f.$('outreachExample').onclick();
  assert.equal(f.$('outreachText').value, f.text);
  f.$('outreachClear').onclick();
  assert.equal(f.$('outreachText').value, '');
  assert.equal(f.main().opts.enabled, false);
  assert.equal(f.posts.length, 0);
});

test('нехватка баланса ведёт к пополнению, возврат восстанавливает текст без отправки', async () => {
  const f = fixture({balance:1});
  assert.match(f.$('sheetBody').innerHTML, /Доступно: 1/);
  assert.match(f.main().label, /Пополнить/);
  await f.main().run();
  assert.equal(f.checkout().minimum, 1);
  assert.equal(f.posts.length, 0);
  f.S.me.search_flow.balance = 3;
  f.checkout().resume();
  assert.equal(f.$('outreachText').value, f.text);
  assert.match(f.main().label, /Отправить/);
  assert.equal(f.posts.length, 0);
  await f.main().run();
  assert.equal(f.posts.length, 1);
  assert.equal(f.posts[0].body.recipients.length, 2);
});

test('402 на устаревшем балансе переключает на пополнение, но сам его не открывает', async () => {
  const f = fixture({balance:2, api:()=>{throw Object.assign(new Error('Недостаточно'), {status:402, data:{balance:1}});}});
  await f.main().run();
  assert.equal(f.checkout(), undefined);
  assert.equal(f.posts.length, 1);
  assert.match(f.main().label, /Пополнить/);
  assert.equal(f.$('outreachText').value, f.text);
});

test('бесплатный режим не показывает оплату и не блокирует отправку', async () => {
  const f = fixture({free:true});
  assert.match(f.main().label, /Отправить/);
  assert.doesNotMatch(f.$('sheetBody').innerHTML, /Доступно: /);
  await f.main().run();
  assert.equal(f.posts.length,1);
});
