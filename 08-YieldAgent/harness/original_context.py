"""Company-owned native admission bindings, never a second execution lease."""

import base64
from datetime import datetime, timezone
import hashlib
import json

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError


class OriginalContextError(RuntimeError):
    pass


def run_identity(scope, sid, submission):
    value = [scope['principal_id'], scope['profile'], sid, submission]
    return 'original-' + hashlib.sha256(json.dumps(value, separators=(',', ':')).encode()).hexdigest()


def checked_receipt(scope, sid, receipt):
    if (not isinstance(receipt, dict)
            or receipt.get('ref') != {'profile_id': scope['profile'], 'session_id': sid}
            or not isinstance(receipt.get('admission_id'), str) or not receipt['admission_id']
            or type(receipt.get('sequence')) is not int or receipt['sequence'] < 1
            or type(receipt.get('authority_epoch')) is not int
            or receipt.get('status') not in ('queued', 'started', 'unknown', 'terminal')
            or (receipt.get('execution_generation') is not None
                and (type(receipt['execution_generation']) is not int or receipt['execution_generation'] < 1))):
        raise OriginalContextError('invalid_native_receipt')
    return {key: receipt.get(key) for key in ('admission_id', 'ref', 'sequence', 'status', 'outcome',
                                             'authority_epoch', 'execution_generation')}


