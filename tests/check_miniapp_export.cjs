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
  });
  await run.exportResults('people',[{name:'  =1+1',username:'hidden',id:10}]);
  assert.equal(file,'люди.csv');
  assert.equal(await blob.text(),`"Имя"\r\n"'  =1+1"\r\n`);
  await run.exportResults('channels',[{name:'Канал "А"',members:42,url:'https://t.me/examplechat'}]);
  assert.equal(file,'каналы.csv');
  assert.equal(await blob.text(),'"Название";"Подписчики";"Ссылка"\r\n"Канал ""А""";"42";"https://t.me/examplechat"\r\n');
});
