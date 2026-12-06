"""Company-authenticated relay to the one shared original gateway."""

import asyncio
from contextlib import asynccontextmanager, suppress
from uuid import uuid4

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError, PyMongoError
from starlette.websockets import WebSocketDisconnect

from harness.original_context import OriginalContextError, OriginalRunBindings
from harness.original_gateway_worker import (
    OriginalGatewayError,
    connect_employee_gateway,
    employee_session_create_params,
    employee_work_directory,
    require_employee_session_policy,
)


# The resolver already maps all accepted identities to a canonical employee ID.
# The native ticket namespace is selected here, independently of the browser.
IDENTITY_PROVIDER = 'yield-harness'
IDENTITY_ISSUER = 'company-gateway'


class ProxyRefusal(Exception):
    def __init__(self, reason, code=4001):
        super().__init__(reason)
        self.code = code


class OriginalBindings:
    """Server-owned session registrations and persisted native creation identities.

    This ledger is the employee boundary on the shared gateway. Measured on it: a
    second ticket subject can natively list, resume and ``session.info`` another
    subject's session and read its ``prompt.receipt`` with the result. Every relayed
    request, event and REST read is therefore checked here before the gateway, and
    the Yield run bindings resolve their owner from it."""

    def __init__(self, store):
        self.bindings = store.db.gateway_original_bindings
        self.creations = store.db.gateway_original_creations
        self.old_sessions = store.db.gateway_sessions
        self.settings = store.db.gateway_original_settings

    async def reserve_create(self, scope, request_id):
        key = {'_id': {**scope, 'request_id': request_id}}
        try:
            row = await self.creations.find_one_and_update(
                key, {'$setOnInsert': {'native_request_id': uuid4().hex}},
                upsert=True, return_document=ReturnDocument.AFTER)
        except DuplicateKeyError:
            row = await self.creations.find_one(key)
        if not row or not identifier(row.get('native_request_id')):
            raise ProxyRefusal('creation_outcome_unknown')
        return row['native_request_id']

    async def register(self, scope, sid):
        if await self.old_sessions.find_one({'principal_id': scope['principal_id'], 'id': sid}, {'_id': 1}):
            raise ProxyRefusal('session_owner_conflict')
        try:
            await self.bindings.insert_one({'_id': sid, **scope, 'mode': 'original'})
        except DuplicateKeyError:
            if not await self.owns(scope, sid):
                raise ProxyRefusal('session_owner_conflict') from None

    async def owns(self, scope, sid):
        return await self.bindings.find_one({'_id': sid, **scope, 'mode': 'original'}, {'_id': 1}) is not None

    async def busy(self, scope):
        row = await self.settings.find_one({'_id': scope})
        return row.get('busy') if row else None

    async def set_busy(self, scope, value):
        await self.settings.update_one({'_id': scope}, {'$set': {'busy': value}}, upsert=True)


def identifier(value):
    return isinstance(value, str) and 0 < len(value) <= 256 and bool(value.strip())


def submission_identifier(value):
    # The native admission drain reserves this namespace for hosted tasks.
    return identifier(value) and not value.startswith('hosted:')


def text(value):
    return isinstance(value, str)


def flag(value):
    return type(value) is bool


def counter(value):
    return type(value) is int and 0 <= value <= 2 ** 53 - 1


BUSY_MODES = ('interrupt', 'steer', 'queue')


def busy_key(value):
    return value == 'busy'


