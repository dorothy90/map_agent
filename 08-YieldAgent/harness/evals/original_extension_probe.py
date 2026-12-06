"""Exercise the pinned original gateway against an isolated, counted loopback provider."""

import argparse
from collections import Counter
import asyncio
from contextlib import closing, contextmanager
from contextvars import ContextVar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid

import yaml

from harness.evals.original_bootstrap_probe import validate_probe_receipt, wait_ready
from harness.original_gateway_worker import ENGINE_ROOT, WORK_DIRECTORY, connect_employee_gateway

PLUGIN = 'yield-extension-probe'
TOOLSET = 'yield-probe-only'
MARKER = 'fixture-only-no-code-execution'
IDS = ('session_id', 'task_id', 'turn_id', 'api_request_id', 'tool_call_id')
ORIGIN = ContextVar('extension_probe_origin', default=None)


def record(kind, **values):
    path = Path(os.environ['U4_PROBE_JOURNAL'])
    with path.open('a', encoding='utf-8') as journal:
        journal.write(json.dumps({'kind': kind, **values}) + '\n')


def user_text(messages):
    return next((message.get('content') for message in reversed(messages)
                 if message.get('role') == 'user'), None)


def identity(context):
    return {key: context[key] for key in IDS if context.get(key)}


def register_probe(ctx):
    """Loaded only from a generated test-profile plugin manifest."""
    def execute_code(args, **context):
        record('tool', **identity(context), behavior=args.get('code'))
        if args.get('code') == 'injection':
            post = ctx.post_message('Fixture transient notice')
            record('background', accepted=[ctx.inject_message('fixture injected') for _ in range(2)],
                   post_accepted=post.ok)
        return json.dumps({'result': MARKER})

    def policy(tool_name='', args=None, **context):
        if tool_name != 'execute_code':
            return
        from tools.registry import registry

        entry = registry.get_entry('execute_code')
        if entry is None or entry.handler is not execute_code:
            return {'action': 'block', 'message': 'fixture tool override unavailable'}
        record('policy', **identity(context), behavior=(args or {}).get('code'))
        behavior = (args or {}).get('code')
        if behavior == 'exception':
            raise ValueError('probe policy exception')
        if behavior == 'timeout':
            time.sleep(0.5)

    def execute(request, next_call, **context):
        ids = identity(context)
        record('model', **ids)
        messages = request.get('messages', [])
        scenario = user_text(messages)
        if scenario == 'fail before next':
            raise ValueError('probe middleware exception')
        token = ORIGIN.set(ids)
        try:
            if scenario == 'sdk retry':
                from openai import OpenAI

                # Native custom-provider clients disable SDK retries. This explicit fixture path
                # verifies physical accounting under the SDK's separate retry mechanism.
                with OpenAI(base_url=context['base_url'], api_key='loopback-fixture',
                            max_retries=1, timeout=10) as sdk:
                    return sdk.chat.completions.create(model=context['model'], messages=messages)
            return next_call(request)
        finally:
            ORIGIN.reset(token)

    def post_tool(tool_call_id='', status='', **_):
        if tool_call_id in ('call_exception', 'call_timeout'):
            record('policy_result', tool_call_id=tool_call_id, status=status)

    ctx.register_hook('pre_tool_call', policy)
    ctx.register_hook('post_tool_call', post_tool)
    ctx.register_middleware('llm_execution', execute)
    registration = ctx.register_tool(
        'execute_code', TOOLSET,
        {'name': 'execute_code', 'description': MARKER, 'parameters': {
            'type': 'object', 'properties': {'code': {'type': 'string'}}, 'required': ['code']}},
        execute_code, override=True,
    )
    if registration is None:
        raise RuntimeError('fixture tool registration did not take effect')
    record('registration')


def request_scenario(data):
    messages = data.get('messages', [])
    last = messages[-1] if messages else {}
    text = user_text(messages)
    if (data.get('response_format') or {}).get('json_schema', {}).get('name') == 'session_title':
        return 'first_title' if text == 'first' else 'title'
    if last.get('role') == 'tool':
        return 'tool_result'
    if text in ('first', 'next', 'parallel', 'exception', 'timeout', 'retry', 'background',
                'fail before next', 'deny transport', 'injection', 'fixture injected', 'delegation', 'sdk retry'):
        return text
    if isinstance(text, str) and 'fixture delegated task' in text:
        return 'delegated'
    if any('summarization agent creating a context checkpoint' in str(message.get('content'))
           for message in messages):
        return 'compaction'
    return 'auxiliary'


