import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from pydantic import BaseModel

from harness.config import Settings
from harness.store import HarnessStore, Conflict
from harness.tools.registry import ToolRegistry, ToolSpec, ToolResult


class Args(BaseModel):
    value: str


@asynccontextmanager
async def database():
    store = HarnessStore(database='original_tools_' + uuid4().hex)
    try:
        await store.setup()
        yield store
    finally:
        await store.client.drop_database(store.db.name)
        store.client.close()


async def bound(store, principal, sid, admission, *, turn='turn', tool='same-call'):
    from harness.original_context import OriginalRunBindings
    from harness.original_tool_executor import NativeInvocation
    scope = {'principal_id': principal, 'profile': '/profiles/' + principal}
    await store.db.gateway_original_bindings.update_one({'_id': sid}, {'$setOnInsert': {**scope, 'mode': 'original'}}, upsert=True)
    bindings = OriginalRunBindings(store)
    row = await bindings.reserve(scope, sid, admission, {'text': 'fixture'})
    receipt = {'admission_id': admission, 'ref': {'profile_id': scope['profile'], 'session_id': sid},
               'sequence': 1, 'status': 'started', 'outcome': None, 'authority_epoch': 2,
               'execution_generation': 3}
    await bindings.bind(scope, sid, admission, receipt)
    return NativeInvocation(principal, scope['profile'], sid, row['run_id'], admission, 2, 3, turn, tool), receipt


def test_reverse_completions_and_repeated_tool_ids_keep_result_ownership():
    async def run():
        from harness.original_tool_executor import executor_for
        async with database() as store:
            a, ar = await bound(store, 'alice', 'a', 'admit-a')
            b, br = await bound(store, 'bob', 'b', 'admit-b')
            entered, release = asyncio.Event(), asyncio.Event()
            calls = []
            async def handler(args, ctx):
                calls.append((ctx.run['principal_id'], args.value))
                if args.value == 'first':
                    entered.set()
                    await release.wait()
                return ToolResult(rows=[{'value': args.value}], summary=args.value)
            registry = ToolRegistry()
            registry.add(ToolSpec('sample', 'fixture', Args, handler))
            async def native(binding):
                return ar if binding == a else br
            ae = await executor_for(store, Settings(), registry, a, native)
            be = await executor_for(store, Settings(), registry, b, native)
            first = asyncio.create_task(ae.execute({'name': 'sample', 'args': {'value': 'first'}, 'id': a.tool_call_id}))
            await entered.wait()
            second = await be.execute({'name': 'sample', 'args': {'value': 'second'}, 'id': b.tool_call_id})
            release.set()
            first = await first
            assert (first.principal_id, first.session_id, first.run_id) == ('alice', 'a', a.run_id)
            assert (second.principal_id, second.session_id, second.run_id) == ('bob', 'b', b.run_id)
            assert first.result_id != second.result_id
            assert await store.runs.count_documents({}) == 0
            replay = await ae.execute({'name': 'sample', 'args': {'value': 'first'}, 'id': a.tool_call_id})
            assert replay.result_id == first.result_id
            assert calls == [('alice', 'first'), ('bob', 'second')]
            with pytest.raises(PermissionError):
                await store.observation('bob', 'b', first.result_id)
    asyncio.run(run())


@pytest.mark.parametrize('change', [None, {'status': 'queued'}, {'status': 'unknown'}, {'status': 'terminal'},
                                    {'execution_generation': 4}, {'authority_epoch': 3}, {'admission_id': 'other'},
                                    {'sequence': 2}, {'sequence': True}, {'ref': {'session_id': 'other'}}])
def test_missing_or_stale_native_claim_denies_before_handler(change):
    async def run():
        from harness.original_tool_executor import executor_for
        async with database() as store:
            binding, receipt = await bound(store, 'alice', 'a', 'admit')
            invoked = []
            async def handler(args, ctx):
                invoked.append(args.value)
                return ToolResult(rows=[{'value': args.value}])
            registry = ToolRegistry()
            registry.add(ToolSpec('sample', 'fixture', Args, handler))
            async def native(_):
                return None if change is None else {**receipt, **change}
            with pytest.raises(Conflict):
                await executor_for(store, Settings(), registry, binding, native)
            assert invoked == []
            assert await store.results.count_documents({}) == 0
            assert await store.runs.count_documents({}) == 0
    asyncio.run(run())


