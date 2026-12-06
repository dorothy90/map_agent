import asyncio
from pathlib import Path

import pytest

from harness.config import Settings


def test_chat_mode_defaults_to_old():
    assert Settings().chat_mode == 'old'
    assert Settings(chat_mode='original').chat_mode == 'original'
    with pytest.raises(ValueError):
        Settings(chat_mode='other')


def test_proxy_uses_scoped_ownership_and_native_create(tmp_path):
    from harness.gateway.auth import Principal
    from harness.gateway.original_proxy import OriginalProxy, ProxyRefusal
    from harness.original_gateway_worker import (
        _load_engine_path, employee_session_create_params, employee_work_directory,
    )

    _load_engine_path()
    shared = tmp_path / 'profiles' / 'original-shared'

    class Bindings:
        rows = {}

        async def register(self, scope, sid):
            assert sid not in self.rows
            self.rows[sid] = scope

        async def owns(self, scope, sid):
            return self.rows.get(sid) == scope

        async def reserve_create(self, scope, request_id):
            return 'server-generated-id'

    class Native:
        def __init__(self):
            self.calls = []
            self.info = {'profile_id': str(shared),
                         'launch_request': employee_session_create_params(employee_work_directory(shared, 'alice'))}

        async def rpc(self, method, **params):
            self.calls.append((method, params))
            if method == 'session.create':
                return {'session_id': 'new-a', 'stored_session_id': 'new-a', 'info': self.info}
            if method == 'session.info':
                return self.info
            if method == 'session.list':
                return {'sessions': [{'session_id': 'new-a'}, {'session_id': 'old-a'}]}
            sid = params.get('session_id')
            return {'session_id': sid, 'stored_session_id': sid, 'info': self.info}

    async def check():
        bindings, native = Bindings(), Native()
        alice = OriginalProxy(Principal('alice'), shared, native, bindings)
        bob = OriginalProxy(Principal('bob'), shared, native, bindings)
        # A cwd naming bob's folder is dropped; alice's session is created in alice's folder.
        created = await alice.dispatch('session.create', {'request_id': 'public', 'cwd': str(bob.cwd)})
        assert created['session_id'] == 'new-a'
        assert native.calls[0][1]['request_id'] != 'public'
        assert native.calls[0][1]['cwd'] == str(employee_work_directory(shared, 'alice'))
        assert alice.cwd.is_dir() and not bob.cwd.exists()
        assert await alice.dispatch('session.list', {}) == {'sessions': [{'session_id': 'new-a'}]}
        assert await bob.dispatch('session.list', {}) == {'sessions': []}

        for method, params in (
            ('session.resume', {'session_id': 'new-a'}),
            ('session.interrupt', {'session_id': 'new-a'}),
            ('session.events.since', {'session_id': 'new-a', 'last_sequence': 4}),
            ('prompt.submit', {'session_id': 'new-a', 'submission_id': 'x', 'text': 'hello'}),
            ('session.info', {'session_id': 'old-a'}),
            ('session.list', {'profile': 'alice'}),
            ('prompt.submit', {'session_id': 'new-a', 'text': 'hello', 'submission_id': 'hosted:guess'}),
            ('session.resume', {'session_id': {'profile': 'alice', 'session_id': 'new-a'}}),
            ('session.events.since', {'session_id': 'new-a', 'last_sequence': {'profile': 'alice'}}),
            ('session.create', {'title': 'old-a'}),
            ('config.set', {'session_id': 'new-a', 'key': 'busy', 'value': 'interrupt'}),
            ('file.attach', {'path': '/test-a/private'}),
            ('file.download_ticket', {'session_id': 'new-a'}),
        ):
            count = len(native.calls)
            with pytest.raises(ProxyRefusal):
                await bob.dispatch(method, params)
            assert len(native.calls) == count

        reconnected = OriginalProxy(alice.principal, shared, native, bindings)
        assert (await reconnected.dispatch('session.resume', {'session_id': 'new-a'}))['session_id'] == 'new-a'
        for method, params in (
            ('prompt.submit', {'submission_id': 'x'}),
            ('session.steer', {'execution_generation': 2}),
            ('prompt.replace_queued', {'admission_id': 'guess', 'submission_id': 'x'}),
        ):
            for directive in (' /terminal input', '@file:local-note.txt', '@diff', '@url:https://example.invalid'):
                count = len(native.calls)
                with pytest.raises(ProxyRefusal, match='native_input_directive_not_allowed'):
                    await reconnected.dispatch(method, {'session_id': 'new-a', 'text': directive, **params})
                assert len(native.calls) == count
        count = len(native.calls)
        with pytest.raises(ProxyRefusal, match='invalid_params'):
            await reconnected.dispatch('prompt.submit', {
                'session_id': 'new-a', 'submission_id': 'hosted:guess', 'text': 'normal text',
            })
        assert len(native.calls) == count
        plain = 'Please explain /terminal as text. Contact first@example.com.'
        await reconnected.dispatch('prompt.submit', {'session_id': 'new-a', 'submission_id': 'text', 'text': plain})
        assert native.calls[-1][1]['text'] == plain
        # The original prompt.submit contract: title_preview and other canonical keys pass through,
        # a profile key is stripped, unknown or denylisted keys are refused before the gateway.
        await reconnected.dispatch('prompt.submit', {
            'session_id': 'new-a', 'submission_id': 'titled', 'text': 'hello', 'title_preview': 'hello',
            'queued': True, 'display_kind': 'hidden', 'profile': 'default'})
        assert native.calls[-1] == ('prompt.submit', {
            'session_id': 'new-a', 'submission_id': 'titled', 'text': 'hello', 'title_preview': 'hello',
            'queued': True, 'display_kind': 'hidden'})
        for extra in ({'bogus': 1}, {'attachments': [{'path': str(shared / 'x')}]}, {'api_text': '/terminal'},
                      {'model_override': {'model': 'other'}}):
            count = len(native.calls)
            with pytest.raises(ProxyRefusal, match='invalid_params'):
                await reconnected.dispatch('prompt.submit', {
                    'session_id': 'new-a', 'submission_id': 'extra', 'text': 'hello', **extra})
            assert len(native.calls) == count
        native.info['profile_id'] = '/test-other'
        with pytest.raises(ProxyRefusal, match='invalid_session_binding'):
            await reconnected.dispatch('session.resume', {'session_id': 'new-a'})
        assert native.calls[-1][0] == 'session.info'
        native.info = {'profile_id': str(shared), 'launch_request': {'toolsets': ['terminal']}}
        with pytest.raises(ProxyRefusal):
            await reconnected.dispatch('prompt.submit', {
                'session_id': 'new-a', 'submission_id': 'x', 'text': 'hello',
            })
        assert native.calls[-1][0] == 'session.info'

    asyncio.run(check())


