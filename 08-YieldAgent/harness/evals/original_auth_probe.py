"""Exercise the company relay: two employees on one shared original gateway and an owned Mongo."""

import argparse
import asyncio
from contextlib import asynccontextmanager, contextmanager
import json
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
from traceback import walk_tb
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pymongo import MongoClient
from pymongo.errors import PyMongoError
from starlette.websockets import WebSocketDisconnect

from harness.evals.original_bootstrap_probe import configure_probe_model, owned_worker, wait_ready
from harness.gateway.auth import AuthenticationFailure, Principal
from harness.gateway.original_proxy import IDENTITY_ISSUER, IDENTITY_PROVIDER
from harness.gateway.routes import build_gateway_router
from harness.gateway.services import GatewayServices
from harness.original_gateway_worker import connect_employee_gateway, employee_session_create_params, employee_work_directory
from harness.store import HarnessStore


ORIGIN = 'https://employee-probe.invalid'


class ProbeFailure(RuntimeError):
    pass


def require(condition, reason):
    if not condition:
        raise ProbeFailure(reason)


class ProbeAuth:
    """Simulated company verification and principal-bound one-use tickets."""

    def __init__(self):
        self.credentials = {uuid4().hex: user for user in ('a', 'b')}
        self.tickets = {}

    def headers(self, user):
        credential = next(token for token, owner in self.credentials.items() if owner == user)
        return {'Authorization': f'Bearer {credential}', 'Origin': ORIGIN}

    def mint(self, user):
        ticket = uuid4().hex
        self.tickets[ticket] = user
        return ticket

    async def resolve(self, connection):
        credential = connection.headers.get('authorization', '').removeprefix('Bearer ')
        if credential not in self.credentials:
            raise AuthenticationFailure()
        return Principal(self.credentials[credential])

    async def allows(self, websocket, principal):
        return websocket.headers.get('origin') == ORIGIN

    async def verify_and_consume(self, websocket, principal):
        ticket = websocket.query_params.get('ticket')
        if self.tickets.get(ticket) != principal.user_id:
            return False
        del self.tickets[ticket]
        return True


def wait_for_mongo(uri, child, deadline):
    with MongoClient(uri, serverSelectionTimeoutMS=300) as client:
        while time.monotonic() < deadline and child.poll() is None:
            try:
                server = client.admin.command('serverStatus')
                if server.get('pid') == child.pid and child.poll() is None:
                    return
            except PyMongoError:
                time.sleep(.1)
    raise ProbeFailure('owned_mongo_not_ready')


