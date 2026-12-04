"""Локальные проверки платного режима: SQLite настоящая, Bot API не вызывается."""
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from tests.goal_browser_fixture import miniapp, store


class PaidOutreachApiTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tmp = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.object(store, 'DB_PATH', Path(tmp) / 'billing.db'))
        stack.enter_context(patch.dict(os.environ, {'MINIAPP_SEARCH_FLOW':'1', 'MINIAPP_FREE_MODE':'0',
                                                     'MINIAPP_OUTREACH_TERMS_URL':'https://example.test/terms-v1'}))
        store.init_store()
        store.upsert_user(1, username='owner_of_search', first_name=None, last_name=None)
        store.set_channel_building(1, 'Ниша', 'topic')
        store.set_channel_ready(1, 'Описание')
        sid = store.create_search(1, 'people', {})
        assert sid is not None
        self.sid = sid
        store.claim_search()
        store.finish_search(self.sid, [{'name':f'Имя {i}', 'username':f'test_{i}'} for i in range(3)])
        app = FastAPI()
        app.include_router(miniapp.router)
        app.dependency_overrides[miniapp.current_user] = lambda: {'tg_id':1}
        self.client = stack.enter_context(TestClient(app))

    def send(self, *indices):
        return self.client.post('/miniapp/api/search-outreach', json={
            'recipients':[{'search_id':self.sid,'id':i} for i in indices],
            'text':'Проверяем только очередь в тестовой базе.'})

    def test_paid_mode_does_not_spend_gifts_and_never_queues_partial_batch(self):
        store.claim_gift(1, 10)
        response = self.send(0, 1)
        self.assertEqual(response.status_code, 402)
        self.assertEqual(response.json()['balance'], 0)
        self.assertEqual(store.pending_taps(1), 0)
        store.create_payment(1, pack_id='fixture', messages=1, amount=5, currency='XTR', method='stars', payload='fixture')
        self.assertEqual(self.send(0).status_code, 402)  # счёт ещё не оплачен
        store.mark_paid('fixture', charge_id='fixture_charge')
        response = self.send(0, 1)
        self.assertEqual(response.status_code, 402)
        self.assertEqual(response.json()['balance'], 1)
        self.assertEqual(store.pending_taps(1), 0)
        self.assertEqual(self.send(0).json()['balance'], 0)
        self.assertEqual(self.send(0).status_code, 409)
        self.assertEqual(self.send(1).status_code, 402)
        self.assertEqual(store.pending_taps(1), 1)
        tap = store.oldest_waiting_tap(1)
        assert tap is not None
        store.finish_tap(tap['id'], status='failed')
        store.finish_tap(tap['id'], status='failed')
        self.assertEqual(store.paid_messages(1), 1)
        self.assertEqual(self.send(1).json()['balance'], 0)
        tap = store.oldest_waiting_tap(1)
        assert tap is not None
        store.finish_tap(tap['id'], status='sent')
        self.assertEqual(store.paid_messages(1), 0)
        user = store.get_user(1)
        assert user is not None
        self.assertEqual(user['balance'], 10)

    def test_entire_selection_over_ten_queues_atomically_with_paid_balance(self):
        sid = store.create_search(1, 'people', {})
        assert sid is not None
        self.sid = sid
        store.claim_search()
        store.finish_search(sid, [{'name': f'Имя {i}', 'username': f'bulk_person_{i}'} for i in range(110)])
        store.create_payment(1, pack_id='fixture', messages=73, amount=5, currency='XTR', method='stars', payload='bulk')
        store.mark_paid('bulk', charge_id='bulk_charge')
        self.send(0).raise_for_status()
        sent = store.oldest_waiting_tap(1)
        assert sent is not None
        store.finish_tap(sent['id'], status='sent')
        self.send(1).raise_for_status()
        batch = list(range(2, 67)) + [109]
        self.assertEqual(self.send(*batch, 0).status_code, 409)
        self.assertEqual(self.send(*batch, 1).status_code, 409)
        self.assertEqual(store.pending_taps(1), 1)
        self.assertEqual(store.paid_messages(1), 71)
        response = self.send(*batch)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {'queued': 66, 'balance': 5})
        self.assertEqual(store.pending_taps(1), 67)
        self.assertEqual(self.send(*batch).status_code, 409)
        self.assertEqual(store.paid_messages(1), 5)

    def test_search_checkout_only_exposes_stars_and_supported_bot_command(self):
        packs = self.client.get('/miniapp/api/packs').json()
        self.assertEqual([method['id'] for method in packs['methods']], ['stars'])
        self.assertFalse(packs['rub_available'])
        self.assertEqual(packs['terms_url'], 'https://example.test/terms-v1')
        pack = packs['packs'][0]['id']
        with patch.object(miniapp.bot, 'create_stars_invoice', new=AsyncMock(return_value='fixture-invoice')):
            self.assertEqual(self.client.post('/miniapp/api/invoice', json={'pack_id':pack,'method':'crypto'}).status_code, 400)
            body = {'pack_id':pack,'method':'stars'}
            self.assertEqual(self.client.post('/miniapp/api/invoice', json=body).status_code, 409)
            invoice = self.client.post('/miniapp/api/invoice', json={**body, 'accepted_terms':packs['terms_url']})
            self.assertEqual(invoice.status_code, 200)
        receipt = self.client.get('/miniapp/api/invoice/' + invoice.json()['payload']).json()
        self.assertEqual(receipt['status'], 'pending')
        self.assertEqual(receipt['search_balance'], 0)
        payload = invoice.json()['payload']
        order = store.get_payment_by_payload(payload)
        assert order is not None
        self.assertEqual(order['terms_url'], packs['terms_url'])
        paid = {'invoice_payload':payload, 'currency':'XTR', 'total_amount':packs['packs'][0]['stars'],
                'telegram_payment_charge_id':'fixture_charge'}
        with patch.object(miniapp.bot, 'send', new_callable=AsyncMock) as notify:
            for i in range(2):
                response = self.client.post('/miniapp/bot/webhook', json={'message':{
                    'chat':{'id':1,'type':'private'},'from':{'id':1},'successful_payment':paid}}, headers={
                    'X-Telegram-Bot-Api-Secret-Token':miniapp.bot.webhook_secret()})
                self.assertEqual(response.status_code, 200)
            notify.assert_awaited_once()
        receipt = self.client.get('/miniapp/api/invoice/' + payload).json()
        self.assertEqual(receipt['status'], 'paid')
        self.assertEqual(receipt['search_balance'], packs['packs'][0]['messages'])
        self.assertEqual(store.pending_taps(1), 0)

    def test_search_checkout_rejects_old_invoice_without_terms(self):
        store.create_payment(1, pack_id='fixture', messages=1, amount=5, currency='XTR', method='stars', payload='old')
        update = {'pre_checkout_query': {'id':'test', 'from':{'id':1}, 'currency':'XTR',
                                         'total_amount':5, 'invoice_payload':'old'}}
        with patch.object(miniapp.bot, 'call', new_callable=AsyncMock) as answer:
            self.client.post('/miniapp/bot/webhook', json=update, headers={
                'X-Telegram-Bot-Api-Secret-Token':miniapp.bot.webhook_secret()}).raise_for_status()
            call = answer.await_args
            assert call is not None
            self.assertFalse(call.kwargs['ok'])

    def test_purchase_terms_are_public_and_available_from_the_bot(self):
        page = self.client.get('/miniapp/static/attempt-terms-v1.html')
        self.assertEqual(page.status_code, 200)
        self.assertIn('одно сообщение одному получателю', page.text)
        self.assertIn('/paysupport', page.text)
        with patch.object(miniapp.bot, 'send', new_callable=AsyncMock) as send:
            self.client.post('/miniapp/bot/webhook', json={'message':{
                'chat':{'id':1,'type':'private'},'from':{'id':1},'text':'/terms'}}, headers={
                'X-Telegram-Bot-Api-Secret-Token':miniapp.bot.webhook_secret()}).raise_for_status()
            send.assert_awaited_once()
            call = send.await_args
            assert call is not None
            self.assertIn('https://example.test/terms-v1', call.args[1])

    def test_pay_support_opens_the_existing_support_thread(self):
        update = {'message':{'chat':{'id':1,'type':'private'},'from':{'id':1},'text':'/paysupport'}}
        with patch.object(miniapp.bot, 'send', new_callable=AsyncMock) as send:
            status = self.client.post('/miniapp/bot/webhook', json=update, headers={
                'X-Telegram-Bot-Api-Secret-Token':miniapp.bot.webhook_secret()}).status_code
            self.assertEqual(status, 200)
            call = send.await_args
            assert call is not None
            self.assertEqual(call.kwargs.get('query'), 'support=1')
