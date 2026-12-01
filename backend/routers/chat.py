import asyncio
import json
import logging
import secrets
import time
from importlib import import_module
import anyio
from fastapi import APIRouter, Depends, HTTPException
from sse_starlette.sse import EventSourceResponse
from starlette.concurrency import run_in_threadpool
from api.models import ChatRequest, ChatResponse
from agent.language import reply_language
from core.workspace import current_owner, workspace
from core.chat_context import owner_context, conversation_context, tool_events
from services.chat_order import (
    ASK_SKU, CONFIRM_COMMAND, REVIEW_COMMAND, START_COMMAND, confirm_chat_order, is_command,
    order_chat_reply, preview_chat_order,
)

router = APIRouter()
logger = logging.getLogger(__name__)


def start_chat(owner, request):
    workspace.get(owner, request.session_id, 'conversation')
    lease = secrets.token_hex(16)
    with workspace.connect(lock=f'chat-lease:{request.session_id}') as db:
        db.execute('DELETE FROM chat_leases WHERE expires<?', (time.time(),))
        if db.execute('SELECT 1 FROM chat_leases WHERE id=?', (request.session_id,)).fetchone():
            raise HTTPException(409, 'Phiên chat đang trả lời ở tab khác. Đợi hoàn tất rồi thử lại.')
        db.execute('INSERT INTO chat_leases VALUES(?,?,?)', (request.session_id, lease, time.time() + 600))
    return lease


def record_chat_message(owner, request):
    conversation = workspace.get(owner, request.session_id, 'conversation')
    body = {k: v for k, v in conversation.items() if k not in {'id', 'version', 'updated_at'}}
    if not body['messages'] or not body.get('title'):
        body['title'] = request.message[:65]
    body['messages'].append({'id': secrets.token_hex(8), 'role': 'user', 'content': request.message})
    return workspace.update(owner, request.session_id, 'conversation', conversation['version'], body)


def record_chat_reply(owner, session_id, reply, events, *, review_changed, chat_review):
    conversation = workspace.get(owner, session_id, 'conversation')
    body = {k: v for k, v in conversation.items() if k not in {'id', 'version', 'updated_at'}}
    if review_changed:
        body['chat_order_review'] = chat_review
    if not reply['interrupted']:
        for event in events:
            result = event['result']
            if event['tool'] == 'search_products':
                body['criteria'] = event.get('criteria', {})
                products = result.get('results') or []
            elif event['tool'] == 'get_sku_info' and result.get('ok') and result.get('sku') and result.get('product'):
                products = [{**result['product'], 'image_url': result.get('product_image_url'),
                             'variants': [result['sku']]}]
            else:
                continue
            if products:
                reply['products'] = products
                body['products'] = products
    body['messages'].append(reply)
    saved = workspace.update(owner, session_id, 'conversation', conversation['version'], body)
    try:
        workspace.event(owner, 'chat_error' if reply['interrupted'] else 'chat_completed', session_id)
    except Exception:
        logger.warning("Could not record chat metrics for a saved reply.")
    return saved


def release_chat(session_id, lease):
    with workspace.connect() as db:
        db.execute('DELETE FROM chat_leases WHERE id=? AND token=?', (session_id, lease))


