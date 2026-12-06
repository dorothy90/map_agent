import asyncio
from contextlib import contextmanager
import importlib
import json

import pytest
import yaml


def bootstrap():
    try:
        return importlib.import_module('harness.original_gateway_worker')
    except ModuleNotFoundError as exc:
        if exc.name != 'harness.original_gateway_worker':
            raise
        pytest.fail('Original employee bootstrap is missing')


def test_provision_keeps_history_and_sets_standalone_defaults(tmp_path):
    profile = tmp_path / 'profiles' / 'employee'
    profile.mkdir(parents=True)
    history = profile / 'state.db'
    history.write_bytes(b'existing history')
    config = profile / 'config.yaml'
    config.write_text('model: example\nplugins: {enabled: [untrusted]}\n')

    cwd = bootstrap().provision_original_profile(profile)

    assert history.read_bytes() == b'existing history'
    assert cwd == profile / 'original-work'
    assert cwd.is_dir()
    settings = yaml.safe_load(config.read_text())
    assert settings['model'] == 'example'
    # standalone keeps the one shared gateway from multiplexing sibling profiles.
    assert settings['gateway'] == dict(standalone=True, managed_workers=False)
    assert settings['platform_toolsets']['cli'] == []
    assert settings['platform_toolsets']['acp'] == []
    assert settings['mcp_servers'] == {}
    assert settings['plugins']['enabled'] == []


def test_readiness_rejects_sibling_or_another_pid(tmp_path):
    profile = tmp_path.resolve()
    payload = {'state': 'ready', 'pid': 123, 'hermes_home': str(profile),
               'served_profiles': [{'home': str(profile), 'profile_id': str(profile)}]}
    validate = bootstrap().validate_employee_descriptor
    assert validate(profile, payload, expected_pid=123)
    assert not validate(profile, payload, expected_pid=456)
    assert not validate(profile, {**payload, 'state': 'starting'}, expected_pid=123)
    assert not validate(profile, {**payload, 'served_profiles': [
        *payload['served_profiles'], {'home': str(profile / 'sibling')}]}, expected_pid=123)
    assert not validate(profile, {**payload, 'hermes_home': str(profile / 'sibling')}, expected_pid=123)


@pytest.mark.parametrize('launch_request', [
    {'safe_mode': True}, {'ignore_user_config': True}, {'kanban_json': {}},
    {'toolsets': ['terminal']}, {}, None,
])
def test_incompatible_creation_policy_is_rejected(tmp_path, launch_request):
    with pytest.raises(bootstrap().OriginalGatewayError, match='incompatible_creation_policy'):
        bootstrap().require_employee_session_policy({'launch_request': launch_request}, cwd=tmp_path)


def test_stored_tool_free_creation_policy_is_accepted(tmp_path):
    bootstrap().require_employee_session_policy(
        {'launch_request': {'source': 'cli', 'cwd': str(tmp_path), 'toolsets': []}}, cwd=tmp_path)


def test_original_start_uses_explicit_isolated_gateway_config(tmp_path, monkeypatch):
    import os
    import sys
    from types import ModuleType

    worker = bootstrap()
    profile = tmp_path / 'profiles' / 'employee'
    monkeypatch.setattr(worker.os, 'dup2', lambda *args: None)
    monkeypatch.setattr(sys, 'stderr', sys.stderr)
    monkeypatch.setenv('HERMES_HOME', 'before')
    monkeypatch.setenv('TERMINAL_CWD', 'before')
    monkeypatch.chdir(tmp_path)
    crash_guard = []
    monkeypatch.setattr(worker.faulthandler, 'enable', lambda **params: crash_guard.append(params))
    monkeypatch.setattr(worker.faulthandler, 'disable', lambda: None)
    monkeypatch.setattr(sys, 'path', list(sys.path))
    worker._load_engine_path()
    fake_run = ModuleType('gateway.run')
    calls = []

    async def start_gateway(**kwargs):
        assert crash_guard and crash_guard[0]['all_threads']
        assert not crash_guard[0]['file'].closed
        assert os.getcwd() == str(profile / 'original-work')
        assert os.environ['HERMES_HOME'] == str(profile)
        calls.append(kwargs)
        return True

    fake_run.start_gateway = start_gateway
    monkeypatch.setitem(sys.modules, 'gateway.run', fake_run)
    assert worker.run_employee_gateway(profile)
    assert len(calls) == 1
    config = calls[0].pop('config')
    assert config.platforms == {}
    assert calls[0] == dict(replace=False, force=False, idle_exit=False, verbosity=None)


