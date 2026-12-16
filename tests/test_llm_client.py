"""shared.llm client behavior: the temperature-rejection retry."""

from __future__ import annotations

from types import SimpleNamespace

# openai 3.x builds on a vendored httpx fork; error construction must match.
import httpx2
import pytest
from openai import BadRequestError

from shared import llm

# The exact 400 gpt-5-mini returned in production.
_TEMPERATURE_400 = {
    'error': {
        'message': "Unsupported value: 'temperature' does not support 0.2 with this model. "
                   'Only the default (1) value is supported.',
        'type': 'invalid_request_error',
        'param': 'temperature',
        'code': 'unsupported_value',
    }
}


def _bad_request(body: dict) -> BadRequestError:
    response = httpx2.Response(
        400, request=httpx2.Request('POST', 'https://api.test/chat/completions')
    )
    return BadRequestError(body['error']['message'], response=response, body=body)


class _FakeCompletions:
    """Rejects any call carrying temperature; succeeds otherwise."""

    def __init__(self):
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if 'temperature' in kwargs:
            raise _bad_request(_TEMPERATURE_400)
        return SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content='ok', tool_calls=None, parsed=None)
        )])

    parse = create  # same behavior for the structured-output surface


@pytest.fixture()
def fixed_temperature_client(monkeypatch):
    completions = _FakeCompletions()
    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    monkeypatch.setattr(llm, 'get_client', lambda: fake_client)
    monkeypatch.setenv('CHAT_DEPLOYMENT', 'gpt-5-mini-test')
    llm._fixed_temperature_models.discard('gpt-5-mini-test')
    yield completions
    llm._fixed_temperature_models.discard('gpt-5-mini-test')


def test_temperature_rejection_retries_without_it(fixed_temperature_client):
    # Models that only accept their default temperature (gpt-5 family) 400
    # when one is sent; the client retries without it and succeeds.
    resp = llm.chat_raw([{'role': 'user', 'content': 'hi'}], temperature=0.2)
    assert resp.choices[0].message.content == 'ok'
    assert len(fixed_temperature_client.calls) == 2
    assert 'temperature' in fixed_temperature_client.calls[0]
    assert 'temperature' not in fixed_temperature_client.calls[1]


def test_rejecting_model_is_remembered(fixed_temperature_client):
    llm.chat_raw([{'role': 'user', 'content': 'hi'}], temperature=0.2)
    fixed_temperature_client.calls.clear()
    llm.chat_text([{'role': 'user', 'content': 'again'}], temperature=0.2)
    # Second turn: one call, temperature never sent.
    assert len(fixed_temperature_client.calls) == 1
    assert 'temperature' not in fixed_temperature_client.calls[0]


def test_unrelated_400s_still_raise(monkeypatch):
    completions = SimpleNamespace(calls=[])

    def create(**kwargs):
        completions.calls.append(kwargs)
        raise _bad_request({'error': {'message': 'context length exceeded',
                                      'type': 'invalid_request_error',
                                      'param': 'messages', 'code': 'context_length'}})

    fake_client = SimpleNamespace(chat=SimpleNamespace(
        completions=SimpleNamespace(create=create, parse=create)
    ))
    monkeypatch.setattr(llm, 'get_client', lambda: fake_client)
    with pytest.raises(llm.LLMError, match='context length'):
        llm.chat_raw([{'role': 'user', 'content': 'hi'}])
    assert len(completions.calls) == 1  # no blind retry on other errors
