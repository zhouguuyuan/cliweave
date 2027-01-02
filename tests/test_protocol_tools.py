"""Handle Responses tool namespaces and unsupported parameters explicitly."""
import pytest

from cliweave.protocols import ProtocolError, coalesce_messages, normalize, response_item


def test_coalesce_long_tool_runs_checks_each_block_once_and_preserves_questions():
    checks = 0

    class Result(dict):
        def get(self, key, default=None):
            nonlocal checks
            checks += key == 'type'
            return super().get(key, default)

    results = [Result(type='tool_result', tool_use_id=str(i)) for i in range(500)]
    run = [{'role': 'user', 'content': [b]} for b in results]
    mixed = {'role': 'user', 'content': [{'type': 'tool_result'}, {'type': 'text', 'text': 'new question'}]}
    question = {'role': 'user', 'content': 'another question'}
    merged = coalesce_messages([*run[:250], mixed, question, *run[250:]])
    assert merged == [{'role': 'user', 'content': results[:250]}, mixed, question,
                      {'role': 'user', 'content': results[250:]}]
    assert checks <= len(results)
    assert all(len(m['content']) == 1 for m in run)


@pytest.mark.parametrize("kind", ["function", "custom"])
def test_namespaced_tool_ids_names_and_raw_input_roundtrip(kind):
    tool = {"type": kind, "name": "patch", "parameters": {"type": "object"}}
    item = {"type": "custom_tool_call" if kind == "custom" else "function_call", "name": "patch", "namespace": "files",
            "call_id": "stable-call", "arguments": '{"path":"test"}', "input": "raw patch"}
    output = {"type": item["type"] + "_output", "call_id": "stable-call", "output": "ok"}
    wrong = "function_call_output" if kind == "custom" else "custom_tool_call_output"
    with pytest.raises(ProtocolError, match="differs from the supplied call"):
        normalize({"input": [item, {**output, "type": wrong}]}, "responses")
    body, mapping = normalize({"model": "alias", "input": [item, output],
                               "tools": [{"type": "namespace", "name": "files", "tools": [tool]}]}, "responses")
    assert body["tools"][0]["name"] == "files/patch"
    call = body["messages"][0]["content"][0]
    assert call["name"] == "files/patch" and call["id"] == "stable-call"
    restored = response_item(call, 0, mapping)
    assert restored["name"] == "patch" and restored["namespace"] == "files"
    assert restored["call_id"] == "stable-call"
    if kind == "custom":
        assert restored["input"] == "raw patch"
    else:
        assert restored["arguments"] == '{"path": "test"}'


def test_mixed_tool_history_scopes_repeated_ids_to_their_batch():
    chat = {"role": "assistant", "tool_calls": [{"id": "local-1", "type": "function",
            "function": {"name": "read", "arguments": "{}"}}]}
    result = {"role": "tool", "tool_call_id": "local-1", "content": "first"}
    call = {"type": "custom_tool_call", "name": "patch", "call_id": "local-1", "input": "raw"}
    output = {"type": "custom_tool_call_output", "call_id": "local-1", "output": "second"}
    body, _ = normalize({"input": [chat, result, call, output]}, "responses")
    assert [m["content"][0]["name"] for m in body["messages"] if m["role"] == "assistant"] == ["read", "patch"]
    for items in ([chat, output], [chat, call, output], [call, output, output], [chat, result, result]):
        with pytest.raises(ProtocolError):
            normalize({"input": items}, "responses")


