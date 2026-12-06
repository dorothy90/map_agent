"""Rerunnable old-path greeting baseline over the real network WebSocket listener.

Run with ``python -m harness.evals.original_gateway_probe --mode old --turns 11``.
Evidence contains timing/ownership metadata only. Server output is discarded because
provider errors may contain secrets. Only the server loads its existing dotenv.
"""
import argparse
import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import uuid

import websockets


class ProbeFailure(Exception):
    pass


class Wire:
    def __init__(self, ws):
        self.ws = ws
        self.request_id = 0
        self.events = []

    async def receive(self, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        frame = json.loads(await asyncio.wait_for(self.ws.recv(), remaining))
        arrived = time.monotonic()
        if frame.get('method') == 'event':
            event = frame.get('params', {})
            # Keep only the correlation fields needed for this turn, never body text.
            self.events.append((arrived, event.get('type'), event.get('session_id'),
                                event.get('payload', {}).get('run_id')))
        return frame

    async def rpc(self, method, params, deadline):
        self.request_id += 1
        rid = self.request_id
        await asyncio.wait_for(self.ws.send(json.dumps({
            'jsonrpc': '2.0', 'id': rid, 'method': method, 'params': params})),
            max(0, deadline - time.monotonic()))
        while True:
            frame = await self.receive(deadline)
            if frame.get('id') == rid:
                if 'error' in frame:
                    raise ProbeFailure('rpc_rejected')
                return frame['result']


def correlate(receipt, session, admitted=None):
    if receipt.get('ref', {}).get('session_id') != session:
        raise ProbeFailure('receipt_session_mismatch')
    if not receipt.get('admission_id') or not receipt.get('run_id'):
        raise ProbeFailure('receipt_identity_missing')
    if admitted and any(receipt.get(key) != admitted[key] for key in ('admission_id', 'run_id')):
        raise ProbeFailure('receipt_identity_mismatch')


async def probe_greeting(ws, *, text, turns, timeout):
    wire = Wire(ws)
    report = {'status': 'failed', 'turns': []}
    try:
        session = (await wire.rpc('session.create', {}, time.monotonic() + timeout))['session_id']
        report['session_id'] = session
        for index in range(turns):
            turn = {'turn': index + 1, 'status': 'failed', 'first_delta_seconds': None,
                    'complete_seconds': None, 'submit_ack_seconds': None}
            report['turns'].append(turn)
            wire.events.clear()
            started = time.monotonic()
            deadline = started + timeout
            try:
                admitted = await wire.rpc('prompt.submit', {'session_id': session,
                    'submission_id': uuid.uuid4().hex, 'text': text}, deadline)
                turn['submit_ack_seconds'] = time.monotonic() - started
                correlate(admitted, session)
                turn.update(admission_id=admitted['admission_id'], run_id=admitted['run_id'])
                while True:
                    receipt = await wire.rpc('prompt.receipt', {
                        'session_id': session, 'admission_id': admitted['admission_id']}, deadline)
                    correlate(receipt, session, admitted)
                    for arrived, kind, sid, run in wire.events:
                        if sid == session and run == admitted['run_id']:
                            key = {'message.delta': 'first_delta_seconds',
                                   'message.complete': 'complete_seconds'}.get(kind)
                            if key and turn[key] is None:
                                turn[key] = arrived - started
                    turn['event_count'] = sum(sid == session and run == admitted['run_id']
                                             for _, _, sid, run in wire.events)
                    status, outcome = receipt.get('status'), receipt.get('outcome')
                    turn['receipt_status'] = status if status in ('queued', 'started', 'terminal', 'unknown') else 'unrecognized'
                    turn['receipt_outcome'] = outcome if outcome in (None, 'completed', 'failed', 'interrupted') else 'unrecognized'
                    if status == 'terminal':
                        if outcome != 'completed':
                            raise ProbeFailure('terminal_not_completed')
                        if turn['complete_seconds'] is not None:
                            turn['status'] = 'passed'
                            break
                    if status == 'unknown':
                        raise ProbeFailure('receipt_unknown')
                    # Collect pushes while waiting to poll the durable receipt again.
                    poll_at = min(deadline, time.monotonic() + .2)
                    try:
                        while time.monotonic() < poll_at:
                            await wire.receive(poll_at)
                    except TimeoutError:
                        pass
            except Exception as exc:
                turn['error'] = ('deadline_exceeded' if isinstance(exc, TimeoutError) else
                                 str(exc) if isinstance(exc, ProbeFailure) else type(exc).__name__)
                break  # Never replay an uncertain request or submit another turn after failure.
            finally:
                turn['elapsed_seconds'] = time.monotonic() - started
        if len(report['turns']) == turns and all(t['status'] == 'passed' for t in report['turns']):
            report['status'] = 'passed'
    except Exception as exc:
        report['error'] = 'deadline_exceeded' if isinstance(exc, TimeoutError) else type(exc).__name__
    return report


@contextmanager
def owned_server(execution_id, metadata, isolation):
    """Pass an already bound loopback socket to our one owned Uvicorn process."""
    env = os.environ.copy()
    env.update(isolation)
    env.update(PYTHONDONTWRITEBYTECODE='1', HARNESS_ENABLED='true', HARNESS_CHAT_MODE='old',
               HARNESS_PRINCIPAL=execution_id, HARNESS_MONGO_DB=execution_id,
               HARNESS_ISOLATION_SANDBOX='required')
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        port = listener.getsockname()[1]
        command = [sys.executable, '-m', 'uvicorn', 'harness.dev.local_gateway_app:app',
                   '--fd', str(listener.fileno()), '--no-access-log', '--log-level', 'error']
        child = subprocess.Popen(command, cwd=Path(__file__).resolve().parents[2], env=env,
                                 pass_fds=(listener.fileno(),), stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        metadata.update(pid=child.pid, port=port, principal=execution_id, mongo_db=execution_id,
                        owned=True, stopped=False)
        try:
            yield f'ws://127.0.0.1:{port}/api/ws', child
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=10)
            metadata.update(stopped=child.poll() is not None, returncode=child.poll())


async def connect_and_probe(url, args, child=None):
    deadline = time.monotonic() + args.startup_timeout
    while True:
        if child is not None and child.poll() is not None:
            raise ProbeFailure('server_exited')
        try:
            ws = await websockets.connect(url, open_timeout=min(2, max(.001, deadline - time.monotonic())))
            break
        except (OSError, TimeoutError):
            if time.monotonic() >= deadline:
                raise ProbeFailure('startup_deadline_exceeded') from None
            await asyncio.sleep(min(.1, max(0, deadline - time.monotonic())))
    async with ws:
        return await probe_greeting(ws, text=args.text, turns=args.turns, timeout=args.timeout)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scenario', choices=['greeting'], default='greeting')
    parser.add_argument('--mode', choices=['old'], default='old')
    parser.add_argument('--text', default='안녕')
    parser.add_argument('--turns', type=int, default=11)
    parser.add_argument('--timeout', type=float, default=360)
    parser.add_argument('--startup-timeout', type=float, default=60)
    parser.add_argument('--url', help='External WS endpoint; no server resources are owned')
    parser.add_argument('--evidence-dir', type=Path, default=Path('/tmp/yfd20/probes'))
    for name in ('backend', 'home', 'work-root', 'analysis-venv', 'launcher'):
        parser.add_argument('--isolation-' + name)
    args = parser.parse_args(argv)
    if args.turns < 1 or args.timeout <= 0 or args.startup_timeout <= 0:
        parser.error('turns and timeouts must be positive')
    execution_id = 'u1_' + uuid.uuid4().hex
    destination = args.evidence_dir / execution_id
    destination.mkdir(parents=True, exist_ok=False)
    report = {'execution_id': execution_id, 'scenario': args.scenario, 'mode': args.mode,
              'status': 'failed', 'requested_turns': args.turns, 'resources': {'owned': False},
              'timeout_seconds': args.timeout, 'startup_timeout_seconds': args.startup_timeout}
    started = time.monotonic()
    try:
        if args.url:
            report.update(asyncio.run(connect_and_probe(args.url, args)))
        else:
            isolation = {'HARNESS_ISOLATION_' + name.upper().replace('-', '_'): value
                         for name in ('backend', 'home', 'work-root', 'analysis-venv', 'launcher')
                         if (value := getattr(args, 'isolation_' + name.replace('-', '_'))) is not None}
            with owned_server(execution_id, report['resources'], isolation) as (url, child):
                report.update(asyncio.run(connect_and_probe(url, args, child)))
    except Exception as exc:
        report['error'] = str(exc) if isinstance(exc, ProbeFailure) else type(exc).__name__
    finally:
        report['elapsed_seconds'] = time.monotonic() - started
        evidence = destination / 'evidence.json'
        evidence.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
        print(json.dumps({'status': report['status'], 'evidence': str(evidence)}))
    return 0 if report['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
