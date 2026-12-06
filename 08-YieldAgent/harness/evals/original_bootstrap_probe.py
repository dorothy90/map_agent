"""Operator probe for two isolated original Hermes gateways and failed duplicate startup."""

import argparse
import asyncio
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid

import yaml

from harness.original_gateway_worker import (
    OriginalGatewayError,
    WORK_DIRECTORY,
    connect_employee_gateway,
    discover_employee_gateway,
    employee_session_create_params,
    require_employee_session_policy,
)


@contextmanager
def owned_worker(profile, evidence):
    child = subprocess.Popen(
        [sys.executable, '-B', '-m', 'harness.original_gateway_worker', '--employee-home', str(profile)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    record = {'pid': child.pid, 'crash_log': str(profile / 'original-gateway-crash.log')}
    evidence['processes'].append(record)
    try:
        yield child, record
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
        record['exit_code'] = child.wait()


def wait_ready(profile, child, deadline):
    while time.monotonic() < deadline:
        if child.poll() is not None:
            raise OriginalGatewayError('employee_gateway_exited')
        endpoint = discover_employee_gateway(profile, expected_pid=child.pid)
        if endpoint is not None:
            return endpoint
        time.sleep(.1)
    raise OriginalGatewayError('employee_gateway_not_ready')


def configure_probe_model(profile, args):
    if not args.provider and not args.model:
        return
    profile.mkdir(mode=0o700)
    model = {}
    if args.provider:
        model['provider'] = args.provider
    if args.model:
        model['default'] = args.model
    if getattr(args, 'base_url', None):
        model['base_url'] = args.base_url
    (profile / 'config.yaml').write_text(yaml.safe_dump({'model': model}), encoding='utf-8')


def check_worker_rows(profile, session_id):
    from hermes_state_local import POLICY_PREFIX

    uri = (profile / 'state.db').as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        row = conn.execute("""SELECT json_type(value, '$.policy.ignore_user_config'),
                    json_type(value, '$.policy.kanban_json'),
                    json_type(json_extract(value, '$.policy.config_json'), '$.gateway.managed_workers')
                FROM state_meta WHERE key = ?""", (POLICY_PREFIX + session_id,)).fetchone()
        if row != ('false', 'null', 'false'):
            raise OriginalGatewayError('managed_worker_policy')
        count = conn.execute('SELECT COUNT(*) FROM worker_executions WHERE session_id = ?', (session_id,)).fetchone()[0]
    if count:
        raise OriginalGatewayError('managed_worker_execution')
    return count


def validate_probe_receipt(receipt, *, profile_id, session_id, admission_id):
    ref = receipt.get('ref') or {}
    if (not isinstance(admission_id, str) or not admission_id or not isinstance(ref, dict)
            or ref.get('profile_id') != profile_id or ref.get('session_id') != session_id
            or receipt.get('admission_id') != admission_id):
        raise OriginalGatewayError('receipt_identity_mismatch')


async def probe_session(profile, endpoint, args):
    from hermes_cli.gateway_client import GatewayClient

    async with connect_employee_gateway(profile, endpoint, provider='company-probe',
                                        issuer='yield-agent-operator', user_id=profile.name) as websocket:
        async with GatewayClient(websocket) as client:
            cwd = profile / WORK_DIRECTORY
            result = await client.rpc('session.create', **employee_session_create_params(cwd))
            session_id = result['session_id']
            require_employee_session_policy(result['info'], cwd=cwd)
            report = {'session_id': session_id, 'turn_status': 'not_requested'}
            if args.text is not None:
                async with asyncio.timeout(args.timeout):
                    admitted = await client.rpc('prompt.submit', session_id=session_id,
                                                submission_id=uuid.uuid4().hex, text=args.text)
                    admission_id = admitted.get('admission_id')
                    validate_probe_receipt(admitted, profile_id=endpoint.profile_id,
                                           session_id=session_id, admission_id=admission_id)
                    while True:
                        receipt = await client.rpc('prompt.receipt', session_id=session_id, admission_id=admission_id)
                        validate_probe_receipt(receipt, profile_id=endpoint.profile_id,
                                               session_id=session_id, admission_id=admission_id)
                        status, outcome = receipt.get('status'), receipt.get('outcome')
                        if status == 'terminal' and outcome == 'completed':
                            report.update(turn_status='completed', admission_id=admission_id,
                                          receipt_status=status, receipt_outcome=outcome)
                            break
                        if status not in ('started', 'queued'):
                            raise OriginalGatewayError('turn_not_completed')
                        await asyncio.sleep(.2)
            report['managed_worker_executions'] = check_worker_rows(profile, session_id)
            return report


def probe_two_gateways(root, args, evidence):
    profiles = root / 'profiles'
    profiles.mkdir(mode=0o700)
    first, second = profiles / 'employee-a', profiles / 'employee-b'
    for profile in (first, second):
        configure_probe_model(profile, args)
    with owned_worker(first, evidence) as (first_child, first_record):
        first_endpoint = wait_ready(first, first_child, time.monotonic() + args.timeout)
        first_record['api_origin'] = first_endpoint.api_origin
        with owned_worker(second, evidence) as (second_child, second_record):
            second_endpoint = wait_ready(second, second_child, time.monotonic() + args.timeout)
            second_record['api_origin'] = second_endpoint.api_origin
            if first_endpoint.api_origin == second_endpoint.api_origin:
                raise OriginalGatewayError('employee_endpoint_collision')
            with owned_worker(first, evidence) as (duplicate, duplicate_record):
                duplicate_record['duplicate'] = True
                if duplicate.wait(timeout=args.timeout) <= 0:
                    raise OriginalGatewayError('duplicate_startup_did_not_fail')
            if (discover_employee_gateway(first, expected_pid=first_child.pid) != first_endpoint
                    or discover_employee_gateway(second, expected_pid=second_child.pid) != second_endpoint):
                raise OriginalGatewayError('employee_gateway_replaced')
            evidence['duplicate_check'] = 'startup_failed_incumbents_live'
            evidence['sessions'] = [
                asyncio.run(probe_session(first, first_endpoint, args)),
                asyncio.run(probe_session(second, second_endpoint, args)),
            ]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scenario', choices=('two-gateways',), required=True)
    parser.add_argument('--mode', choices=('original',), required=True)
    parser.add_argument('--text', help='Send a real model turn for each employee.')
    parser.add_argument('--model', help='Model for the two fresh probe profiles.')
    parser.add_argument('--provider', help='Configured original Hermes provider for the probe.')
    parser.add_argument('--timeout', type=float, default=90)
    args = parser.parse_args(argv)
    root = Path(tempfile.mkdtemp(prefix='yfd20-u2-')).resolve()
    evidence = {'scenario': args.scenario, 'mode': args.mode, 'status': 'failed', 'processes': [],
                'verification': 'real_turns' if args.text is not None else 'create_only'}
    try:
        probe_two_gateways(root, args, evidence)
        evidence['status'] = 'passed'
    except OriginalGatewayError as exc:
        evidence['error'] = str(exc)
    except Exception as exc:
        evidence['error'] = type(exc).__name__
    path = root / 'evidence.json'
    path.write_text(json.dumps(evidence, indent=2) + '\n', encoding='utf-8')
    print(path)
    return 0 if evidence['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
