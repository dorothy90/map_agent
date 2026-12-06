"""Public Hermes plugin registrations with per-invocation native ownership."""

from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, time
from functools import partial
import json
from threading import Lock
from zoneinfo import ZoneInfo

from .instructions import load_behavior_notes, load_domain_notes
from .native_tools import domain_model_result
from .tools.registry import native_domain_registry


TOOLSET = 'yield'
BUILTIN_OVERRIDES = frozenset({'execute_code'})
PYTHON_GUIDANCE = (
    'execute_code runs Python in this chat’s isolated persistent kernel, not on the host. Variables and imports '
    'survive later calls and turns; reset=true starts a fresh kernel. Read query_db CSV paths with pd.read_csv. '
    'Use print for output. read_result(export_for_python=true) exports other stored tables as full CSVs. Use '
    'emit_table and emit_plot for chat artifacts. Write finished files to publish_directory (a Path) to attach '
    'them to this reply. Only Python and published files are available; hermes_tools RPC stubs are not.'
)


@dataclass(frozen=True)
class TurnIdentity:
    session_id: str
    turn_id: str
    admission_id: str


@dataclass(frozen=True)
class ToolIdentity(TurnIdentity):
    tool_call_id: str


def register_plugin(ctx, bridge, *, registry=None, timezone='Asia/Seoul', clock=None):
    registry = registry or native_domain_registry()
    zone = ZoneInfo(timezone)
    clock = clock or (lambda: datetime.now(zone))
    turns, lock = {}, Lock()
    current = ContextVar('yield_native_tool', default=None)
    domain_notes = load_domain_notes()
    handles = []

    def pre_llm_call(session_id='', turn_id='', conversation_history=None, **_):
        messages = conversation_history or []
        row = messages[-1] if messages else {}
        admission = row.get('platform_message_id') if isinstance(row, dict) and row.get('role') == 'user' else None
        if not all(isinstance(value, str) and value for value in (session_id, turn_id, admission)):
            if session_id and turn_id:
                with lock:
                    turns[(session_id, turn_id)] = None
            return None
        key = (session_id, turn_id)
        with lock:
            if key in turns and turns[key] != admission:
                turns[key] = None
                return None
        try:
            bridge.bind_turn(TurnIdentity(session_id, turn_id, admission))
        except Exception:
            with lock:
                turns[key] = None
            raise
        with lock:
            if key in turns and turns[key] != admission:
                turns[key] = None
                return None
            turns[key] = admission
        current_time = clock().astimezone(zone)
        day_start = datetime.combine(current_time.date(), time.min)
        return {'context': (f'{domain_notes}\n\n## Current turn time\n'
                            f'{current_time.isoformat()} ({zone})\n'
                            f'Local day starts at {day_start.isoformat()}. '
                            'Use the requested period and cutoff when the user specifies them.')}

    def on_session_end(session_id='', turn_id='', **_):
        with lock:
            turns.pop((session_id, turn_id), None)
        bridge.end_turn(session_id, turn_id)

    def tool_execution(tool_name, args, next_call, session_id='', turn_id='', tool_call_id='', **_):
        with lock:
            admission = turns.get((session_id, turn_id))
        identity = (ToolIdentity(session_id, turn_id, admission, tool_call_id)
                    if admission and isinstance(tool_call_id, str) and tool_call_id else None)
        token = current.set((tool_name, identity))
        try:
            return next_call(args)
        finally:
            current.reset(token)

    def invoke(name, args, session_id='', **_):
        binding = current.get()
        if not binding or binding[0] != name or binding[1] is None or binding[1].session_id != session_id:
            return json.dumps({'status': 'error', 'error': 'native_tool_identity_unavailable'})
        try:
            observation = bridge.invoke(binding[1], name, args)
            return json.dumps(domain_model_result(observation), ensure_ascii=False)
        except Exception as exc:
            return json.dumps({'status': 'error', 'error': type(exc).__name__})

    def close():
        with lock:
            turns.clear()
        bridge.close()

    try:
        for tool in registry.model_tools():
            schema = tool['function']
            name = schema['name']
            if registry.tools[name].effect not in ('read', 'artifact'):
                raise RuntimeError('native_tool_effect_not_allowed')
            handle = ctx.register_tool(name=name, toolset=TOOLSET, schema=schema,
                                       handler=partial(invoke, name), description=schema['description'],
                                       override=name in BUILTIN_OVERRIDES)
            if handle is None:
                raise RuntimeError('native_tool_registration_failed')
            handles.append(handle)
        handles.append(ctx.register_hook('pre_llm_call', pre_llm_call))
        handles.append(ctx.register_hook('on_session_end', on_session_end))
        handles.append(ctx.register_middleware('tool_execution', tool_execution))
        handles.append(ctx.register_system_prompt_section('yield.behavior', load_behavior_notes()))
        if 'execute_code' in registry.tools:
            handles.append(ctx.register_system_prompt_section('yield.python', PYTHON_GUIDANCE))
        handles.append(ctx.on_unload(close))
    except BaseException:
        for handle in reversed(handles):
            if handle is not None:
                handle.dispose()
        close()
        raise
    return bridge


def register(ctx):
    from .original_plugin_runtime import create_bridge

    bridge = create_bridge(ctx)
    try:
        return register_plugin(ctx, bridge, registry=bridge.registry,
                               timezone=bridge.settings.timezone or 'Asia/Seoul')
    except BaseException:
        bridge.close()
        raise