class OriginalRunBindings:
    def __init__(self, store):
        self.rows = store.db.gateway_original_runs
        self.sessions = store.db.gateway_original_bindings
        self.business = store.db.gateway_original_business_runs
        self._indexed = False

    async def owns(self, scope, sid):
        return await self.sessions.find_one({'_id': sid, **scope, 'mode': 'original'}) is not None

    async def reserve(self, scope, sid, submission_id, request):
        if not await self.owns(scope, sid):
            raise OriginalContextError('session_not_found')
        if not self._indexed:
            await self.rows.create_index([('principal_id', 1), ('profile', 1), ('session_id', 1),
                                          ('native.admission_id', 1)], unique=True,
                                         partialFilterExpression={'native.admission_id': {'$exists': True}})
            self._indexed = True
        run_id = run_identity(scope, sid, submission_id)
        row = {'_id': run_id, 'run_id': run_id, **scope, 'session_id': sid,
               'submission_id': submission_id, 'request': request,
               'created_at': datetime.now(timezone.utc).isoformat()}
        try:
            stored = await self.rows.find_one_and_update({'_id': run_id}, {'$setOnInsert': row},
                                                         upsert=True, return_document=ReturnDocument.AFTER)
        except DuplicateKeyError:
            stored = await self.rows.find_one({'_id': run_id})
        self._check(scope, stored)
        if stored['request'] != request:
            raise OriginalContextError('submission_conflict')
        return stored

    def _check(self, scope, row):
        try:
            valid = (row['principal_id'] == scope['principal_id'] and row['profile'] == scope['profile']
                     and row['_id'] == row['run_id'] == run_identity(scope, row['session_id'], row['submission_id'])
                     and isinstance(row['request'], dict) and isinstance(row['request']['text'], str)
                     and isinstance(row['created_at'], str))
            if 'native' in row:
                native = row['native']
                valid = (valid and isinstance(native, dict)
                         and isinstance(native.get('admission_id'), str) and bool(native['admission_id'])
                         and type(native.get('sequence')) is int and native['sequence'] > 0)
        except (KeyError, TypeError):
            valid = False
        if not valid:
            raise OriginalContextError('invalid_run_binding')
        return row

    async def get_binding(self, scope, run_id):
        row = await self.rows.find_one({'_id': run_id, **scope})
        if row is not None:
            self._check(scope, row)
            if not await self.owns(scope, row['session_id']):
                raise OriginalContextError('session_not_found')
        return row

    async def bind(self, scope, sid, submission_id, receipt):
        receipt = checked_receipt(scope, sid, receipt)
        run_id = run_identity(scope, sid, submission_id)
        row = await self.get_binding(scope, run_id)
        if row is None:
            raise OriginalContextError('run_not_found')
        native = {key: receipt[key] for key in ('admission_id', 'sequence')}
        try:
            result = await self.rows.update_one({'_id': run_id, '$or': [{'native': {'$exists': False}}, {'native': native}]},
                                               {'$set': {'native': native}})
        except DuplicateKeyError:
            raise OriginalContextError('admission_conflict') from None
        if not result.matched_count:
            raise OriginalContextError('admission_conflict')
        return await self.observe(scope, sid, receipt)

    async def observe(self, scope, sid, receipt):
        receipt = checked_receipt(scope, sid, receipt)
        row = await self.rows.find_one({**scope, 'session_id': sid, 'native.admission_id': receipt['admission_id']})
        if row is None:
            raise OriginalContextError('run_not_found')
        self._check(scope, row)
        if row['native']['sequence'] != receipt['sequence']:
            raise OriginalContextError('admission_conflict')
        if receipt['status'] == 'terminal':
            # Unclaimed cancelled admissions use the current gateway epoch on
            # reads. Their settlement is immutable, but that observer epoch is not.
            settled = {f'terminal.{key}': value for key, value in receipt.items()
                       if key != 'authority_epoch' or receipt['execution_generation'] is not None}
            result = await self.rows.update_one({'_id': row['_id'], '$or': [
                {'terminal': {'$exists': False}}, settled]}, {'$set': {'terminal': receipt}})
            if not result.matched_count:
                raise OriginalContextError('terminal_receipt_conflict')
            row['terminal'] = receipt
        return row

    async def get(self, scope, run_id, native=None):
        row = await self.get_binding(scope, run_id)
        if row is None:
            raise OriginalContextError('run_not_found')
        if 'native' not in row:
            raise OriginalContextError('submission_outcome_unknown')
        receipt = row.get('terminal')
        if receipt is None or (native is not None and not row.get('terminal_result_checked')):
            if native is None:
                raise OriginalContextError('native_gateway_required')
            receipt = await native.rpc('prompt.receipt', session_id=row['session_id'],
                                       admission_id=row['native']['admission_id'], include_result=True)
            checked = checked_receipt(scope, row['session_id'], receipt)
            if checked['admission_id'] != row['native']['admission_id'] or checked['sequence'] != row['native']['sequence']:
                raise OriginalContextError('admission_conflict')
            observed = await self.observe(scope, row['session_id'], receipt)
            if receipt.get('status') == 'terminal':
                hydrated = {'terminal_result_checked': True, 'result': receipt.get('result'), 'usage': receipt.get('usage')}
                await self.rows.update_one({'_id': run_id}, {'$set': hydrated})
                row.update(hydrated)
            elif 'terminal' in observed:
                receipt = observed['terminal']
        receipt = checked_receipt(scope, row['session_id'], receipt)
        if receipt['admission_id'] != row['native']['admission_id'] or receipt['sequence'] != row['native']['sequence']:
            raise OriginalContextError('admission_conflict')
        status = {'started': 'running', 'terminal': receipt['outcome']}.get(receipt['status'], receipt['status'])
        business = await self.business.find_one({'_id': run_id})
        if business is not None and any(business.get(key) != value for key, value in {
                **scope, 'session_id': row['session_id'], 'admission_id': receipt['admission_id']}.items()):
            raise OriginalContextError('invalid_business_binding')
        return {'run_id': run_id, 'session_id': row['session_id'], 'query': row['request']['text'],
                'status': status, 'answer': (row.get('result') or {}).get('final_response') if isinstance(row.get('result'), dict) else None,
                'stop_reason': receipt['outcome'],
                'goal_revision': None, 'usage': row.get('usage'), 'question': None,
                'observations': (business or {}).get('observations', []),
                'runtime_version': 'hermes-original/v1', 'native': receipt}

    async def list(self, scope, sid, native=None, *, limit=50, cursor=None):
        if not await self.owns(scope, sid):
            raise OriginalContextError('session_not_found')
        query = {**scope, 'session_id': sid}
        if cursor:
            try:
                created, run_id = json.loads(base64.urlsafe_b64decode(cursor).decode())
                datetime.fromisoformat(created)
                if not isinstance(run_id, str):
                    raise ValueError()
            except (ValueError, TypeError, UnicodeError):
                raise OriginalContextError('invalid_cursor') from None
            query['$or'] = [{'created_at': {'$lt': created}}, {'created_at': created, 'run_id': {'$lt': run_id}}]
        rows = await self.rows.find(query).sort([('created_at', -1), ('run_id', -1)]).to_list(length=limit + 1)
        page = rows[:limit]
        runs = [await self.get(scope, row['run_id'], native) for row in page]
        next_cursor = (base64.urlsafe_b64encode(json.dumps([page[-1]['created_at'], page[-1]['run_id']]).encode()).decode()
                       if len(rows) > limit else None)
        return {'session_id': sid, 'runs': runs, 'next_cursor': next_cursor}

    async def reconcile(self, scope, sid, native):
        if not await self.owns(scope, sid):
            raise OriginalContextError('session_not_found')
        async for row in self.rows.find({**scope, 'session_id': sid, 'native': {'$exists': True},
                                         'terminal': {'$exists': False}}):
            await self.get(scope, row['run_id'], native)
