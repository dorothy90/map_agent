"""Yield tools and artifact delivery over the company WS and original gateway."""

import argparse
import asyncio
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from bson import ObjectId
import httpx
import yaml

from harness.config import Settings
from harness.evals.original_lifecycle_probe import browser_client
from harness.evals.original_proxy_probe import ProbeAuth, owned_mongo, proxy_server, receipt, require
from harness.evals.original_bootstrap_probe import check_worker_rows
from harness.original_gateway_worker import _load_engine_path

YIELD_TOOLS = {'read_result', 'query_db', 'list_tables', 'load_wafer_maps', 'render_yield_table', 'query_lot_history'}
KERNEL_CODE = ("total = sum(range(10))\n"
               "(publish_directory / 'kernel_probe.html').write_text(f'<html><body>kernel {total}</body></html>')\n"
               "print('kernel total', total)")

CLARIFY_QUESTION, CLARIFY_ANSWER = 'Which threshold?', '95 percent'
STEER_TEXT = 'Mention the lowest wafer first.'
REDIRECT_TEXT = 'Use the 85 percent threshold instead.'
APPROVAL_REASON = 'Fixture rule: confirm before reading results.'
USABLE_READ = {'success', 'partial', 'empty'}
# Started in the worker through PYTHONPATH: once the company plugin registers, add the
# pre_tool_call hook a Hermes plugin uses to escalate a tool to the human-approval gate
# (hermes_cli/plugins.py _get_pre_tool_call_directive_details, tools/approval.py request_tool_approval).
APPROVAL_HOOK = '''
import importlib.abc, importlib.machinery, sys

def _approve(tool_name='', **_):
    if tool_name == 'read_result':
        return {'action': 'approve', 'message': REASON}

class _Finder(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path, target=None):
        if name != 'harness.original_yield_plugin':
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, path)
        load = spec.loader.exec_module
        def exec_module(module):
            load(module)
            register = module.register
            def with_rule(ctx):
                bridge = register(ctx)
                ctx.register_hook('pre_tool_call', _approve)
                return bridge
            module.register = with_rule
        spec.loader.exec_module = exec_module
        return spec

sys.meta_path.insert(0, _Finder())
'''


@dataclass
class TurnEvidence:
    outcome: str
    tool_events: list
    observations: list
    run_view_result_ids: set
    answer_text: str
    answer_artifact_issues: list


def expected_sandbox(isolation):
    from harness.config import LocalIsolationSettings, SeatbeltIsolationSettings, WindowsIsolationSettings
    return next((name for kind, name in ((WindowsIsolationSettings, 'appcontainer'),
                                         (SeatbeltIsolationSettings, 'sandbox-exec'),
                                         (LocalIsolationSettings, 'bwrap')) if isinstance(isolation, kind)), None)


def verdict(turn, expect, *, require_read=True, expected_sandbox=None):
    """Failure codes for one turn. Grounding and unrequested artifacts are recorded by the caller, never failed."""
    failures = []
    if turn.outcome != 'completed':
        failures.append('native_yield_turn_not_completed')
    starts = turn.tool_events.count('tool.start')
    if not starts or starts != turn.tool_events.count('tool.complete'):
        failures.append('native_tool_events_unpaired')
    if require_read and not any(row['effect'] == 'read' and row['status'] in USABLE_READ
                                for row in turn.observations):
        failures.append('read_observation_missing')
    if turn.run_view_result_ids != {row['result_id'] for row in turn.observations}:
        failures.append('business_read_projection_missing')
    if not turn.answer_text.strip():
        failures.append('answer_text_empty')
    if turn.answer_artifact_issues:
        failures.append('answer_artifact_link_unresolved')
    if any(row['tool_name'] == 'execute_code' and row.get('sandbox') != expected_sandbox
           for row in turn.observations):
        failures.append('kernel_sandbox_unverified')
    if expect == 'artifact' and not any(row['artifact_refs'] for row in turn.observations):
        failures.append('yield_artifact_missing')
    return failures