SESSION = {'session_id': identifier}
ADMISSION = {**SESSION, 'admission_id': identifier}
INPUT = {**SESSION, 'text': text, 'submission_id': submission_identifier}
# Required and optional fields from the canonical wire contract. Rich launch,
# configuration, file, and identity payloads have no entry point in this relay.
METHODS = {
    'ping': ({}, {}),
    'gateway.ping': ({}, {}),
    # A client cwd is accepted and dropped: the server pins each employee's cwd.
    'session.create': ({}, {'request_id': identifier, 'source': lambda value: value == 'gui', 'cwd': text}),
    'session.list': ({}, {'limit': lambda value: counter(value) and 1 <= value <= 200,
                          'scope': lambda value: value in ('live', 'stored')}),
    'session.info': (SESSION, {}),
    'session.mutate': ({**SESSION, 'request_id': identifier, 'expected_revision': counter,
                        'operation': lambda value: value in ('rename', 'archive', 'sidebar', 'delete'),
                        'payload': lambda value: isinstance(value, dict)}, {'expected_generation': counter}),
    'session.resume': (SESSION, {'display_projection': flag, 'defer_history': flag, 'omit_messages': flag}),
    'session.detach': ({**SESSION, 'subscription_id': identifier}, {}),
    'session.events.since': (SESSION, {'last_sequence': counter, 'last_seen': counter, 'replay_epoch': identifier}),
    'session.interrupt': ({**SESSION, 'execution_generation': counter}, {}),
    'session.steer': ({**SESSION, 'execution_generation': counter, 'text': text}, {}),
    'session.redirect': ({**SESSION, 'execution_generation': counter, 'text': text}, {}),
    'prompt.receipt': (ADMISSION, {'include_result': flag}),
    'prompt.cancel': (ADMISSION, {}),
    'prompt.resolve_unknown': ({**ADMISSION, 'execution_generation': counter}, {}),
    'prompt.steer_queued': (ADMISSION, {}),
    'prompt.replace_queued': ({**INPUT, 'admission_id': identifier}, {}),
    'clarify.respond': ({**SESSION, 'execution_generation': counter, 'prompt_id': identifier,
                         'answer': lambda value: isinstance(value, (str, list, dict))}, {}),
    'approval.respond': ({**SESSION, 'execution_generation': counter, 'prompt_id': identifier,
                          'choice': lambda value: value in ('once', 'session', 'always', 'deny')}, {}),
    # Native config.get/config.set take session_id as optional; a new chat has no session yet.
    'config.get': ({'key': busy_key}, SESSION),
    'config.set': ({'key': busy_key, 'value': lambda value: value in BUSY_MODES}, SESSION),
}


# Canonical prompt.submit keys this relay refuses: file attachments, model-facing
# text that skips the directive check below, and the one-turn /model override.
SUBMIT_DENIED = frozenset({'attachments', 'api_text', 'model_override'})


def strip_own_profile(params, served):
    """Every canonical session verb takes an optional ``profile`` (canonical_sessions.ProfileParams),
    and the console sends the owner's name once a resume reported it. Native dispatch strips its own
    home's name and routes any other to a sibling home (session_controls dispatch); this relay serves
    one home, so its name (or the client's implicit ``default``) is dropped and any other is refused."""
    if not isinstance(params, dict) or 'profile' not in params:
        return params
    if params['profile'] not in (None, '', 'default', served):
        raise ProxyRefusal('invalid_params')
    return {key: value for key, value in params.items() if key != 'profile'}


def validate_submit(params):
    """The original prompt.submit contract (canonical_sessions.CanonicalSubmitParams), checked
    the way session_controls does: a closed key set once ``profile`` is stripped."""
    from tui_gateway.contracts.registry import CANONICAL_METHODS, canonical_param_problems

    if not isinstance(params, dict):
        raise ProxyRefusal('invalid_params')
    if (canonical_param_problems(CANONICAL_METHODS['prompt.submit'], params)
            or not identifier(params['session_id']) or not submission_identifier(params.get('submission_id'))
            or not text(params['text'])
            or params.keys() & SUBMIT_DENIED):
        raise ProxyRefusal('invalid_params')
    return params


def validate(method, params):
    if method == 'prompt.submit':
        return validate_submit(params)
    schema = METHODS.get(method)
    if schema is None:
        raise ProxyRefusal('method_not_allowed', -32601)
    if method == 'session.mutate' and isinstance(params, dict):
        operation, payload = params.get('operation'), params.get('payload')
        if not isinstance(operation, str):
            raise ProxyRefusal('invalid_params')
        fields = {'rename': {'title': text}, 'archive': {'archived': flag},
                  'sidebar': {'hidden': flag}, 'delete': {}}.get(operation, {})
        if (not isinstance(payload, dict) or payload.keys() != fields.keys()
                or any(not fields[key](value) for key, value in payload.items())):
            raise ProxyRefusal('invalid_params')
    required, optional = schema
    fields = {**required, **optional}
    if (not isinstance(params, dict) or required.keys() - params.keys()
            or params.keys() - fields.keys()
            or any(not fields[key](value) for key, value in params.items())):
        raise ProxyRefusal('invalid_params')
    return params


