import asyncio
import json
from uuid import uuid4

from pydantic import BaseModel
import pytest
import yaml

from harness.config import Settings
from harness.tests.test_original_yield_plugin import Bridge, Context


def _registry():
    from harness.tools.registry import ToolRegistry, ToolResult, ToolSpec
    from harness.runtime.session_kernel import SessionKernels

    class Arguments(BaseModel):
        pass

    async def read(args, ctx):
        return ToolResult(status='success', summary='ok')

    registry = ToolRegistry()
    registry.add(ToolSpec('fixture_read', 'Fixture read', Arguments, read))
    registry.add(SessionKernels().spec())
    return registry


def test_plugin_overrides_builtin_execute_code_and_routes_stock_args_through_owned_bridge():
    from harness.original_yield_plugin import register_plugin
    ctx, bridge = Context(), Bridge()
    register_plugin(ctx, bridge, registry=_registry())
    assert ctx.tools['execute_code']['override'] is True
    assert ctx.tools['fixture_read'].get('override', False) is False
    ctx.hooks['pre_llm_call'](session_id='s', turn_id='t',
                              conversation_history=[{'role': 'user', 'platform_message_id': 'a'}])
    stock_args = {'code': 'print(1)', 'reset': True}
    result = ctx.middleware['tool_execution'](
        'execute_code', stock_args,
        lambda args: ctx.tools['execute_code']['handler'](args, session_id='s', enabled_tools=['x']),
        session_id='s', turn_id='t', tool_call_id='call-1')
    assert json.loads(result) == {'admission_id': 'a', 'tool_call_id': 'call-1'}
    ((identity, name, args),) = bridge.calls
    assert (identity.session_id, identity.admission_id, name, args) == ('s', 'a', 'execute_code', stock_args)


def test_execute_code_without_native_identity_never_reaches_bridge():
    from harness.original_yield_plugin import register_plugin
    ctx, bridge = Context(), Bridge()
    register_plugin(ctx, bridge, registry=_registry())
    result = ctx.tools['execute_code']['handler']({'code': 'print(1)'}, session_id='s')
    assert json.loads(result)['error'] == 'native_tool_identity_unavailable' and bridge.calls == []


@pytest.mark.parametrize('sandboxed', [True, False])
def test_runtime_registers_session_kernel_only_with_configured_sandbox(monkeypatch, tmp_path, sandboxed):
    from harness import original_plugin_runtime as module
    from harness.tools.registry import ToolRegistry
    monkeypatch.setattr(Settings, 'web_python_enabled', property(lambda self: sandboxed))
    monkeypatch.setattr(module, 'native_domain_registry', ToolRegistry)
    settings = Settings(mongo_db='original_kernel_bridge_' + uuid4().hex)
    bridge = module.OriginalPluginBridge(settings, tmp_path)
    try:
        bridge._submit(bridge._ready)
        assert ('execute_code' in bridge.registry.tools) is sandboxed
        assert (bridge.kernels is not None) is sandboxed
        if sandboxed:
            closed = []
            async def close(owner=None):
                closed.append(owner)
            bridge.kernels.close = close
    finally:
        async def cleanup():
            await bridge.store.client.drop_database(settings.mongo_db)
        try:
            asyncio.run_coroutine_threadsafe(cleanup(), bridge.loop).result(5)
        finally:
            bridge.close()
    if sandboxed:
        assert closed == [None]


@pytest.mark.parametrize('sandboxed', [True, False])
def test_provisioning_grants_tool_override_only_with_configured_sandbox(monkeypatch, tmp_path, sandboxed):
    from harness.original_gateway_worker import provision_original_profile
    monkeypatch.setattr(Settings, 'web_python_enabled', property(lambda self: sandboxed))
    monkeypatch.setenv('HARNESS_ORIGINAL_YIELD_TOOLS', '1')
    monkeypatch.setenv('HARNESS_ORIGINAL_BUSINESS_CONFIG', Settings().model_dump_json(exclude={'api_key'}))
    profile = tmp_path / 'profiles' / 'a'
    provision_original_profile(profile)
    config = yaml.safe_load((profile / 'config.yaml').read_text())
    expected = {'yield-harness-tools': {'granted_capabilities': ['tools.override']}} if sandboxed else {}
    assert config['plugins']['entries'] == expected
    assert config['platform_toolsets'] == {'cli': ['yield', 'clarify'], 'acp': []}


def test_registered_tools_come_from_the_bridge_registry_that_executes_them(monkeypatch):
    from types import SimpleNamespace
    from harness import original_plugin_runtime, original_yield_plugin
    bridge = Bridge()
    bridge.registry = _registry()
    bridge.settings = SimpleNamespace(timezone='Asia/Seoul')
    monkeypatch.setattr(original_plugin_runtime, 'create_bridge', lambda ctx: bridge)
    ctx = Context()
    original_yield_plugin.register(ctx)
    assert set(ctx.tools) == set(bridge.registry.tools) == {'fixture_read', 'execute_code'}


def test_kernel_helper_guidance_is_a_system_section_only_when_execute_code_is_registered():
    from harness.original_yield_plugin import register_plugin
    from harness.tools.registry import native_domain_registry
    ctx = Context()
    register_plugin(ctx, Bridge(), registry=_registry())
    guidance = ctx.sections['yield.python']
    assert all(name in guidance for name in ('emit_table', 'emit_plot', 'publish_directory'))
    without = Context()
    register_plugin(without, Bridge(), registry=native_domain_registry())
    assert 'yield.python' not in without.sections


