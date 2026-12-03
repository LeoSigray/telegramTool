"""Проверка HTTP-контракта на локальном стенде, без Telegram и отправки."""
import tempfile
from pathlib import Path
from fastapi.testclient import TestClient
from tests.goal_browser_fixture import make_app
from data import miniapp_store as store

with tempfile.TemporaryDirectory() as tmp:
    with TestClient(make_app(Path(tmp) / 'api.db')) as client:
        base = '/miniapp/api/'
        specs = {'searches':[{'kind':'people'}]}
        assert client.post(base+'search-batches', json=specs).status_code == 409
        assert client.post(base+'searches', json={'kind':'people'}).status_code == 409
        setup = {'goal':'Найти работодателей','niche':'Разработка приложений iOS'}
        for key in setup:
            assert client.post(base+'search-setup', json={**setup,key:'   '}).status_code == 422
        assert client.post(base+'search-setup', json=setup).json()['channel']['handle'] == setup['niche']
        assert not store.list_searches(1)
        assert client.post(base+'search-goal', json={'goal':'   '}).status_code == 422
        assert client.get(base+'search-goal').json()['goal'] == 'Найти работодателей'
        assert client.get(base+'search-goal', headers={'x-fixture-user':'2'}).json()['goal'] == ''
        assert client.post(base+'search-goal', json={'goal':'я'*601}).status_code == 422
        assert client.post(base+'search-batches', json={'searches':[{'kind':'people','people_mode':'ошибка'}]}).status_code == 422
        batch = client.post(base+'search-batches', json={'searches':[{'kind':'people','people_mode':'mixed','min_chats':3}]}).json()['id']
        assert store.get_search(1, batch)['filters']['goal'] == 'Найти работодателей'
        assert store.get_search(1, batch)['filters']['_window_seconds'] == 10800
        assert store.get_search(1, batch)['filters']['people_mode'] == 'mixed'
        assert client.post(base+'search-goal', json={'goal':'Заказчики'}).status_code == 409
        assert client.post(base+'search-setup', json={'goal':'Заказчики','niche':'Мобильный маркетинг'}).status_code == 409
        assert store.get_user(1)['channel'] == setup['niche']
        assert store.get_search(1, batch)['project'] == setup['niche']
        assert client.post(base+f'search-batches/{batch}/cancel').status_code == 200
        sid = client.post('/fixture/seed').json()['id']
        row = client.get(base+'search-feed').json()['people'][0]
        payload = {'result_key':row['result_key'], 'suitable':False, 'reason':'Не та роль'}
        url = base+f'searches/{sid}/feedback'
        assert client.post(url, json=payload, headers={'x-fixture-user':'2'}).status_code == 404
        assert client.post(url, json={**payload, 'result_key':'0'*32}).status_code == 404
        assert client.post(url, json=payload).status_code == 200
        assert client.get(base+'search-feed').json()['people'][0]['feedback']['reason'] == 'Не та роль'
        metrics = client.get(base+f'searches/{sid}/quality').json()
        assert metrics['rated'] == 1 and metrics['suitable'] == 0 and metrics['ttfl_seconds'] >= 0
        assert client.get(base+f'searches/{sid}/quality', headers={'x-fixture-user':'2'}).status_code == 404
        assert client.post(base+'search-goal', json={'goal':'Заказчики'}).status_code == 200
        assert client.get(base+'search-feed').json()['people'] == []
        assert client.post(base+'search-goal', json={'goal':'Найти работодателей'}).status_code == 200
        assert client.get(base+'search-feed').json()['people'][0]['result_key'] == row['result_key']
        assert client.post(base+'search-outreach', json={}).status_code == 404
        blocked = store.create_search(1, 'groups', {})
        with store._conn() as db:
            db.execute("UPDATE mini_searches SET status='failed',filters=json_set(filters,'$._policy.blocked',json('true')) WHERE id=?", (blocked,))
        assert client.get(base+f'search-batches/{blocked}').json()['items'][0]['reason'] == 'review_goal'
        store.set_channel_building(2, 'ios_jobs','channel')
        store.set_channel_ready(2, 'Сохранённый текст')
        headers = {'x-fixture-user':'2'}
        assert client.post(base+'search-goal', json={'goal':setup['goal']}, headers=headers).status_code == 200
        assert client.post(base+'search-batches', json=specs, headers=headers).status_code == 409
        connected = client.post(base+'search-setup', json=setup, headers=headers).json()['channel']
        assert (connected['handle'],connected['description'],connected['text']) == ('ios_jobs',setup['niche'],'Сохранённый текст')
        batch2 = client.post(base+'search-batches', json=specs, headers=headers).json()['id']
        assert store.get_search(2, batch2)['filters']['brief'] == setup['niche']
        assert client.post(base+f'search-batches/{batch2}/cancel', headers=headers).status_code == 200
        assert client.post('/fixture/seed-export').status_code == 200
        for kind, username, description in [('people', 'fixture_person', 'Публичное био стенда'),
                                             ('groups', 'fixture_group', 'Описание: Демо-чат'),
                                             ('channels', 'fixture_channel', 'Описание: Демо-канал')]:
            export = client.get(base + 'search-export/' + kind)
            assert export.status_code == 200 and export.headers['cache-control'] == 'no-store'
            items = export.json()['items']
            assert len(items) == 1 and (items[0]['username'], items[0]['description']) == (username, description)
            assert client.get(base + 'search-export/' + kind, headers=headers).json() == {'items': []}
        assert client.get(base + 'search-export/invalid').status_code == 422
        assert client.post(base+'search-goal', json={'goal':'Другая цель'}).status_code == 200
        assert client.get(base + 'search-export/people').json() == {'items': []}
        print('HTTP: ниша, цель, владение, отзыв, TTFL и экспорт трёх типов — проверено; отправка отсутствует')