def require_chat_text(value):
    # Native admission reconstructs a MessageEvent, including its slash and
    # context-reference actions. Deny those capabilities through this relay.
    from agent.context_references import parse_context_references
    from gateway.platforms.event import MessageEvent

    if MessageEvent(text=value, source=None).get_command() or parse_context_references(value):
        raise ProxyRefusal('native_input_directive_not_allowed')


def project_turn_durations(messages):
    """Read projection of the old history's whole-turn ``duration_s`` on each final answer row,
    from native row timestamps (turn's user row to its final answer). The transcript is not written."""
    def seconds(row):
        value = row.get('timestamp')
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None

    projected, started, final = [dict(row) for row in messages], None, None
    for index, row in enumerate([*projected, {'role': 'user'}]):
        if row.get('role') == 'user' and row.get('display_kind') != 'steer':
            if final is not None and started is not None and seconds(projected[final]) is not None:
                projected[final]['duration_s'] = max(1, int(round(seconds(projected[final]) - started)))
            started, final = seconds(row), None
        elif row.get('role') == 'assistant' and row.get('content') and not row.get('tool_calls'):
            final = index
    return projected


class OriginalProxy:
    def __init__(self, principal, profile, native, bindings, runs=None):
        self.principal = principal
        self.cwd = employee_work_directory(profile, principal.user_id)
        self.native, self.bindings = native, bindings
        self.runs = runs
        self.scope = {'principal_id': principal.user_id, 'profile': str(profile)}
        self.creation_lock = asyncio.Lock()

    async def owns(self, sid):
        return identifier(sid) and await self.bindings.owns(self.scope, sid)

    def require_policy(self, info):
        if not isinstance(info, dict) or info.get('profile_id') != self.scope['profile']:
            raise ProxyRefusal('invalid_session_binding')
        try:
            require_employee_session_policy(info, cwd=self.cwd)
        except OriginalGatewayError:
            raise ProxyRefusal('incompatible_creation_policy') from None

    async def create(self, params):
        request_id = params.get('request_id')
        native_request_id = (await self.bindings.reserve_create(self.scope, request_id)
                             if request_id is not None else uuid4().hex)
        async with self.creation_lock:
            if self.cwd.is_symlink():
                raise ProxyRefusal('invalid_session_binding')
            self.cwd.mkdir(parents=True, mode=0o700, exist_ok=True)
            result = await self.native.rpc('session.create', request_id=native_request_id,
                                           **employee_session_create_params(self.cwd))
            sid = result.get('session_id')
            if not identifier(sid) or result.get('stored_session_id') != sid:
                raise ProxyRefusal('invalid_session_binding')
            self.require_policy(result.get('info'))
            await self.bindings.register(self.scope, sid)
        return result

    async def dispatch(self, method, params):
        from gateway.session_authorities import served_profile_name

        params = validate(method, strip_own_profile(params, served_profile_name(self.scope['profile'])))
        if method == 'session.create':
            return await self.create(params)
        if method == 'session.list':
            result = await self.native.rpc(method, **params)
            visible = []
            for row in result['sessions']:
                sid = row.get('session_id')
                if (await self.owns(sid)
                        and all(row.get(key, sid) == sid for key in ('id', 'resolved_id'))):
                    visible.append(row)
            return {**result, 'sessions': visible}
        if method in ('ping', 'gateway.ping'):
            return await self.native.rpc(method, **params)
        if method in ('config.get', 'config.set'):
            return await self.busy_config(method, params)
        sid = params['session_id']
        if not await self.owns(sid):
            raise ProxyRefusal('session_not_found')
        if 'text' in params:
            require_chat_text(params['text'])
        if method in ('session.resume', 'session.steer', 'session.redirect', 'prompt.submit',
                      'prompt.steer_queued', 'prompt.replace_queued'):
            info = await self.native.rpc('session.info', session_id=sid)
            self.require_policy(info)
        if self.runs is not None and method in ('prompt.submit', 'prompt.replace_queued'):
            await self.runs.reserve(self.scope, sid, params['submission_id'],
                                    {key: value for key, value in params.items() if key not in ('session_id', 'submission_id')})
        result = await self.native.rpc(method, **params)
        if self.runs is not None and method in ('prompt.submit', 'prompt.replace_queued'):
            await self.runs.bind(self.scope, sid, params['submission_id'], result)
        if self.runs is not None and method in ('prompt.receipt', 'prompt.cancel', 'prompt.resolve_unknown'):
            try:
                await self.runs.observe(self.scope, sid, result)
            except OriginalContextError as exc:
                if str(exc) != 'run_not_found':
                    raise
        if method == 'session.resume':
            if result.get('session_id') != sid or result.get('stored_session_id') != sid:
                raise ProxyRefusal('invalid_session_binding')
            self.require_policy(result.get('info'))
            if self.runs is not None:
                await self.runs.reconcile(self.scope, sid, self.native)
            if isinstance(result.get('messages'), list):
                result = {**result, 'messages': project_turn_durations(result['messages'])}
        return result

    async def busy_config(self, method, params):
        """The per-user busy setting. Native ``config.set busy`` writes the shared profile's
        config.yaml, which every employee on this gateway reads, so a change is kept per
        employee and the profile's own value is only the default."""
        if 'session_id' in params and not await self.owns(params['session_id']):
            raise ProxyRefusal('session_not_found')
        if method == 'config.set':
            await self.bindings.set_busy(self.scope, params['value'])
            return {'key': 'busy', 'value': params['value']}
        # Native ``config.get busy`` is session-scoped and refuses a session-less read, so the
        # default comes from the profile's display config, as the engine's own fallback does.
        value = await self.bindings.busy(self.scope)
        if not value:
            display = (await self.native.rpc('config.get', key='full'))['config'].get('display') or {}
            value = display.get('busy_input_mode')
        return {'key': 'busy', 'value': value if value in BUSY_MODES else 'interrupt'}

    async def client_config(self):
        """The profile's presentation config, as the original config.get ``full`` projects it."""
        config = (await self.native.rpc('config.get', key='full'))['config']
        busy = await self.bindings.busy(self.scope)
        return {**config, 'display': {**(config.get('display') or {}), 'busy_input_mode': busy}} if busy else config

    async def allows_event(self, event):
        if event.get('method') != 'event' or not isinstance(event.get('params'), dict):
            return False
        params = event['params']
        if params.get('type') == 'gateway.ready' and 'session_id' not in params:
            return True
        async with self.creation_lock:
            return await self.owns(params.get('session_id'))