def test_native_interrupt_during_tool_prevents_result_publication():
    async def run():
        from harness.original_tool_executor import executor_for
        async with database() as store:
            binding, receipt = await bound(store, 'alice', 'a', 'admit')
            async def handler(args, ctx):
                receipt['status'] = 'terminal'
                receipt['outcome'] = 'interrupted'
                return ToolResult(rows=[{'value': args.value}])
            registry = ToolRegistry()
            registry.add(ToolSpec('sample', 'fixture', Args, handler))
            async def native(_):
                return receipt
            executor = await executor_for(store, Settings(), registry, binding, native)
            with pytest.raises(Conflict):
                await executor.execute({'name': 'sample', 'args': {'value': 'done'}, 'id': binding.tool_call_id})
            assert await store.results.count_documents({}) == 0
    asyncio.run(run())


def test_repeated_turns_share_tool_budget_without_invocation_alias_or_lease():
    async def run():
        from dataclasses import replace
        from harness.original_tool_executor import executor_for
        from harness.store import BudgetExceeded
        async with database() as store:
            binding, receipt = await bound(store, 'alice', 'a', 'admit')
            invoked = []
            async def handler(args, ctx):
                invoked.append(args.value)
                return ToolResult(rows=[{'value': args.value}])
            registry = ToolRegistry()
            registry.add(ToolSpec('sample', 'fixture', Args, handler))
            async def native(_):
                return receipt
            settings = Settings(tool_limit=2)
            observations = []
            for turn in ('first', 'second', 'denied'):
                executor = await executor_for(store, settings, registry, replace(binding, turn_id=turn), native)
                call = {'name': 'sample', 'args': {'value': turn}, 'id': binding.tool_call_id}
                if turn == 'denied':
                    with pytest.raises(BudgetExceeded, match='tools_limit'):
                        await executor.execute(call)
                else:
                    observations.append(await executor.execute(call))
            assert observations[0].result_id != observations[1].result_id
            assert invoked == ['first', 'second']
            ledger = await store.db.gateway_original_business_runs.find_one({'_id': binding.run_id})
            assert ledger['usage']['tools'] == 2
            assert 'lease_until' not in ledger
            assert await store.runs.count_documents({}) == 0
    asyncio.run(run())


def test_missing_company_binding_cannot_be_replaced_by_native_receipt():
    async def run():
        from harness.original_tool_executor import executor_for
        from harness.original_context import OriginalContextError
        async with database() as store:
            binding, receipt = await bound(store, 'alice', 'a', 'admit')
            await store.db.gateway_original_bindings.delete_one({'_id': 'a'})
            async def native(_):
                return receipt
            with pytest.raises(OriginalContextError, match='session_not_found'):
                await executor_for(store, Settings(), ToolRegistry(), binding, native)
            assert await store.db.gateway_original_business_runs.count_documents({}) == 0
    asyncio.run(run())


class FixtureModel:
    def __init__(self):
        self.seen = []

    async def ainvoke(self, messages):
        from langchain_core.messages import AIMessage
        self.seen.append(messages[-1].content)
        return AIMessage(content='fixture answer')


def test_business_model_call_reaches_provider_without_token_or_model_limit():
    async def run():
        from harness.original_tool_executor import executor_for
        from langchain_core.messages import HumanMessage
        async with database() as store:
            binding, receipt = await bound(store, 'alice', 'a', 'admit')
            async def native(_):
                return receipt
            executor = await executor_for(store, Settings(token_limit=4096, model_limit=3), ToolRegistry(), binding, native)
            model = FixtureModel()
            texts = ['first', 'second', 'third', 'fourth']
            for text in texts:
                response = await executor.context.model_call(model, [HumanMessage(content=text)])
                assert response.content == 'fixture answer'
            assert model.seen == texts
    asyncio.run(run())


def test_business_model_call_denies_before_provider_when_native_execution_ended():
    async def run():
        from harness.original_tool_executor import executor_for
        from langchain_core.messages import HumanMessage
        async with database() as store:
            binding, receipt = await bound(store, 'alice', 'a', 'admit')
            async def native(_):
                return receipt
            executor = await executor_for(store, Settings(), ToolRegistry(), binding, native)
            receipt['status'] = 'terminal'
            model = FixtureModel()
            with pytest.raises(Conflict, match='native_execution_not_current'):
                await executor.context.model_call(model, [HumanMessage(content='late')])
            assert model.seen == []
    asyncio.run(run())