@contextmanager
def provider_fixture():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            messages = request.get('messages', [])
            title = bool(request.get('response_format'))
            from agent.prompt_builder import STEER_MARKER_OPEN
            # A mid-turn steer row is guidance inside the running turn, not a new prompt.
            user_at = max((i for i, row in enumerate(messages) if row.get('role') == 'user'
                           and not str(row.get('content') or '').startswith(STEER_MARKER_OPEN)), default=-1)
            self.server.redirect_seen |= any(row.get('role') == 'user' and REDIRECT_TEXT in str(row.get('content'))
                                             for row in messages)
            self.server.steer_after_tool |= any(
                row.get('role') == 'tool' and nxt.get('role') == 'user' and STEER_TEXT in str(nxt.get('content'))
                for row, nxt in zip(messages[user_at + 1:], messages[user_at + 2:]))
            called = any(row.get('role') == 'tool' for row in messages[user_at + 1:])
            schemas = [row['function']['name'] for row in request.get('tools', [])]
            self.server.advertised.update(schemas)
            self.server.tool_results.extend(str(row.get('content'))[:4000] for row in messages[user_at + 1:]
                                            if row.get('role') == 'tool')
            # Like a model following the answer_refs contract, repeat the stored artifact link.
            links = [link for row in messages[user_at + 1:] if row.get('role') == 'tool'
                     for link in re.findall(r'\]\((/harness/artifacts/[^)\s]+)\)', str(row.get('content')))]
            answer = 'Fixture report ready.' + (f' [report]({links[0]})' if links else '')
            message = {'role': 'assistant', 'content': '{"title":"Fixture"}' if title else answer}
            finish = 'stop'
            user = str(messages[user_at].get('content') or '') if user_at >= 0 else ''
            if not title and not called and user.startswith(('RUN:', 'RESET:')):
                # Like a model turning the user's cell into one execute_code call.
                # Plugin pre_llm_call context is appended to the user turn; the cell ends at :END.
                reset, code = user.startswith('RESET:'), user.split(':', 1)[1].split('\n:END', 1)[0]
                self.server.tool_call = ('execute_code', {'code': code, 'reset': reset})
            if not title and not called:
                report = {'wafer_report': {'threshold_pct': 90, 'delivery': 'complete_answer'}} if self.server.report else {}
                name, arguments = self.server.tool_call or ('read_result', {
                    'result_id': self.server.result_id, **report})
                message.update(content=None, tool_calls=[{'id': 'fixture_report', 'type': 'function',
                    'function': {'name': name, 'arguments': json.dumps(arguments)}}])
                finish = 'tool_calls'
                if self.server.hold is not None and user_at >= 0:
                    # Keep the native turn's own model call in flight until the probe has sent its busy
                    # input; auxiliary requests without a user row are not the turn.
                    self.server.held.set()
                    self.server.hold.wait(30)
            response = {'id': uuid4().hex, 'object': 'chat.completion', 'created': 1,
                        'model': request.get('model'), 'choices': [{'index': 0, 'message': message,
                        'finish_reason': finish}], 'usage': {'prompt_tokens': 30, 'completion_tokens': 10, 'total_tokens': 40}}
            streaming = request.get('stream') and not title
            if streaming:
                delta = dict(message)
                if 'tool_calls' in delta:
                    delta['tool_calls'][0]['index'] = 0
                response.update(object='chat.completion.chunk', choices=[{'index': 0, 'delta': delta, 'finish_reason': finish}])
                body = ('data: ' + json.dumps(response) + '\n\ndata: [DONE]\n\n').encode()
            else:
                body = json.dumps(response).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream' if streaming else 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        server.advertised = set()
        server.result_id = ''
        server.report = True
        server.tool_call = None
        server.tool_results = []
        server.hold, server.held, server.steer_after_tool = None, threading.Event(), False
        server.redirect_seen = False
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def probe_settings(uri, *, fixture):
    settings = Settings() if fixture else Settings.from_env()
    return settings.model_copy(update={'mongo_uri': uri, 'mongo_db': 'original_proxy_probe'})


