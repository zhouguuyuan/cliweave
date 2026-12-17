import asyncio
from types import SimpleNamespace

from _cliweave_stream_kernel import EventFrames
from cliweave import protocols


class PythonEventFrames:
    def __init__(self, limit):
        self.limit = limit
        self.buffer = ""

    def feed(self, text):
        self.buffer = (self.buffer + text).replace("\r\n", "\n")
        while "\n\n" in self.buffer:
            frame, self.buffer = self.buffer.split("\n\n", 1)
            if len(frame.encode()) > self.limit:
                yield None
                return
            data = "\n".join(line[5:].lstrip(" ") for line in frame.splitlines() if line.startswith("data:"))
            if data:
                yield data
        if len(self.buffer.encode()) > self.limit:
            yield None

    def incomplete(self):
        return bool(self.buffer.strip())


def test_strict_event_frames(monkeypatch):
    assert protocols._EventFrames is EventFrames
    frame = 'data:   {"type":"中文"}'.encode()
    good = frame + b"\r\n\r\n"
    cases = [[good[:i], good[i:]] for i in range(len(good) + 1)]
    cases.extend([[good * 3], [good, b"data: "], [good + b"x" * 80], [b"\xe4"], [b"\xff"],
                  [b"data: []\n\n"], [b"data: {\n\ndata: {}\n\n"], [" \t\x1f"],
                  ['data: {\r\ndata: "type":"X"}\n\r\n'], [frame + b"\n\r\r\n", b""],
                  ['data: { data: "type":"X"}\n\n']])

    async def collect(chunks, cls):
        async def stream():
            for chunk in chunks:
                yield chunk

        monkeypatch.setattr(protocols, "_EventFrames", cls)
        events = []
        try:
            async for event in protocols.message_events(SimpleNamespace(body_iterator=stream())):
                events.append(event)
        except (ValueError, protocols.ProtocolError) as exc:
            return events, type(exc), str(exc)
        return events, None, None

    async def check():
        for limit in (len(frame) - 1, len(frame), 64):
            monkeypatch.setattr(protocols, "LIMIT", limit)
            for chunks in cases:
                assert await collect(chunks, EventFrames) == await collect(chunks, PythonEventFrames)

    asyncio.run(check())
