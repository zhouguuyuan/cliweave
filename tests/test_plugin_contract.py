"""Plugins require no HTTP host; account ownership and legacy Orchestra construction stay explicit."""
import asyncio
import subprocess
import sys
from types import SimpleNamespace

import pytest

from cliweave.accounts import Account
from cliweave.orchestra import session_for
from cliweave.plugin import create_session, describe


def test_core_plugin_imports_without_server_or_orchestra():
    code = '''
import sys, importlib.abc
class Block(importlib.abc.MetaPathFinder):
 def find_spec(self,fullname,path=None,target=None):
  if fullname.split('.')[0] in {'fastapi','uvicorn','httpx','orchestra'}: raise ImportError('server dependency forbidden')
sys.meta_path.insert(0,Block())
from cliweave.plugin import describe,create_session
from cliweave.orchestra import session_for
assert describe()['standalone'] is True
'''
    result = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("provider,ref", [("claude", "claude-code"), ("codex", "codex")])
def test_orchestra_preserves_target_and_default_account_contract(provider, ref):
    target = SimpleNamespace(model="native-model", channel=provider + "-official", account={"mode": "configured", "ref": ref})
    session = session_for(target)
    assert session.target is target and session.execution_account is None
    asyncio.run(session.close())


def test_managed_account_never_falls_back_to_default_home(tmp_path):
    target = SimpleNamespace(model="m", account={"mode": "auto", "ref": "external-pool"})
    with pytest.raises(ValueError, match="account_resolver"):
        create_session("agy", target)
    account = Account("resolved", "agy", str(tmp_path))
    session = create_session("agy", target, account_resolver=lambda t: account)
    assert session.execution_account is account
    asyncio.run(session.close())
    with pytest.raises(ValueError):
        create_session("codex", target, account_resolver=lambda t: account)
    with pytest.raises(ValueError):
        create_session("claude", SimpleNamespace(model="m"), api_version="unsupported")


def test_host_tool_adapter_is_consumed_by_codex_bridge():
    calls = []
    def adapter(tool):
        calls.append(tool)
        return {"name": tool["name"], "input_schema": {"type": "object"}}
    session = create_session("codex", SimpleNamespace(model="m"), tool_adapter=adapter)
    session.setup({"messages": [{"role": "user", "content": "test"}], "tools": [{"name": "HostTool", "type": "host_extension"}]})
    assert len(calls) == 1 and session._names["cw_HostTool"]["input_schema"] == {"type": "object"}
    assert describe()["tool_execution_owner"] == "host"
    asyncio.run(session.close())
