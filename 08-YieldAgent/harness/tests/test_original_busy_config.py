import asyncio
from pathlib import Path
from uuid import uuid4

import pytest

from harness.gateway.auth import Principal
from harness.gateway.original_proxy import OriginalBindings, OriginalProxy, ProxyRefusal
from harness.original_gateway_worker import _load_engine_path
from harness.store import HarnessStore


def test_busy_mode_reads_profile_default_and_persists_per_employee():
    """The web composer reads and writes ``busy`` with no session (a new chat has none).
    The shared profile's value is the default; a change is that employee's own."""
    _load_engine_path()
    from hermes_cli.gateway_client import GatewayRPCError
    profile = Path('/profiles/original-shared')

    class Native:
        """Like the engine: ``config.get busy`` is session-scoped, so a session-less read is refused
        (``gateway/session_busy_controls.py``) and only ``key=full`` carries the profile default."""

        def __init__(self, display):
            self.calls = []
            self.display = display

        async def rpc(self, method, **params):
            self.calls.append((method, params))
            if params == {'key': 'full'}:
                return {'config': {'display': self.display}}
            raise GatewayRPCError('invalid_params', 4001, {'reason': 'invalid_params'})

    async def run():
        store = HarnessStore(database='original_busy_' + uuid4().hex)
        try:
            native, bindings = Native({'busy_input_mode': 'queue', 'skin': 'default'}), OriginalBindings(store)
            alice = OriginalProxy(Principal('alice'), profile, native, bindings)
            bob = OriginalProxy(Principal('bob'), profile, native, bindings)
            await bindings.bindings.insert_one({'_id': 'alice-chat', **alice.scope, 'mode': 'original'})

            assert await alice.dispatch('config.get', {'key': 'busy'}) == {'key': 'busy', 'value': 'queue'}
            assert (await alice.client_config())['display']['busy_input_mode'] == 'queue'
            assert await alice.dispatch('config.set', {'key': 'busy', 'value': 'interrupt'}) == {
                'key': 'busy', 'value': 'interrupt'}
            assert (await alice.dispatch('config.get', {'key': 'busy'}))['value'] == 'interrupt'
            assert (await alice.dispatch('config.get', {'key': 'busy', 'session_id': 'alice-chat'}))['value'] == 'interrupt'
            # GET /api/config, the console's other read of the same setting, agrees.
            assert (await alice.client_config())['display'] == {'busy_input_mode': 'interrupt', 'skin': 'default'}
            assert (await bob.client_config())['display']['busy_input_mode'] == 'queue'
            # The shared profile config is never written, so another employee keeps its default.
            assert (await bob.dispatch('config.get', {'key': 'busy'}))['value'] == 'queue'
            assert all(method != 'config.set' for method, _ in native.calls)

            count = len(native.calls)
            for method, params in (
                ('config.get', {'key': 'busy', 'session_id': 'alice-chat'}),
                ('config.set', {'key': 'busy', 'value': 'steer', 'session_id': 'alice-chat'}),
                ('config.set', {'key': 'busy', 'value': 'later'}),
                ('config.get', {'key': 'model'}),
            ):
                with pytest.raises(ProxyRefusal):
                    await bob.dispatch(method, params)
            assert len(native.calls) == count
            assert (await bob.dispatch('config.get', {'key': 'busy'}))['value'] == 'queue'

            # A profile with no display.busy_input_mode falls back to the engine's non-TUI default.
            carol = OriginalProxy(Principal('carol'), profile, Native({'skin': 'default'}), bindings)
            assert await carol.dispatch('config.get', {'key': 'busy'}) == {'key': 'busy', 'value': 'interrupt'}
        finally:
            await store.client.drop_database(store.db.name)
            store.client.close()

    asyncio.run(run())