@contextmanager
def owned_mongo(root, args, evidence):
    mongod = shutil.which(args.mongod)
    require(mongod, 'mongod_not_found')
    with socket.socket() as available:
        available.bind(('127.0.0.1', 0))
        port = available.getsockname()[1]
    data = root / 'mongo'
    data.mkdir(mode=0o700)
    child = subprocess.Popen([mongod, '--dbpath', str(data), '--bind_ip', '127.0.0.1',
                              '--port', str(port), '--nounixsocket'],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    record = {'pid': child.pid, 'port': port, 'role': 'mongo'}
    evidence['processes'].append(record)
    try:
        uri = f'mongodb://127.0.0.1:{port}/?directConnection=true'
        wait_for_mongo(uri, child, time.monotonic() + args.timeout)
        yield uri
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
        record['exit_code'] = child.wait()


def call(ws, method, **params):
    rid = uuid4().hex
    ws.send_json({'jsonrpc': '2.0', 'id': rid, 'method': method, 'params': params})
    while True:
        frame = ws.receive_json()
        if frame.get('id') == rid:
            return frame


def result(ws, method, **params):
    frame = call(ws, method, **params)
    if 'result' not in frame:
        error = frame.get('error') or {}
        code, reason = error.get('code'), error.get('message')
        if (type(code) is int and isinstance(reason, str) and len(reason) <= 80
                and reason.isascii() and reason.replace('_', '').isalnum()):
            raise ProbeFailure(f'expected_success_{method}_{code}_{reason}')
        raise ProbeFailure(f'expected_success_{method}')
    return frame['result']


def denied(ws, method, reason, **params):
    frame = call(ws, method, **params)
    require(frame.get('error', {}).get('message') == reason, f'expected_refusal_{method}')


def denied_upgrade(browser, auth, user, ticket, **headers):
    try:
        with browser.websocket_connect(f'/api/ws?ticket={ticket}',
                                       headers={**auth.headers(user), **headers}):
            raise ProbeFailure('expected_rejected_upgrade')
    except WebSocketDisconnect as exc:
        require(exc.code == 1008, 'unexpected_upgrade_close_code')


def complete_victim_turn(ws, sid, args, evidence):
    receipt = result(ws, 'prompt.submit', session_id=sid, submission_id=uuid4().hex, text=args.text)
    admission_id = receipt['admission_id']
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        receipt = result(ws, 'prompt.receipt', session_id=sid, admission_id=admission_id)
        if receipt['status'] == 'terminal':
            require(receipt['outcome'] == 'completed', 'victim_turn_failed')
            evidence['victim_admission_id'] = admission_id
            return
        require(receipt['status'] in ('queued', 'started'), 'victim_turn_unsettled')
        time.sleep(.2)
    raise ProbeFailure('victim_turn_timed_out')


async def create_unregistered(profile, endpoint):
    from hermes_cli.gateway_client import GatewayClient

    async with connect_employee_gateway(profile, endpoint, provider=IDENTITY_PROVIDER,
                                        issuer=IDENTITY_ISSUER, user_id='a') as socket:
        async with GatewayClient(socket) as client:
            cwd = employee_work_directory(profile, 'a')
            cwd.mkdir(parents=True, exist_ok=True)
            result = await client.rpc('session.create', **employee_session_create_params(cwd))
            return result['session_id']


def probe_rest(browser, auth, aid, bid, evidence):
    for user, own, foreign in (('a', aid, bid), ('b', bid, aid)):
        listed = browser.get('/api/sessions', headers=auth.headers(user))
        require(listed.status_code == 200, 'rest_session_list_failed')
        ids = {row['id'] for row in listed.json()['sessions']}
        require(own in ids and foreign not in ids, 'rest_session_list_scope')
        require(browser.get(f'/api/sessions/{own}/messages', headers=auth.headers(user)).status_code == 200,
                'rest_own_messages_failed')
        require(browser.get(f'/api/sessions/{foreign}/messages', headers=auth.headers(user)).status_code == 404,
                'rest_foreign_messages_not_denied')
    config = browser.get('/api/config', headers=auth.headers('a'))
    require(config.status_code == 200, 'rest_config_failed')
    evidence['rest_busy_input_mode'] = (config.json().get('display') or {}).get('busy_input_mode')
    require(evidence['rest_busy_input_mode'] == 'queue', 'rest_config_not_original_profile')


def probe_browser(browser, auth, args, evidence, unregistered, profile):
    def connect(user, ticket):
        return browser.websocket_connect(f'/api/ws?ticket={ticket}', headers=auth.headers(user))

    ticket_a, ticket_b = auth.mint('a'), auth.mint('b')
    denied_upgrade(browser, auth, 'a', ticket_a, Origin='https://denied.invalid')
    denied_upgrade(browser, auth, 'b', ticket_a)
    denied_upgrade(browser, auth, 'a', ticket_a, Authorization='Bearer not-authorized')
    with connect('a', ticket_a) as a, connect('b', ticket_b) as b:
        ready = a.receive_json()
        require(ready.get('method') == 'event' and ready.get('params', {}).get('type') == 'gateway.ready',
                'native_ready_event_missing')
        require(result(a, 'gateway.ping') == {'ok': True}, 'native_heartbeat_failed')
        own_b = result(b, 'session.create', request_id='first')
        a_folder, b_folder = (employee_work_directory(profile, user) for user in ('a', 'b'))
        # A browser-supplied cwd naming another employee's folder is ignored.
        own_a = result(a, 'session.create', request_id='first', cwd=str(b_folder))
        aid, bid = own_a['session_id'], own_b['session_id']
        require(aid != bid, 'session_collision')
        cwds = {user: created['info']['launch_request']['cwd'] for user, created in (('a', own_a), ('b', own_b))}
        require(cwds == {'a': str(a_folder), 'b': str(b_folder)} and a_folder.is_dir() and b_folder.is_dir(),
                'employee_cwd_not_pinned')
        evidence['session_cwds'] = cwds
        evidence['sessions'] = [aid, bid]
        if args.text is not None:
            complete_victim_turn(b, bid, args, evidence)
        before = result(b, 'session.resume', session_id=bid)
        if args.text is not None:
            require(before['message_count'] >= 2, 'victim_turn_missing_transcript')
        for name, own, remote in ((a, aid, bid), (b, bid, aid)):
            rows = result(name, 'session.list')['sessions']
            ids = {row['session_id'] for row in rows}
            require(own in ids and remote not in ids and unregistered not in ids, 'session_listing_scope')
        denied(a, 'session.resume', 'session_not_found', session_id=unregistered)
        for method, params in {
            'session.resume': {},
            'session.info': {},
            'prompt.submit': {'text': 'denied test input', 'submission_id': 'must-not-admit'},
            'prompt.receipt': {'admission_id': evidence.get('victim_admission_id', 'guessed-admission')},
            'prompt.cancel': {'admission_id': evidence.get('victim_admission_id', 'guessed-admission')},
            'session.interrupt': {'execution_generation': before['execution_generation']},
            'session.events.since': {'last_sequence': before['last_sequence'], 'replay_epoch': before['replay_epoch']},
            'session.detach': {'subscription_id': before['subscription_id']},
            'config.set': {'key': 'busy', 'value': 'steer'},
        }.items():
            denied(a, method, 'session_not_found', session_id=bid, **params)
        denied(a, 'session.list', 'invalid_params', profile='b')
        denied(a, 'session.resume', 'invalid_params', session_id={'profile': 'b', 'session_id': bid})
        require(result(a, 'session.create', request_id='first')['session_id'] == aid, 'creation_retry_changed_session')
        denied(a, 'prompt.submit', 'invalid_params', session_id=aid, submission_id='file',
               text='blocked file upload', attachments=[{'path': '/probe-only', 'mime': 'text/plain'}])
        denied(a, 'groups.attachment.download', 'method_not_allowed', session_id=bid, ticket='guess')
        denied(a, 'file.attach', 'method_not_allowed', session_id=bid, path='/probe-only')
        denied(a, 'worker.register', 'method_not_allowed', session_id=bid)
        denied(a, 'prompt.submit', 'native_input_directive_not_allowed', session_id=aid,
               submission_id='fake-command', text='/help')
        denied(a, 'prompt.replace_queued', 'native_input_directive_not_allowed', session_id=aid,
               submission_id='fake-replacement', admission_id='guess', text='@file:probe-only')
        denied(a, 'prompt.submit', 'invalid_params', session_id=aid,
               submission_id='hosted:guess', text='probe')
        resource = {'path': '/outputs/probe/probe/probe.txt', 'session_id': bid}
        response = browser.post('/api/files/ticket', headers=auth.headers('a'),
                                json={'route': 'download', **resource})
        require(response.status_code == 404, 'foreign_download_ticket_not_denied')
        response = browser.get('/api/fs/download', headers=auth.headers('a'),
                               params={**resource, 'ticket': 'guess'})
        require(response.status_code == 403, 'foreign_download_not_denied')
        after = result(b, 'session.resume', session_id=bid)
        require(after['messages'] == before['messages'] and after['pending'] == before['pending'],
                'victim_state_changed')
        evidence['victim_message_count'] = after['message_count']
        evidence['victim_transcript_unchanged'] = True
        probe_rest(browser, auth, aid, bid, evidence)

    denied_upgrade(browser, auth, 'a', ticket_a)
    with connect('a', auth.mint('a')) as a:
        own = result(a, 'session.resume', session_id=aid)
        require(own['session_id'] == aid, 'own_reconnect_failed')
        result(a, 'session.events.since', session_id=aid,
               replay_epoch=own['replay_epoch'], last_sequence=own['last_sequence'])
        denied(a, 'session.resume', 'session_not_found', session_id=bid)
    evidence['reconnect'] = 'own_resumed_foreign_denied'


class OwnedGateway:
    """The shared gateway this probe started itself, in place of the app's on-demand owner."""

    def __init__(self, profile, endpoint):
        self.profile, self.endpoint = profile.resolve(), endpoint

    async def acquire(self):
        return self.endpoint

    async def close(self):
        pass


def run(root, args, evidence):
    homes = root / 'profiles'
    homes.mkdir(mode=0o700)
    profile = homes / 'original-shared'
    configure_probe_model(profile, args)
    with owned_mongo(root, args, evidence) as uri:
        with owned_worker(profile, evidence) as (child, record):
            endpoint = wait_ready(profile, child, time.monotonic() + args.timeout)
            record['api_origin'] = endpoint.api_origin
            before = asyncio.run(create_unregistered(profile, endpoint))
            evidence['unregistered_session'] = before
            auth = ProbeAuth()
            gateway = OwnedGateway(profile, endpoint)

            @asynccontextmanager
            async def lifespan(app):
                store = HarnessStore(uri, 'original_auth_probe')
                try:
                    app.include_router(build_gateway_router(
                        auth, origin_policy=auth, ticket_verifier=auth, rpc_mode='authority',
                        services=GatewayServices(store, None, chat_mode=args.mode, original_gateway=gateway),
                    ))
                    yield
                finally:
                    store.client.close()

            with patch('harness.native_hermes.original_profile_path', lambda: profile):
                with TestClient(FastAPI(lifespan=lifespan)) as browser:
                    probe_browser(browser, auth, args, evidence, before, profile.resolve())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scenario', choices=('employee-isolation',), required=True)
    parser.add_argument('--mode', choices=('original',), required=True)
    parser.add_argument('--mongod', default='mongod')
    parser.add_argument('--provider', help='Configured Hermes provider for the shared probe profile.')
    parser.add_argument('--model', help='Configured Hermes model for the shared probe profile.')
    parser.add_argument('--base-url', help='OpenAI-compatible endpoint for a custom provider.')
    parser.add_argument('--text', help='Populate the victim transcript with one real model turn.')
    parser.add_argument('--timeout', type=float, default=90)
    args = parser.parse_args(argv)
    root = Path(tempfile.mkdtemp(prefix='yfd20-u3-')).resolve()
    evidence = {'scenario': args.scenario, 'mode': args.mode, 'browser_auth': 'simulated',
                'browser_hop': 'fastapi_testclient_asgi', 'upstream_hop': 'native_loopback_websocket',
                'victim_model_turn': args.text is not None, 'processes': [], 'status': 'failed'}
    try:
        run(root, args, evidence)
        evidence['status'] = 'passed'
    except ProbeFailure as exc:
        evidence['error'] = str(exc)
    except Exception as exc:
        evidence['error'] = type(exc).__name__
        evidence['stack'] = [
            {'file': Path(frame.f_code.co_filename).name, 'function': frame.f_code.co_name, 'line': line}
            for frame, line in list(walk_tb(exc.__traceback__))[-12:]
        ]
    path = root / 'evidence.json'
    path.write_text(json.dumps(evidence, indent=2) + '\n', encoding='utf-8')
    print(path)
    return 0 if evidence['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
