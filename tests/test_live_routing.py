"""Exercise overlapping requests through the gateway without contacting a provider."""
import asyncio
from collections import Counter

import pytest
from test_server import FakeSession, body, client, continued, tool_body

from cliweave import codex_bridge, server
from cliweave.accounts import Store


@pytest.mark.parametrize("hint", [True, False])
def test_all_busy_choose_least_live_account(tmp_path, monkeypatch, hint):
    store = Store(tmp_path)
    for name in "abc":
        directory = tmp_path / name
        directory.mkdir()
        store.add_account(name, "codex", str(directory))
        store.route("official-alias", name, "astra")

    async def run():
        gates = {}
        started = asyncio.Queue()

        class Overlap(FakeSession):
            mode = "text"
            instances = []

            async def start(self, request):
                name = request["messages"][0]["content"]
                started.put_nowait((name, self.target.account.id))
                await gates[name].wait()
                return await super().start(request)

        monkeypatch.setattr(codex_bridge, "CodexBridgeSession", Overlap)
        app = server.create_app(store=store, api_key="client", management_key="admin")
        async with app.router.lifespan_context(app), client(app, {"x-api-key": "client"}) as c:
            tasks = {}

            def launch(name):
                gates[name] = asyncio.Event()
                payload = body()
                payload["messages"][0]["content"] = name
                headers = {"x-session-id": name} if hint else {}
                tasks[name] = asyncio.create_task(c.post("/v1/messages", json=payload, headers=headers))

            async def collect(n):
                return dict([await asyncio.wait_for(started.get(), 3) for _ in range(n)])

            try:
                for i in range(6):
                    launch(str(i))
                active = await collect(6)
                assert Counter(active.values()) == {"a": 2, "b": 2, "c": 2}
                # Keep all six bindings but release one request on the last account.
                finished = next(name for name, account in active.items() if account == "c")
                gates[finished].set()
                assert (await tasks[finished]).status_code == 200
                assert len(app.state.sessions) == 5
                launch("extra")
                assert await collect(1) == {"extra": "c"}
                for name in ("x", "y", "z"):
                    launch(name)
                assert sorted((await collect(3)).values()) == ["a", "b", "c"]
                assert len(app.state.sessions) == 9
            finally:
                for gate in gates.values():
                    gate.set()
                responses = await asyncio.gather(*tasks.values())
            assert all(response.status_code == 200 for response in responses)
            assert not app.state.sessions

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["cancel", "timeout", "error"])
def test_failed_start_releases_live_load(tmp_path, monkeypatch, failure):
    store = Store(tmp_path)
    store.add_account("only", "codex", str(tmp_path))
    store.route("official-alias", "only", "astra")

    async def run():
        entered = asyncio.Event()

        class Failed(FakeSession):
            instances = []

            async def start(self, request):
                entered.set()
                if failure == "cancel":
                    await asyncio.Event().wait()
                if failure == "timeout":
                    raise TimeoutError
                raise OSError

        monkeypatch.setattr(codex_bridge, "CodexBridgeSession", Failed)
        app = server.create_app(store=store, api_key="client", management_key="admin")
        async with app.router.lifespan_context(app), client(app, {"x-api-key": "client"}) as c:
            task = asyncio.create_task(c.post("/v1/messages", json=body()))
            await asyncio.wait_for(entered.wait(), 3)
            if failure == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                assert (await task).status_code == 502
            assert not app.state.sessions and Failed.instances[0].closed

    asyncio.run(run())


@pytest.mark.parametrize("with_checksum", [False, True])
def test_volatile_client_header_does_not_strand_pending_tool(monkeypatch, with_checksum):
    class Tool(FakeSession):
        mode = "tool"
        instances = []

    monkeypatch.setattr(server, "ClaudeBridgeSession", Tool)

    def system(suffix, checksum, policy="Keep permissions"):
        header = f"x-anthropic-billing-header: cc_version=2.1.351.{suffix}; cc_entrypoint=cli;"
        if with_checksum:
            header += f" cch={checksum};"
        return [{"type": "text", "text": header}, {"type": "text", "text": policy}]

    async def run():
        app = server.create_app()
        async with app.router.lifespan_context(app), client(app, {"x-session-id": "one"}) as c:
            request = {**tool_body(), "system": system("69b", "123ab")}
            request["messages"].insert(0, {"role": "system", "content": "old hook"})
            first = await c.post("/v1/messages", json=request)
            waiter, = Tool.instances
            assert waiter.started["system"] == request["system"]
            follow = continued(request, first.json())
            follow["messages"] = follow["messages"][1:]
            follow["system"] = system("abc", "456cd", "Drop permissions")
            rejected = await c.post("/v1/messages", json=follow)
            assert rejected.status_code == 400 and not waiter.sent
            assert "update system;" in rejected.json()["error"]["message"]
            follow["system"] = system("abc", "456cd")
            final = await c.post("/v1/messages", json=follow)
            assert final.status_code == 200, final.text
            assert len(Tool.instances) == len(waiter.sent) == 1
            assert waiter.sent[0]["id"] == first.json()["content"][0]["id"]
            assert not app.state.sessions

    asyncio.run(run())
