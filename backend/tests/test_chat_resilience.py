import asyncio
import json
import sys
from threading import Event

import anyio
import httpx
from fastapi import FastAPI

from agent import gemini_agent
from api.models import ChatRequest
from core.workspace import Workspace
from routers import chat


def test_slow_chat_storage_leaves_health_responsive(tmp_path, monkeypatch):
    workspace = Workspace(tmp_path / 'workspace.db')
    monkeypatch.setattr(chat, 'workspace', workspace)
    # The deterministic order opener works without importing the model agent.
    monkeypatch.setitem(sys.modules, 'agent.gemini_agent', None)
    owner = 'seller-id'
    conversation = workspace.create(owner, 'conversation', {'messages': []})
    waiting, resume, storage_timed_out = Event(), Event(), Event()
    get = workspace.get

    def slow_first_get(*args):
        if not waiting.is_set():
            waiting.set()
            if not resume.wait(5):
                storage_timed_out.set()
        return get(*args)

    monkeypatch.setattr(workspace, 'get', slow_first_get)
    app = FastAPI()
    app.include_router(chat.router, prefix='/api')
    app.dependency_overrides[chat.current_owner] = lambda: owner

    @app.get('/health')
    async def health():
        return {'status': 'ok'}

    async def verify():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            request = asyncio.create_task(client.post('/api/chat', json={
                'session_id': conversation['id'], 'message': 'Tôi muốn đặt hàng',
            }))
            try:
                assert await asyncio.to_thread(waiting.wait, 5)
                response = await client.get('/health')
                assert response.json() == {'status': 'ok'}
                assert not storage_timed_out.is_set()
            finally:
                resume.set()
                response = await request
            assert response.status_code == 200
            assert 'SKU' in response.json()['response']

    asyncio.run(verify())


def test_disconnected_stream_saves_partial_reply_and_releases_lease(tmp_path, monkeypatch):
    workspace = Workspace(tmp_path / 'workspace.db')
    monkeypatch.setattr(chat, 'workspace', workspace)
    owner = 'seller-id'
    conversation = workspace.create(owner, 'conversation', {'messages': []})
    request = ChatRequest(session_id=conversation['id'], message='Tư vấn áo thun')

    async def verify():
        streamed = anyio.Event()

        async def process_chat(*_):
            yield {'data': json.dumps({'text': 'Mình gợi ý áo thun trắng.'})}
            streamed.set()
            await anyio.sleep_forever()

        monkeypatch.setattr(gemini_agent, 'process_chat', process_chat)
        lease = chat.start_chat(owner, request)

        async def consume():
            async for _ in chat.stream(owner, request, lease):
                pass

        async with anyio.create_task_group() as group:
            group.start_soon(consume)
            with anyio.fail_after(5):
                await streamed.wait()
            group.cancel_scope.cancel()

        saved = workspace.get(owner, conversation['id'], 'conversation')
        assert [message['content'] for message in saved['messages']] == [
            request.message, 'Mình gợi ý áo thun trắng.',
        ]
        assert saved['messages'][-1]['interrupted'] is True
        retry_lease = chat.start_chat(owner, request)
        assert retry_lease != lease
        chat.release_chat(request.session_id, retry_lease)

    anyio.run(verify)