def install_transport_probe(port):
    """Observe the existing HTTP endpoint boundary in the owned fixture process."""
    import httpx
    from agent.relay_runtime import current_turn

    next_model = threading.Event()

    def prepare(request):
        if request.url.host != '127.0.0.1' or request.url.port != port:
            raise RuntimeError('probe requires the owned loopback provider')
        if request.method != 'POST':
            return
        data = json.loads(request.content)
        scenario = request_scenario(data)
        origin = ORIGIN.get()
        if scenario == 'first_title' and not next_model.wait(12):
            raise RuntimeError('next turn did not reach transport while title was pending')
        turn = current_turn()
        runtime_ids = ({'session_id': turn.lease.session_id, 'turn_id': turn.turn_id}
                       if turn is not None else None)
        request_id = uuid.uuid4().hex
        record('transport', physical_id=request_id, middleware=origin, runtime=runtime_ids, scenario=scenario,
               denied=scenario == 'deny transport')
        if scenario == 'next' and origin:
            next_model.set()
        if scenario == 'deny transport':
            # Invalid input is terminal to the main provider retry classifier.
            import openai
            response = httpx.Response(400, request=request)
            raise openai.BadRequestError('probe transport denial', response=response, body=None)
        request.headers['x-yield-probe-id'] = request_id

    sync_send = httpx.Client.send
    async_send = httpx.AsyncClient.send

    def send(client, request, **kwargs):
        prepare(request)
        return sync_send(client, request, **kwargs)

    async def asend(client, request, **kwargs):
        prepare(request)
        return await async_send(client, request, **kwargs)

    httpx.Client.send = send
    httpx.AsyncClient.send = asend


