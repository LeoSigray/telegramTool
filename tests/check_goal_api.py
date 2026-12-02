"""Проверка HTTP-контракта на локальном стенде, без Telegram и отправки."""
import tempfile
from pathlib import Path
from fastapi.testclient import TestClient
from tests.goal_browser_fixture import make_app
from data import miniapp_store as store

with tempfile.TemporaryDirectory() as tmp:
    with TestClient(make_app(Path(tmp) / 'api.db')) as client:
        base = '/miniapp/api/'
        assert client.post(base+'search-goal', json={'goal':'Найти работодателей'}).status_code == 200
        assert client.get(base+'search-goal').json()['goal'] == 'Найти работодателей'
        assert client.get(base+'search-goal', headers={'x-fixture-user':'2'}).json()['goal'] == ''
        assert client.post(base+'search-goal', json={'goal':'я'*601}).status_code == 422
        assert client.post(base+'search-batches', json={'searches':[{'kind':'people','people_mode':'ошибка'}]}).status_code == 422
        batch = client.post(base+'search-batches', json={'searches':[{'kind':'people','people_mode':'mixed','min_chats':3}]}).json()['id']
        assert store.get_search(1, batch)['filters']['goal'] == 'Найти работодателей'
        assert store.get_search(1, batch)['filters']['people_mode'] == 'mixed'
        assert client.post(base+'search-goal', json={'goal':'Заказчики'}).status_code == 409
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
        print('HTTP: цель, режимы, изоляция, валидация, владение, отзыв, TTFL — проверено; отправка отсутствует')