async def exercise(root, uri, provider, text, model, timeout, evidence, scenario='report', expect='text'):
    _load_engine_path()
    profile = root / 'profiles' / 'employee-a'
    profile.mkdir(parents=True)
    config = {'provider': 'custom' if provider else 'openrouter', 'default': model}
    if provider:
        config.update(base_url=f'http://127.0.0.1:{provider.server_port}/v1', api_key='loopback-fixture')
    (profile / 'config.yaml').write_text(yaml.safe_dump({'model': config, 'display': {'streaming': True}}))
    settings = probe_settings(uri, fixture=provider is not None and not scenario.startswith('kernel'))
    if scenario in ('kernel', 'kernel-isolation'):
        require(settings.web_python_enabled, 'kernel_scenario_requires_configured_isolation')
        provider.tool_call = ('execute_code', {'code': KERNEL_CODE})
    env = {'HARNESS_ORIGINAL_YIELD_TOOLS': '1',
           'HARNESS_ORIGINAL_BUSINESS_CONFIG': settings.model_dump_json(exclude={'api_key'})}
    if scenario == 'approval':
        hooks = root / 'approval_hook'
        hooks.mkdir()
        (hooks / 'sitecustomize.py').write_text(f'REASON = {APPROVAL_REASON!r}\n' + APPROVAL_HOOK)
        env['PYTHONPATH'] = os.pathsep.join(filter(None, [str(hooks), os.environ.get('PYTHONPATH')]))
    auth = ProbeAuth()
    with patch.dict(os.environ, env), patch('harness.native_hermes.original_profile_path', lambda: profile):
        async with proxy_server(root, uri, auth, evidence) as (base, app):
            from harness.router import router
            # The probe app has no cookie middleware; its fixed principal stands in for employee 'a'.
            app.state.harness = SimpleNamespace(store=app.state.services.store,
                                                settings=SimpleNamespace(principal='a', chat_mode='old'))
            app.state.gateway = app.state.services
            app.include_router(router)
            store = app.state.services.store
            evidence['phase'] = 'native_connection'
            async with browser_client(base, auth) as (_, client):
                evidence['phase'] = 'session_create'
                sid = (await client.rpc('session.create', request_id=uuid4().hex))['session_id']
                if provider:
                    evidence['phase'] = 'fixture_source'
                    observation = await store.put_result('a', sid, {
                        'run_id': 'fixture-source', 'invocation_id': uuid4().hex, 'tool_name': 'query_db',
                        'status': 'success', 'summary': 'Synthetic fixture measurements',
                        'scope': {}, 'provenance': {'data_origin': 'fixture'},
                    }, [{'LOT_ID': 'fixture-lot', 'PARAM_NM': 'fixture-yield', 'WFID': '1', 'VALUE': .85},
                        {'LOT_ID': 'fixture-lot', 'PARAM_NM': 'fixture-yield', 'WFID': '2', 'VALUE': .95}], [])
                    provider.result_id = observation.result_id
                    provider.report = expect == 'artifact'
                if scenario in ('kernel-isolation', 'kernel-interrupt'):
                    key = evidence['phase'] = scenario.replace('-', '_')
                    check = kernel_isolation if scenario == 'kernel-isolation' else kernel_interrupt
                    try:
                        evidence[key] = await check(client, sid, provider, timeout)
                    finally:
                        evidence['tool_results'] = list(provider.tool_results)
                    evidence.update(native_session_id=sid, managed_worker_executions=check_worker_rows(profile, sid))
                    return
                if scenario == 'clarify':
                    evidence['phase'] = 'clarify'
                    provider.tool_call = ('clarify', {'questions': [{'question': CLARIFY_QUESTION,
                                                                     'choices': ['90', '95']}]})
                    evidence['clarify'] = await clarify_after_reload(base, auth, client, sid, text, provider, timeout)
                    evidence.update(native_session_id=sid, managed_worker_executions=check_worker_rows(profile, sid))
                    return
                if scenario == 'approval':
                    evidence['phase'] = 'approval'
                    evidence['approval'] = await approval_after_reload(base, auth, client, sid, text, provider, timeout)
                    evidence.update(native_session_id=sid, managed_worker_executions=check_worker_rows(profile, sid))
                    return
                if scenario == 'steer':
                    evidence['phase'] = 'steer'
                    evidence['steer'] = await steer_mid_turn(client, store, sid, text, provider, timeout)
                    evidence.update(native_session_id=sid, managed_worker_executions=check_worker_rows(profile, sid))
                    return
                if scenario == 'redirect':
                    evidence['phase'] = 'redirect'
                    evidence['redirect'] = await redirect_mid_turn(client, store, sid, text, provider, timeout)
                    evidence.update(native_session_id=sid, managed_worker_executions=check_worker_rows(profile, sid))
                    return
                evidence['phase'] = 'native_turn'
                from harness.original_context import OriginalRunBindings
                original_bind = OriginalRunBindings.bind
                async def delayed_bind(bindings, scope, session_id, submission_id, native_receipt):
                    async with asyncio.timeout(timeout):
                        while not await bindings.rows.find_one({**scope, 'session_id': session_id,
                                'native.admission_id': native_receipt['admission_id']}):
                            await asyncio.sleep(.01)
                    evidence['binding_reconciled_before_proxy_reply'] = True
                    return await original_bind(bindings, scope, session_id, submission_id, native_receipt)
                with patch.object(OriginalRunBindings, 'bind', delayed_bind) if provider else nullcontext():
                    result = await client.rpc('prompt.submit', session_id=sid, submission_id=uuid4().hex, text=text)
                completed = await receipt(client, sid, result['admission_id'], timeout)
                if provider:
                    evidence['advertised_tools'] = sorted(provider.advertised)
                    evidence['tool_results'] = list(provider.tool_results)
                frames = []
                async with asyncio.timeout(timeout):
                    while True:
                        event = (await client.events.get()).get('params', {})
                        frames.append(event)
                        if (event.get('type') == 'message.complete' and
                                (event.get('admission_id') or event.get('payload', {}).get('admission_id')) == result['admission_id']):
                            break
                evidence['tool_events'] = [row['type'] for row in frames
                                           if row.get('type') in ('tool.start', 'tool.complete')]
                evidence['phase'] = 'business_projection'
                binding = await store.db.gateway_original_runs.find_one({'principal_id': 'a', 'session_id': sid,
                                                                         'native.admission_id': result['admission_id']})
                require(binding is not None, 'native_run_binding_missing')
                business = await store.db.gateway_original_business_runs.find_one({'_id': binding['run_id']})
                observations = (business or {}).get('observations', [])
                turn = await collect_turn(base, client, store, sid, completed, evidence['tool_events'],
                                          binding['run_id'], observations)
                kernel = scenario == 'kernel'
                evidence.update(expect=expect, business_observations=turn.observations, answer_text=turn.answer_text,
                                answer_artifact_issues=turn.answer_artifact_issues,
                                unrequested_artifacts=0 if expect == 'artifact' else
                                sum(len(row['artifact_refs']) for row in turn.observations),
                                # Record-only: a live grounding judge is deferred and never gates the probe.
                                grounding={'verdict': 'not_run', 'reason': 'record_only_judge_deferred'},
                                failures=verdict(turn, expect, require_read=not kernel,
                                                 expected_sandbox=expected_sandbox(settings.isolation)))
                require(not evidence['failures'], ','.join(evidence['failures']))
                if expect == 'text':
                    evidence.update(native_session_id=sid, admission_id=result['admission_id'],
                                    managed_worker_executions=check_worker_rows(profile, sid))
                    if provider:
                        require(set(evidence['advertised_tools']) == YIELD_TOOLS | {'clarify'}, 'unexpected_model_tools')
                    return
                artifacts = [artifact for row in observations for artifact in row.get('artifact_refs', [])]
                evidence['phase'] = 'artifact_download'
                artifact = artifacts[0]
                if scenario == 'kernel':
                    require(artifact.get('output_path', '').startswith('/outputs/'), 'kernel_output_path_missing')
                    blob = await store.blobs.open_download_stream(ObjectId(artifact['artifact_id']))
                    content = await blob.read()
                    require(b'kernel 45' in content, 'kernel_artifact_content_mismatch')
                    query = {'path': artifact['output_path'], 'session_id': sid}
                    from fastapi import FastAPI
                    from harness.gateway.routes import build_gateway_router
                    from harness.gateway.services import GatewayServices
                    files = FastAPI()
                    files.include_router(build_gateway_router(auth, origin_policy=auth, ticket_verifier=auth,
                                                              services=GatewayServices(store, None)))
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=files), base_url=base) as browser:
                        mint = await browser.post(base + '/api/files/ticket', headers=auth.headers('a'),
                                                  json={'route': 'download', **query})
                        require(mint.status_code == 200, 'generated_ticket_refused')
                        downloaded = await browser.get(base + '/api/fs/download', headers=auth.headers('a'),
                                                       params=query | mint.json())
                        require(downloaded.status_code == 200 and downloaded.content == content,
                                'generated_download_mismatch')
                        foreign = await browser.post(base + '/api/files/ticket', headers=auth.headers('b'),
                                                     json={'route': 'download', **query})
                        require(foreign.status_code == 404, 'generated_download_cross_employee')
                    evidence.update(kernel_output_path=artifact['output_path'], artifact_bytes=len(content),
                                    artifact_mime=artifact['mime'], generated_http_download_matches=True,
                                    generated_foreign_status=foreign.status_code,
                                    native_session_id=sid, admission_id=result['admission_id'],
                                    managed_worker_executions=check_worker_rows(profile, sid))
                    require(set(evidence['advertised_tools']) == YIELD_TOOLS | {'clarify', 'execute_code'},
                            'unexpected_model_tools')
                    return
                _, expected = await store.artifact('a', sid, artifact['artifact_id'])
                async with httpx.AsyncClient() as browser:
                    downloaded = await browser.get(base + '/harness/artifacts/' + artifact['artifact_id'],
                                                   params={'session_id': sid})
                    require(downloaded.status_code == 200 and downloaded.content == expected,
                            'artifact_download_mismatch')
                if scenario == 'reload':
                    evidence['phase'] = 'browser_reload'
                    evidence['reload'] = await replay_after_reload(base, auth, sid, text, expected, observations)
                evidence.update(artifact_bytes=len(expected), artifact_download_matches=True,
                                artifact_mime=artifact['mime'], native_session_id=sid,
                                admission_id=result['admission_id'], managed_worker_executions=check_worker_rows(profile, sid))
                if provider:
                    evidence['advertised_tools'] = sorted(provider.advertised)
                    require(set(evidence['advertised_tools']) == YIELD_TOOLS | {'clarify'}, 'unexpected_model_tools')


