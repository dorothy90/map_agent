"""Original mode takes the employee from the front's lastuser cookie, per request, and nothing else."""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse
from starlette.websockets import WebSocketDisconnect

from harness.dev.local_gateway_app import DEV_FIXED_PRINCIPAL, create_app
from harness.router import principal

SPOOFED = {'X-Forwarded-User': 'spoofed', 'X-User': 'spoofed', 'X-Remote-User': 'spoofed',
           'Authorization': 'Bearer spoofed'}


class Recorder:
    async def serve_http(self, request, user, row):
        return JSONResponse({'principal_id': user.user_id})

    async def serve_ws(self, websocket, user, manifest, mode):
        await websocket.send_json({'principal_id': user.user_id})
        await websocket.close()


def gateway_app(chat_mode):
    base_app = FastAPI()
    base_app.state.harness = SimpleNamespace(settings=SimpleNamespace(chat_mode=chat_mode, principal='local'))

    @base_app.post('/runs')
    async def runs(request: Request):
        return {'principal_id': principal(request)}

    return create_app(base_app=base_app, user='local-dev', services_factory=lambda ctrl: Recorder())


@pytest.fixture
def original(monkeypatch):
    monkeypatch.delenv(DEV_FIXED_PRINCIPAL, raising=False)
    with TestClient(gateway_app('original')) as client:
        yield client


def observed(client, cookies=None, headers=None):
    headers = headers or {}
    client.cookies.clear()
    for name, value in (cookies or {}).items():
        client.cookies.set(name, value)
    http = [client.post('/runs', headers=headers, json={}), client.get('/api/sessions', headers=headers)]
    try:
        with client.websocket_connect('/api/ws', headers=headers) as ws:
            socket = ws.receive_json()['principal_id']
    except WebSocketDisconnect as exc:
        socket = exc.code
    return [response.json()['principal_id'] if response.status_code == 200 else response.status_code
            for response in http] + [socket]


def test_cookie_names_the_employee_for_http_and_websocket(original):
    assert observed(original, {'lastuser': 'E12345'}) == ['E12345', 'E12345', 'E12345']
    assert observed(original, {'lastuser': 'E67890'}) == ['E67890', 'E67890', 'E67890']


@pytest.mark.parametrize('cookies', [None, {'lastuser': ''}, {'lastuser': '   '}, {'otheruser': 'E12345'}])
def test_missing_or_empty_cookie_is_unauthorized_not_local(original, cookies):
    # 401 on HTTP; the WebSocket upgrade is refused before accept (TestClient shows close 1008).
    assert observed(original, cookies) == [401, 401, 1008]


def test_client_identity_headers_never_become_the_principal(original):
    assert observed(original, None, SPOOFED) == [401, 401, 1008]
    assert observed(original, {'lastuser': 'E12345'}, SPOOFED) == ['E12345', 'E12345', 'E12345']


def test_explicit_dev_setting_runs_original_mode_as_the_fixed_user(monkeypatch):
    monkeypatch.setenv(DEV_FIXED_PRINCIPAL, '1')
    with TestClient(gateway_app('original')) as client:
        assert observed(client) == ['local-dev', 'local-dev', 'local-dev']


def test_old_mode_keeps_the_fixed_user_and_ignores_the_cookie(monkeypatch):
    monkeypatch.delenv(DEV_FIXED_PRINCIPAL, raising=False)
    with TestClient(gateway_app('old')) as client:
        assert observed(client, {'lastuser': 'E12345'}) == ['local-dev', 'local-dev', 'local-dev']