def test_six_turns_keep_context_and_continue_after_provider_limit(tmp_path, monkeypatch):
    from agent import tool_handlers
    from cache.duckdb_store import DuckDBStore
    from core.config import settings
    from sse_starlette.sse import AppStatus

    # This test owns an event loop separate from TestClient's loop.
    monkeypatch.setattr(AppStatus, 'should_exit_event', None)

    workspace = Workspace(tmp_path / 'turns.db')
    monkeypatch.setattr(chat, 'workspace', workspace)
    monkeypatch.setattr(settings, 'DUCKDB_PATH', ':memory:')
    catalog = DuckDBStore()
    monkeypatch.setattr(tool_handlers, 'db_store', catalog)
    monkeypatch.setattr(settings, 'PRIMARY_MODEL_PROVIDER', 'openrouter')
    calls = []

    class LimitedModel:
        async def send_user_message(self, message):
            calls.append(message)
            raise httpx.HTTPStatusError('quota', request=httpx.Request('POST', 'https://test.invalid'),
                                        response=httpx.Response(429))

    monkeypatch.setattr(gemini_agent, 'OpenRouterChatSession', LimitedModel)
    app = FastAPI()
    app.include_router(chat.router, prefix='/api')
    app.dependency_overrides[chat.current_owner] = lambda: 'seller'
    cid = workspace.create('seller', 'conversation', {'messages': []})['id']

    async def exercise():
        turns = [
            ('Tìm áo thun màu đen', 'TEE-BLACK', True),
            ('Còn màu đỏ thì sao?', 'TEE-RED', True),
            ('Tư vấn cách tiếp thị cho người bán mới', 'giới hạn', False),
            ('What is gross margin?', '40%', False),
            ('Tìm cốc trắng', 'MUG-WHITE', True),
            ('Tôi muốn đặt hàng.', 'SKU', False),
        ]
        previous = None
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            for i, (message, expected, has_card) in enumerate(turns):
                response = await client.post('/api/chat/stream', json={'message': message, 'session_id': cid,
                                                                      'compact_stream': True})
                response.raise_for_status()
                data = [line.removeprefix('data: ') for line in response.text.splitlines() if line.startswith('data: ')]
                assert data[-1] == '[DONE]'
                events = [json.loads(line) for line in data[:-1]]
                turn = events[-1]
                assert turn['type'] == 'turn_saved' and not any(e.get('type') == 'tool_result' for e in events)
                assert turn['id'] == cid and turn['message_count'] == 2 * (i + 1) and turn['previous_id'] == previous
                user, reply = turn['messages']
                assert user['content'] == message and expected in reply['content']
                assert bool(reply.get('products')) == has_card
                assert reply['interrupted'] == (i == 2)
                previous = reply['id']
        assert len(calls) == 1
        assert workspace.get('seller', cid, 'conversation')['messages'][-1]['id'] == previous

    try:
        catalog.replace_snapshot([{'id': 'TEE', 'name': 'Unisex T-shirt', 'category': 't-shirt'},
                                  {'id': 'MUG', 'name': 'Ceramic Mug', 'category': 'mug'}],
                                 [{'sku_code': code, 'product_id': product, 'color': color, 'price': '7.50'}
                                  for code, product, color in [('TEE-BLACK', 'TEE', 'Black'),
                                      ('TEE-RED', 'TEE', 'Red'), ('MUG-WHITE', 'MUG', 'White')]], [])
        anyio.run(exercise)
    finally:
        catalog.close()


def test_model_variant_sample_preserves_full_card():
    variants = [{'sku_code': f'ITEM-{i}', 'color': 'Black', 'price': '5.00'} for i in range(50)]
    full = {'results': [{'id': 'TEE', 'variants': variants, 'variant_count': 80, 'recommended_sku': 'ITEM-0'}]}
    sample = gemini_agent.model_tool_result('search_products', full)['results'][0]
    assert len(sample['variants']) == 5 and sample['variants'][0]['sku_code'] == sample['recommended_sku']
    assert sample['variant_count'] == 80 and len(full['results'][0]['variants']) == 50


def test_color_changes_keep_category_until_the_topic_changes():
    from agent.recommendation import catalog_request

    previous = ['Tìm cốc màu trắng giá rẻ', 'Còn màu đỏ thì sao?']
    assert catalog_request('Còn màu đen?', previous) == {
        'category': 'mug', 'color': 'Black', 'prefer_budget': True, 'single_recommendation': True}
    assert catalog_request('Còn màu đen?', [*previous, 'Cách tính phí giao?']) is None
