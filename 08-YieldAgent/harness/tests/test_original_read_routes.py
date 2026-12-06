import asyncio
from types import SimpleNamespace
from uuid import uuid4

import httpx
from fastapi import FastAPI

from harness.config import Settings
from harness.router import router
from harness.store import HarnessStore


def test_native_reads_keep_owner_and_old_history_without_old_execution(monkeypatch, tmp_path):
    async def scenario():
        store = HarnessStore(database='original_read_routes_' + uuid4().hex)
        profile = tmp_path / 'profiles' / 'alice'
        scope = {'principal_id': 'alice', 'profile': str(profile)}
        app = FastAPI()
        app.state.harness = SimpleNamespace(store=store, settings=Settings(principal='alice'))
        app.include_router(router)
        try:
            await store.db.gateway_original_bindings.insert_one({'_id': 'native-s', **scope, 'mode': 'original'})
            await store.db.gateway_original_runs.insert_one({
                '_id': 'native-run', 'run_id': 'native-run', **scope, 'session_id': 'native-s'})
            await store.runs.insert_one({'_id': 'old-run', 'run_id': 'old-run', 'principal_id': 'alice',
                                        'session_id': 'old-s', 'status': 'completed', 'answer': 'old answer',
                                        'created_at': '2026-01-01T00:00:00+00:00'})
            from harness import router as module
            calls = []
            async def read(request, *, run_id=None, session_id=None, limit=50, cursor=None):
                calls.append((run_id, session_id, limit, cursor))
                if run_id:
                    return {'run_id': run_id, 'session_id': 'native-s', 'status': 'completed',
                            'runtime_version': 'hermes-original/v1', 'native': {'admission_id': 'a'}}
                return {'session_id': session_id, 'runs': [{'run_id': 'native-run'}], 'next_cursor': None}
            monkeypatch.setattr(module, 'read_original', read)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                result = await client.get('/runs/native-run')
                assert result.status_code == 200
                assert result.json()['native']['admission_id'] == 'a'
                assert (await client.get('/harness/sessions/native-s?limit=7')).json()['runs'] == [{'run_id': 'native-run'}]
                assert (await client.get('/runs/old-run')).json()['answer'] == 'old answer'
                assert (await client.get('/harness/sessions/old-s')).json()['runs'][0]['run_id'] == 'old-run'
                await store.db.gateway_original_runs.insert_one({'_id': 'foreign-run', 'run_id': 'foreign-run',
                                                                 'principal_id': 'bob', 'session_id': 'b'})
                assert (await client.get('/runs/foreign-run')).status_code == 404
            assert calls == [('native-run', None, 50, None), (None, 'native-s', 7, None)]
        finally:
            await store.client.drop_database(store.db.name)
            store.client.close()
    asyncio.run(scenario())


def test_terminal_native_reads_need_no_gateway_and_pending_reads_fail_closed(monkeypatch, tmp_path):
    async def scenario():
        from harness.original_context import OriginalRunBindings
        from unittest.mock import AsyncMock
        store = HarnessStore(database='original_cached_reads_' + uuid4().hex)
        profile = (tmp_path / 'profiles' / 'original-shared').resolve()
        scope = {'principal_id': 'alice', 'profile': str(profile)}
        monkeypatch.setattr('harness.native_hermes.original_profile_path', lambda: profile)
        app = FastAPI()
        start = AsyncMock(side_effect=AssertionError('Native session sent to old controller'))
        app.state.harness = SimpleNamespace(store=store, settings=Settings(principal='alice'), start=start)
        app.include_router(router)
        try:
            await store.db.gateway_original_bindings.insert_one({'_id': 's', **scope, 'mode': 'original'})
            runs = OriginalRunBindings(store)
            completed = await runs.reserve(scope, 's', 'first', {'text': 'hello'})
            receipt = {'admission_id': 'a', 'ref': {'profile_id': str(profile), 'session_id': 's'},
                       'sequence': 1, 'status': 'terminal', 'outcome': 'completed',
                       'authority_epoch': 1, 'execution_generation': 1}
            await runs.bind(scope, 's', 'first', receipt)
            native = SimpleNamespace(rpc=AsyncMock(return_value={**receipt, 'result': {'final_response': 'stored answer'}, 'usage': {}}))
            await runs.get(scope, completed['run_id'], native)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                result = await client.get('/runs/' + completed['run_id'])
                assert result.status_code == 200, result.text
                assert result.json()['native'] == receipt
                assert result.json()['status'] == 'completed'
                assert result.json()['answer'] == 'stored answer'
                listing = await client.get('/harness/sessions/s')
                assert listing.status_code == 200, listing.text
                assert listing.json()['runs'][0]['run_id'] == completed['run_id']
                assert (await client.get('/harness/sessions/s?cursor=invalid')).status_code == 422
                rejected = await client.post('/runs', json={'session_id': 's', 'request_id': 'new', 'query': 'next'})
                assert rejected.status_code == 503
                assert rejected.json()['detail'] == 'Original gateway unavailable'
                start.assert_not_awaited()
                pending = await runs.reserve(scope, 's', 'second', {'text': 'pending'})
                await runs.bind(scope, 's', 'second', {**receipt, 'admission_id': 'b', 'sequence': 2,
                                                      'status': 'queued', 'outcome': None, 'execution_generation': None})
                assert (await client.get('/runs/' + pending['run_id'])).status_code == 503
                await store.db.gateway_original_runs.update_one({'_id': completed['run_id']}, {'$set': {'request': None}})
                assert (await client.get('/runs/' + completed['run_id'])).status_code == 409
        finally:
            await store.client.drop_database(store.db.name)
            store.client.close()
    asyncio.run(scenario())
