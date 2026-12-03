const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const code=fs.readFileSync(require('node:path').join(__dirname,'../api/static/miniapp-search.js'),'utf8');
test('CSV exports only public columns of the selected kind and neutralizes formulas',async()=>{
  let blob, file;
  const link={remove(){},click(){file=this.download;}};
  const run=vm.runInNewContext(code.replace('return { renderHome,','return { exportResults, renderHome,')+'\nSearchFlow',{
    Blob, navigator:{}, URL:{createObjectURL(b){blob=b;return 'blob:test';},revokeObjectURL(){}},
    document:{createElement:()=>link,body:{append(){}}},setTimeout(){},toast(){},
    api:async path=>({items:({
      'search-export/people':[{name:'  =1+1',username:'person_nick',description:'@SUM(1;2)',url:'https://t.me/person_nick',user_id:10}],
      'search-export/groups':[{name:'Чат',username:'chat_nick',description:'1\n2',members:20,url:'https://t.me/chat_nick'}],
      'search-export/channels':[{name:'Канал "А"',username:'examplechat',members:42,url:'https://t.me/examplechat'}],
    })[path]}),
  });
  await run.exportResults('people',[{name:'В ленте только имя'}]);
  assert.equal(file,'люди.csv');
  assert.equal(await blob.text(),`"Имя";"Ник";"Описание";"Ссылка"\r\n"'  =1+1";"person_nick";"'@SUM(1;2)";"https://t.me/person_nick"\r\n`);
  await run.exportResults('groups',[{name:'Чат'}]);
  assert.equal(file,'чаты.csv');
  assert.equal(await blob.text(),'"Название";"Ник";"Описание";"Участники";"Ссылка"\r\n"Чат";"chat_nick";"1\n2";"20";"https://t.me/chat_nick"\r\n');
  await run.exportResults('channels',[{name:'Канал'}]);
  assert.equal(file,'каналы.csv');
  assert.equal(await blob.text(),'"Название";"Ник";"Описание";"Подписчики";"Ссылка"\r\n"Канал ""А""";"examplechat";"";"42";"https://t.me/examplechat"\r\n');
});
