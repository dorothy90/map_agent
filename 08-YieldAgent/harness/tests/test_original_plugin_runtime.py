import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml

from harness.config import Settings
from harness.original_gateway_worker import employee_session_create_params, provision_original_profile


def test_plugin_provisioning_requires_business_config(monkeypatch, tmp_path):
    from harness.original_gateway_worker import OriginalGatewayError
    monkeypatch.setenv('HARNESS_ORIGINAL_YIELD_TOOLS', '1')
    monkeypatch.delenv('HARNESS_ORIGINAL_BUSINESS_CONFIG', raising=False)
    with pytest.raises(OriginalGatewayError, match='original_business_config_required'):
        provision_original_profile(tmp_path / 'profiles' / 'a')


def test_plugin_provisioning_exposes_only_yield_and_clarify_toolsets(monkeypatch, tmp_path):
    monkeypatch.setenv('HARNESS_ORIGINAL_YIELD_TOOLS', '1')
    monkeypatch.setenv('HARNESS_ORIGINAL_BUSINESS_CONFIG', Settings().model_dump_json(exclude={'api_key'}))
    profile = tmp_path / 'profiles' / 'a'
    cwd = provision_original_profile(profile)
    config = yaml.safe_load((profile / 'config.yaml').read_text())
    assert config['platform_toolsets'] == {'cli': ['yield', 'clarify'], 'acp': []}
    assert config['plugins']['enabled'] == ['yield-harness-tools']
    assert config['tools']['tool_search']['enabled'] == 'off'
    assert employee_session_create_params(cwd)['toolsets'] == ['yield', 'clarify']
    assert (profile / 'plugins' / 'yield-harness-tools' / '__init__.py').read_text() == 'from harness.original_yield_plugin import register\n'


def test_runtime_missing_mapping_denies_before_native_connection(monkeypatch, tmp_path):
    from harness import original_plugin_runtime as module
    from harness.store import Conflict
    settings = Settings(mongo_db='original_plugin_runtime_' + uuid4().hex)
    called = []
    monkeypatch.setattr(module, 'discover_employee_gateway', lambda *a: called.append(a))
    bridge = module.OriginalPluginBridge(settings, tmp_path)
    identity = SimpleNamespace(session_id='missing', admission_id='a', turn_id='t', tool_call_id='c')
    try:
        with pytest.raises(Conflict, match='native_invocation_owner_unavailable'):
            bridge.bind_turn(identity)
        with pytest.raises(Conflict, match='native_turn_binding_missing'):
            bridge.invoke(identity, 'read_result', {})
        assert called == []
    finally:
        async def cleanup():
            await bridge.store.client.drop_database(settings.mongo_db)
        try:
            asyncio.run_coroutine_threadsafe(cleanup(), bridge.loop).result(5)
        finally:
            bridge.close()
    assert not bridge.thread.is_alive()
    with pytest.raises(Conflict, match='native_plugin_closed'):
        bridge.invoke(identity, 'read_result', {})


def test_runtime_captures_native_generation_once_and_rejects_later_claim(monkeypatch, tmp_path):
    from contextlib import asynccontextmanager
    from pydantic import BaseModel
    from harness import original_plugin_runtime as module
    from harness.original_context import OriginalRunBindings
    from harness.store import Conflict
    from harness.tools.registry import ToolRegistry, ToolResult, ToolSpec

    class Arguments(BaseModel):
        value: str

    effects = []
    async def execute(args, context):
        effects.append((context.run['principal_id'], args.value))
        return ToolResult(rows=[{'value': args.value}])
    registry = ToolRegistry()
    registry.add(ToolSpec('fixture_read', 'Fixture read', Arguments, execute))
    monkeypatch.setattr(module, 'native_domain_registry', lambda: registry)
    settings = Settings(mongo_db='original_plugin_runtime_' + uuid4().hex)
    bridge = module.OriginalPluginBridge(settings, tmp_path)
    identity = SimpleNamespace(session_id='s', admission_id='a', turn_id='t', tool_call_id='c')
    scope = {'principal_id': 'actual-owner', 'profile': str(tmp_path.resolve())}
    current = {'admission_id': 'a', 'ref': {'profile_id': scope['profile'], 'session_id': 's'},
               'sequence': 1, 'authority_epoch': 1, 'execution_generation': 1,
               'status': 'started', 'outcome': None}
    owners = []
    class Native:
        async def rpc(self, method, **params):
            assert method == 'prompt.receipt'
            assert params['session_id'] == 's' and params['admission_id'] == 'a'
            return dict(current)
    @asynccontextmanager
    async def connection(owner):
        owners.append(owner)
        yield Native()
    monkeypatch.setattr(bridge, '_native', connection)
    async def seed():
        await bridge._ready()
        await bridge.store.db.gateway_original_bindings.insert_one({'_id': 's', **scope, 'mode': 'original'})
        bindings = OriginalRunBindings(bridge.store)
        await bindings.reserve(scope, 's', 'submit', {'text': 'question'})
        await bindings.bind(scope, 's', 'submit', current)
    try:
        asyncio.run_coroutine_threadsafe(seed(), bridge.loop).result(10)
        bridge.bind_turn(identity)
        result = bridge.invoke(identity, 'fixture_read', {'value': 'first'})
        assert result.principal_id == 'actual-owner'
        current['execution_generation'] = 2
        bridge.bind_turn(identity)
        identity.tool_call_id = 'second-call'
        with pytest.raises(Conflict, match='native_execution_not_current'):
            bridge.invoke(identity, 'fixture_read', {'value': 'second'})
        assert effects == [('actual-owner', 'first')]
        assert set(owners) == {'actual-owner'}
        bridge.end_turn('s', 't')
        with pytest.raises(Conflict, match='native_turn_binding_missing'):
            bridge.invoke(identity, 'fixture_read', {'value': 'third'})
    finally:
        async def cleanup():
            await bridge.store.client.drop_database(settings.mongo_db)
        try:
            asyncio.run_coroutine_threadsafe(cleanup(), bridge.loop).result(5)
        finally:
            bridge.close()
    assert not bridge.thread.is_alive()


