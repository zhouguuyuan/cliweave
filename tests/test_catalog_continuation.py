"""Catalog reordering is not a permission change; actual catalog/policy changes must preserve pending calls."""
import asyncio
from copy import deepcopy

import pytest
from test_server import FakeSession, client, continued, tool_body

from cliweave import server


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("change", ["order", "schema", "choice"])
def test_catalog_identity_controls_continuation_not_list_order(monkeypatch, stream, change):
    FakeSession.instances, FakeSession.mode = [], "tool"
    monkeypatch.setattr(server, "ClaudeBridgeSession", FakeSession)

    async def run():
        app = server.create_app()
        async with app.router.lifespan_context(app), client(app, {"x-session-id": "owner"}) as c:
            request = tool_body()
            request["tools"].append({"name": "Other", "input_schema": {"type": "object"}})
            first = await c.post("/v1/messages", json=request)
            assert first.status_code == 200
            session = FakeSession.instances[0]
            pending = set(session.pending)
            follow = deepcopy(continued(request, first.json()))
            follow["stream"] = stream
            follow["tools"].reverse()
            follow["tools"][0]["cache_control"] = {"type": "ephemeral"}
            if change == "schema":
                follow["tools"][1]["input_schema"]["required"] = ["path"]
            elif change == "choice":
                follow["tool_choice"] = {"type": "any"}
            last = await c.post("/v1/messages", json=follow)
            if change == "order":
                assert last.status_code == 200, last.text
                assert len(FakeSession.instances) == 1 and len(session.sent) == 1
                assert session.closed and not app.state.sessions
                if stream:
                    assert "event: message_stop" in last.text
                else:
                    assert last.json()["stop_reason"] == "end_turn"
            else:
                assert last.status_code == 400 and last.json()["error"]["type"] == "tool_catalog_changed"
                assert session.pending == pending and not session.sent and not session.closed
                assert len(FakeSession.instances) == 1
    asyncio.run(run())