def test_original_unavailable_never_calls_old(monkeypatch):
    from harness.gateway.auth import Principal
    from harness.gateway.connection import GatewayConnection
    from harness.gateway.services import GatewayServices
    from harness.original_gateway_worker import OriginalGatewayError

    class Unready:
        async def acquire(self):
            raise OriginalGatewayError('employee_gateway_not_ready')

    class Browser:
        async def close(self, *, code, reason):
            assert code == 1013
            assert reason == 'employee_gateway_not_ready'
            self.closed = True

    async def old(*args):
        pytest.fail('original mode called old execution')

    monkeypatch.setattr(GatewayConnection, 'run', old)
    ws = Browser()
    asyncio.run(GatewayServices(None, None, chat_mode='original', original_gateway=Unready()).serve_ws(
        ws, Principal('alice'), {}, 'authority',
    ))
    assert ws.closed


def test_relay_preserves_native_ready_owned_events_and_request_errors():
    from harness.gateway.auth import Principal
    from harness.gateway.original_proxy import OriginalProxy, relay
    from harness.original_gateway_worker import _load_engine_path

    _load_engine_path()
    from hermes_cli.gateway_client import GatewayRPCError
    from starlette.websockets import WebSocketDisconnect

    def event(kind, **params):
        return {'jsonrpc': '2.0', 'method': 'event', 'params': {'type': kind, **params}}

    class Browser:
        def __init__(self):
            self.outgoing = asyncio.Queue()
            self.incoming = asyncio.Queue()

        async def receive_json(self):
            frame = await self.incoming.get()
            if frame is None:
                raise WebSocketDisconnect(1000)
            return frame

        async def send_json(self, frame):
            await self.outgoing.put(frame)

    class Bindings:
        async def owns(self, scope, sid):
            return scope['principal_id'] == 'employee' and sid == 'owned'

    class Native:
        def __init__(self):
            self.events = asyncio.Queue()

        async def rpc(self, method, **params):
            assert method == 'gateway.ping' and params == {}
            raise GatewayRPCError('probe_refused', 7777, {'reason': 'probe_refused'})

    async def check():
        ws, native = Browser(), Native()
        proxy = OriginalProxy(Principal('employee'), Path('/employee'), native, Bindings())
        ready = event('gateway.ready', payload={'replay_epoch': 'probe-epoch', 'chat_mode': 'original'})
        message = event('message.delta', session_id='owned', seq=6, replay_epoch='session-epoch',
                        payload={'text': 'probe'})
        await native.events.put(ready)
        await native.events.put(event('internal.notice', payload={}))
        await native.events.put(event('message.delta', session_id='foreign', payload={'text': 'secret'}))
        await native.events.put(message)
        running = asyncio.create_task(relay(ws, proxy))
        try:
            assert await asyncio.wait_for(ws.outgoing.get(), .5) == ready
            assert await asyncio.wait_for(ws.outgoing.get(), .5) == message
            await ws.incoming.put({'jsonrpc': '2.0', 'id': 'browser', 'method': 'gateway.ping', 'params': {}})
            assert await asyncio.wait_for(ws.outgoing.get(), .5) == {
                'jsonrpc': '2.0', 'id': 'browser',
                'error': {'code': 7777, 'message': 'probe_refused', 'data': {'reason': 'probe_refused'}},
            }
            await ws.incoming.put({'jsonrpc': '2.0', 'id': 33, 'method': 'session.resume',
                                   'params': {'session_id': 'owned'}, 'profile': 'foreign'})
            assert (await asyncio.wait_for(ws.outgoing.get(), .5))['error']['code'] == -32600
            await ws.incoming.put(None)
            with pytest.raises(WebSocketDisconnect):
                await running
        finally:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)

    asyncio.run(check())