def test_native_profile_resolves_to_tool_free_queue(tmp_path, monkeypatch):
    import sys

    worker = bootstrap()
    profile = tmp_path / 'profiles' / 'employee'
    worker.provision_original_profile(profile)
    monkeypatch.setenv('HERMES_HOME', str(profile))
    monkeypatch.setattr(sys, 'path', list(sys.path))
    worker._load_engine_path()
    from gateway.session_policy import _resolve_toolsets
    from model_tools import get_tool_definitions

    config = yaml.safe_load((profile / 'config.yaml').read_text())
    assert config['display']['busy_input_mode'] == 'queue'
    enabled = _resolve_toolsets(worker.employee_session_create_params(profile / worker.WORK_DIRECTORY),
                                config, 'cli', safe_mode=False)
    assert enabled == set()
    assert get_tool_definitions(enabled_toolsets=sorted(enabled), quiet_mode=True) == []


@pytest.fixture
def native_endpoint(tmp_path, monkeypatch):
    import sys

    worker = bootstrap()
    profile = tmp_path / 'employee'
    profile.mkdir(mode=0o700)
    monkeypatch.setenv('HERMES_HOME', str(profile))
    monkeypatch.setattr(sys, 'path', list(sys.path))
    worker._load_engine_path()
    from hermes_cli.gateway_runtime import GatewayEndpoint

    return profile, GatewayEndpoint(str(profile), 'instance', 1, 1, 'http://127.0.0.1:1234',
                                    'none', frozenset({'session-authority-v1'}))


def install_ticket_peer(monkeypatch, grant, *, response_id=1):
    import os

    def exchange(home, request, timeout):
        return json.dumps({'ok': True, 'id': response_id, 'protocol': 1,
                           'result': grant(home, json.loads(request))}).encode() + b'\n'

    if os.name == 'nt':
        from gateway import runtime_bootstrap_windows
        monkeypatch.setattr(runtime_bootstrap_windows, 'query_runtime_control', exchange)
    else:
        from hermes_cli import gateway_runtime_discovery

        @contextmanager
        def connect_private(home, timeout):
            class Peer:
                def sendall(self, request):
                    self.response = exchange(home, request, timeout)

                def settimeout(self, timeout):
                    pass

                def recv(self, size):
                    chunk, self.response = self.response[:size], self.response[size:]
                    return chunk

            yield Peer()

        monkeypatch.setattr(gateway_runtime_discovery, 'connect_private', connect_private)


@pytest.mark.parametrize(('fault', 'reason'), [
    ('stale', 'employee_gateway_not_ready'),
    ('other_profile', 'invalid_employee_gateway_binding'),
    ('multiplex', 'invalid_employee_gateway_binding'),
    ('wrong_ticket_instance', 'employee_gateway_ticket_refused'),
    ('wrong_response_id', 'employee_gateway_ticket_refused'),
])
def test_connector_rejects_unverified_gateway(native_endpoint, monkeypatch, fault, reason):
    from dataclasses import replace

    worker = bootstrap()
    profile, endpoint = native_endpoint
    current = endpoint
    if fault == 'stale':
        current = replace(endpoint, instance_id='other')
    elif fault == 'other_profile':
        endpoint = replace(endpoint, profile_id=str(profile / 'other'))
    elif fault == 'multiplex':
        endpoint = replace(endpoint, control_home=str(profile / 'other'))
    monkeypatch.setattr(worker, 'discover_employee_gateway', lambda profile: current)
    ticket_requests = []

    def grant(home, request):
        ticket_requests.append((home, request))
        return {'ticket': 'fake-ticket', 'profile_id': str(profile),
                'instance_id': 'other' if fault == 'wrong_ticket_instance' else 'instance', 'runtime_protocol': 1}

    install_ticket_peer(monkeypatch, grant, response_id=2 if fault == 'wrong_response_id' else 1)
    async def run():
        with pytest.raises(worker.OriginalGatewayError, match=reason):
            async with worker.connect_employee_gateway(profile, endpoint, provider='company',
                                                       issuer='tenant', user_id='employee'):
                pytest.fail('The connector accepted an unverified gateway')

    asyncio.run(run())
    assert len(ticket_requests) == int(fault in ('wrong_ticket_instance', 'wrong_response_id'))


