"""Verify conversion using official-shaped Messages events independently of the project SSE producer."""
import asyncio
import json

import pytest
from fastapi.responses import StreamingResponse

from cliweave import protocols
from cliweave.protocols import finish_chat, message_events, translate_stream


def start():
    return {"type": "message_start", "message": {"id": "msg_native", "type": "message", "role": "assistant",
        "model": "native", "content": [], "stop_reason": None,
        "usage": {"input_tokens": 11, "cache_read_input_tokens": 7, "cache_creation_input_tokens": 3, "output_tokens": 1}}}


def text(index=0):
    return [
        {"type": "content_block_start", "index": index, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": "中文"}},
        {"type": "content_block_stop", "index": index},
    ]


def end(reason="end_turn"):
    return [
        {"type": "message_delta", "delta": {"stop_reason": reason, "stop_sequence": None}, "usage": {"output_tokens": 4}},
        {"type": "message_stop"},
    ]


def convert(events, protocol="responses", custom=None, completed=None):
    async def run():
        async def source():
            for event in events:
                # Byte-level splitting covers UTF-8, CRLF, and independent SSE comments.
                data = (": heartbeat\r\nevent: " + event["type"] + "\r\ndata: " + json.dumps(event, ensure_ascii=False) + "\r\n\r\n").encode()
                for offset in range(0, len(data), 7):
                    yield data[offset:offset + 7]
        return "".join([part async for part in translate_stream(StreamingResponse(source()), protocol, "m", custom or {},
            include_usage=True, on_complete=completed)])
    raw = asyncio.run(run())
    rows = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: ") and line != "data: [DONE]"]
    return rows, raw


@pytest.mark.parametrize("protocol", ["responses", "chat"])
def test_usage_is_cumulative_and_start_cache_counts_survive(protocol):
    events = [start(), *text(), {"type": "message_delta", "delta": {}, "usage": {"output_tokens": 2}},
        *end(), {"type": "ping"}]
    rows, raw = convert(events, protocol)
    assert not any("error" in row or row.get("type") == "response.failed" for row in rows), raw
    if protocol == "responses":
        usage = rows[-1]["response"]["usage"]
        assert usage["input_tokens"] == 21 and usage["output_tokens"] == 4 and usage["total_tokens"] == 25
        assert usage["input_tokens_details"]["cached_tokens"] == 7
    else:
        usage = rows[-1]["usage"]
        assert usage["prompt_tokens"] == 21 and usage["completion_tokens"] == 4 and usage["total_tokens"] == 25
        assert usage["prompt_tokens_details"]["cached_tokens"] == 7
        assert raw.endswith("data: [DONE]\n\n")


def test_interleaved_fragments_finish_in_start_order_without_rebuilding_items(monkeypatch):
    created = []
    new_id = protocols.uuid.uuid4

    def count_ids():
        created.append(new_id())
        return created[-1]

    monkeypatch.setattr(protocols.uuid, 'uuid4', count_ids)
    initial, delta, stop = text(7)
    initial['content_block']['text'] = '开头'
    args = '{ "name" : "中文" }'
    events = [start(), initial,
              {'type': 'content_block_start', 'index': 3, 'content_block': {
                  'type': 'tool_use', 'id': 'tool', 'name': 'T', 'input': {}}},
              *[{'type': 'content_block_delta', 'index': 3, 'delta': {
                  'type': 'input_json_delta', 'partial_json': char}} for char in args],
              delta, {'type': 'content_block_stop', 'index': 3}, delta, stop, *end('tool_use')]
    saved = []
    rows, _ = convert(events, completed=saved.append)
    final = rows[-1]['response']
    assert saved == [final]
    assert len(created) == 3  # 一个响应、两个输出项，结束时不生成替代 ID。
    assert final['output'][0]['content'][0]['text'] == '开头中文中文'
    assert final['output'][1]['arguments'] == args
    assert [r['item'] for r in rows if r['type'] == 'response.output_item.done'] == final['output'][::-1]


@pytest.mark.parametrize('protocol', ['responses', 'chat'])
@pytest.mark.parametrize('tool', [False, True])
def test_invalid_fragment_is_rejected_before_forwarding(protocol, tool):
    block = {'type': 'tool_use', 'id': 'call', 'name': 'T', 'input': {}} if tool else {'type': 'text', 'text': ''}
    delta = {'type': 'input_json_delta', 'partial_json': 123} if tool else {'type': 'text_delta', 'text': 123}
    rows, raw = convert([start(), {'type': 'content_block_start', 'index': 0, 'content_block': block},
                         {'type': 'content_block_delta', 'index': 0, 'delta': delta}, *text()[2:], *end()], protocol)
    assert rows[-1].get('type') == 'response.failed' if protocol == 'responses' else 'error' in rows[-1]
    assert '[DONE]' not in raw and 'response.completed' not in raw
    assert not any(r.get('delta') == 123 for r in rows)


def test_sparse_source_indices_map_to_dense_output_and_keep_item_identity():
    rows, raw = convert([start(), {"type": "future_notice", "detail": "extension"}, *text(4), *end()])
    assert rows[-1]["type"] == "response.completed", raw
    final = rows[-1]["response"]["output"]
    assert final[0]["content"][0]["text"] == "中文"
    item_id = final[0]["id"]
    for row in rows:
        if "output_index" in row:
            assert row["output_index"] == 0
            assert row.get("item_id", row.get("item", {}).get("id")) == item_id
    assert [row["sequence_number"] for row in rows] == list(range(len(rows)))


@pytest.mark.parametrize("protocol", ["responses", "chat"])
def test_parallel_tool_blocks_keep_call_ids_indices_and_exact_arguments(protocol):
    events = [start(), *text()]
    arguments = ['{"x":1}', '{"x": "二"}']
    for index, value in enumerate(arguments, 1):
        events.extend([
            {"type": "content_block_start", "index": index, "content_block": {"type": "tool_use", "id": f"call_{index}", "name": "probe", "input": {}}},
            {"type": "content_block_delta", "index": index, "delta": {"type": "input_json_delta", "partial_json": value[:4]}},
            {"type": "content_block_delta", "index": index, "delta": {"type": "input_json_delta", "partial_json": value[4:]}},
            {"type": "content_block_stop", "index": index},
        ])
    rows, raw = convert([*events, *end("tool_use")], protocol)
    if protocol == "responses":
        assert rows[-1]["type"] == "response.completed", raw
        calls = rows[-1]["response"]["output"][1:]
        for index, call in enumerate(calls, 1):
            assert call["call_id"] == f"call_{index}" and call["arguments"] == arguments[index - 1]
            related = [row for row in rows if row.get("item_id") == call["id"]]
            assert all(row["output_index"] == index for row in related)
            assert "".join(row["delta"] for row in related if row["type"].endswith(".delta")) == call["arguments"]
            assert next(row["arguments"] for row in related if row["type"].endswith(".done")) == call["arguments"]
    else:
        calls = [call for row in rows for choice in row.get("choices", []) for call in choice["delta"].get("tool_calls", [])]
        for index, value in enumerate(arguments):
            parts = [call for call in calls if call["index"] == index]
            assert parts[0]["id"] == f"call_{index + 1}"
            assert "".join(part["function"]["arguments"] for part in parts) == value
        assert rows[-2]["choices"][0]["finish_reason"] == "tool_calls"


@pytest.mark.parametrize("input_value", [{}, {"x": 1}])
def test_tool_with_initial_input_and_no_json_delta_is_not_lost(input_value):
    rows, raw = convert([start(), {"type": "content_block_start", "index": 0,
        "content_block": {"type": "tool_use", "id": "call", "name": "probe", "input": input_value}},
        {"type": "content_block_stop", "index": 0}, *end("tool_use")])
    assert rows[-1]["type"] == "response.completed", raw
    call = rows[-1]["response"]["output"][0]
    deltas = [row["delta"] for row in rows if row["type"] == "response.function_call_arguments.delta"]
    assert json.loads("".join(deltas)) == input_value
    assert call["arguments"] == "".join(deltas)


@pytest.mark.parametrize("broken", [
    [start(), *text()[:-1], *end()],
    [start(), *text(), *text(), *end()],
    [start(), *text(), {"type": "message_stop"}],
    [start(), *text(), *end("pause_turn")],
    [start(), *text(), {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}, *end("max_tokens")],
    [{"type": "message_start", "message": []}, *text(), *end()],
    [start(), *text()[:1], {"type": "content_block_delta", "index": 0, "delta": {"type": "future_delta", "data": "unknown"}}, *text()[2:], *end()],
    [*text(), *end()],
    [start(), *text(), {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "late"}}, *end()],
    [start(), {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "private"}},
        {"type": "content_block_stop", "index": 0}, *end()],
    [start(), {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "call", "name": "probe", "input": {}}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": "[]"}},
        {"type": "content_block_stop", "index": 0}, *end("tool_use")],
])
@pytest.mark.parametrize("protocol", ["responses", "chat"])
def test_invalid_or_unrepresentable_stream_never_claims_success(broken, protocol):
    completed = []
    rows, raw = convert(broken, protocol, completed=completed.append)
    assert completed == []
    if protocol == "responses":
        assert rows[-1]["type"] == "response.failed", raw
        assert rows[-1]["response"]["error"]["code"] == "server_error"
        assert not any(row["type"] == "response.completed" for row in rows)
    else:
        assert "error" in rows[-1] and "[DONE]" not in raw


