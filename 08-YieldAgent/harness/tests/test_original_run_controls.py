import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import pytest

from harness.gateway.auth import Principal
from harness.gateway.original_proxy import OriginalBindings, OriginalProxy
from harness.original_context import OriginalContextError, OriginalRunBindings
from harness.original_gateway_worker import _load_engine_path, employee_session_create_params, employee_work_directory
from harness.store import HarnessStore


@asynccontextmanager
async def controls():
    from harness.original_run_controls import OriginalRunControls
    _load_engine_path()
    store = HarnessStore(database='original_controls_' + uuid4().hex)
    profile = Path('/profiles/original-shared')
    scope = {'principal_id': 'alice', 'profile': str(profile)}
    class Native:
        def __init__(self):
            self.calls, self.receipts = [], {}
        async def rpc(self, method, **params):
            self.calls.append((method, params))
            sid = params['session_id']
            info = {'profile_id': str(profile),
                    'launch_request': employee_session_create_params(employee_work_directory(profile, 'alice'))}
            if method == 'session.info':
                return info
            if method == 'session.resume':
                return {'session_id': sid, 'stored_session_id': sid, 'info': info}
            if method == 'prompt.submit':
                key = (sid, params['submission_id'])
                self.receipts.setdefault(key, {'admission_id': 'admit-' + params['submission_id'],
                    'ref': {'profile_id': str(profile), 'session_id': sid}, 'sequence': 1,
                    'status': 'queued', 'outcome': None, 'authority_epoch': 1, 'execution_generation': None})
                return self.receipts[key]
            receipt = next(value for (session, _), value in self.receipts.items()
                           if session == sid and (method == 'session.interrupt' or value['admission_id'] == params['admission_id']))
            if method in ('prompt.cancel', 'session.interrupt'):
                receipt.update(status='terminal', outcome='cancelled' if method == 'prompt.cancel' else 'interrupted')
            return receipt
    try:
        for sid in ('a', 'b'):
            await store.db.gateway_original_bindings.insert_one({'_id': sid, **scope, 'mode': 'original'})
        native, runs = Native(), OriginalRunBindings(store)
        proxy = OriginalProxy(Principal('alice'), profile, native, OriginalBindings(store), runs)
        yield OriginalRunControls(proxy), store, native, runs, scope
    finally:
        await store.client.drop_database(store.db.name)
        store.client.close()


def test_start_is_native_idempotent_and_never_creates_old_run():
    async def run():
        async with controls() as (control, store, native, runs, scope):
            first = await control.start('a', 'request', 'hello')
            replay = await control.start('a', 'request', 'hello')
            assert first['run_id'] == replay['run_id']
            assert first['status'] == 'queued'
            assert await runs.rows.count_documents({}) == 1
            assert await store.runs.count_documents({}) == 0
            with pytest.raises(OriginalContextError, match='submission_conflict'):
                await control.start('a', 'request', 'changed')
            assert all(method not in ('session.create', 'session.interrupt') for method, _ in native.calls)
    asyncio.run(run())


def test_cancel_uses_native_admission_or_exact_generation_only():
    async def run():
        async with controls() as (control, store, native, runs, scope):
            queued = await control.start('a', 'queued', 'hello')
            running = await control.start('b', 'running', 'hello')
            native.receipts[('b', 'running')].update(status='started', execution_generation=7)
            cancelled = await control.cancel(queued['run_id'])
            assert cancelled['status'] == 'cancelled'
            assert native.receipts[('b', 'running')]['status'] == 'started'
            interrupted = await control.cancel(running['run_id'])
            assert interrupted['status'] == 'interrupted'
            assert ('session.interrupt', {'session_id': 'b', 'execution_generation': 7}) in native.calls
            count = sum(method in ('session.interrupt', 'prompt.cancel') for method, _ in native.calls)
            assert (await control.cancel(running['run_id']))['status'] == 'interrupted'
            assert sum(method in ('session.interrupt', 'prompt.cancel') for method, _ in native.calls) == count
            assert await store.runs.count_documents({}) == 0
    asyncio.run(run())


def test_unknown_and_foreign_cancel_never_issue_native_control():
    async def run():
        async with controls() as (control, store, native, runs, scope):
            row = await control.start('a', 'request', 'hello')
            native.receipts[('a', 'request')].update(status='unknown', execution_generation=2)
            with pytest.raises(OriginalContextError, match='native_unknown_requires_acknowledgement'):
                await control.cancel(row['run_id'])
            with pytest.raises(OriginalContextError, match='run_not_found'):
                await control.cancel('foreign-run')
            assert not any(method in ('session.interrupt', 'prompt.cancel', 'prompt.resolve_unknown') for method, _ in native.calls)
    asyncio.run(run())


def test_http_native_commands_use_owner_and_never_old_controller(monkeypatch):
    async def run():
        import httpx
        from fastapi import FastAPI
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from harness.config import Settings
        from harness.router import router
        async with controls() as (control, store, native, runs, scope):
            from harness import original_run_controls
            @asynccontextmanager
            async def connection(received_store, user, gateway):
                assert received_store is store and user == 'alice' and gateway is shared
                yield control
            shared = SimpleNamespace(profile=Path(scope['profile']))
            monkeypatch.setattr(original_run_controls, 'connect_run_controls', connection)
            monkeypatch.setattr('harness.native_hermes.original_profile_path', lambda: Path(scope['profile']))
            old = AsyncMock(side_effect=AssertionError('native command reached old controller'))
            app = FastAPI()
            app.state.harness = SimpleNamespace(store=store, settings=Settings(principal='alice'),
                                               start=old, cancel=old, submit_input=old)
            app.state.gateway = SimpleNamespace(original_gateway=shared)
            app.include_router(router)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                first = await client.post('/runs', json={'session_id': 'a', 'request_id': 'r', 'query': 'hello'})
                assert first.status_code == 200, first.text
                run_id = first.json()['run_id']
                replay = await client.post('/runs', json={'session_id': 'a', 'request_id': 'r', 'query': 'hello'})
                assert replay.json()['run_id'] == run_id
                unsupported = await client.post('/runs/' + run_id + '/input', json={
                    'kind': 'steer', 'request_id': 'steer', 'goal_revision': 1, 'value': 'hello'})
                assert unsupported.status_code == 409
                assert unsupported.json()['detail'] == 'native_input_requires_ws'
                cancelled = await client.post('/runs/' + run_id + '/cancel')
                assert cancelled.status_code == 200, cancelled.text
                assert cancelled.json()['status'] == 'cancelled'
                assert (await client.post('/runs/foreign/cancel')).status_code == 404
                await store.db.gateway_original_bindings.insert_one({'_id': 'foreign-session',
                    'principal_id': 'bob', 'profile': scope['profile'], 'mode': 'original'})
                foreign = await client.post('/runs', json={
                    'session_id': 'foreign-session', 'request_id': 'foreign', 'query': 'hello'})
                assert foreign.status_code == 404
            old.assert_not_awaited()
    asyncio.run(run())
