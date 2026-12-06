"""Run existing business tools against an exact native execution claim."""

from dataclasses import dataclass
import hashlib

from pymongo.errors import DuplicateKeyError

from .executor import ExecutionContext, ToolExecutor
from .original_context import OriginalContextError, OriginalRunBindings, checked_receipt
from .store import BudgetExceeded, Conflict, HarnessStore


@dataclass(frozen=True)
class NativeInvocation:
    principal_id: str
    profile: str
    session_id: str
    run_id: str
    admission_id: str
    authority_epoch: int
    execution_generation: int
    turn_id: str
    tool_call_id: str

    def __post_init__(self):
        if (any(not isinstance(value, str) or not value for value in (
                self.principal_id, self.profile, self.session_id, self.run_id,
                self.admission_id, self.turn_id, self.tool_call_id))
                or any(type(value) is not int or value < 1 for value in (
                    self.authority_epoch, self.execution_generation))):
            raise Conflict('invalid_native_invocation')

    @property
    def scope(self):
        return {'principal_id': self.principal_id, 'profile': self.profile}


class NativeToolStore(HarnessStore):
    def __init__(self, store, binding, read_receipt):
        self.client, self.db, self.blobs = store.client, store.db, store.blobs
        self.results, self.calls = store.results, store.calls
        self.runs = store.db.gateway_original_business_runs
        self.binding, self.read_receipt = binding, read_receipt
        self.bindings = OriginalRunBindings(store)

    async def guard(self):
        binding = self.binding
        row = await self.bindings.get_binding(binding.scope, binding.run_id)
        if (row is None or row['session_id'] != binding.session_id
                or row.get('native', {}).get('admission_id') != binding.admission_id):
            raise Conflict('native_invocation_owner_unavailable')
        try:
            receipt = checked_receipt(binding.scope, binding.session_id, await self.read_receipt(binding))
        except OriginalContextError:
            raise Conflict('native_execution_not_current') from None
        if (receipt.get('status') != 'started'
                or receipt.get('sequence') != row['native']['sequence']
                or receipt.get('ref') != {'profile_id': binding.profile, 'session_id': binding.session_id}
                or receipt.get('admission_id') != binding.admission_id
                or receipt.get('authority_epoch') != binding.authority_epoch
                or receipt.get('execution_generation') != binding.execution_generation):
            raise Conflict('native_execution_not_current')

    async def initialize(self):
        await self.guard()
        b = self.binding
        row = {'_id': b.run_id, 'run_id': b.run_id, 'principal_id': b.principal_id, 'profile': b.profile,
               'session_id': b.session_id, 'epoch': b.execution_generation,
               'native_authority_epoch': b.authority_epoch, 'admission_id': b.admission_id,
               'execution_kind': 'original', 'status': 'running', 'active': True,
               'usage': {}, 'events': [], 'observations': []}
        try:
            await self.runs.update_one({'_id': b.run_id}, {'$setOnInsert': row}, upsert=True)
        except DuplicateKeyError:
            pass
        return await self.fence(b.run_id, b.execution_generation)

    async def fence(self, run_id, epoch):
        b = self.binding
        if (run_id, epoch) != (b.run_id, b.execution_generation):
            raise Conflict('native_execution_not_current')
        await self.guard()
        row = await self.runs.find_one({'_id': run_id, 'epoch': epoch,
                                       'principal_id': b.principal_id, 'profile': b.profile, 'session_id': b.session_id,
                                       'admission_id': b.admission_id, 'native_authority_epoch': b.authority_epoch})
        if row is None:
            raise Conflict('native_accounting_binding_conflict')
        return row

    async def reserve_tool_call(self, run_id, epoch, *, invocation_id, tool_limit, child_kind=None):
        await self.fence(run_id, epoch)
        marker = 'tool_charges.' + hashlib.sha256(invocation_id.encode()).hexdigest()
        limits = {'tools': tool_limit, **({child_kind: 6} if child_kind else {})}
        result = await self.runs.update_one({'_id': run_id, 'epoch': epoch, marker: {'$exists': False},
            '$expr': {'$and': [{'$lt': [{'$ifNull': ['$usage.' + kind, 0]}, limit]} for kind, limit in limits.items()]}},
            {'$set': {marker: True}, '$inc': {'usage.' + kind: 1 for kind in limits}})
        if not result.modified_count:
            row = await self.fence(run_id, epoch)
            if row.get('tool_charges', {}).get(marker.split('.')[1]):
                return
            raise BudgetExceeded('tools_limit')

    async def reserve_model_call(self, run_id, epoch, **_):
        await self.fence(run_id, epoch)

    async def event(self, run_id, kind, payload, *, event_key=None, epoch=None):
        await self.fence(run_id, epoch)
        return await super().event(run_id, kind, payload, event_key=event_key, epoch=epoch)

    async def put_result(self, principal_id, session_id, observation, rows, artifacts, **kwargs):
        b = self.binding
        if (principal_id, session_id, observation['run_id']) != (b.principal_id, b.session_id, b.run_id):
            raise Conflict('native_result_owner_mismatch')
        await self.fence(b.run_id, b.execution_generation)
        return await super().put_result(principal_id, session_id, observation, rows, artifacts, **kwargs)


class NativeToolExecutor(ToolExecutor):
    async def execute(self, call):
        binding = self.context.store.binding
        if call.get('id') != binding.tool_call_id:
            raise Conflict('native_tool_identity_mismatch')
        spec = self.registry.tools.get(call['name'])
        if spec is None or spec.effect not in ('read', 'artifact'):
            raise Conflict('native_tool_not_allowed')
        return await super().execute(call)


async def executor_for(store, settings, registry, binding, read_receipt):
    native_store = NativeToolStore(store, binding, read_receipt)
    run = await native_store.initialize()
    namespace = hashlib.sha256(binding.turn_id.encode()).hexdigest() + ':'
    context = ExecutionContext(native_store, settings, run, namespace=namespace)
    return NativeToolExecutor(registry, context)