def test_plugin_provisioning_rejects_symlinked_manifest(monkeypatch, tmp_path):
    from harness.original_gateway_worker import OriginalGatewayError
    monkeypatch.setenv('HARNESS_ORIGINAL_YIELD_TOOLS', '1')
    monkeypatch.setenv('HARNESS_ORIGINAL_BUSINESS_CONFIG', Settings().model_dump_json(exclude={'api_key'}))
    profile = tmp_path / 'profiles' / 'a'
    plugin = profile / 'plugins' / 'yield-harness-tools'
    plugin.mkdir(parents=True)
    other = tmp_path / 'unrelated-manifest'
    other.write_text('unchanged')
    (plugin / 'plugin.yaml').symlink_to(other)
    with pytest.raises(OriginalGatewayError, match='invalid_employee_gateway_binding'):
        provision_original_profile(profile)
    assert other.read_text() == 'unchanged'


@pytest.mark.parametrize('reserved', [True, False])
def test_runtime_reconciles_exact_native_pending_admission_only_when_reserved(monkeypatch, tmp_path, reserved):
    from contextlib import asynccontextmanager
    from harness import original_plugin_runtime as module
    from harness.original_context import OriginalRunBindings, run_identity
    from harness.store import Conflict
    from harness.tools.registry import ToolRegistry

    monkeypatch.setattr(module, 'native_domain_registry', ToolRegistry)
    settings = Settings(mongo_db='original_plugin_reconcile_' + uuid4().hex)
    bridge = module.OriginalPluginBridge(settings, tmp_path)
    identity = SimpleNamespace(session_id='s', admission_id='exact-admission', turn_id='t')
    scope = {'principal_id': 'actual-owner', 'profile': str(tmp_path.resolve())}
    current = {'admission_id': identity.admission_id, 'ref': {'profile_id': scope['profile'], 'session_id': 's'},
               'sequence': 2, 'authority_epoch': 1, 'execution_generation': 1,
               'status': 'started', 'outcome': None}
    calls = []
    class Native:
        async def rpc(self, method, **params):
            calls.append((method, params))
            if method == 'session.resume':
                return {'session_id': 's', 'pending': [
                    {**current, 'admission_id': 'other', 'input_id': 'other-submission'},
                    {**current, 'input_id': 'exact-submission'}]}
            assert method == 'prompt.receipt'
            assert params['admission_id'] == identity.admission_id
            return dict(current)
    @asynccontextmanager
    async def connection(owner):
        assert owner == 'actual-owner'
        yield Native()
    monkeypatch.setattr(bridge, '_native', connection)
    async def seed():
        await bridge._ready()
        await bridge.store.db.gateway_original_bindings.insert_one({'_id': 's', **scope, 'mode': 'original'})
        if reserved:
            await OriginalRunBindings(bridge.store).reserve(scope, 's', 'exact-submission', {'text': 'same text'})
    async def verify():
        runs = OriginalRunBindings(bridge.store)
        assert await runs.rows.count_documents({}) == int(reserved)
        if reserved:
            row = await runs.get_binding(scope, run_identity(scope, 's', 'exact-submission'))
            assert row['native'] == {'admission_id': 'exact-admission', 'sequence': 2}
    try:
        asyncio.run_coroutine_threadsafe(seed(), bridge.loop).result(10)
        if reserved:
            bridge.bind_turn(identity)
        else:
            with pytest.raises(Conflict, match='native_invocation_owner_unavailable'):
                bridge.bind_turn(identity)
        asyncio.run_coroutine_threadsafe(verify(), bridge.loop).result(5)
        assert calls[0] == ('session.resume', {'session_id': 's'})
    finally:
        async def cleanup():
            await bridge.store.client.drop_database(settings.mongo_db)
        try:
            asyncio.run_coroutine_threadsafe(cleanup(), bridge.loop).result(5)
        finally:
            bridge.close()
