import json

import httpx

from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.provider import ModelRequest, ProviderUser
from XBotv2.core.api.stream import ModelCompleted, TextDelta
from XBotv2.llm.api.contracts import LlmConfig, ProviderConfig
from XBotv2.llm.impl import llama_server
from XBotv2.llm.impl.plugin import ProviderDirectories


async def test_native_catalog_and_stream_use_reported_limits(monkeypatch):
    paths = []

    def respond(request):
        path = request.url.path
        paths.append(path)
        assert 'Authorization' not in request.headers
        if path == '/models':
            return httpx.Response(200, json={'data': [
                {'id': 'hosted/model:q4', 'status': {'value': 'loaded'}},
                {'id': 'unloaded', 'status': {'value': 'unloaded'}},
            ]})
        if path == '/props':
            assert dict(request.url.params) == {'model': 'hosted/model:q4', 'autoload': 'false'}
            return httpx.Response(200, json={'default_generation_settings': {
                'n_ctx': 12000, 'params': {'n_predict': 2048},
            }})
        body = json.loads(request.content)
        assert body['model'] == 'hosted/model:q4'
        if path == '/apply-template':
            assert body['messages'] == [{'role': 'user', 'content': 'Hello'}]
            assert body['chat_template_kwargs'] == {'enable_thinking': False}
            return httpx.Response(200, json={'prompt': '<user>Hello</user>'})
        assert path == '/completion'
        assert body['prompt'] == '<user>Hello</user>' and body['n_predict'] == 2048
        frames = [{'content': 'Hi', 'stop': False}, {
            'stop': True, 'stop_type': 'limit', 'tokens_evaluated': 12,
            'tokens_predicted': 1, 'timings': {'cache_n': 9},
        }]
        return httpx.Response(200, content=''.join(f'data: {json.dumps(event)}\n\n' for event in frames),
                              headers={'Content-Type': 'text/event-stream'})

    client = httpx.AsyncClient
    monkeypatch.setattr(llama_server.httpx, 'AsyncClient',
                        lambda **options: client(transport=httpx.MockTransport(respond), **options))
    provider = ProviderConfig(protocol='llama-server', base_url='http://local')
    config = LlmConfig(default_provider='local', providers={'local': provider})
    directory = ProviderDirectories()
    try:
        catalog = await directory.acquire_live(config)
        assert await directory.acquire_live(config) is catalog
        loaded = catalog.provider_config('local')
        model = loaded.resolve()
        assert [entry.model for entry in loaded.models] == ['hosted/model:q4']
        selection = model.selection('local')
        assert selection.context_window == 12000
        adapter = llama_server.LlamaServerProvider(loaded, model)
        try:
            request = ModelRequest(messages=(ProviderUser(parts=(TextPart(text='Hello'),)),),
                                   selection=selection, tools=())
            delta, completed = [frame async for frame in adapter.astream(request)]
        finally:
            await adapter.close()
        assert isinstance(delta, TextDelta) and delta.text == 'Hi'
        assert isinstance(completed, ModelCompleted)
        assert completed.response.stop.kind == 'length_limited'
        assert completed.response.usage.counters.cache_read == 9
        assert paths == ['/models', '/props', '/apply-template', '/completion']
    finally:
        await directory.close()
