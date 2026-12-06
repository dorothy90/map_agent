"""Crash and next-demand restart through an owned native gateway and real proxy."""

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
import yaml
from websockets.asyncio.client import connect

from harness.evals.original_proxy_probe import (
    ORIGIN, ProbeAuth, control_prompt, fixture_provider, owned_mongo, proxy_server, receipt, require,
)
from harness.original_gateway_worker import _load_engine_path


@asynccontextmanager
async def browser_client(base, auth):
    from hermes_cli.gateway_client import GatewayClient

    async with httpx.AsyncClient() as browser:
        result = await browser.post(base + '/api/auth/ws-ticket', headers=auth.headers('a'))
        result.raise_for_status()
        ticket = result.json()['ticket']
    headers = auth.headers('a')
    headers.pop('Origin')
    async with connect(base.replace('http:', 'ws:') + '/api/ws?ticket=' + ticket,
                       origin=ORIGIN, additional_headers=headers, proxy=None) as websocket:
        async with GatewayClient(websocket) as client:
            await client.rpc('session.list', limit=1)
            yield websocket, client


async def exercise(root, uri, provider, evidence):
    from harness.original_context import OriginalRunBindings

    _load_engine_path()
    auth = ProbeAuth()
    profile = root / 'profiles' / 'employee-a'
    profile.mkdir(parents=True)
    (profile / 'config.yaml').write_text(yaml.safe_dump({
        'model': {'provider': 'custom', 'default': 'fixture', 'base_url': provider},
        'display': {'streaming': True},
    }))
    with patch('harness.native_hermes.original_profile_path', lambda: profile):
        async with proxy_server(root, uri, auth, evidence) as (base, app):
            from harness.router import router
            app.state.gateway = app.state.services
            # The probe app has no cookie middleware; its fixed principal stands in for employee 'a'.
            app.state.harness = SimpleNamespace(store=app.state.services.store,
                                               settings=SimpleNamespace(principal='a', chat_mode='old'))
            app.include_router(router)
            gateway = app.state.services.original_gateway
            runs = OriginalRunBindings(app.state.services.store)
            scope = {'principal_id': 'a', 'profile': str(profile.resolve())}
            async with browser_client(base, auth) as (websocket, client):
                created = await client.rpc('session.create', request_id=uuid4().hex)
                sid = created['session_id']
                text = control_prompt(4000)
                first = await client.rpc('prompt.submit', session_id=sid, text=text, submission_id=uuid4().hex)
                async with asyncio.timeout(20):
                    while True:
                        event = (await client.events.get()).get('params', {})
                        if (event.get('type') == 'message.delta' and event.get('session_id') == sid
                                and event.get('admission_id') == first['admission_id']):
                            break
                child = gateway.child
                evidence['crashed_pid'] = child.pid
                child.kill()
                evidence['crash_exit_code'] = await child.wait()
                async with asyncio.timeout(10):
                    await websocket.wait_closed()
                evidence['browser_close'] = {'code': websocket.close_code, 'reason': websocket.close_reason}
                require(websocket.close_code == 1013 and websocket.close_reason == 'original_gateway_unavailable',
                        'missing_clear_crash_error')
                require(gateway.child is child, 'restarted_without_demand')
            async with browser_client(base, auth) as (_, client):
                replacement = gateway.child
                evidence['replacement_pid'] = replacement.pid
                require(replacement.pid != child.pid and replacement.returncode is None, 'replacement_not_started')
                await client.rpc('session.resume', session_id=sid)
                prior = await client.rpc('prompt.receipt', session_id=sid, admission_id=first['admission_id'])
                evidence['prior_receipt_status'] = prior['status']
                evidence['prior_outcome'] = prior.get('outcome')
                require(prior['status'] == 'unknown', 'missing_crash_uncertainty')
                binding = await runs.rows.find_one({**scope, 'session_id': sid,
                                                   'native.admission_id': first['admission_id']})
                require(binding is not None, 'missing_crashed_run_binding')
                projected = await runs.get(scope, binding['run_id'], client)
                evidence['projection_status_after_crash'] = projected['native']['status']
                require(projected['native']['status'] == 'unknown', 'projection_hid_crash_uncertainty')
                async with httpx.AsyncClient() as browser:
                    response = await browser.get(base + '/runs/' + binding['run_id'])
                    require(response.status_code == 200 and response.json()['native']['status'] == 'unknown',
                            'http_projection_hid_crash_uncertainty')
                    evidence['http_projection_status_after_crash'] = response.json()['native']['status']
                resolved = await client.rpc('prompt.resolve_unknown', session_id=sid,
                                            admission_id=first['admission_id'],
                                            execution_generation=prior['execution_generation'])
                require(resolved['status'] == 'terminal', 'unknown_not_acknowledged')
                evidence['explicit_unknown_acknowledgement'] = True
                projected = await runs.get(scope, binding['run_id'], client)
                evidence['projection_status_after_ack'] = projected['native']['status']
                require(projected['native']['status'] == 'terminal', 'projection_not_reconciled')
                followup = 'A short restart fixture greeting.'
                second = await client.rpc('prompt.submit', session_id=sid, text=followup, submission_id=uuid4().hex)
                result = await receipt(client, sid, second['admission_id'], 20)
                require(result['outcome'] == 'completed', 'replacement_turn_failed')
                next_binding = await runs.rows.find_one({**scope, 'session_id': sid,
                                                        'native.admission_id': second['admission_id']})
                require(next_binding is not None, 'missing_followup_run_binding')
                projected = await runs.get(scope, next_binding['run_id'], client)
                evidence['projection_followup_status'] = projected['status']
                evidence['projection_run_ids_distinct'] = binding['run_id'] != next_binding['run_id']
                require(projected['status'] == 'completed' and evidence['projection_run_ids_distinct'],
                        'projection_followup_identity_mismatch')
                async with httpx.AsyncClient() as browser:
                    response = await browser.get(base + '/harness/sessions/' + sid)
                    require(response.status_code == 200, 'http_projection_list_failed')
                    require({row['run_id'] for row in response.json()['runs']} ==
                            {binding['run_id'], next_binding['run_id']}, 'http_projection_list_identity_mismatch')
                    evidence['http_projection_run_count'] = len(response.json()['runs'])
                    command = {'session_id': sid, 'request_id': uuid4().hex, 'query': control_prompt(3999)}
                    started = await browser.post(base + '/runs', json=command)
                    require(started.status_code == 200, 'http_native_start_failed')
                    http_run = started.json()
                    repeated = await browser.post(base + '/runs', json=command)
                    require(repeated.status_code == 200 and repeated.json()['run_id'] == http_run['run_id'],
                            'http_native_start_not_idempotent')
                    evidence['http_start_retry_same_run'] = True
                    cancelled = await browser.post(base + '/runs/' + http_run['run_id'] + '/cancel')
                    require(cancelled.status_code == 200, 'http_native_cancel_failed')
                    settled = await receipt(client, sid, http_run['native']['admission_id'], 20)
                    evidence['http_cancel_outcome'] = settled['outcome']
                    require(settled['outcome'] in ('cancelled', 'interrupted'), 'http_native_cancel_wrong_outcome')
                history = await client.rpc('session.resume', session_id=sid)
                messages = history['messages']
                inputs = [row.get('content') for row in messages if row.get('role') == 'user']
                require(inputs.count(text) == 1 and inputs.count(followup) == 1, 'input_replayed_or_missing')
                evidence['native_session_id'] = sid
                evidence['completed_after_restart'] = True
                evidence['prior_input_count'] = inputs.count(text)
                evidence['replacement_input_count'] = inputs.count(followup)


def run_probe(root):
    evidence = {'status': 'failed', 'processes': [], 'model_mode': 'local_fixture'}
    try:
        with fixture_provider() as provider:
            with owned_mongo(root, SimpleNamespace(mongod='mongod', timeout=20), evidence) as uri:
                asyncio.run(exercise(root, uri, provider, evidence))
        evidence['status'] = 'passed'
    except Exception as exc:
        evidence['error_type'] = type(exc).__name__
        from harness.evals.original_auth_probe import ProbeFailure
        if isinstance(exc, ProbeFailure):
            evidence['error'] = str(exc)
    (root / 'evidence.json').write_text(json.dumps(evidence, indent=2) + '\n')
    return evidence


def main():
    root = Path(tempfile.mkdtemp(prefix='yfd20-u5b1-')).resolve()
    evidence = run_probe(root)
    print(root / 'evidence.json')
    return 0 if evidence['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