@pytest.mark.parametrize("protocol", ["responses", "chat"])
def test_max_tokens_is_not_reported_as_normal_tool_completion(protocol):
    events = [start(), {"type": "content_block_start", "index": 0,
        "content_block": {"type": "tool_use", "id": "call", "name": "probe", "input": {}}},
        {"type": "content_block_stop", "index": 0}, *end("max_tokens")]
    rows, raw = convert(events, protocol)
    if protocol == "responses":
        assert rows[-1]["type"] == "response.incomplete", raw
        assert rows[-1]["response"]["incomplete_details"] == {"reason": "max_output_tokens"}
    else:
        assert rows[-2]["choices"][0]["finish_reason"] == "length"
    plain = finish_chat({"model": "m", "content": [{"type": "tool_use", "id": "call", "name": "probe", "input": {}}], "stop_reason": "max_tokens"})
    assert plain["choices"][0]["finish_reason"] == "length"


@pytest.mark.parametrize('cached', [None, False, -1, '0', 0, 7])
def test_unknown_cache_read_is_not_reported_as_zero(cached):
    event = start()
    usage = event['message']['usage']
    usage['cache_read_input_tokens'] = cached
    expected = {'cached_tokens': cached} if type(cached) is int and cached >= 0 else None
    rows, _ = convert([event, *text(), *end()])
    assert rows[-1]['response']['usage'].get('input_tokens_details') == expected
    chat, _ = convert([event, *text(), *end()], 'chat')
    assert chat[-1]['usage'].get('prompt_tokens_details') == expected
    plain = finish_chat({'model': 'm', 'content': [], 'usage': {**usage, 'output_tokens': 4}})
    assert plain['usage'] == chat[-1]['usage']


def test_sse_limit_applies_per_frame_not_per_transport_chunk(monkeypatch):
    monkeypatch.setattr(protocols, "LIMIT", 100)
    event = {"type": "ping"}
    frame = ("data: " + json.dumps(event) + "\n\n").encode()
    async def run():
        async def source():
            yield frame * 20
        assert [row async for row in message_events(StreamingResponse(source()))] == [event] * 20
    asyncio.run(run())


def test_custom_tool_input_is_decoded_without_changing_call_identity():
    value = {"input": "print('中文')"}
    rows, raw = convert([start(), {"type": "content_block_start", "index": 0,
        "content_block": {"type": "tool_use", "id": "call_custom", "name": "shell", "input": {}}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": json.dumps(value)}},
        {"type": "content_block_stop", "index": 0}, *end("tool_use")], custom={"shell": "custom"})
    assert rows[-1]["type"] == "response.completed", raw
    call = rows[-1]["response"]["output"][0]
    assert call["call_id"] == "call_custom" and call["input"] == value["input"]
    assert next(row["input"] for row in rows if row["type"] == "response.custom_tool_call_input.done") == value["input"]
