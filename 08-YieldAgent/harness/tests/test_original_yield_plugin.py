import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Event
from types import SimpleNamespace

import pytest


class Context:
    def __init__(self):
        self.tools, self.hooks, self.middleware, self.sections, self.handles = {}, {}, {}, {}, []
        self.unload = None

    def handle(self, mapping=None, key=None):
        handle = SimpleNamespace(dispose=lambda: mapping.pop(key, None) if mapping is not None else None)
        self.handles.append(handle)
        return handle

    def register_tool(self, **kwargs):
        name = kwargs['name']
        assert name not in self.tools
        self.tools[name] = kwargs
        return self.handle(self.tools, name)

    def register_hook(self, name, callback):
        self.hooks[name] = callback
        return self.handle(self.hooks, name)

    def register_middleware(self, name, callback):
        self.middleware[name] = callback
        return self.handle(self.middleware, name)

    def register_system_prompt_section(self, name, content, **kwargs):
        self.sections[name] = content
        return self.handle(self.sections, name)

    def on_unload(self, callback):
        self.unload = callback
        return self.handle()


class Observation:
    tool_name, status = 'render_yield_table', 'success'

    def __init__(self, identity):
        self.identity = identity

    def model_view(self):
        return {'admission_id': self.identity.admission_id, 'tool_call_id': self.identity.tool_call_id}


class Bridge:
    def __init__(self):
        self.calls = []
        self.closed = False

    def invoke(self, identity, name, args):
        self.calls.append((identity, name, args))
        return Observation(identity)

    def bind_turn(self, identity):
        pass

    def end_turn(self, session_id, turn_id):
        pass

    def close(self):
        self.closed = True


def setup(**kwargs):
    from harness.original_yield_plugin import register_plugin
    ctx, bridge = Context(), Bridge()
    register_plugin(ctx, bridge, **kwargs)
    return ctx, bridge


def bind(ctx, session='s', turn='t', admission='a'):
    return ctx.hooks['pre_llm_call'](session_id=session, turn_id=turn,
        conversation_history=[{'role': 'user', 'content': 'question', 'platform_message_id': admission}])


def call(ctx, session='s', turn='t', call_id='call', name='render_yield_table', args=None):
    arguments = args or {}
    return json.loads(ctx.middleware['tool_execution'](tool_name=name, args=arguments,
        next_call=lambda value: ctx.tools[name]['handler'](value, session_id=session),
        session_id=session, turn_id=turn, tool_call_id=call_id))


def test_registers_six_existing_schemas_once_and_refreshes_turn_context():
    from harness.tools.registry import native_domain_registry
    dates = iter([datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 1, 2, tzinfo=timezone.utc)])
    ctx, bridge = setup(clock=lambda: next(dates), timezone='UTC')
    expected = {row['function']['name']: row['function'] for row in native_domain_registry().model_tools()}
    assert len(ctx.tools) == 6
    assert {name: row['schema'] for name, row in ctx.tools.items()} == expected
    before = dict(ctx.tools)
    first = bind(ctx)
    assert call(ctx)['admission_id'] == 'a'
    ctx.hooks['on_session_end'](session_id='s', turn_id='t')
    second = bind(ctx, turn='t2', admission='a2')
    assert call(ctx, turn='t2')['admission_id'] == 'a2'
    assert '2026-01-01' in first['context'] and '2026-01-02' in second['context']
    assert ctx.tools == before
    assert ctx.sections
    ctx.unload()
    assert bridge.closed


def test_missing_or_wrong_context_denies_without_business_effects():
    ctx, bridge = setup()
    assert call(ctx)['error'] == 'native_tool_identity_unavailable'
    bind(ctx)
    direct = json.loads(ctx.tools['render_yield_table']['handler']({}, session_id='s'))
    assert direct['error'] == 'native_tool_identity_unavailable'
    assert call(ctx, session='other')['error'] == 'native_tool_identity_unavailable'
    assert bridge.calls == []