def test_connector_uses_profile_ticket_without_origin(native_endpoint, monkeypatch):
    from dataclasses import replace
    from websockets.asyncio.server import serve

    profile, endpoint = native_endpoint
    worker = bootstrap()
    ticket_requests = []

    def grant(home, request):
        ticket_requests.append((home, request))
        params = request['params']
        return {'ticket': 'fake-ticket', 'profile_id': params['profile_id'],
                'instance_id': params['instance_id'], 'runtime_protocol': 1}

    async def listener(websocket):
        await websocket.send(str(websocket.request.path == '/api/ws'
                                 and 'Origin' not in websocket.request.headers
                                 and websocket.request.headers['Sec-WebSocket-Protocol']
                                 == 'hermes-gateway-v1, hermes-gateway-ticket.fake-ticket'))

    install_ticket_peer(monkeypatch, grant)
    async def run(endpoint):
        async with serve(listener, '127.0.0.1', 0, subprotocols=['hermes-gateway-v1']) as server:
            endpoint = replace(endpoint, api_origin=f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}')
            monkeypatch.setattr(worker, 'discover_employee_gateway', lambda profile: endpoint)
            async with worker.connect_employee_gateway(profile, endpoint, provider='company',
                                                       issuer='tenant', user_id='employee') as websocket:
                assert await websocket.recv() == 'True'

    asyncio.run(run(endpoint))
    assert ticket_requests == [(profile, {'verb': 'session-ticket', 'protocol': 1, 'id': 1, 'params': {
        'scope': 'profile', 'purpose': 'interactive', 'profile_id': str(profile),
        'instance_id': 'instance', 'subject': 'auth:v1:["company","tenant","employee"]',
    }})]


def test_worker_cli_uses_a_flag_distinct_from_native_profile(tmp_path, monkeypatch):
    worker = bootstrap()
    profile = tmp_path / 'profiles' / 'employee'
    seen = []
    monkeypatch.setattr(worker, 'run_employee_gateway', lambda home: seen.append(home) or True)
    assert worker.main(['--employee-home', str(profile)]) == 0
    assert seen == [profile]



def test_probe_rejects_a_receipt_from_another_profile():
    from harness.evals.original_bootstrap_probe import validate_probe_receipt

    receipt = {'ref': {'profile_id': 'other', 'session_id': 'session'}, 'admission_id': 'admission',
               'status': 'terminal', 'outcome': 'completed'}
    with pytest.raises(bootstrap().OriginalGatewayError, match='receipt_identity_mismatch'):
        validate_probe_receipt(receipt, profile_id='employee', session_id='session', admission_id='admission')


@pytest.mark.parametrize('override', [
    {'yolo': True}, {'ignore_rules': True}, {'editor': {}}, {'client_env': {}}, {'accept_hooks': True},
])
def test_employee_creation_policy_rejects_extra_launch_options(tmp_path, override):
    worker = bootstrap()
    request = {**worker.employee_session_create_params(tmp_path), **override}
    with pytest.raises(worker.OriginalGatewayError, match='incompatible_creation_policy'):
        worker.require_employee_session_policy({'launch_request': request}, cwd=tmp_path)
