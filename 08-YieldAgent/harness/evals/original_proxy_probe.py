"""Real network company proxy probes; live models take credentials only from environment."""

import argparse
import asyncio
from contextlib import asynccontextmanager, contextmanager, nullcontext
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from pathlib import Path
import socket
import math
import statistics
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI, Request
import httpx
import uvicorn
import yaml
from websockets.asyncio.client import connect

from harness.evals.original_auth_probe import ProbeAuth, ProbeFailure, ORIGIN, owned_mongo, require
from harness.evals.original_bootstrap_probe import check_worker_rows
from harness.gateway.routes import build_gateway_router
from harness.gateway.services import GatewayServices
from harness.original_gateway_worker import _load_engine_path
from harness.store import HarnessStore

QUEUED_TEXT = 'After the list, reply with a short greeting.'
STEER_TEXT = 'Use concise wording for the remaining sentences.'
MANUAL_TITLE = 'Manual probe title'


@contextmanager
def fixture_provider():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass
        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            title = bool(data.get('response_format'))
            text = '{"title":"Probe"}' if title else 'A fixture response.'
            message = {'role': 'assistant', 'content': text}
            response = {'id': uuid4().hex, 'object': 'chat.completion', 'created': 1,
                        'model': data.get('model'), 'choices': [{'index': 0, 'message': message,
                        'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 20, 'completion_tokens': 5, 'total_tokens': 25}}
            self.send_response(200)
            streaming = data.get('stream') and not title
            self.send_header('Content-Type', 'text/event-stream' if streaming else 'application/json')
            self.end_headers()
            try:
                if not streaming:
                    self.wfile.write(json.dumps(response).encode())
                    return
                user = next((m.get('content','') for m in reversed(data['messages']) if m.get('role') == 'user'), '')
                count = 100 if user.startswith('Write a numbered list of ') else 2
                for index in range(count):
                    chunk = {**response, 'object': 'chat.completion.chunk', 'choices': [
                        {'index': 0, 'delta': {'content': 'fixture '}, 'finish_reason': None}]}
                    self.wfile.write(('data: '+json.dumps(chunk)+'\n\n').encode())
                    self.wfile.flush()
                    time.sleep(.03)
                chunk['choices'] = [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]
                self.wfile.write(('data: '+json.dumps(chunk)+'\n\ndata: [DONE]\n\n').encode())
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/v1'
        finally:
            server.shutdown()
            thread.join()


@asynccontextmanager
async def proxy_server(root, uri, auth, evidence):
    @asynccontextmanager
    async def lifespan(app):
        store = HarnessStore(uri, 'original_proxy_probe')
        services = GatewayServices(store, None, chat_mode='original')
        app.state.services = services
        try:
            yield
        finally:
            gateway = services.original_gateway
            await services.close()
            child = gateway.child
            evidence['gateways'] = [{'pid': child.pid, 'profile': str(gateway.profile), 'exit_code': child.returncode}
                                    ] if child else []
            evidence['gateways_stopped'] = child is None or child.returncode is not None
            store.client.close()
    app = FastAPI(lifespan=lifespan)
    class Services:
        async def serve_ws(self, websocket, principal, manifest, mode):
            await websocket.app.state.services.serve_ws(websocket, principal, manifest, mode)
    @app.post('/api/auth/ws-ticket')
    async def ticket(request: Request):
        principal = await auth.resolve(request)
        return {'ticket': auth.mint(principal.user_id)}
    app.include_router(build_gateway_router(auth, origin_policy=auth, ticket_verifier=auth,
                                           services=Services(), rpc_mode='authority'))
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level='error', access_log=False))
        server.install_signal_handlers = lambda: None
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(20):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError('proxy_start_failed')
                    await asyncio.sleep(.02)
            yield f'http://127.0.0.1:{port}', app
        finally:
            server.should_exit = True
            await task


async def receipt(client, sid, admission, timeout):
    async with asyncio.timeout(timeout):
        while True:
            result = await client.rpc('prompt.receipt', session_id=sid, admission_id=admission)
            if result['status'] == 'terminal':
                return result
            await asyncio.sleep(.05)


def control_prompt(sentences):
    return (f'Write a numbered list of {sentences} distinct detailed sentences about software testing. '
            'Write every numbered item in full. Do not summarize or stop before the final item.')


async def wait_for_overlap(events, admissions, timeout, *, event_type='message.start'):
    """Native message.start names a committed execution claim, before model text is available."""
    async with asyncio.timeout(timeout):
        while True:
            observed = []
            for sid, admission in admissions:
                matching = [(stamp, event) for stamp, event in events
                            if event.get('session_id') == sid
                            and (event.get('admission_id') or (event.get('payload') or {}).get('admission_id')) == admission]
                require(not any(event.get('type') == 'message.complete' for _, event in matching),
                        'turn_finished_before_concurrency_check')
                first = next(((stamp, event) for stamp, event in matching
                              if event.get('type') == event_type
                              and (event_type != 'message.delta' or (event.get('payload') or {}).get('text'))
                              and type(event.get('execution_generation')) is int
                              and event['execution_generation'] > 0), None)
                if first:
                    stamp, event = first
                    observed.append({'session_id': sid, 'admission_id': admission,
                                     'execution_generation': event['execution_generation'],
                                     'event_type': event_type, 'observed_at': stamp})
            if len(observed) == len(admissions):
                return observed
            await asyncio.sleep(.005)


async def reconnect_replay(base, auth, sid):
    """A fresh connection reads the display projection the console hydrates from after a page refresh."""
    from harness.evals.original_lifecycle_probe import browser_client
    async with browser_client(base, auth) as (_, client):
        snapshot = await client.rpc('session.resume', session_id=sid, display_projection=True)
    # The console hydrates raw ``messages``; ``display_messages`` is the engine's own TUI projection.
    history, display = snapshot.get('messages') or [], snapshot.get('display_messages') or []
    users = [row for row in display if row.get('role') == 'user']
    steer = next((row for row in users if row.get('text') == STEER_TEXT), {})
    return {'user_texts': [row.get('text') for row in users],
            'raw_user_rows': [{'content': str(row.get('content')), 'display_kind': row.get('display_kind')}
                              for row in history if row.get('role') == 'user'],
            'steer_display_kind': steer.get('display_kind'),
            'row_keys': sorted({key for row in history + display for key in row})}


async def title_priority(base, auth, client, events, sid, timeout):
    """The auto title lands after the turn (live session.info and a fresh list); a manual rename keeps priority."""
    async def title_of(session_id):
        return (await client.rpc('session.info', session_id=session_id)).get('title')

    async with asyncio.timeout(timeout):
        while not (generated := await title_of(sid)):
            await asyncio.sleep(.05)
    live = any(event.get('type') == 'session.info' and event.get('session_id') == sid
               and (event.get('payload') or {}).get('title') == generated for _, event in events)
    from harness.evals.original_lifecycle_probe import browser_client
    async with browser_client(base, auth) as (_, fresh):
        listed = {row.get('session_id'): row.get('title') for row in (await fresh.rpc('session.list', limit=50))['sessions']}
    manual = (await client.rpc('session.create', request_id=uuid4().hex))['session_id']
    snapshot = await client.rpc('session.resume', session_id=manual)
    await client.rpc('session.mutate', session_id=manual, request_id=uuid4().hex,
                     expected_revision=snapshot['revision'], expected_generation=snapshot['execution_generation'],
                     operation='rename', payload={'title': MANUAL_TITLE})
    turn = await submit(client, manual, 'hello')
    require((await receipt(client, manual, turn['admission_id'], timeout))['outcome'] == 'completed',
            'manual_title_turn_not_completed')
    # The auto title of the comparison session took this long; give the renamed session the same window.
    await asyncio.sleep(1)
    return {'generated': generated, 'live_session_info_event': live, 'relisted': listed.get(sid),
            'manual_after_turn': await title_of(manual)}


async def submit(client, sid, text):
    identity = uuid4().hex
    result = await client.rpc('prompt.submit', session_id=sid, submission_id=identity, text=text)
    return {**result, 'probe_submission_id': identity}


async def exercise(root, uri, args, evidence):
    _load_engine_path()
    from hermes_cli.gateway_client import GatewayClient
    auth = ProbeAuth()
    profile = root / 'profiles' / 'employee-a'
    profile.mkdir(parents=True)
    model = {'provider': args.provider, 'default': args.model}
    if args.base_url:
        model.update(base_url=args.base_url)
    (profile / 'config.yaml').write_text(yaml.safe_dump({'model': model, 'display': {'streaming': True}}))
    with patch('harness.native_hermes.original_profile_path', lambda: profile):
        async with proxy_server(root, uri, auth, evidence) as (base, app):
            evidence['proxy_origin'] = base
            async with httpx.AsyncClient() as browser:
                response = await browser.post(base + '/api/auth/ws-ticket', headers=auth.headers('a'))
                response.raise_for_status()
                ticket = response.json()['ticket']
            startup = time.monotonic()
            url = base.replace('http:', 'ws:') + '/api/ws?ticket=' + ticket
            headers = auth.headers('a')
            headers.pop('Origin')
            async with connect(url, origin=ORIGIN, additional_headers=headers, proxy=None,
                               max_size=8 * 1024 * 1024) as websocket:
                async with GatewayClient(websocket) as client:
                    await client.rpc('session.list', limit=1)
                    require(not client.events.empty(), 'ready_not_before_initial_reply')
                    evidence['ready_before_initial_list_reply'] = True
                    async with asyncio.timeout(args.timeout):
                        while True:
                            frame = await client.events.get()
                            if frame.get('params', {}).get('type') == 'gateway.ready':
                                break
                    evidence['startup_seconds'] = time.monotonic() - startup
                    events = []
                    async def collect():
                        while True:
                            frame = await client.events.get()
                            if isinstance(frame, dict):
                                events.append((time.monotonic(), frame.get('params', {})))
                    collector = asyncio.create_task(collect())
                    try:
                        creation_started = time.monotonic()
                        a = (await client.rpc('session.create', request_id=uuid4().hex))['session_id']
                        evidence['session_create_seconds'] = time.monotonic() - creation_started
                        gateway = app.state.services.original_gateway
                        pid = gateway.child.pid
                        evidence['gateway_pid'] = pid
                        if args.scenario == 'greeting':
                            turns = []
                            evidence['turns'] = turns
                            for index in range(args.turns):
                                begin = time.monotonic()
                                admission = await submit(client, a, args.text)
                                ack = time.monotonic() - begin
                                result = await receipt(client, a, admission['admission_id'], args.timeout)
                                require(result['outcome'] == 'completed', 'greeting_not_completed')
                                async with asyncio.timeout(args.timeout):
                                    while not any(e.get('type') == 'message.complete'
                                                  and (e.get('payload') or {}).get('admission_id') == admission['admission_id']
                                                  for _,e in events):
                                        await asyncio.sleep(.01)
                                relevant = [(t, e) for t, e in events if e.get('session_id') == a
                                            and (e.get('admission_id') or (e.get('payload') or {}).get('admission_id')) == admission['admission_id']]
                                delta = next((t-begin for t,e in relevant if e.get('type') == 'message.delta'
                                              and (e.get('payload') or {}).get('text')), None)
                                complete = next((t-begin for t,e in relevant if e.get('type') == 'message.complete'), None)
                                require(complete is not None, 'completion_event_missing')
                                turns.append({'turn': index+1, 'first_delta_seconds': delta,
                                              'total_seconds': complete, 'receipt_seconds': time.monotonic()-begin,
                                              'ack_seconds': ack, 'pid': gateway.child.pid,
                                              'admission_id': admission['admission_id']})
                            require(all(row['pid'] == pid for row in turns), 'gateway_restarted_per_message')
                            evidence['cold_connection_to_complete_seconds'] = evidence['startup_seconds'] + evidence['session_create_seconds'] + turns[0]['total_seconds']
                            warm = turns[1:]
                            evidence['warm_summary'] = {}
                            for field in ('first_delta_seconds', 'total_seconds'):
                                values = sorted(row[field] for row in warm if row[field] is not None)
                                evidence['warm_summary'][field] = {'samples': len(values),
                                    'median': statistics.median(values) if values else None,
                                    'p95_nearest_rank': values[math.ceil(.95*len(values))-1] if values else None}
                            evidence['titles'] = await title_priority(base, auth, client, events, a, args.timeout)
                        else:
                            b = (await client.rpc('session.create', request_id=uuid4().hex))['session_id']
                            long_text = control_prompt(args.control_sentences)
                            first, second = await asyncio.gather(submit(client, a, long_text),
                                                                 submit(client, b, long_text))
                            overlap = await wait_for_overlap(events, [(a, first['admission_id']),
                                                                      (b, second['admission_id'])], args.timeout)
                            info = overlap[0]
                            evidence['concurrent_admissions'] = [first['admission_id'], second['admission_id']]
                            evidence['concurrency_observed_at'] = time.monotonic()
                            evidence['concurrency_basis'] = 'native_committed_message_start'
                            evidence['concurrent_executions'] = overlap
                            if args.scenario == 'interrupt':
                                interrupt_at = time.monotonic()
                                evidence['interrupt'] = await client.rpc('session.interrupt', session_id=a,
                                                                         execution_generation=info['execution_generation'])
                                ar = await receipt(client, a, first['admission_id'], args.timeout)
                                br = await receipt(client, b, second['admission_id'], args.timeout)
                                require(ar['outcome'] == 'interrupted' and br['outcome'] == 'completed', 'interrupt_isolation_failed')
                                evidence['outcomes'] = {'a': ar['outcome'], 'b': br['outcome']}
                                evidence['b_delta_after_interrupt'] = any(t > interrupt_at and e.get('session_id') == b
                                    and e.get('admission_id') == second['admission_id'] and e.get('type') == 'message.delta' for t,e in events)
                                require(evidence['b_delta_after_interrupt'], 'b_no_progress_after_interrupt')
                            else:
                                queued = await submit(client, a, QUEUED_TEXT)
                                require(queued['status'] == 'queued', 'busy_input_not_queued')
                                evidence['queued_admission'] = queued['admission_id']
                                guidance = await submit(client, a, STEER_TEXT)
                                require(guidance['status'] == 'queued', 'steer_input_not_queued')
                                await wait_for_overlap(events, [(a, first['admission_id'])], args.timeout,
                                                       event_type='message.delta')
                                transfer = await client.rpc('prompt.steer_queued', session_id=a, admission_id=guidance['admission_id'])
                                require(transfer.get('admission_id') == guidance['admission_id']
                                        and transfer.get('ref', {}).get('session_id') == a
                                        and transfer.get('status') == 'started'
                                        and transfer.get('execution_generation') == info['execution_generation'],
                                        'steer_transfer_identity_mismatch')
                                evidence['steer_transfer'] = {key: transfer.get(key) for key in ('status','outcome','execution_generation','admission_id')}
                                evidence['steered_admission'] = guidance['admission_id']
                                results = [await receipt(client, sid, row['admission_id'], args.timeout)
                                           for sid,row in ((a,first),(b,second),(a,queued))]
                                require(all(row['outcome'] == 'completed' for row in results), 'queued_turn_not_completed')
                                evidence['outcomes'] = [row['outcome'] for row in results]
                                guided = await receipt(client, a, guidance['admission_id'], args.timeout)
                                require(guided['outcome'] in ('steered', 'completed'), 'steer_not_processed')
                                generation = guided.get('execution_generation')
                                require(type(generation) is int and (generation == info['execution_generation']
                                        if guided['outcome'] == 'steered' else generation > info['execution_generation']),
                                        'steer_settlement_generation_mismatch')
                                evidence['steer_final_generation'] = generation
                                replay = await client.rpc('prompt.submit', session_id=a, submission_id=queued['probe_submission_id'],
                                                          text=QUEUED_TEXT)
                                require(replay['admission_id'] == queued['admission_id'], 'queued_replay_duplicated')
                                history = await client.rpc('session.resume', session_id=a)
                                user_messages = [row for row in history['messages'] if row.get('role') == 'user']
                                require(sum(QUEUED_TEXT in str(row.get('content'))
                                            for row in user_messages) == 1, 'queued_input_not_once')
                                require(sum(STEER_TEXT in str(row.get('content'))
                                            for row in user_messages) == 1, 'steer_input_not_once')
                                evidence['queued_and_guidance_processed_once'] = True
                                evidence['reconnect_replay'] = await reconnect_replay(base, auth, a)
                                evidence['steer_outcome'] = guided['outcome']
                            require(gateway.child.pid == pid, 'control_changed_gateway_pid')
                        evidence['managed_worker_executions'] = check_worker_rows(profile, a)
                        creation_id = uuid4().hex
                        metadata = await client.rpc('session.create', request_id=creation_id, source='gui')
                        sid = metadata['session_id']
                        repeated = await client.rpc('session.create', request_id=creation_id, source='gui')
                        require(repeated['session_id'] == sid, 'create_retry_not_idempotent')
                        for operation,payload in (('rename', {'title': 'Probe renamed'}),
                                                  ('sidebar', {'hidden': True}),
                                                  ('sidebar', {'hidden': False}),
                                                  ('archive', {'archived': True}),
                                                  ('archive', {'archived': False}), ('delete', {})):
                            snapshot = await client.rpc('session.resume', session_id=sid)
                            await client.rpc('session.mutate', session_id=sid, request_id=uuid4().hex,
                                             expected_revision=snapshot['revision'],
                                             expected_generation=snapshot['execution_generation'],
                                             operation=operation, payload=payload)
                        listing = await client.rpc('session.list')
                        require(sid not in [row['session_id'] for row in listing['sessions']], 'delete_still_listed')
                        evidence['metadata_mutations'] = ['rename', 'hide', 'unhide', 'archive', 'unarchive', 'delete']
                        evidence['create_retry_same_session'] = True
                    finally:
                        collector.cancel()
                        await asyncio.gather(collector, return_exceptions=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scenario', choices=('greeting','interrupt','busy'), required=True)
    parser.add_argument('--provider', default='openrouter')
    parser.add_argument('--model', required=True)
    parser.add_argument('--base-url')
    parser.add_argument('--text', default='안녕')
    parser.add_argument('--turns', type=int, default=11)
    parser.add_argument('--control-sentences', type=int, default=4000,
                        help='Requested generation length for one interrupt/busy attempt; no automatic live retries')
    parser.add_argument('--timeout', type=float, default=180)
    parser.add_argument('--mongod', default='mongod')
    parser.add_argument('--fixture', action='store_true', help='Use a local counted-model fixture, never live performance evidence')
    args = parser.parse_args(argv)
    if args.control_sentences < 1 or args.turns < 1 or args.timeout <= 0:
        parser.error('control-sentences, turns and timeout must be positive')
    root = Path(tempfile.mkdtemp(prefix='yfd20-u6-')).resolve()
    evidence = {'status': 'failed', 'scenario': args.scenario, 'processes': [],
                'control_sentences': args.control_sentences,
                'company_auth': 'simulated_resolver_real_network_origin_and_ticket_gate'}
    try:
        with fixture_provider() if args.fixture else nullcontext(None) as provider:
            if provider:
                args.provider, args.base_url = 'custom', provider
            evidence['model_mode'] = 'local_fixture' if provider else 'live_provider'
            with owned_mongo(root, args, evidence) as uri:
                asyncio.run(exercise(root, uri, args, evidence))
        evidence['status'] = 'passed'
    except Exception as exc:
        evidence['error_type'] = type(exc).__name__
        if isinstance(exc, ProbeFailure):
            evidence['error'] = str(exc)
    output = root / 'evidence.json'
    output.write_text(json.dumps(evidence, indent=2) + '\n')
    print(output)
    return 0 if evidence['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
