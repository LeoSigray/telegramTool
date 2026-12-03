"""Локальный стенд: настоящий API и SQLite, вымышленные карточки, без Telegram и отправки.

Запуск: python -m tests.goal_browser_fixture
Открыть http://127.0.0.1:8768/ — только локально, не выкладывать на сервер.
"""
import os
import sys
import types
import importlib.util

# В этом снимке нет серверного модуля аватаров. Стенд не запускает отправку.
# Любое обращение к отсутствующему модулю завершится ошибкой, а не имитацией.
if importlib.util.find_spec('api.avatar_branding') is None:
    sys.modules['api.avatar_branding'] = types.ModuleType('api.avatar_branding')
import re
import tempfile
from pathlib import Path

from fastapi import FastAPI, Header
from fastapi.responses import HTMLResponse, FileResponse

from api import miniapp
from data import miniapp_store as store

ROOT = Path(__file__).resolve().parents[1]


def make_app(db_path):
    os.environ['MINIAPP_SEARCH_FLOW'] = '1'
    os.environ['MINIAPP_HIDE_MESSENGER'] = '1'
    store.DB_PATH = Path(db_path)
    store.init_store()
    with store._conn() as db:
        db.execute("INSERT OR IGNORE INTO mini_users(tg_id,channel,channel_kind,channel_status,created_at) VALUES (1,'iOS','topic','ready','2026-01-01'),(2,'iOS','topic','ready','2026-01-01')")
    app = FastAPI()
    allowed = {'/miniapp/api/search-goal', '/miniapp/api/search-setup', '/miniapp/api/searches', '/miniapp/api/search-feed', '/miniapp/api/search-export/{kind}', '/miniapp/api/search-batches',
               '/miniapp/api/search-batches/{batch}', '/miniapp/api/search-batches/{batch}/cancel',
               '/miniapp/api/searches/{search_id}/feedback', '/miniapp/api/searches/{search_id}/quality'}
    from fastapi import APIRouter
    routes = APIRouter()
    routes.routes.extend(r for r in miniapp.router.routes if getattr(r, 'path', '') in allowed)
    app.include_router(routes)

    def fixture_user(x_fixture_user: int = Header(default=1)):
        return {'tg_id': x_fixture_user}
    app.dependency_overrides[miniapp.current_user] = fixture_user

    @app.get('/script.js')
    def script():
        return FileResponse(ROOT / 'api/static/miniapp-search.js')

    @app.post('/fixture/seed')
    def seed():
        sid = store.create_search(1, 'people', {'people_mode':'mixed'})
        claimed = store.claim_search(kinds={'people'})
        assert sid is not None and claimed is not None and claimed['id'] == sid
        items = [{'username':'fixture_person', 'user_id':42, 'name':'Демо: нанимающий', 'description':'Публичное био стенда', 'evidence':{
            'kind':'request', 'quote':'Демонстрационный запрос: ищем iOS-разработчика',
            'communities':[{'title':'Демо-чат', 'url':'https://t.me/fixture_chat', 'activity':True},
                           {'title':'Демо-обсуждение', 'url':'https://t.me/fixture_discussion', 'confirmed_membership':True, 'scope':'discussion'}],
            'communities_unavailable':1}}]
        store.publish_search_people(sid, items)
        store.finish_search(sid, items)
        return {'id':sid}

    @app.post('/fixture/seed-export')
    def seed_export():
        seed()
        for kind, name, username in [('groups', 'Демо-чат', 'fixture_group'), ('channels', 'Демо-канал', 'fixture_channel')]:
            sid = store.create_search(1, kind, {})
            claimed = store.claim_search(kinds={kind})
            assert sid is not None and claimed is not None and claimed['id'] == sid
            store.finish_search(sid, [{'name': name, 'url': 'https://t.me/' + username, 'members': 20,
                                       'description': f'Описание: {name}'}])
        return {'ok': True}

    @app.get('/')
    def page():
        css = re.search(r'<style>(.*?)</style>', (ROOT / 'api/miniapp.html').read_text(), re.S).group(1)
        return HTMLResponse('''<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<style>''' + css + '''body{overflow:auto} main{max-width:390px;margin:auto;padding:16px} #searchFlowScreen{display:block;position:static;overflow:auto}</style>
<main><b>Локальный стенд · карточки вымышлены · Telegram отключён</b>
<nav><button onclick="showTab('home')">Главная</button><button onclick="showTab('collections')">Результаты</button></nav>
<div id="home"><div id="plaque"></div><button id="orb"></button><p id="hint"></p><div id="searchHomeTypes"></div><button id="searchSetupBtn">Настройки поиска</button><p id="homeFilterSummary"></p><div id="homeSearchRadar"><button id="homeSearchCancel">Отменить</button></div></div>
<div id="searchFlowScreen"></div></main><script src="/script.js"></script><script>
const $=id=>document.getElementById(id), esc=x=>String(x).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;');
const fmt=String, initials=x=>x.slice(0,1), when=()=>'', ICON={}, syncBack=()=>{}, toast=alert;
const S={tab:'home',layer:null,me:{user:{id:1},channel:{kind:'topic',handle:'iOS',status:'ready'},search_flow:{free:true,online:0,goal:''}}};
async function api(path,method='GET',body) { const response=await fetch('/miniapp/api/'+path,{method,headers:{'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined}); const data=await response.json(); if(!response.ok)throw Error(data.detail); return data; }
function showTab(tab) { S.tab=tab; $('home').hidden=tab!=='home'; $('searchFlowScreen').hidden=tab==='home'; if(tab==='home')SearchFlow.renderHome(); if(tab==='collections')SearchFlow.collections(); }
$('orb').onclick=()=>SearchFlow.start();
api('search-goal').then(x=>{S.me.search_flow.goal=x.goal;showTab('home');});
</script>''')
    return app


if __name__ == '__main__':
    import uvicorn
    with tempfile.TemporaryDirectory(prefix='goal-fixture-') as tmp:
        uvicorn.run(make_app(Path(tmp) / 'fixture.db'), host='127.0.0.1', port=8768)
