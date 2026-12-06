import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4
import pytest
from harness.store import HarnessStore

@asynccontextmanager
async def database():
    from harness.original_context import OriginalRunBindings
    store = HarnessStore(database='original_context_' + uuid4().hex)
    scope = {'principal_id': 'alice', 'profile': '/profiles/alice'}
    try:
        for sid in ('a', 'b'):
            await store.db.gateway_original_bindings.insert_one({'_id': sid, **scope, 'mode': 'original'})
        yield OriginalRunBindings(store), store, scope
    finally:
        await store.client.drop_database(store.db.name)
        store.client.close()

def receipt(sid='a', admission='admit-a', status='queued', generation=None, outcome=None):
    return {'admission_id': admission, 'ref': {'profile_id': '/profiles/alice', 'session_id': sid},
            'sequence': 1, 'status': status, 'outcome': outcome, 'authority_epoch': 1,
            'execution_generation': generation}

class Native:
    def __init__(self, receipts):
        self.receipts, self.calls = receipts, []
    async def rpc(self, method, **params):
        self.calls.append((method, params))
        assert method == 'prompt.receipt'
        return self.receipts[params['admission_id']]

def test_concurrent_submission_is_immutable_and_has_no_legacy_lease():
    async def run():
        from harness.original_context import OriginalContextError
        async with database() as (bindings, store, scope):
            request = {'text': 'question', 'queued': True}
            rows = await asyncio.gather(*(bindings.reserve(scope, 'a', 'submit', request) for _ in range(8)))
            assert len({row['run_id'] for row in rows}) == 1
            assert await bindings.rows.count_documents({}) == 1
            assert await store.runs.count_documents({}) == 0
            assert not {'lease_until', 'epoch', 'active', 'status'} & rows[0].keys()
            with pytest.raises(OriginalContextError, match='submission_conflict'):
                await bindings.reserve(scope, 'a', 'submit', {'text': 'changed'})
            with pytest.raises(OriginalContextError, match='session_not_found'):
                await bindings.reserve({**scope, 'principal_id': 'bob'}, 'a', 'submit', request)
    asyncio.run(run())

def test_reconnect_reads_native_steer_requeue_without_status_ranking():
    async def run():
        async with database() as (bindings, store, scope):
            row = await bindings.reserve(scope, 'a', 'submit', {'text': 'question'})
            await bindings.bind(scope, 'a', 'submit', receipt())
            native = Native({'admit-a': receipt(status='started', generation=2)})
            assert (await bindings.get(scope, row['run_id'], native))['status'] == 'running'
            native.receipts['admit-a'] = receipt()
            assert (await bindings.get(scope, row['run_id'], native))['status'] == 'queued'
            from harness.original_context import OriginalRunBindings
            reconnected = OriginalRunBindings(store)
            await reconnected.reconcile(scope, 'a', native)
            assert (await reconnected.get(scope, row['run_id'], native))['status'] == 'queued'
            assert all(method == 'prompt.receipt' for method, _ in native.calls)
    asyncio.run(run())

def test_reverse_completions_keep_owner_and_terminal_results():
    async def run():
        from harness.original_context import OriginalContextError
        async with database() as (bindings, store, scope):
            a = await bindings.reserve(scope, 'a', 'submit-a', {'text': 'first'})
            b = await bindings.reserve(scope, 'b', 'submit-b', {'text': 'second'})
            await bindings.bind(scope, 'a', 'submit-a', receipt())
            await bindings.bind(scope, 'b', 'submit-b', receipt('b', 'admit-b'))
            await bindings.observe(scope, 'b', receipt('b', 'admit-b', 'terminal', 1, 'completed'))
            await bindings.observe(scope, 'a', receipt(status='terminal', generation=3, outcome='interrupted'))
            native = None
            assert (await bindings.get(scope, a['run_id'], native))['stop_reason'] == 'interrupted'
            assert (await bindings.get(scope, b['run_id'], native))['status'] == 'completed'
            await bindings.observe(scope, 'a', receipt(status='started', generation=3))
            assert (await bindings.get(scope, a['run_id'], native))['stop_reason'] == 'interrupted'
            with pytest.raises(OriginalContextError, match='run_not_found'):
                await bindings.get({**scope, 'principal_id': 'bob'}, a['run_id'], native)
            assert await store.runs.count_documents({}) == 0
    asyncio.run(run())

def test_missing_corrupt_or_wrong_native_binding_is_denied():
    async def run():
        from harness.original_context import OriginalContextError
        async with database() as (bindings, store, scope):
            with pytest.raises(OriginalContextError, match='run_not_found'):
                await bindings.bind(scope, 'a', 'missing', receipt())
            row = await bindings.reserve(scope, 'a', 'submit', {'text': 'question'})
            with pytest.raises(OriginalContextError, match='invalid_native_receipt'):
                await bindings.bind(scope, 'a', 'submit', receipt('b'))
            await bindings.bind(scope, 'a', 'submit', receipt())
            with pytest.raises(OriginalContextError, match='admission_conflict'):
                await bindings.bind(scope, 'a', 'submit', receipt(admission='other'))
            await bindings.rows.update_one({'_id': row['run_id']}, {'$set': {'session_id': 'b'}})
            with pytest.raises(OriginalContextError, match='invalid_run_binding'):
                await bindings.get(scope, row['run_id'], Native({}))
    asyncio.run(run())