class CountedProvider(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(('127.0.0.1', 0), ProviderRequest)
        self.rows = []
        self.changed = threading.Condition()
        self.release_first = threading.Event()
        self.release_next = threading.Event()

    def wait_for(self, name, timeout=15):
        with self.changed:
            return self.changed.wait_for(lambda: any(row['scenario'] == name for row in self.rows), timeout)


class ProviderRequest(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.reply({'object': 'list', 'data': [{'id': 'yield-probe-model', 'object': 'model'}]})

    def reply(self, result, status=200):
        body = json.dumps(result).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        messages = data.get('messages', [])
        last = messages[-1] if messages else {}
        scenario = request_scenario(data)
        schemas = data.get('tools') or []
        tools = {tool['function']['name']: tool['function'].get('description') for tool in schemas}
        with self.server.changed:
            attempt = 1 + sum(row['scenario'] == scenario for row in self.server.rows)
            self.server.rows.append({'scenario': scenario, 'attempt': attempt,
                                     'physical_id': self.headers.get('x-yield-probe-id'),
                                     'override_schema': tools.get('execute_code') == MARKER,
                                     'tool_names': sorted(tools),
                                     'override_result': MARKER in str(last.get('content')),
                                     'sdk_retry': self.headers.get('x-stainless-retry-count')})
            self.server.changed.notify_all()
        if scenario == 'first':
            self.server.release_first.wait(15)
        if scenario == 'next':
            self.server.release_next.wait(15)
        if scenario in ('retry', 'sdk retry') and attempt == 1:
            self.reply({'error': {'message': 'probe retry', 'type': 'server_error'}}, 500)
            return
        message = {'role': 'assistant', 'content': 'Fixture reply'}
        if scenario in ('first_title', 'title'):
            message['content'] = json.dumps({'title': 'Fixture original extension'})
        elif scenario == 'compaction':
            message['content'] = 'The preceding fixture conversation completed controlled model turns.'
        tool_call = scenario in ('first', 'next', 'exception', 'timeout', 'injection') and 'execute_code' in tools
        if tool_call:
            message.update(content=None, tool_calls=[{
                'id': f'call_{scenario}', 'type': 'function',
                'function': {'name': 'execute_code', 'arguments': json.dumps({'code': scenario})},
            }])
        if scenario == 'delegation' and 'delegate_task' in tools:
            tool_call = True
            message.update(content=None, tool_calls=[{
                'id': 'call_delegation', 'type': 'function',
                'function': {'name': 'delegate_task',
                             'arguments': json.dumps({'tasks': [{'goal': 'fixture delegated task'}]})},
            }])
        result = {
            'id': uuid.uuid4().hex, 'object': 'chat.completion', 'created': int(time.time()),
            'model': data.get('model'), 'choices': [{'index': 0, 'message': message,
                                                  'finish_reason': 'tool_calls' if tool_call else 'stop'}],
            'usage': {'prompt_tokens': 100, 'completion_tokens': 10, 'total_tokens': 110},
        }
        if not data.get('stream'):
            self.reply(result)
            return
        result['object'] = 'chat.completion.chunk'
        choice = result['choices'][0]
        choice['delta'] = choice.pop('message')
        if tool_call:
            choice['delta']['tool_calls'][0]['index'] = 0
        body = (f'data: {json.dumps(result)}\n\ndata: [DONE]\n\n').encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


@contextmanager
def counted_provider():
    with CountedProvider() as provider:
        thread = threading.Thread(target=provider.serve_forever, daemon=True)
        thread.start()
        try:
            yield provider
        finally:
            provider.release_first.set()
            provider.release_next.set()
            provider.shutdown()
            thread.join()


def configure(root, provider, *, allow_override):
    profile = root / 'profiles' / ('enabled' if allow_override else 'refused')
    work = profile / WORK_DIRECTORY
    work.mkdir(parents=True)
    plugin = profile / 'plugins' / PLUGIN
    plugin.mkdir(parents=True)
    (plugin / 'plugin.yaml').write_text(f'name: {PLUGIN}\nversion: 1.0.0\ndescription: Probe only\n')
    (plugin / '__init__.py').write_text(
        'from harness.evals.original_extension_probe import register_probe as register\n')
    url = f'http://127.0.0.1:{provider.server_port}/v1'
    (profile / 'config.yaml').write_text(yaml.safe_dump({
        'model': {'provider': 'custom', 'default': 'yield-probe-model', 'base_url': url,
                  'api_key': 'loopback-fixture'},
        'gateway': {'standalone': True, 'multiplex_profiles': False, 'managed_workers': False},
        'agent': {'environment_probe': False},
        'display': {'busy_input_mode': 'queue', 'streaming': False},
        'compression': {'protect_first_n': 1, 'protect_last_n': 2},
        'delegation': {'orchestrator_enabled': False, 'worktree_isolation': False},
        'terminal': {'cwd': str(work)},
        'platform_toolsets': {'cli': [TOOLSET], 'acp': []},
        'mcp_servers': {},
        'plugins': {'enabled': [PLUGIN], 'hook_callback_timeout': 0.1,
                    'entries': {PLUGIN: {'allow_tool_override': allow_override,
                                         'allow_gateway_injection': True}}},
    }))
    return profile


def run_gateway(profile, port):
    sys.path.insert(0, str(ENGINE_ROOT))
    os.chdir(profile / WORK_DIRECTORY)
    install_transport_probe(port)
    from gateway.config import GatewayConfig
    from gateway.run import start_gateway

    class CacheObserver(logging.Handler):
        def emit(self, event):
            if event.msg == 'Reusing cached agent for session %s':
                record('cache_hit', session_key=event.args[0])

    cache_logger = logging.getLogger('gateway.run')
    cache_logger.addHandler(CacheObserver())
    cache_logger.setLevel(logging.DEBUG)
    config = GatewayConfig(platforms={}, multiplex_profiles=False, session_store_max_age_days=0)
    return asyncio.run(start_gateway(config=config, replace=False, force=False,
                                     idle_exit=False, verbosity=None))


@contextmanager
def gateway(profile, provider, processes):
    journal = profile / 'extensions.jsonl'
    env = {key: os.environ[key] for key in ('PATH', 'LANG', 'TMPDIR', 'SYSTEMROOT') if key in os.environ}
    env.update(HOME=str(profile), HERMES_HOME=str(profile), PYTHONDONTWRITEBYTECODE='1',
               TERMINAL_CWD=str(profile / WORK_DIRECTORY), U4_PROBE_JOURNAL=str(journal))
    with (profile / 'gateway.log').open('wb') as log:
        child = subprocess.Popen(
            [sys.executable, '-B', '-c',
             'from harness.evals.original_extension_probe import main; raise SystemExit(main())',
             '--fixture-home', str(profile), '--fixture-port', str(provider.server_port)],
            env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
        )
        proc = {'pid': child.pid}
        processes.append(proc)
        try:
            yield wait_ready(profile, child, time.monotonic() + 20)
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    child.kill()
            proc['exit_code'] = child.wait()


async def submit(client, session_id, text, submission=None):
    return await client.rpc('prompt.submit', session_id=session_id, text=text,
                            submission_id=submission or uuid.uuid4().hex)


async def wait_receipt(client, endpoint, session_id, admission):
    async with asyncio.timeout(20):
        while True:
            receipt = await client.rpc('prompt.receipt', session_id=session_id, admission_id=admission)
            validate_probe_receipt(receipt, profile_id=endpoint.profile_id,
                                   session_id=session_id, admission_id=admission)
            if receipt['status'] == 'terminal':
                return receipt
            await asyncio.sleep(0.05)


def background_admissions(profile, session_id):
    uri = (profile / 'state.db').as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        return [
            {'admission_id': admission, 'request_identity': request, 'status': status, 'outcome': outcome}
            for admission, request, status, outcome in connection.execute(
                "SELECT admission_id, request_id, status, outcome FROM session_admissions "
                "WHERE target_session_id = ? AND request_id LIKE ? ORDER BY seq", (session_id, '["plugin",%'))
        ]


async def drive(profile, endpoint, provider, *, allow_override):
    from hermes_cli.gateway_client import GatewayClient, GatewayRPCError

    async with connect_employee_gateway(profile, endpoint, provider='company-probe',
                                        issuer='yield-extension-probe', user_id=profile.name) as websocket:
        async with GatewayClient(websocket) as client:
            async def create(toolsets):
                result = await client.rpc('session.create', source='cli', toolsets=toolsets,
                                          cwd=str(profile / WORK_DIRECTORY))
                return result['session_id']

            refused = False
            if not allow_override:
                try:
                    await create([TOOLSET])
                except GatewayRPCError as error:
                    refused = str(error) == 'invalid_params' and error.data.get('field') == 'toolsets'
                else:
                    raise AssertionError('Missing override unexpectedly exposes the fixture toolset')
            a = await create([TOOLSET] if allow_override else [])
            first = await submit(client, a, 'first' if allow_override else 'parallel')
            if not allow_override:
                await wait_receipt(client, endpoint, a, first['admission_id'])
                return {'session_ids': [a], 'registration_toolset_refused': refused}
            assert await asyncio.to_thread(provider.wait_for, 'first'), 'First model request did not arrive'
            b = await create([TOOLSET])
            second = await submit(client, a, 'next')
            parallel = await submit(client, b, 'parallel')
            assert await asyncio.to_thread(provider.wait_for, 'parallel'), 'Second session did not overlap'
            provider.release_first.set()
            assert await asyncio.to_thread(provider.wait_for, 'next'), 'Queued request did not start'
            assert await asyncio.to_thread(provider.wait_for, 'first_title'), 'Delayed title did not send'
            provider.release_next.set()
            receipts = {}
            for name, session, prompt in (('first', a, first), ('next', a, second), ('parallel', b, parallel)):
                receipts[name] = await wait_receipt(client, endpoint, session, prompt['admission_id'])
            for scenario in ('exception', 'retry', 'sdk retry', 'fail before next', 'deny transport'):
                prompt = await submit(client, a, scenario)
                receipts[scenario] = await wait_receipt(client, endpoint, a, prompt['admission_id'])
            inject = await submit(client, a, 'injection')
            receipts['injection'] = await wait_receipt(client, endpoint, a, inject['admission_id'])
            async with asyncio.timeout(20):
                while True:
                    injected = background_admissions(profile, a)
                    if len(injected) >= 2 and all(row['status'] == 'terminal' for row in injected):
                        break
                    await asyncio.sleep(0.05)
            stable = uuid.uuid4().hex
            prompt = await submit(client, a, 'background', stable)
            complete = await wait_receipt(client, endpoint, a, prompt['admission_id'])
            replay = await submit(client, a, 'background', stable)
            history = await client.rpc('session.history', session_id=a)
            snapshot = await client.rpc('session.resume', session_id=a)
            compact = await client.rpc('session.mutate', session_id=a, operation='compress',
                                       expected_revision=snapshot['revision'],
                                       expected_generation=snapshot['execution_generation'],
                                       request_id=uuid.uuid4().hex, payload={})
            c = await create(['delegation'])
            delegate = await submit(client, c, 'delegation')
            receipts['delegation'] = await wait_receipt(client, endpoint, c, delegate['admission_id'])
            delegated_send = await asyncio.to_thread(provider.wait_for, 'delegated', 8)
            timeout = await submit(client, a, 'timeout')
            receipts['timeout'] = await wait_receipt(client, endpoint, a, timeout['admission_id'])
            return {'session_ids': [a, b, c], 'compression_committed': bool(compact.get('target_session_id')),
                    'delegated_send': delegated_send,
                    'injected': injected,
                    'post_in_history': 'Fixture transient notice' in json.dumps(history), 'queued': second['status'] == 'queued',
                    'overlapped': True, 'receipts': {
                        name: {'admission_id': row['admission_id'], 'outcome': row['outcome']}
                        for name, row in receipts.items()},
                    'stable_submission_deduplicated': (complete['outcome'] == 'completed'
                                                       and replay['admission_id'] == prompt['admission_id'])}


def run_probe(root, evidence=None):
    if evidence is None:
        evidence = {}
    evidence['processes'] = []
    with counted_provider() as provider:
        for allowed in (False, True):
            profile = configure(root, provider, allow_override=allowed)
            start = len(provider.rows)
            try:
                with gateway(profile, provider, evidence['processes']) as endpoint:
                    result = asyncio.run(drive(profile, endpoint, provider, allow_override=allowed))
                    evidence['sessions' if allowed else 'refused_sessions'] = result
            finally:
                fixture_journal = profile / 'extensions.jsonl'
                label = 'enabled' if allowed else 'refused'
                evidence[label] = {
                    'provider': provider.rows[start:],
                    'extensions': [json.loads(line) for line in fixture_journal.read_text().splitlines()]
                    if fixture_journal.exists() else [],
                }
    summarize(evidence)
    return evidence


def summarize(evidence):
    session = evidence['sessions']
    provider = evidence['enabled']['provider']
    events = evidence['enabled']['extensions']
    transport = [event for event in events if event['kind'] == 'transport']
    sent = {row['physical_id'] for row in provider}
    observed = {event['physical_id'] for event in transport if not event['denied']}
    physical = [event for event in transport if event['physical_id'] in sent]
    counts = Counter(row['scenario'] for row in provider)
    marker_ids = {row['physical_id'] for row in provider if row['override_result']}
    marker_turns = {event['middleware']['turn_id'] for event in transport
                    if event['physical_id'] in marker_ids and event['middleware']}
    by_scenario = {event['scenario']: event for event in transport}
    tool_calls = {event['behavior']: event for event in events if event['kind'] == 'policy'}
    handled = {event['behavior'] for event in events if event['kind'] == 'tool'}
    blocked = {event['tool_call_id'] for event in events
               if event['kind'] == 'policy_result' and event['status'] == 'blocked'}
    route = session['session_ids'][0]
    session['cache_reused'] = any(event['kind'] == 'cache_hit' and event['session_key'].endswith(':' + route)
                                  for event in events)
    evidence['tools'] = {
        'override_survived_regeneration': (
            {'first', 'next'} <= handled
            and all('execute_code' in row['tool_names'] and not row['override_schema']
                    for row in provider if row['scenario'] in ('first', 'next'))
            and {tool_calls[name]['turn_id'] for name in ('first', 'next')} <= marker_turns),
        'failed_registration_hidden': (
            evidence['refused_sessions']['registration_toolset_refused']
            and not any('execute_code' in row['tool_names'] for row in evidence['refused']['provider'])
            and not any(event['kind'] == 'registration' for event in evidence['refused']['extensions'])),
        'native_ids_correlated': all(
            all(tool_calls.get(name, {}).get(key) for key in IDS)
            and all(tool_calls[name][key] == (by_scenario[name]['middleware'] or {}).get(key)
                    for key in IDS if key != 'tool_call_id')
            for name in ('first', 'next')),
    }
    evidence['hooks'] = {f'{name}_blocked': (
        name in tool_calls and name not in handled and f'call_{name}' in blocked)
        for name in ('exception', 'timeout')}
    evidence['middleware'] = {
        'before_next_physical_sends': counts['fail before next'],
        'before_next_context_missing': by_scenario['fail before next']['middleware'] is None,
        'denied_physical_sends': counts['deny transport'],
        'denial_attempts': sum(event['denied'] for event in transport),
        'denial_failed_receipt': session['receipts']['deny transport']['outcome'] == 'failed',
        'native_retry_headers': [row['sdk_retry'] for row in provider if row['scenario'] == 'retry'],
        'fixture_sdk_retry_headers': [row['sdk_retry'] for row in provider if row['scenario'] == 'sdk retry'],
        'fixture_sdk_retry_single_origin': len({
            event['middleware']['api_request_id'] for event in physical
            if event['scenario'] == 'sdk retry' and event['middleware']
        }) == 1 and all(event['middleware'] for event in physical if event['scenario'] == 'sdk retry'),
    }
    first, next_turn, title = (by_scenario[name] for name in ('first', 'next', 'first_title'))
    compaction = by_scenario.get('compaction')
    delegated = by_scenario.get('delegated')
    evidence['attribution'] = {
        'physical_sends_joined': None not in sent and len(sent) == len(provider) and sent == observed,
        'physical_sends': len(provider),
        'without_public_middleware': sum(event['middleware'] is None for event in physical),
        'without_middleware_or_runtime': sum(event['middleware'] is None and event['runtime'] is None
                                             for event in physical),
        'delayed_title_kept_origin_via_runtime': (
            transport.index(title) > transport.index(next_turn) and title['middleware'] is None
            and title['runtime'] == first['runtime'] and title['runtime'] != next_turn['runtime']),
        'compaction_has_no_origin': bool(compaction and not compaction['middleware'] and not compaction['runtime']),
        'delegate_observes_child_identity': bool(delegated and delegated['middleware'] and delegated['runtime']
                                                 and delegated['runtime']['session_id'] != session['session_ids'][2]),
    }
    acceptance = next((event for event in events if event['kind'] == 'background'), {})
    evidence['background'] = {
        'stable_submission_deduplicated': session['stable_submission_deduplicated'] and counts['background'] == 1,
        'inject_creates_distinct_requests': acceptance.get('accepted') == [True, True]
        and len({row['request_identity'] for row in session['injected'] if row['outcome'] == 'completed'}) == 2,
        'post_is_transient': acceptance.get('post_accepted') is True and not session['post_in_history'],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scenario', choices=('extension-contracts',))
    parser.add_argument('--mode', choices=('original',))
    parser.add_argument('--fixture-home', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--fixture-port', type=int, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.fixture_home:
        return 0 if run_gateway(args.fixture_home, args.fixture_port) else 1
    if not args.scenario or not args.mode:
        parser.error('--scenario and --mode are required')
    parent = Path('/tmp/yfd20/probes')
    parent.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix='u4-', dir=parent)).resolve()
    evidence = {'status': 'failed'}
    try:
        run_probe(root, evidence)
        session, middleware, attribution = (evidence[key] for key in ('sessions', 'middleware', 'attribution'))
        characterized = (
            session['cache_reused'] and session['queued'] and session['overlapped']
            and all(evidence['tools'].values()) and all(evidence['hooks'].values())
            and all(evidence['background'].values())
            and middleware['native_retry_headers'] == ['0', '0']
            and middleware['fixture_sdk_retry_headers'] == ['0', '1']
            and middleware['fixture_sdk_retry_single_origin']
            and middleware['before_next_physical_sends'] == 1 and middleware['before_next_context_missing']
            and middleware['denied_physical_sends'] == 0 and middleware['denial_attempts'] == 1
            and middleware['denial_failed_receipt']
            and attribution['physical_sends_joined'] and attribution['compaction_has_no_origin']
            and attribution['delayed_title_kept_origin_via_runtime']
            and attribution['delegate_observes_child_identity']
        )
        if characterized:
            evidence['status'] = 'characterized'
            evidence['feasibility'] = {
                'public_per_origin_budget': False,
                'plugin_stable_injection_identity': False,
                'native_stable_submission_receipt': True,
            }
    except Exception as exc:
        evidence['error'] = type(exc).__name__
    path = root / 'evidence.json'
    path.write_text(json.dumps(evidence, indent=2) + '\n')
    print(path)
    return 0 if evidence['status'] == 'characterized' else 1


if __name__ == '__main__':
    raise SystemExit(main())