def test_failed_native_turn_binding_cannot_execute_after_hook_fail_open():
    ctx, bridge = setup()
    def fail(identity):
        raise RuntimeError('native binding unavailable')
    bridge.bind_turn = fail
    with pytest.raises(RuntimeError, match='native binding unavailable'):
        bind(ctx)
    assert call(ctx)['error'] == 'native_tool_identity_unavailable'
    assert bridge.calls == []


def test_only_current_user_structured_identity_is_accepted():
    ctx, bridge = setup()
    ctx.hooks['pre_llm_call'](session_id='s', turn_id='t', conversation_history=[
        {'role': 'user', 'platform_message_id': 'old', 'content': 'old'},
        {'role': 'user', 'content': 'new without identity'},
    ])
    assert call(ctx)['error'] == 'native_tool_identity_unavailable'
    assert bridge.calls == []


def test_conflicting_turn_identity_stays_denied_and_finished_turn_is_retired():
    ctx, bridge = setup()
    bind(ctx)
    bind(ctx, admission='other')
    bind(ctx)
    assert call(ctx)['error'] == 'native_tool_identity_unavailable'
    bind(ctx, turn='next', admission='next-admission')
    ctx.hooks['on_session_end'](session_id='s', turn_id='next')
    assert call(ctx, turn='next')['error'] == 'native_tool_identity_unavailable'
    assert bridge.calls == []


def test_parallel_reversed_completions_and_reused_call_ids_keep_identity():
    ctx, bridge = setup()
    bind(ctx, 'a', 'turn-a', 'admission-a')
    bind(ctx, 'b', 'turn-b', 'admission-b')
    entered, release = Event(), Event()
    original = bridge.invoke
    def invoke(identity, name, args):
        if identity.session_id == 'a':
            entered.set()
            assert release.wait(5)
        return original(identity, name, args)
    bridge.invoke = invoke
    with ThreadPoolExecutor(max_workers=2) as pool:
        slow = pool.submit(call, ctx, 'a', 'turn-a', 'same-call')
        assert entered.wait(5)
        fast = pool.submit(call, ctx, 'b', 'turn-b', 'same-call')
        assert fast.result()['admission_id'] == 'admission-b'
        release.set()
        assert slow.result()['admission_id'] == 'admission-a'
    assert [identity.session_id for identity, _, _ in bridge.calls] == ['b', 'a']


def test_partial_registration_is_unwound():
    from harness.original_yield_plugin import register_plugin
    ctx, bridge = Context(), Bridge()
    original = ctx.register_tool
    def register(**kwargs):
        return None if len(ctx.tools) == 2 else original(**kwargs)
    ctx.register_tool = register
    with pytest.raises(RuntimeError, match='native_tool_registration_failed'):
        register_plugin(ctx, bridge)
    assert ctx.tools == {}
    assert bridge.closed


def test_original_plugin_context_registers_profile_scoped_tools(tmp_path):
    import os
    from pathlib import Path
    import subprocess
    import sys
    import textwrap

    command = textwrap.dedent('''
        import json
        from harness.original_gateway_worker import _load_engine_path
        _load_engine_path()
        from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest
        from tools.registry import registry
        from harness.original_yield_plugin import register_plugin
        from hermes_constants import get_hermes_home
        class Bridge:
            def bind_turn(self, identity):
                raise AssertionError('No turn hook invoked in registration test')
            def end_turn(self, *args):
                pass
            def invoke(self, *args):
                raise AssertionError('Missing identity reached business tools')
            def close(self):
                pass
        scope = str(get_hermes_home())
        manager = PluginManager(scope_key=scope)
        context = PluginContext(PluginManifest(name='yield-native-test'), manager)
        register_plugin(context, Bridge())
        names = ('read_result', 'query_db', 'list_tables', 'load_wafer_maps', 'render_yield_table', 'query_lot_history')
        for name in names:
            entry = registry.get_entry(name, scope=scope)
            assert entry is not None
            assert json.loads(entry.handler({}, session_id='missing'))['error'] == 'native_tool_identity_unavailable'
        print('six native registrations verified')
    ''')
    result = subprocess.run([sys.executable, '-c', command], cwd=Path(__file__).resolve().parents[2],
                            env={**os.environ, 'HERMES_HOME': str(tmp_path)},
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert 'six native registrations verified' in result.stdout