def test_native_kernels_isolate_sessions_and_reset(tmp_path):
    """Real sandbox: a variable set in session A is invisible to B, persists for A across turns, and reset clears it."""
    from harness.config import Settings
    try:
        configured = Settings.from_env().web_python_enabled
    except ValueError as exc:
        pytest.skip(f'requires configured isolation: {exc}')
    if not configured:
        pytest.skip('requires configured isolation (HARNESS_ISOLATION_*)')
    from harness.evals.original_yield_probe import run_probe

    evidence = run_probe(tmp_path, fixture=True, timeout=120, scenario='kernel-isolation')
    assert evidence['status'] == 'passed', evidence
    assert evidence['kernel_isolation'] == {'a_set': True, 'b_sees_a_variable': False,
                                            'a_persists_across_turns': True, 'a_after_reset_sees_variable': False}


def test_interrupting_session_a_cell_leaves_session_b_running(tmp_path):
    """Real sandbox: B completes cells while A's long cell runs; interrupting A ends only A, promptly."""
    from harness.config import Settings
    try:
        configured = Settings.from_env().web_python_enabled
    except ValueError as exc:
        pytest.skip(f'requires configured isolation: {exc}')
    if not configured:
        pytest.skip('requires configured isolation (HARNESS_ISOLATION_*)')
    from harness.evals.original_yield_probe import run_probe

    evidence = run_probe(tmp_path, fixture=True, timeout=120, scenario='kernel-interrupt')
    assert evidence['status'] == 'passed', evidence
    result = evidence['kernel_interrupt']
    assert result['b_completed_while_a_running'] is True
    assert result['a_outcome'] == 'interrupted'
    assert result['a_interrupt_seconds'] < 20
    assert result['b_after_interrupt'] is True
    assert result['a_next_cell'] is True
    assert result['a_next_cell_attempts'] <= 2
    assert result['a_next_cell_seconds'] < 20


def _stub_kernels(monkeypatch, tmp_path, verify):
    from types import SimpleNamespace
    from harness.runtime import session_kernel as module

    calls = []
    monkeypatch.setattr(module, 'isolation_backend', lambda config, run_id, *owner: SimpleNamespace(
        run_id=run_id, workdir=tmp_path, cleanup_workspace=lambda: None, _terminate=lambda p: None))

    def prepare(config, run_id, *owner):
        calls.append((run_id, owner))
        return verify()
    monkeypatch.setattr(module, 'prepare_isolated_run', prepare)
    started = []

    async def start(self):
        started.append(self)
        self.process = SimpleNamespace(returncode=None)

    async def cell(self, source, cell_id):
        return {'id': cell_id, 'status': 'ok', 'stdout': 'ok'}

    async def collect(self, directory):
        return {}
    monkeypatch.setattr(module.SessionKernel, 'start', start)
    monkeypatch.setattr(module.SessionKernel, 'cell', cell)
    monkeypatch.setattr(module.SessionKernel, 'collect', collect)
    ctx = SimpleNamespace(settings=SimpleNamespace(isolation=object()),
                          run={'principal_id': 'p', 'session_id': 's'})
    return module.SessionKernels(), module.CellInput(code='print(1)'), ctx, calls, started


def test_new_kernel_verifies_sandbox_once_and_reports_it(monkeypatch, tmp_path):
    kernels, args, ctx, calls, _ = _stub_kernels(
        monkeypatch, tmp_path, lambda: {'selected_sandbox': 'sandbox-exec'})

    async def scenario():
        first = await kernels.execute(args, ctx)
        second = await kernels.execute(args, ctx)
        for kernel in kernels.sessions.values():
            kernel.idle_timer.cancel()
        return first, second
    first, second = asyncio.run(scenario())
    assert [row.scope['execute_code']['kernel']['sandbox'] for row in (first, second)] == ['sandbox-exec'] * 2
    assert second.scope['execute_code']['kernel']['reused'] is True
    assert len(calls) == 1 and calls[0][1] == ('p', 's')


def test_failed_sandbox_verification_refuses_the_cell(monkeypatch, tmp_path):
    from harness.isolation.backend import IsolationError

    def refuse():
        raise IsolationError('isolated backend verification failed')
    kernels, args, ctx, calls, started = _stub_kernels(monkeypatch, tmp_path, refuse)
    with pytest.raises(IsolationError):
        asyncio.run(kernels.execute(args, ctx))
    assert len(calls) == 1 and started == [] and kernels.sessions == {}


def test_fixture_kernel_turn_records_configured_sandbox(tmp_path):
    """Real sandbox: the stored execute_code observation names the sandbox the kernel was verified under."""
    from harness.config import Settings
    try:
        settings = Settings.from_env()
    except ValueError as exc:
        pytest.skip(f'requires configured isolation: {exc}')
    if not settings.web_python_enabled:
        pytest.skip('requires configured isolation (HARNESS_ISOLATION_*)')
    from harness.evals.original_yield_probe import expected_sandbox, run_probe

    evidence = run_probe(tmp_path, fixture=True, timeout=120, scenario='kernel')
    assert evidence['status'] == 'passed', evidence
    assert [row['sandbox'] for row in evidence['business_observations']] == [expected_sandbox(settings.isolation)]


def test_windows_verification_path_logs_selected_sandbox(monkeypatch, caplog):
    import logging
    from harness.config import WindowsIsolationSettings
    from harness.isolation import backend as module

    verified = {'workdir': 'w', 'selected_sandbox': 'appcontainer'}
    monkeypatch.setattr(module, 'isolation_backend',
                        lambda *a: type('B', (), {'verify': lambda self: verified})())
    with caplog.at_level(logging.INFO, logger=module.__name__):
        assert module.prepare_isolated_run(WindowsIsolationSettings.model_construct(), 'r', 'p', 's') is verified
    assert 'isolation verified sandbox=appcontainer' in caplog.text