def test_turn_controls_accept_the_owner_profile_the_console_stamps(tmp_path):
    """The console routes every session request after a resume with the snapshot's ``profile_name``
    (src/hermes/api/client.ts:258-276, :368-370). Native dispatch strips its own home's profile and routes
    any other name to a sibling home (engine/gateway/session_controls.py:260-273); the relay serves one
    home, so the own name reaches native without the key and any other name is refused before it."""
    from harness.gateway.auth import Principal
    from harness.gateway.original_proxy import OriginalProxy, ProxyRefusal
    from harness.original_gateway_worker import (
        _load_engine_path, employee_session_create_params, employee_work_directory,
    )

    _load_engine_path()
    shared = tmp_path / 'profiles' / 'original-shared'

    class Bindings:
        async def owns(self, scope, sid):
            return sid == 'own'

    class Native:
        calls = []
        info = {'profile_id': str(shared),
                'launch_request': employee_session_create_params(employee_work_directory(shared, 'alice'))}

        async def rpc(self, method, **params):
            self.calls.append((method, params))
            return self.info if method == 'session.info' else {'status': 'queued', **params}

    async def check():
        native = Native()
        proxy = OriginalProxy(Principal('alice'), shared, native, Bindings())
        for method, extra in (('session.steer', {'text': 'next'}), ('session.redirect', {'text': 'instead'}),
                              ('session.interrupt', {})):
            params = {'session_id': 'own', 'execution_generation': 3, **extra}
            for profile in ('original-shared', 'default'):
                await proxy.dispatch(method, {**params, 'profile': profile})
                assert native.calls[-1] == (method, params)
            count = len(native.calls)
            with pytest.raises(ProxyRefusal, match='invalid_params'):
                await proxy.dispatch(method, {**params, 'profile': 'other-team'})
            assert len(native.calls) == count

    asyncio.run(check())