async def relay(websocket, proxy):
    from hermes_cli.gateway_client import GatewayClientError, GatewayRPCError

    send_lock = asyncio.Lock()
    ready = asyncio.Event()

    async def send(frame):
        async with send_lock:
            await websocket.send_json(frame)

    async def requests():
        await ready.wait()
        while True:
            try:
                frame = await websocket.receive_json()
            except ValueError:
                await send(error(None, -32700, 'Parse error'))
                continue
            if (not isinstance(frame, dict) or frame.get('jsonrpc') != '2.0'
                    or not isinstance(frame.get('method'), str)
                    or set(frame) - {'jsonrpc', 'id', 'method', 'params'}
                    or type(frame.get('id')) not in (type(None), str, int)):
                await send(error(None, -32600, 'Invalid Request'))
                continue
            if 'id' not in frame:
                continue
            rid = frame['id']
            try:
                result = await proxy.dispatch(frame['method'], frame.get('params', {}))
            except OriginalContextError as exc:
                await send(error(rid, 4001, str(exc)))
            except ProxyRefusal as exc:
                await send(error(rid, exc.code, str(exc)))
            except GatewayRPCError as exc:
                await send(error(rid, exc.code if exc.code is not None else 4001, str(exc), exc.data))
            else:
                await send({'jsonrpc': '2.0', 'id': rid, 'result': result})

    async def events():
        while True:
            event = await proxy.native.events.get()
            if isinstance(event, GatewayClientError):
                raise event
            if await proxy.allows_event(event):
                if event.get('params', {}).get('type') == 'gateway.ready':
                    params = event['params']
                    event = {**event, 'params': {**params, 'payload': {**params.get('payload', {}), 'chat_mode': 'original'}}}
                await send(event)
                if event.get('params', {}).get('type') == 'gateway.ready':
                    ready.set()

    tasks = (asyncio.create_task(requests()), asyncio.create_task(events()))
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def error(rid, code, reason, data=None):
    return {'jsonrpc': '2.0', 'id': rid,
            'error': {'code': code, 'message': reason, 'data': data or {'reason': reason}}}