async def collect_turn(base, client, store, sid, completed, tool_events, run_id, observations):
    from harness.native_verification import inspect_answer_artifacts
    from harness.runtime.session_kernel import SessionKernels
    from harness.tools.registry import native_domain_registry

    registry = native_domain_registry()
    registry.add(SessionKernels().spec())
    rows = []
    for row in observations:
        item = {'tool_name': row['tool_name'], 'status': row['status'], 'result_id': row['result_id'],
                'effect': getattr(registry.tools.get(row['tool_name']), 'effect', None),
                'artifact_refs': row.get('artifact_refs', [])}
        if row['tool_name'] == 'execute_code':
            stored = (await store.observation('a', sid, row['result_id'])).model_dump(mode='json')
            item['sandbox'] = stored['scope'].get('execute_code', {}).get('kernel', {}).get('sandbox')
        rows.append(item)
    async with httpx.AsyncClient() as browser:
        run_view = await browser.get(base + '/runs/' + run_id)
    run_ids = {row['result_id'] for row in run_view.json()['observations']} if run_view.status_code == 200 else None
    snapshot = await client.rpc('session.resume', session_id=sid, display_projection=True)
    answer = next((str(row.get('text') or row.get('content') or '') for row in reversed(snapshot.get('messages') or [])
                   if row.get('role') == 'assistant' and (row.get('text') or row.get('content'))), '')
    try:
        issues = (await inspect_answer_artifacts(store, 'a', sid, answer))['issues']
    except Exception as exc:
        issues = [f'{type(exc).__name__}: answer artifact inspection failed']
    return TurnEvidence(outcome=completed['outcome'], tool_events=tool_events, observations=rows,
                        run_view_result_ids=run_ids, answer_text=answer, answer_artifact_issues=issues)


