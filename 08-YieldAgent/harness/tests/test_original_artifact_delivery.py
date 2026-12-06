"""Generated /outputs files from native (original-mode) sessions download through the ticket route."""
import asyncio
import uuid

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from harness.gateway.routes import build_gateway_router
from harness.gateway.services import GatewayServices
from harness.store import HarnessStore
from harness.tests.test_gateway_generated_files import DOWNLOAD, TICKET, TestLogin


def test_native_session_generated_file_downloads_with_ticket_and_denies_other_employee(monkeypatch, tmp_path):
    import harness.native_hermes as native_hermes
    shared = tmp_path / 'profiles' / 'original-shared'
    monkeypatch.setattr(native_hermes, 'original_profile_path', lambda: shared)

    async def scenario():
        store = HarnessStore(database='harness_original_delivery_' + uuid.uuid4().hex)
        try:
            await store.setup()
            shared.mkdir(parents=True)
            sid = 'local-native-session'
            await store.db.gateway_original_bindings.insert_one({
                '_id': sid, 'principal_id': 'owner', 'profile': str(shared.resolve()), 'mode': 'original'})
            body = b'<html><body>kernel 45</body></html>'
            result_id, run_id = uuid.uuid4().hex, 'original-' + uuid.uuid4().hex
            path = f'/outputs/{run_id}/{result_id}/kernel_probe.html'
            key = await store.blobs.upload_from_stream('kernel_probe.html', body)
            await store.results.insert_one({'principal_id': 'owner', 'session_id': sid, 'result_id': result_id,
                'observation': {'run_id': run_id, 'invocation_id': 'call', 'result_id': result_id,
                                'principal_id': 'owner', 'session_id': sid, 'tool_name': 'execute_code',
                                'artifact_refs': [{'artifact_id': str(key), 'title': 'kernel_probe.html',
                                                   'mime': 'text/html', 'output_path': path}]}})
            app = FastAPI()
            app.include_router(build_gateway_router(TestLogin(), services=GatewayServices(store, None)),
                               prefix='/gateway-m1')
            async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
                owner = {'x-test-user': 'owner'}
                query = {'path': path, 'session_id': sid}
                mint = await client.post(TICKET, headers=owner, json={'route': 'download', **query})
                assert mint.status_code == 200
                downloaded = await client.get(DOWNLOAD, headers=owner, params=query | mint.json())
                assert downloaded.status_code == 200 and downloaded.content == body
                assert downloaded.headers['content-type'].startswith('text/html')
                other = await client.post(TICKET, headers={'x-test-user': 'other'}, json={'route': 'download', **query})
                assert other.status_code == 404
                await store.db.gateway_original_bindings.delete_one({'_id': sid})
                gone = await client.post(TICKET, headers=owner, json={'route': 'download', **query})
                assert gone.status_code == 404
        finally:
            try:
                await store.client.drop_database(store.db.name)
            finally:
                store.client.close()

    asyncio.run(scenario())
