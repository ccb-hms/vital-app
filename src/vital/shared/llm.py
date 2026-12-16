"""Lazy OpenAI/Azure client wrapper whose failures surface instead of vanishing.

The client is constructed on first use, so the app starts without a key
present, and every failure raises LLMError with an actionable message rather
than returning '' (which would show up as a blank chat bubble logged as a
success).
"""

from __future__ import annotations

import logging
import os
import threading

from openai import BadRequestError, OpenAIError

log = logging.getLogger(__name__)

_EMBED_BATCH = 64

_lock = threading.Lock()
_client = None

# Models that rejected a custom temperature (gpt-5/o-series accept only their
# default); learned at runtime so new model names never need code changes.
_fixed_temperature_models: set[str] = set()


class LLMError(RuntimeError):
    """An LLM or embedding call failed after the SDK's own retries."""


def chat_model_name() -> str:
    return os.environ.get('CHAT_DEPLOYMENT', 'gpt-4.1-nano')


def embed_model_name() -> str:
    return os.environ.get('EMBED_DEPLOYMENT', 'text-embedding-3-small')


def _build_client():
    # Deferred import cost is negligible; deferring construction is the point -
    # openai>=3 raises at construction when no credentials are present.
    from openai import AzureOpenAI, OpenAI

    azure_endpoint = os.environ.get('AZURE_OPENAI_ENDPOINT')
    if azure_endpoint:
        return AzureOpenAI(
            azure_endpoint=azure_endpoint,
            api_key=os.environ.get('AZURE_OPENAI_API_KEY'),
            api_version=os.environ.get('OPENAI_API_VERSION', '2024-10-21'),
        )
    # Reads OPENAI_API_KEY and OPENAI_BASE_URL from the environment itself.
    return OpenAI()


def get_client():
    global _client
    if _client is None:
        with _lock:
            if _client is None:
                try:
                    _client = _build_client()
                except OpenAIError as e:
                    raise LLMError(
                        f'Could not construct the LLM client: {e}. Set AZURE_OPENAI_ENDPOINT '
                        '+ AZURE_OPENAI_API_KEY, or OPENAI_API_KEY.'
                    ) from e
    return _client


def embed_texts(texts: list[str]) -> list[list[float]]:
    """Embed texts in batches, preserving order.

    Raises:
        LLMError: on any API failure - callers must not index partial batches.
    """
    client = get_client()
    model = embed_model_name()
    vectors: list[list[float]] = []
    for i in range(0, len(texts), _EMBED_BATCH):
        batch = texts[i:i + _EMBED_BATCH]
        try:
            resp = client.embeddings.create(model=model, input=batch)
        except OpenAIError as e:
            raise LLMError(
                f'Embedding call failed on batch {i // _EMBED_BATCH + 1} '
                f'({len(batch)} texts, model {model}): {e}'
            ) from e
        vectors.extend(d.embedding for d in resp.data)
    return vectors


def chat_raw(
    messages: list[dict],
    *,
    tools: list[dict] | None = None,
    tool_choice: str | None = None,
    response_format: object | None = None,
    temperature: float = 0.0,
):
    """One chat completion returning the full SDK response.

    For callers that need tool_calls and/or the structured `.parsed` payload
    (the tutor engine). chat_text below is the simple text path.

    Reasoning-tier models (gpt-5 family, o-series) reject any non-default
    temperature with a 400. Rather than sniffing model names, the first such
    rejection triggers one retry without the parameter and the model is
    remembered for the rest of the process.

    Raises:
        LLMError: on API failure.
    """
    client = get_client()
    model = chat_model_name()
    kwargs: dict = {'model': model, 'messages': messages}
    if model not in _fixed_temperature_models:
        kwargs['temperature'] = temperature
    if tools:
        kwargs['tools'] = tools
    if tool_choice:
        kwargs['tool_choice'] = tool_choice
    try:
        try:
            return _dispatch(client, kwargs, response_format)
        except BadRequestError as e:
            if 'temperature' in kwargs and _rejects_temperature(e):
                _fixed_temperature_models.add(model)
                log.info(f'{model} only supports its default temperature; retrying without it')
                del kwargs['temperature']
                return _dispatch(client, kwargs, response_format)
            raise
    except OpenAIError as e:
        raise LLMError(f'Chat completion failed (model {model}): {e}') from e


def _dispatch(client, kwargs: dict, response_format: object | None):
    if response_format is not None:
        return client.chat.completions.parse(response_format=response_format, **kwargs)
    return client.chat.completions.create(**kwargs)


def _rejects_temperature(error: BadRequestError) -> bool:
    """True when a 400 specifically blames the temperature parameter."""
    body = getattr(error, 'body', None)
    if isinstance(body, dict):
        detail = body.get('error') if isinstance(body.get('error'), dict) else body
        if detail.get('param') == 'temperature':
            return True
    # Older/other SDK shapes: fall back to the message text.
    return "'temperature'" in str(error)


def chat_text(
    messages: list[dict],
    *,
    response_format: object | None = None,
    temperature: float = 0.0,
) -> str:
    """One chat completion, returning the message text.

    Args:
        response_format: optional Pydantic model for structured output.

    Raises:
        LLMError: on API failure or an empty completion.
    """
    resp = chat_raw(messages, response_format=response_format, temperature=temperature)
    content = resp.choices[0].message.content
    if not content:
        raise LLMError(f'Chat completion returned empty content (model {chat_model_name()})')
    return content