async def kernel_isolation(client, a, provider, timeout):
    """Two native sessions of one employee each get their own sandbox kernel; reset starts A over."""
    b = (await client.rpc('session.create', request_id=uuid4().hex))['session_id']

    async def cell(sid, text):
        seen = len(provider.tool_results)
        turn = await client.rpc('prompt.submit', session_id=sid, submission_id=uuid4().hex, text=text + '\n:END')
        require((await receipt(client, sid, turn['admission_id'], timeout))['outcome'] == 'completed',
                'kernel_cell_turn_not_completed')
        return ' '.join(provider.tool_results[seen:])

    def printed(output, label):
        # None when the cell never printed its label (a failed cell is not evidence of isolation).
        found = re.findall(label + r' (True|False)', output)
        return found[-1] == 'True' if found else None

    result = {'a_set': 'set 41' in await cell(a, "RUN:probe_value = 41\nprint('set', probe_value)"),
            'b_sees_a_variable': printed(await cell(b, "RUN:print('b_sees', 'probe_value' in globals())"), 'b_sees'),
            'a_persists_across_turns': 'a_sees 42' in await cell(a, "RUN:print('a_sees', probe_value + 1)"),
            'a_after_reset_sees_variable': printed(await cell(
                a, "RESET:print('after_reset', 'probe_value' in globals())"), 'after_reset')}
    require(result == {'a_set': True, 'b_sees_a_variable': False, 'a_persists_across_turns': True,
                       'a_after_reset_sees_variable': False}, 'kernel_session_isolation_failed')
    return result