@asynccontextmanager
async def connect_original(principal, store, gateway):
    """One connection to the shared gateway, authenticated as this employee's ticket subject."""
    if gateway is None:
        raise OriginalGatewayError('original_gateway_unavailable')
    endpoint = await gateway.acquire()
    # Discovery installs the pinned source path before the public import.
    from hermes_cli.gateway_client import GatewayClient, GatewayClientError, GatewayRPCError
    from websockets.exceptions import WebSocketException

    try:
        async with connect_employee_gateway(gateway.profile, endpoint, provider=IDENTITY_PROVIDER,
                                            issuer=IDENTITY_ISSUER, user_id=principal.user_id) as upstream:
            async with GatewayClient(upstream) as native:
                yield OriginalProxy(principal, gateway.profile, native, OriginalBindings(store),
                                    OriginalRunBindings(store))
    except GatewayRPCError:
        raise
    except (GatewayClientError, WebSocketException, PyMongoError, TimeoutError):
        raise OriginalGatewayError('original_gateway_unavailable') from None


async def serve_original_ws(websocket, principal, store, *, gateway):
    try:
        async with connect_original(principal, store, gateway) as proxy:
            await relay(websocket, proxy)
    except WebSocketDisconnect:
        return
    except (OriginalGatewayError, OSError) as exc:
        reason = str(exc) if isinstance(exc, OriginalGatewayError) else 'original_gateway_unavailable'
        with suppress(WebSocketDisconnect):
            await websocket.close(code=1013, reason=reason)


ORIGINAL_REST = frozenset({'/api/sessions', '/api/sessions/{session_id}/messages', '/api/config'})


async def original_rest(gateway, store, principal, path, path_params, query, profile):
    """REST reads served by the original gateway, under the same per-employee ownership as the relay."""
    from .rest import integer

    async with connect_original(principal, store, gateway) as proxy:
        if path == '/api/config':
            return await proxy.client_config()
        if path == '/api/sessions':
            limit, offset = integer(query, 'limit', 20, maximum=100), integer(query, 'offset', 0)
            # A just-created session is live before it is stored; the console merges both feeds too.
            unique = {}
            for scope in ('stored', 'live'):
                for row in (await proxy.dispatch('session.list', {'limit': 200, 'scope': scope}))['sessions']:
                    unique[row['session_id']] = row
            rows = sorted(({**row, 'id': row['session_id'], 'profile': profile} for row in unique.values()),
                          key=lambda row: row.get('started_at') or 0, reverse=True)
            return {'sessions': rows[offset:offset + limit], 'total': len(rows),
                    'limit': limit, 'offset': offset, 'storage': {}}
        sid = path_params['session_id']
        snapshot = await proxy.dispatch('session.resume', {'session_id': sid})
        history = snapshot.get('messages') or []
        limit, offset = integer(query, 'limit', None), integer(query, 'offset', 0)
        order = query.get('order') or ('latest' if limit is None else 'oldest')
        page_limit = 500 if limit is None else min(limit, 500)
        selected = list(reversed(history)) if order == 'latest' else list(history)
        selected = selected[offset:offset + page_limit]
        if order == 'latest':
            selected.reverse()
        return {'session_id': sid, 'profile': profile, 'messages': selected,
                'pagination': {'limit': page_limit, 'offset': offset, 'order': order, 'returned': len(selected)}}
