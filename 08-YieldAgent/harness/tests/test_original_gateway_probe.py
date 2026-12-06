"""Real loopback WS protocol checks; no provider, database, or engine imports."""
import asyncio
import importlib
import json
import time

import pytest
import websockets


def probe_module():
    try:
        return importlib.import_module('harness.evals.original_gateway_probe')
    except ModuleNotFoundError:
        pytest.fail('U1 network probe has not been implemented')


def exercise(behavior, *, timeout=1):
    probe = probe_module()

    async def scenario():
        async def handler(ws):
            async for raw in ws:
                request = json.loads(raw)
                method = request['method']
                if method == 'session.create':
                    result = {'session_id': 'session-1'}
                elif method == 'prompt.submit':
                    await behavior(ws)
                    result = {'ref': {'session_id': 'session-1'}, 'admission_id': 'admission-1',
                              'run_id': 'run-1', 'status': 'started'}
                else:
                    result = {'ref': {'session_id': 'session-1'}, 'admission_id': 'admission-1',
                              'run_id': 'run-1', 'status': 'terminal',
                              'outcome': getattr(behavior, 'outcome', 'completed')}
                    result.update(getattr(behavior, 'receipt_overrides', {}))
                await ws.send(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}))
        async with websockets.serve(handler, '127.0.0.1', 0) as server:
            port = server.sockets[0].getsockname()[1]
            async with websockets.connect(f'ws://127.0.0.1:{port}') as ws:
                return await probe.probe_greeting(ws, text='PRIVATE INPUT', turns=1, timeout=timeout)
    return asyncio.run(scenario())


async def event(ws, kind, *, session='session-1', run='run-1'):
    await ws.send(json.dumps({'jsonrpc': '2.0', 'method': 'event', 'params': {
        'type': kind, 'session_id': session, 'payload': {'run_id': run, 'text': 'PRIVATE OUTPUT'}}}))


def test_captures_events_before_submit_ack_and_measures_from_send():
    async def behavior(ws):
        await event(ws, 'message.complete', run='foreign')
        await asyncio.sleep(.025)
        await event(ws, 'message.delta')
        await asyncio.sleep(.025)
        await event(ws, 'message.complete')
        await asyncio.sleep(.025)
    result = exercise(behavior)
    turn = result['turns'][0]
    assert result['status'] == 'passed'
    assert 0 < turn['first_delta_seconds'] < turn['complete_seconds'] < turn['submit_ack_seconds']
    assert turn['receipt_status'] == 'terminal'
    assert turn['receipt_outcome'] == 'completed'
    assert 'PRIVATE' not in json.dumps(result)


def test_failed_terminal_receipt_is_failure_even_with_complete_event():
    async def behavior(ws):
        await event(ws, 'message.complete')
    behavior.outcome = 'failed'
    result = exercise(behavior)
    assert result['status'] == 'failed'
    assert result['turns'][0]['error'] == 'terminal_not_completed'


def test_foreign_session_completion_cannot_pass_and_timeout_is_bounded():
    async def behavior(ws):
        await event(ws, 'message.complete', session='other')
    started = time.monotonic()
    result = exercise(behavior, timeout=.12)
    assert time.monotonic() - started < 1
    assert result['status'] == 'failed'
    assert result['turns'][0]['complete_seconds'] is None
    assert result['turns'][0]['error'] == 'deadline_exceeded'


def test_interrupted_receipt_is_not_success():
    async def behavior(ws):
        await event(ws, 'message.complete')
    behavior.outcome = 'interrupted'
    assert exercise(behavior)['status'] == 'failed'


def test_owned_launcher_reserves_socket_and_cleans_only_its_handle(monkeypatch):
    import socket
    probe = probe_module()
    calls = []

    class Child:
        pid = 123456
        returncode = None
        def poll(self):
            return self.returncode
        def terminate(self):
            calls.append('terminate')
        def wait(self, timeout):
            calls.append('wait')
            self.returncode = 0
            return 0

    def spawn(command, **kwargs):
        inherited = socket.fromfd(kwargs['pass_fds'][0], socket.AF_INET, socket.SOCK_STREAM)
        with inherited:
            assert inherited.getsockname()[0] == '127.0.0.1'
            assert inherited.getsockname()[1] > 0
        assert kwargs['env']['PYTHONDONTWRITEBYTECODE'] == '1'
        assert kwargs['env']['HARNESS_CHAT_MODE'] == 'old'
        assert kwargs['env']['HARNESS_ISOLATION_SANDBOX'] == 'required'
        assert kwargs['env']['HARNESS_PRINCIPAL'].startswith('u1_')
        assert kwargs['env']['HARNESS_MONGO_DB'].startswith('u1_')
        assert 'harness.dev.local_gateway_app:app' in command
        return Child()

    monkeypatch.setattr(probe.subprocess, 'Popen', spawn)
    metadata = {}
    with pytest.raises(RuntimeError):
        with probe.owned_server('u1_test', metadata, {}):
            raise RuntimeError('PRIVATE FAILURE')
    assert calls == ['terminate', 'wait']
    assert metadata['pid'] == 123456
    assert metadata['stopped'] is True


@pytest.mark.parametrize('override', [
    {'admission_id': 'wrong'}, {'run_id': 'wrong'}, {'ref': {'session_id': 'wrong'}},
])
def test_receipt_must_match_admitted_identity(override):
    async def behavior(ws):
        await event(ws, 'message.complete')
    behavior.receipt_overrides = override
    assert exercise(behavior)['status'] == 'failed'


def test_cli_persists_redacted_startup_failure(monkeypatch, tmp_path, capsys):
    probe = probe_module()

    async def fail(*args):
        raise RuntimeError('PRIVATE provider or credential material')

    monkeypatch.setattr(probe, 'connect_and_probe', fail)
    result = probe.main(['--url', 'ws://localhost:1/PRIVATE', '--text', 'PRIVATE',
                         '--evidence-dir', str(tmp_path)])
    assert result == 1
    evidence = list(tmp_path.glob('*/evidence.json'))
    assert len(evidence) == 1
    saved = evidence[0].read_text()
    assert 'PRIVATE' not in saved + capsys.readouterr().out
    assert json.loads(saved)['error'] == 'RuntimeError'


def test_connection_wrapper_uses_real_ws_and_closes_connection():
    from types import SimpleNamespace
    probe = probe_module()

    async def scenario():
        closed = asyncio.Event()

        async def handler(ws):
            request = json.loads(await ws.recv())
            await ws.send(json.dumps({'id': request['id'], 'error': {'message': 'PRIVATE'}}))
            await ws.wait_closed()
            closed.set()

        async with websockets.serve(handler, '127.0.0.1', 0) as server:
            port = server.sockets[0].getsockname()[1]
            result = await probe.connect_and_probe(f'ws://127.0.0.1:{port}',
                SimpleNamespace(startup_timeout=1, text='PRIVATE', turns=1, timeout=1))
            await asyncio.wait_for(closed.wait(), 1)
            assert result['status'] == 'failed'
            assert 'PRIVATE' not in json.dumps(result)
    asyncio.run(scenario())