async def kernel_interrupt(client, a, provider, timeout):
    """B's kernel keeps serving while A's long cell runs; interrupting A ends only A's turn and cell."""
    import time
    b = (await client.rpc('session.create', request_id=uuid4().hex))['session_id']

    async def submit_cell(sid, text):
        return (await client.rpc('prompt.submit', session_id=sid, submission_id=uuid4().hex,
                                 text=text + '\n:END'))['admission_id']

    async def cell(sid, text, label):
        seen = len(provider.tool_results)
        outcome = (await receipt(client, sid, await submit_cell(sid, text), timeout))['outcome']
        return outcome == 'completed' and label in ' '.join(provider.tool_results[seen:])

    long_cell = await submit_cell(a, "RUN:import time\ntime.sleep(90)\nprint('a_end')")
    generation = None
    async with asyncio.timeout(timeout):
        while generation is None:
            event = (await client.events.get()).get('params', {})
            if event.get('session_id') == a and event.get('type') == 'tool.start':
                generation = event.get('execution_generation')
                if type(generation) is not int:
                    generation = (await client.rpc('session.resume', session_id=a))['execution_generation']
    b_started = time.monotonic()
    b_done = await cell(b, "RUN:print('b_runs', 6 * 7)", 'b_runs 42')
    b_seconds = round(time.monotonic() - b_started, 2)
    a_running = (await client.rpc('prompt.receipt', session_id=a, admission_id=long_cell))['status'] != 'terminal'
    started = time.monotonic()
    await client.rpc('session.interrupt', session_id=a, execution_generation=generation)
    a_outcome = (await receipt(client, a, long_cell, timeout))['outcome']
    return {'b_completed_while_a_running': b_done and a_running, 'a_outcome': a_outcome,
            'a_interrupt_seconds': round(time.monotonic() - started, 2), 'b_cell_seconds': b_seconds,
            'b_after_interrupt': await cell(b, "RUN:print('b_after', 1)", 'b_after 1'),
            **await next_cell_after_interrupt(cell, a)}


async def next_cell_after_interrupt(cell, a):
    # SessionKernels answers 'The Python session was closed. Retry the cell.' while the interrupted
    # kernel is being retired; a model retries. Record how many attempts a fresh kernel took.
    import time
    started = time.monotonic()
    for attempt in (1, 2):
        if await cell(a, "RUN:print('a_again', 2)", 'a_again 2'):
            return {'a_next_cell': True, 'a_next_cell_attempts': attempt,
                    'a_next_cell_seconds': round(time.monotonic() - started, 2)}
    return {'a_next_cell': False, 'a_next_cell_attempts': 2, 'a_next_cell_seconds': round(time.monotonic() - started, 2)}


async def clarify_after_reload(base, auth, client, sid, text, provider, timeout):
    """The model asks; the page refreshes; the fresh connection sees the pending clarify and answers it."""
    result = await client.rpc('prompt.submit', session_id=sid, submission_id=uuid4().hex, text=text)
    seen = []
    async with asyncio.timeout(timeout):
        while not any(kind == 'clarify.request' for kind in seen):
            event = (await client.events.get()).get('params', {})
            if event.get('session_id') == sid:
                seen.append(event.get('type'))
    async with browser_client(base, auth) as (_, fresh):
        snapshot = await fresh.rpc('session.resume', session_id=sid)
        prompts = snapshot.get('prompts') or []
        require(prompts, 'pending_clarify_not_replayed')
        prompt = prompts[0]
        await fresh.rpc('clarify.respond', session_id=sid, execution_generation=snapshot['execution_generation'],
                        prompt_id=prompt['prompt_id'], answer=CLARIFY_ANSWER)
        completed = await receipt(fresh, sid, result['admission_id'], timeout)
    return {'live_request_event': True, 'replayed_prompt_kinds': [row.get('kind') for row in prompts],
            'replayed_question': next((q.get('question') for q in prompt.get('questions') or []), prompt.get('question')),
            'prompt_keys': sorted(prompt), 'outcome': completed['outcome'],
            'answer_reached_model': any(CLARIFY_ANSWER in row for row in provider.tool_results)}


async def approval_after_reload(base, auth, client, sid, text, provider, timeout):
    """A plugin rule holds the tool for approval; the page refreshes; the fresh connection approves it."""
    result = await client.rpc('prompt.submit', session_id=sid, submission_id=uuid4().hex, text=text)
    async with asyncio.timeout(timeout):
        while True:
            event = (await client.events.get()).get('params', {})
            if event.get('session_id') == sid and event.get('type') == 'approval.request':
                break
    async with browser_client(base, auth) as (_, fresh):
        snapshot = await fresh.rpc('session.resume', session_id=sid)
        prompts = snapshot.get('prompts') or []
        require(prompts, 'pending_approval_not_replayed')
        prompt = prompts[0]
        reply = await fresh.rpc('approval.respond', session_id=sid, execution_generation=snapshot['execution_generation'],
                                prompt_id=prompt['prompt_id'], choice='once')
        completed = await receipt(fresh, sid, result['admission_id'], timeout)
    return {'live_request_event': True, 'replayed_prompt_kinds': [row.get('kind') for row in prompts],
            'replayed_description': prompt.get('description'), 'replayed_choices': prompt.get('choices'),
            'reply_status': reply.get('status'), 'outcome': completed['outcome'],
            'tool_ran_after_approval': any('"tool_name": "read_result", "status": "success"' in row
                                           for row in provider.tool_results)}