async def stream(owner, request, lease):
    tokens = [owner_context.set(owner), conversation_context.set(request.session_id), tool_events.set([])]
    content, failed = '', False
    review_changed, chat_review = False, None
    recorded = False
    saved = None
    draft_changed = False
    confirm_requested = is_command(request.message, CONFIRM_COMMAND)
    try:
        conversation = await run_in_threadpool(record_chat_message, owner, request)
        recorded = True
        async with asyncio.timeout(180):
            if confirm_requested:
                content = await confirm_chat_order(owner, conversation)
                yield {'data': json.dumps({'text': content})}
            elif is_command(request.message, REVIEW_COMMAND):
                chat_review, content = await preview_chat_order(owner, conversation)
                review_changed = True
                yield {'data': json.dumps({'text': content})}
            elif not conversation.get('draft_id') and is_command(request.message.strip('.!?'), START_COMMAND):
                content = ASK_SKU
                yield {'data': json.dumps({'text': content})}
            else:
                agent = await run_in_threadpool(import_module, 'agent.gemini_agent')
                order_reply = None
                async for event in agent.process_chat(request.session_id, request.message, conversation):
                    if event.get('data') == '[DONE]':
                        continue
                    data = json.loads(event['data'])
                    if data.get('text'):
                        if order_reply is None:
                            order_reply = order_chat_reply(tool_events.get(), conversation, request.message) or ''
                            if order_reply:
                                content += order_reply
                                yield {'data': json.dumps({'text': order_reply})}
                        if order_reply:
                            continue
                    content += data.get('text', '')
                    if data.get('error'):
                        content += '\n\nLỗi: ' + data['error']
                        failed = True
                    yield event
                draft_changed = any(event['tool'] == 'update_draft' and event['result'].get('updated')
                                    for event in tool_events.get())
                if draft_changed:
                    conversation = await run_in_threadpool(workspace.get, owner, request.session_id, 'conversation')
                    chat_review, preview = await preview_chat_order(owner, conversation)
                    review_changed = True
                    if chat_review or order_reply:
                        preview = '\n\n' + preview if content else preview
                        content += preview
                        yield {'data': json.dumps({'text': preview})}
        if not request.compact_stream:
            for event in tool_events.get():
                yield {'data': json.dumps(event, ensure_ascii=False, default=str)}
    except (asyncio.CancelledError, GeneratorExit):
        failed = True
        raise
    except Exception as exc:
        failed = True
        logger.warning("Chat stream failed: %s", type(exc).__name__)
        vi = reply_language(request.message) == 'vi'
        if isinstance(exc, TimeoutError):
            notice = ('Lượt này mất quá nhiều thời gian. Bạn có thể gửi lại riêng phần muốn hỏi trước.'
                      if vi else 'This turn took too long. Try sending the part you want help with first.')
        else:
            notice = ('Kết nối bị gián đoạn. Mở lại hội thoại để tiếp tục với nội dung đã lưu.'
                      if vi else 'The connection was interrupted. Open the conversation to continue from saved messages.')
        content += ('\n\n' if content else '') + notice
        yield {'data': json.dumps({'error': notice})}
    finally:
        try:
            # SSE disconnect cancels the stream. Finish persisting the turn and
            # clearing its lease before allowing another message in this chat.
            with anyio.CancelScope(shield=True):
                try:
                    if recorded:
                        reply = {'id': secrets.token_hex(8), 'role': 'agent',
                                 'content': content or 'Đã dừng trả lời. Đơn hàng không bị hủy.',
                                 'interrupted': failed}
                        saved = await run_in_threadpool(record_chat_reply, owner, request.session_id, reply,
                                                        tool_events.get(), review_changed=review_changed,
                                                        chat_review=chat_review)
                finally:
                    await run_in_threadpool(release_chat, request.session_id, lease)
        finally:
            owner_context.reset(tokens[0])
            conversation_context.reset(tokens[1])
            tool_events.reset(tokens[2])
    if request.compact_stream and saved is not None:
        messages = saved['messages']
        yield {'data': json.dumps({
            'type': 'turn_saved', 'id': saved['id'], 'title': saved['title'], 'draft_id': saved.get('draft_id'),
            'previous_id': messages[-3]['id'] if len(messages) > 2 and 'id' in messages[-3] else None,
            'message_count': len(messages), 'messages': messages[-2:],
            'draft_changed': draft_changed, 'check_orders': confirm_requested,
        }, ensure_ascii=False, default=str)}
    yield {'data': '[DONE]'}


@router.post('/chat', response_model=ChatResponse)
async def chat_sync(request: ChatRequest, owner=Depends(current_owner)):
    lease = await run_in_threadpool(start_chat, owner, request)
    chunks = []
    async for event in stream(owner, request, lease):
        if event['data'] != '[DONE]':
            data = json.loads(event['data'])
            if part := data.get('text') or data.get('error'):
                chunks.append(part)
    return ChatResponse(response=''.join(chunks), session_id=request.session_id)


@router.post('/chat/stream')
async def chat_stream(request: ChatRequest, owner=Depends(current_owner)):
    lease = await run_in_threadpool(start_chat, owner, request)
    return EventSourceResponse(stream(owner, request, lease))
