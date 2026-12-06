"""Process-owned business loop for native plugin invocations."""

import asyncio
import atexit
from concurrent.futures import TimeoutError
from contextlib import asynccontextmanager
import os
from pathlib import Path
import threading
import time

from .config import Settings
from .original_context import OriginalRunBindings, checked_receipt, run_identity
from .original_gateway_worker import _load_engine_path, connect_employee_gateway, discover_employee_gateway
from .original_tool_executor import NativeInvocation, executor_for
from .runtime.session_kernel import SessionKernels
from .store import Conflict, HarnessStore
from .tools.registry import native_domain_registry


def business_settings():
    raw = os.environ.get('HARNESS_ORIGINAL_BUSINESS_CONFIG')
    if not raw:
        raise Conflict('original_business_config_required')
    try:
        return Settings.model_validate_json(raw)
    except ValueError:
        raise Conflict('invalid_original_business_config') from None


class OriginalPluginBridge:
    def __init__(self, settings, profile):
        self.settings, self.profile = settings, Path(profile).resolve()
        self.timezone = settings.timezone or 'Asia/Seoul'
        self.store = self.registry = self.kernels = None
        self._initialization = None
        self._turns = {}
        self.loop = asyncio.new_event_loop()
        self.closed = False
        _load_engine_path()
        from tools.interrupt import is_interrupted
        self._interrupted = is_interrupted
        self.thread = threading.Thread(target=self.loop.run_forever, name='yield-native-tools', daemon=True)
        self.thread.start()

    def invoke(self, identity, name, args):
        return self._submit(self._invoke, identity, name, args)

    def bind_turn(self, identity):
        return self._submit(self._bind_turn, identity)

    def end_turn(self, session_id, turn_id):
        if not self.closed:
            self.loop.call_soon_threadsafe(self._turns.pop, (session_id, turn_id), None)

    def _submit(self, operation, *args):
        if self.closed:
            raise Conflict('native_plugin_closed')
        future = asyncio.run_coroutine_threadsafe(operation(*args), self.loop)
        deadline = time.monotonic() + self.settings.call_timeout + 30
        # Like the engine's own execute_code (tools/code_kernel.py _await_cell): the session
        # interrupt is a bit on this tool thread, so poll it and cancel the business call.
        while True:
            try:
                return future.result(timeout=.25)
            except TimeoutError:
                if self._interrupted():
                    future.cancel()
                    raise Conflict('native_tool_interrupted') from None
                if time.monotonic() >= deadline:
                    future.cancel()
                    raise Conflict('native_tool_timeout') from None

    async def _ready(self):
        if self._initialization is None:
            self._initialization = asyncio.create_task(self._initialize())
        await asyncio.shield(self._initialization)

    async def _bind_turn(self, identity):
        await self._ready()
        key = (identity.session_id, identity.turn_id)
        cached = self._turns.get(key)
        if cached is not None:
            if cached['admission_id'] != identity.admission_id:
                raise Conflict('native_turn_binding_conflict')
            return
        row = await self.store.db.gateway_original_runs.find_one({
            'profile': str(self.profile), 'session_id': identity.session_id,
            'native.admission_id': identity.admission_id,
        })
        if row is None:
            row = await self._reconcile_pending(identity)
        scope = {'principal_id': row['principal_id'], 'profile': str(self.profile)}
        binding = await OriginalRunBindings(self.store).get_binding(scope, row['run_id'])
        if binding is None:
            raise Conflict('native_invocation_owner_unavailable')
        async with self._native(row['principal_id']) as native:
            current = checked_receipt(scope, identity.session_id, await native.rpc(
                'prompt.receipt', session_id=identity.session_id, admission_id=identity.admission_id))
        if current['status'] != 'started' or current['execution_generation'] is None:
            raise Conflict('native_execution_not_current')
        claim = {'principal_id': row['principal_id'], 'run_id': row['run_id'],
                 'admission_id': identity.admission_id, 'authority_epoch': current['authority_epoch'],
                 'execution_generation': current['execution_generation']}
        if self._turns.setdefault(key, claim) != claim:
            raise Conflict('native_turn_binding_conflict')

    async def _reconcile_pending(self, identity):
        owner = await self.store.db.gateway_original_bindings.find_one({
            '_id': identity.session_id, 'profile': str(self.profile), 'mode': 'original'})
        if owner is None:
            raise Conflict('native_invocation_owner_unavailable')
        scope = {'principal_id': owner['principal_id'], 'profile': str(self.profile)}
        async with self._native(owner['principal_id']) as native:
            snapshot = await native.rpc('session.resume', session_id=identity.session_id)
        pending = [row for row in snapshot.get('pending', [])
                   if isinstance(row, dict) and row.get('admission_id') == identity.admission_id]
        if len(pending) != 1 or not isinstance(pending[0].get('input_id'), str) or not pending[0]['input_id']:
            raise Conflict('native_invocation_owner_unavailable')
        receipt = checked_receipt(scope, identity.session_id, pending[0])
        submission = pending[0]['input_id']
        runs = OriginalRunBindings(self.store)
        if await runs.get_binding(scope, run_identity(scope, identity.session_id, submission)) is None:
            raise Conflict('native_invocation_owner_unavailable')
        return await runs.bind(scope, identity.session_id, submission, receipt)

    @asynccontextmanager
    async def _native(self, principal_id):
        endpoint = await asyncio.to_thread(discover_employee_gateway, self.profile, expected_pid=os.getpid())
        if endpoint is None:
            raise Conflict('native_gateway_unavailable')
        from hermes_cli.gateway_client import GatewayClient
        from .gateway.original_proxy import IDENTITY_ISSUER, IDENTITY_PROVIDER

        async with connect_employee_gateway(self.profile, endpoint, provider=IDENTITY_PROVIDER,
                                            issuer=IDENTITY_ISSUER, user_id=principal_id) as websocket:
            async with GatewayClient(websocket) as native:
                yield native

    async def _invoke(self, identity, name, args):
        claim = self._turns.get((identity.session_id, identity.turn_id))
        if claim is None or claim['admission_id'] != identity.admission_id:
            raise Conflict('native_turn_binding_missing')
        invocation = NativeInvocation(claim['principal_id'], str(self.profile), identity.session_id,
            claim['run_id'], identity.admission_id, claim['authority_epoch'],
            claim['execution_generation'], identity.turn_id, identity.tool_call_id)
        async with self._native(claim['principal_id']) as native:
            async def receipt(_binding=None):
                return await native.rpc('prompt.receipt', session_id=identity.session_id,
                                        admission_id=identity.admission_id)
            executor = await executor_for(self.store, self.settings, self.registry, invocation, receipt)
            return await executor.execute({'id': identity.tool_call_id, 'name': name, 'args': args})

    async def _initialize(self):
        self.store = HarnessStore(self.settings.mongo_uri, self.settings.mongo_db)
        self.registry = native_domain_registry()
        if self.settings.web_python_enabled:
            self.kernels = SessionKernels()
            self.registry.add(self.kernels.spec())
        await self.store.setup()

    async def _shutdown(self):
        if self.kernels is not None:
            await self.kernels.close()
        tasks = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.store is not None:
            self.store.client.close()

    def close(self):
        if self.closed:
            return
        self.closed = True
        asyncio.run_coroutine_threadsafe(self._shutdown(), self.loop).result(timeout=15)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=15)
        if not self.thread.is_alive():
            self.loop.close()


def create_bridge(ctx):
    from hermes_constants import get_hermes_home

    bridge = OriginalPluginBridge(business_settings(), get_hermes_home())
    try:
        bridge._submit(bridge._ready)
    except BaseException:
        bridge.close()
        raise
    ctx.on_unload(bridge.close)
    atexit.register(bridge.close)
    return bridge