async def client_control_route(client, sid):
    """The running generation and the owner profile the console stamps on a turn control: after a
    resume, client.ts snapshotRoute adopts ``info.profile_name`` and routeCanonicalParams adds it to
    every later session request (src/hermes/api/client.ts:258-276, :368-370)."""
    snapshot = await client.rpc('session.resume', session_id=sid)
    return snapshot['execution_generation'], snapshot['info']['profile_name']


async def steer_mid_turn(client, store, sid, text, provider, timeout):
    """Busy input in steer mode: session.steer reaches the running generation's agent (not a new admission)."""
    provider.hold = threading.Event()
    try:
        result = await client.rpc('prompt.submit', session_id=sid, submission_id=uuid4().hex, text=text)
        require(await asyncio.to_thread(provider.held.wait, timeout), 'native_turn_never_reached_model')
        running, profile = await client_control_route(client, sid)
        reply = await client.rpc('session.steer', session_id=sid, profile=profile, execution_generation=running,
                                 text=STEER_TEXT)
    finally:
        provider.hold.set()
    completed = await receipt(client, sid, result['admission_id'], timeout)
    messages = (await client.rpc('session.resume', session_id=sid, display_projection=True)).get('messages') or []
    users = [row for row in messages if row.get('role') == 'user']
    steer_row = next((row for row in users if STEER_TEXT in str(row.get('content'))), {})
    return {'reply_status': reply.get('status'), 'reply_generation': reply.get('execution_generation'),
            'running_generation': running, 'outcome': completed['outcome'],
            'admissions': await store.db.gateway_original_runs.count_documents({'principal_id': 'a', 'session_id': sid}),
            'model_saw_steer_after_tool': provider.steer_after_tool,
            'raw_roles': [row.get('role') for row in messages],
            'raw_user_texts': [str(row.get('content')) for row in users],
            'steer_row_display_kind': steer_row.get('display_kind'),
            'answer_duration_s': next((row.get('duration_s') for row in reversed(messages)
                                       if row.get('role') == 'assistant' and row.get('content')), None)}


async def redirect_mid_turn(client, store, sid, text, provider, timeout):
    """Busy input in interrupt mode: session.redirect corrects the running generation in place
    (agent.redirect), not session.interrupt plus a new prompt.submit admission."""
    busy = await client.rpc('config.set', session_id=sid, key='busy', value='interrupt')
    provider.hold = threading.Event()
    try:
        result = await client.rpc('prompt.submit', session_id=sid, submission_id=uuid4().hex, text=text)
        require(await asyncio.to_thread(provider.held.wait, timeout), 'native_turn_never_reached_model')
        running, profile = await client_control_route(client, sid)
        reply = await client.rpc('session.redirect', session_id=sid, profile=profile, execution_generation=running,
                                 text=REDIRECT_TEXT)
    finally:
        provider.hold.set()
    completed = await receipt(client, sid, result['admission_id'], timeout)
    messages = (await client.rpc('session.resume', session_id=sid, display_projection=True)).get('messages') or []
    users = [str(row.get('content')) for row in messages if row.get('role') == 'user']
    return {'busy_mode': busy.get('value'), 'reply_status': reply.get('status'),
            'reply_generation': reply.get('execution_generation'), 'running_generation': running,
            'outcome': completed['outcome'],
            'admissions': await store.db.gateway_original_runs.count_documents({'principal_id': 'a', 'session_id': sid}),
            'model_saw_redirect': provider.redirect_seen, 'raw_user_texts': users}


