"""Compatibility run commands delegated to the original session authority."""

from contextlib import asynccontextmanager

from .gateway.auth import Principal
from .gateway.original_proxy import connect_original
from .original_context import OriginalContextError, run_identity


class OriginalRunControls:
    def __init__(self, proxy):
        self.proxy = proxy

    async def start(self, session_id, request_id, text):
        await self.proxy.dispatch('session.resume', {'session_id': session_id})
        await self.proxy.dispatch('prompt.submit', {'session_id': session_id,
                                  'submission_id': request_id, 'text': text})
        return await self.proxy.runs.get(self.proxy.scope,
                                        run_identity(self.proxy.scope, session_id, request_id), self.proxy.native)

    async def cancel(self, run_id):
        row = await self.proxy.runs.get_binding(self.proxy.scope, run_id)
        if row is None:
            raise OriginalContextError('run_not_found')
        sid = row['session_id']
        await self.proxy.dispatch('session.resume', {'session_id': sid})
        run = await self.proxy.runs.get(self.proxy.scope, run_id, self.proxy.native)
        receipt = run['native']
        if receipt['status'] == 'unknown':
            raise OriginalContextError('native_unknown_requires_acknowledgement')
        if receipt['status'] == 'queued':
            await self.proxy.dispatch('prompt.cancel', {'session_id': sid, 'admission_id': receipt['admission_id']})
        elif receipt['status'] == 'started':
            await self.proxy.dispatch('session.interrupt', {'session_id': sid,
                                      'execution_generation': receipt['execution_generation']})
        return await self.proxy.runs.get(self.proxy.scope, run_id, self.proxy.native)


@asynccontextmanager
async def connect_run_controls(store, user, gateway):
    async with connect_original(Principal(user), store, gateway) as proxy:
        from hermes_cli.gateway_client import GatewayRPCError
        try:
            yield OriginalRunControls(proxy)
        except GatewayRPCError:
            raise OriginalContextError('native_run_control_refused') from None