def test_admission_cannot_be_attached_to_another_submission():
    async def run():
        from harness.original_context import OriginalContextError
        async with database() as (bindings, store, scope):
            await bindings.reserve(scope, 'a', 'one', {'text': 'one'})
            await bindings.reserve(scope, 'a', 'two', {'text': 'two'})
            await bindings.bind(scope, 'a', 'one', receipt())
            with pytest.raises(OriginalContextError, match='admission_conflict'):
                await bindings.bind(scope, 'a', 'two', receipt())
    asyncio.run(run())

def test_terminal_receipt_later_hydrates_committed_result():
    async def run():
        async with database() as (bindings, store, scope):
            row = await bindings.reserve(scope, 'a', 'one', {'text': 'one'})
            completed = receipt(status='terminal', generation=1, outcome='completed')
            await bindings.bind(scope, 'a', 'one', completed)
            native = Native({'admit-a': {**completed, 'result': {'final_response': 'answer'}, 'usage': {'tokens': 42}}})
            view = await bindings.get(scope, row['run_id'], native)
            assert view['answer'] == 'answer'
            assert view['usage'] == {'tokens': 42}
            assert native.calls[0][1]['include_result'] is True
            assert (await bindings.get(scope, row['run_id'])) == view
    asyncio.run(run())

def test_wrong_receipt_does_not_settle_sibling_before_refusal():
    async def run():
        from harness.original_context import OriginalContextError
        async with database() as (bindings, store, scope):
            first = await bindings.reserve(scope, 'a', 'first', {'text': 'first'})
            second = await bindings.reserve(scope, 'a', 'second', {'text': 'second'})
            await bindings.bind(scope, 'a', 'first', receipt())
            await bindings.bind(scope, 'a', 'second', receipt(admission='sibling'))
            native = Native({'admit-a': receipt(admission='sibling', status='terminal', generation=2, outcome='completed')})
            with pytest.raises(OriginalContextError, match='admission_conflict'):
                await bindings.get(scope, first['run_id'], native)
            assert 'terminal' not in await bindings.get_binding(scope, second['run_id'])
    asyncio.run(run())

def test_queued_cancel_terminal_can_be_observed_after_authority_restart():
    async def run():
        from harness.original_context import OriginalContextError
        async with database() as (bindings, store, scope):
            row = await bindings.reserve(scope, 'a', 'one', {'text': 'one'})
            terminal = receipt(status='terminal', outcome='cancelled')
            await bindings.bind(scope, 'a', 'one', terminal)
            await bindings.observe(scope, 'a', {**terminal, 'authority_epoch': 2})
            assert (await bindings.get(scope, row['run_id']))['status'] == 'cancelled'
            with pytest.raises(OriginalContextError, match='terminal_receipt_conflict'):
                await bindings.observe(scope, 'a', {**terminal, 'authority_epoch': 3, 'outcome': 'completed'})
            with pytest.raises(OriginalContextError, match='terminal_receipt_conflict'):
                await bindings.observe(scope, 'a', {**terminal, 'authority_epoch': 3, 'execution_generation': 1})
    asyncio.run(run())

@pytest.mark.parametrize('corrupt', [None, {}, {'admission_id': 'admit-a'}, {'admission_id': 7, 'sequence': 1}])
def test_corrupt_native_mapping_is_an_explicit_refusal(corrupt):
    async def run():
        from harness.original_context import OriginalContextError
        async with database() as (bindings, store, scope):
            row = await bindings.reserve(scope, 'a', 'one', {'text': 'one'})
            await bindings.rows.update_one({'_id': row['run_id']}, {'$set': {'native': corrupt}})
            with pytest.raises(OriginalContextError, match='invalid_run_binding'):
                await bindings.get(scope, row['run_id'], Native({}))
    asyncio.run(run())

def test_delayed_nonterminal_receipt_does_not_regress_observed_completion():
    async def run():
        async with database() as (bindings, store, scope):
            row = await bindings.reserve(scope, 'a', 'one', {'text': 'one'})
            await bindings.bind(scope, 'a', 'one', receipt())
            class Delayed:
                async def rpc(self, method, **params):
                    await bindings.observe(scope, 'a', receipt(status='terminal', generation=1, outcome='completed'))
                    return receipt(status='started', generation=1)
            view = await bindings.get(scope, row['run_id'], Delayed())
            assert view['status'] == 'completed'
    asyncio.run(run())

def test_read_projection_includes_only_owned_business_observations():
    async def run():
        from harness.original_context import OriginalContextError
        async with database() as (bindings, store, scope):
            row = await bindings.reserve(scope, 'a', 'one', {'text': 'one'})
            await bindings.bind(scope, 'a', 'one', receipt(status='terminal', generation=1, outcome='completed'))
            observation = {'result_id': 'report', 'artifact_refs': [{'artifact_id': 'table'}]}
            await store.db.gateway_original_business_runs.insert_one({
                '_id': row['run_id'], **scope, 'session_id': 'a', 'admission_id': 'admit-a',
                'epoch': 1, 'native_authority_epoch': 1, 'observations': [observation]})
            assert (await bindings.get(scope, row['run_id']))['observations'] == [observation]
            await store.db.gateway_original_business_runs.update_one({'_id': row['run_id']}, {'$set': {'principal_id': 'bob'}})
            with pytest.raises(OriginalContextError, match='invalid_business_binding'):
                await bindings.get(scope, row['run_id'])
    asyncio.run(run())