async def replay_after_reload(base, auth, sid, text, expected, observations):
    """A fresh browser connection reads the completed native conversation like a page refresh."""
    from urllib.parse import parse_qs, urlsplit

    replay = {}
    async with browser_client(base, auth) as (_, client):
        # Same merged feeds as the console picker; canonical sessions are in the live feed.
        feeds = {scope: {row.get('session_id') for row in
                         (await client.rpc('session.list', limit=50, scope=scope))['sessions']}
                 for scope in ('live', 'stored')}
        replay['listed_feeds'] = sorted(scope for scope, ids in feeds.items() if sid in ids)
        snapshot = await client.rpc('session.resume', session_id=sid, display_projection=True)
    messages = snapshot.get('messages') or []
    replay['roles'] = [row.get('role') for row in messages]
    replay['user_text_replayed'] = any(row.get('role') == 'user' and
                                       text in str(row.get('text') or row.get('content'))
                                       for row in messages)
    replay['tool_rows'] = [row.get('name') or row.get('tool_name') for row in messages if row.get('role') == 'tool']
    answers = [str(row.get('text') or row.get('content') or '') for row in messages if row.get('role') == 'assistant']
    replay['answer_duration_s'] = next((row.get('duration_s') for row in reversed(messages)
                                        if row.get('role') == 'assistant' and row.get('content')), None)
    hrefs = [href for text in answers for href in re.findall(r'\]\((/harness/artifacts/[^)\s]+)\)', text)]
    require(hrefs, 'replayed_answer_artifact_link_missing')
    replay['answer_artifact_href'] = hrefs[-1]
    url = urlsplit(hrefs[-1])
    require(parse_qs(url.query).get('session_id') == [sid], 'replayed_artifact_link_foreign_session')
    async with httpx.AsyncClient() as browser:
        downloaded = await browser.get(base + url.path, params={'session_id': sid})
        replay['answer_artifact_download_matches'] = downloaded.status_code == 200 and downloaded.content == expected
        # Restored tool rows keep only status; the console resolves report data from the owned session read.
        session = (await browser.get(base + '/harness/sessions/' + sid)).json()
        artifact_id = url.path.rsplit('/', 1)[1]
        replay['session_observation_artifact'] = any(ref.get('artifact_id') == artifact_id
                                                     for run in session.get('runs', [])
                                                     for row in run.get('observations') or []
                                                     for ref in row.get('artifact_refs', []))
        source = observations[0]
        table = next(row['table_id'] for row in source.get('tables', []) if row.get('complete'))
        page = (await browser.get(base + '/harness/results/' + source['result_id'],
                                  params={'session_id': sid, 'table_id': table, 'limit': 1000})).json()
        replay['result_table_page_complete'] = (page.get('result_id') == source['result_id']
                                               and page.get('complete') is True
                                               and len(page.get('rows', [])) == page.get('total_rows'))
    return replay


def run_probe(root, *, fixture=False, text='오늘 4SA 수율 알려줘', model='z-ai/glm-5.3-flash', timeout=180,
              scenario='report', expect='text'):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    # Kernel and reload scenarios exercise artifact delivery by construction.
    if scenario.startswith('kernel') or scenario == 'reload':
        expect = 'artifact'
    evidence = {'status': 'failed', 'processes': [], 'scenario': scenario, 'expect': expect,
                'model_mode': 'local_fixture' if fixture else 'live_provider'}
    try:
        if scenario.startswith('kernel') and not fixture:
            raise RuntimeError('kernel_scenario_requires_fixture_model')
        if not fixture and not os.environ.get('OPENROUTER_API_KEY'):
            raise RuntimeError('OPENROUTER_API_KEY_required_in_environment')
        with provider_fixture() if fixture else nullcontext(None) as provider:
            with owned_mongo(root, SimpleNamespace(mongod='mongod', timeout=20), evidence) as uri:
                asyncio.run(exercise(root, uri, provider, text, model, timeout, evidence, scenario, expect))
        evidence['status'] = 'passed'
    except Exception as exc:
        from harness.evals.original_auth_probe import ProbeFailure
        evidence['error_type'] = type(exc).__name__
        if isinstance(exc, ProbeFailure):
            evidence['error'] = str(exc)
    (root / 'evidence.json').write_text(json.dumps(evidence, indent=2) + '\n')
    return evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixture', action='store_true')
    parser.add_argument('--scenario', choices=('report', 'kernel', 'reload', 'clarify', 'approval', 'steer', 'redirect', 'kernel-isolation', 'kernel-interrupt'), default='report')
    parser.add_argument('--expect', choices=('text', 'artifact'), default='text')
    parser.add_argument('--text', default='오늘 4SA 수율 알려줘')
    parser.add_argument('--model', default='z-ai/glm-5.3-flash')
    parser.add_argument('--timeout', type=float, default=180)
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error('--timeout must be positive')
    root = Path(tempfile.mkdtemp(prefix='yfd20-u8-')).resolve()
    result = run_probe(root, fixture=args.fixture, text=args.text, model=args.model, timeout=args.timeout,
                       scenario=args.scenario, expect=args.expect)
    print(root / 'evidence.json')
    return 0 if result['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