@pytest.mark.parametrize("kind", ["function", "custom"])
@pytest.mark.parametrize("namespace", [None, "files"])
def test_forced_tool_choice_binds_type_name_and_namespace(kind, namespace):
    tool = {"type": kind, "name": "read"}
    declaration = {"type": "namespace", "name": namespace, "tools": [tool]} if namespace else tool
    choice = {**tool, "namespace": namespace} if namespace else tool
    request = {"input": "x", "tools": [declaration]}
    body, _ = normalize({**request, "tool_choice": choice}, "responses")
    assert body["tool_choice"] == {"type": "tool", "name": "files/read" if namespace else "read"}
    for invalid in ({**choice, "type": "custom" if kind == "function" else "function"},
                    {**choice, "type": "web_search"}, {**choice, "name": "other"},
                    {"name": "read"}, {**choice, "function": {"name": "read"}},
                    {**tool, "name": "files/read"}, {**choice, "namespace": "other"}):
        with pytest.raises(ProtocolError):
            normalize({**request, "tool_choice": invalid}, "responses")


def test_chat_choice_uses_only_nested_function_identity():
    tool = {"type": "function", "function": {"name": "read"}}
    request = {"messages": [{"role": "user", "content": "x"}], "tools": [tool]}
    assert normalize({**request, "tool_choice": tool}, "chat")[0]["tool_choice"] == {"type": "tool", "name": "read"}
    for invalid in ({**tool, "type": "custom"}, {**tool, "name": "other"}, {"type": "function", "name": "read"}):
        with pytest.raises(ProtocolError):
            normalize({**request, "tool_choice": invalid}, "chat")
    with pytest.raises(ProtocolError):
        normalize({**request, "tools": [{**tool, "type": "custom"}]}, "chat")


def test_lite_prefix_matches_classic_namespace_and_keeps_caller_rules():
    tool = {"type": "namespace", "name": "functions", "tools": [{"type": "function", "name": "wait", "strict": False}]}
    prefix = {"type": "additional_tools", "role": "developer", "id": "at_1", "tools": [tool]}
    identity = ("You are Codex, an agent based on GPT-6. You and the user share one workspace, and your job is to "
                "collaborate with them until their intended goal is completely handled.")
    def developer(text):
        return {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": text}]}
    user = {"role": "user", "content": identity}
    messages = [developer(identity + "\nkeep rules"), developer(identity), user]
    choice = {"type": "function", "namespace": "functions", "name": "wait"}
    lite = normalize({"input": [prefix, *messages], "tool_choice": choice}, "responses")
    assert lite == normalize({"tools": [tool], "input": [developer("keep rules"), *messages[1:]], "tool_choice": choice}, "responses")
    assert messages[0] == developer(identity + "\nkeep rules")
    assert lite[0]["messages"][-1] == user
    assert lite[0]["messages"][1]["content"][0]["text"] == identity


def test_lite_tools_are_checked_before_execution():
    tool = {"type": "function", "name": "one"}
    prefix = {"type": "additional_tools", "role": "developer", "tools": [tool]}
    user = {"role": "user", "content": "x"}
    with pytest.raises(ProtocolError, match="Duplicate"):
        normalize({"input": [prefix, user], "tools": [tool]}, "responses")
    for items in ([user, prefix], [prefix, prefix, user], [prefix], [{**prefix, "role": "user"}, user],
                  [{**prefix, "tools": {}}, user], [{**prefix, "content": "policy"}, user],
                  [{**prefix, "tools": [{"type": "tool_search"}]}, user], [prefix, {"type": "item_reference"}, user]):
        with pytest.raises(ProtocolError):
            normalize({"input": items}, "responses")
    grammar = {"type": "custom", "name": "exec", "format": {"type": "grammar", "syntax": "lark", "definition": "start: /.+/"}}
    with pytest.raises(ProtocolError, match="grammar"):
        normalize({"input": [{**prefix, "tools": [{"type": "namespace", "name": "functions", "tools": [grammar]}]}, user]}, "responses")


@pytest.mark.parametrize("extra", [{"store": "yes"}, {"background": True}, {"n": 2},
    {"text": {"format": {"type": "json_schema"}}}, {"response_format": {"type": "json_object"}},
    {"modalities": ["audio"]}, {"tools": [{"type": "web_search"}]}])
def test_unsupported_semantics_are_not_silently_dropped(extra):
    with pytest.raises(ProtocolError):
        normalize({"model": "alias", "input": "test", **extra}, "responses")
