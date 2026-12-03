import asyncio
from types import SimpleNamespace

import pytest
from google.genai import errors, types

from agent.gemini_agent import normalize_error_message
from agent.vertex_agent import GeminiChatSession
from core.config import settings


@pytest.fixture
def gemini(monkeypatch):
    monkeypatch.setattr(settings, 'GEMINI_API_KEY', 'fixture-key')
    monkeypatch.setattr(settings, 'GEMINI_MODEL', 'primary')
    monkeypatch.setattr(settings, 'GEMINI_FALLBACK_MODEL', 'fallback')

    def make(outcomes):
        calls = []

        async def generate_content(*, model, contents, config):
            calls.append((model, [turn.role for turn in contents]))
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        def build_client(**kwargs):
            assert kwargs['http_options'].retry_options.attempts == 1
            return SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))

        monkeypatch.setattr('agent.vertex_agent.genai.Client', build_client)
        return GeminiChatSession(), calls

    return make


def completion(text):
    return types.GenerateContentResponse(candidates=[types.Candidate(
        content=types.Content(role='model', parts=[types.Part(text=text)]),
    )])


@pytest.mark.parametrize('first_error', [
    errors.ClientError(404, {'status': 'NOT_FOUND'}),
    errors.ServerError(503, {'status': 'UNAVAILABLE'}),
    TimeoutError(),
])
def test_gemini_switches_on_initial_unavailable_request(gemini, first_error):
    session, calls = gemini(iter([first_error, completion('Mình có thể tư vấn mẫu áo.')]))
    result = asyncio.run(session.send_user_message('Tư vấn áo.'))
    assert result['text'] == 'Mình có thể tư vấn mẫu áo.'
    assert calls == [('primary', ['user']), ('fallback', ['user'])]


def test_gemini_keeps_model_after_it_returns_a_turn(gemini):
    session, calls = gemini(iter([completion('Mẫu áo.'), errors.ServerError(503, {})]))

    async def exercise():
        await session.send_user_message('Tư vấn áo.')
        with pytest.raises(errors.ServerError):
            await session.force_final_answer()

    asyncio.run(exercise())
    assert calls == [('primary', ['user']), ('primary', ['user', 'model', 'user'])]


@pytest.mark.parametrize(('code', 'response', 'message'), [
    (400, {'details': [{'reason': 'API_KEY_INVALID'}]}, 'Khóa Gemini không hợp lệ'),
    (429, {'status': 'RESOURCE_EXHAUSTED'}, 'Gemini đang giới hạn lượt gọi'),
])
def test_gemini_does_not_switch_for_key_or_quota_errors(gemini, code, response, message):
    session, calls = gemini(iter([errors.ClientError(code, {'error': response})]))
    with pytest.raises(errors.ClientError) as raised:
        asyncio.run(session.send_user_message('Tư vấn áo.'))
    assert message in normalize_error_message(raised.value, 'gemini')
    assert calls == [('primary', ['user'])]


def test_empty_gemini_completion_keeps_history_usable(gemini):
    session, calls = gemini(iter([types.GenerateContentResponse(), completion('Đây là câu trả lời.')]))

    async def exercise():
        first = await session.send_user_message('Tư vấn áo.')
        assert first['text'] == '' and first['tool_calls'] == []
        assert (await session.force_final_answer())['text'] == 'Đây là câu trả lời.'

    asyncio.run(exercise())
    assert calls == [('primary', ['user']), ('primary', ['user', 'user'])]
