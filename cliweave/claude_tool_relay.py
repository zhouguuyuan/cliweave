"""Minimal stdio MCP relay for the unmodified native Claude CLI.

Entry point: python -I claude_tool_relay.py <private_unix_socket_path>

Uses only the standard library. Handles initialize/ping locally; forwards each tools/list and tools/call
unchanged to the parent over a new AF_UNIX connection, sending and receiving one JSON line.
"""

import json
import socket
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

MAX_LINE = 8 * 1024 * 1024
SOCKET_TIMEOUT = 600
SUPPORTED_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")
DEFAULT_VERSION = "2024-11-05"
FORWARDED = ("tools/list", "tools/call")


class RelayError(Exception):
    pass


def _dump(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"


def _error(req_id, code, message):
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _valid_id(value):
    return isinstance(value, (str, int, float)) and not isinstance(value, bool)


def _same_id(a, b):
    return type(a) is type(b) and a == b


def _forward(sock_path, message):
    payload = _dump(message)
    if len(payload) > MAX_LINE:
        raise RelayError
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(SOCKET_TIMEOUT)
            sock.connect(sock_path)
            sock.sendall(payload)
            with sock.makefile("rb") as reader:
                line = reader.readline(MAX_LINE + 1)
    except (OSError, ValueError):
        raise RelayError from None
    if not line.endswith(b"\n") or len(line) > MAX_LINE:
        raise RelayError
    try:
        response = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise RelayError from None
    if (
        not isinstance(response, dict)
        or response.get("jsonrpc") != "2.0"
        or "id" not in response
        or not _same_id(response["id"], message["id"])
        or (("result" in response) == ("error" in response))
    ):
        raise RelayError
    return response


def handle(sock_path, raw):
    """Handle one input line; return a response object, or None for notifications."""
    try:
        message = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return _error(None, -32700, "JSON parsing failed")
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _error(None, -32600, "Invalid request")
    method = message.get("method")
    if "id" not in message:
        # Notifications and responses to requests not sent by this relay produce no output.
        if isinstance(method, str) or "result" in message or "error" in message:
            return None
        return _error(None, -32600, "Invalid request")
    req_id = message["id"]
    if not _valid_id(req_id):
        return _error(None, -32600, "Invalid request")
    if not isinstance(method, str):
        return _error(req_id, -32600, "Invalid request")
    params = message.get("params")
    if params is not None and not isinstance(params, (dict, list)):
        return _error(req_id, -32600, "Invalid request")

    if method == "initialize":
        requested = params.get("protocolVersion") if isinstance(params, dict) else None
        version = requested if requested in SUPPORTED_VERSIONS else DEFAULT_VERSION
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "cliweave-relay", "version": "1"},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method in FORWARDED:
        try:
            return _forward(sock_path, message)
        except RelayError:
            return _error(req_id, -32603, "Internal tool relay error")
    return _error(req_id, -32601, "Unknown method")


def _parallel_call(line):
    try:
        message = json.loads(line)
    except (UnicodeDecodeError, ValueError):
        return False
    return (isinstance(message, dict) and message.get("jsonrpc") == "2.0"
            and "id" in message and message.get("method") == "tools/call")


def main(argv):
    if len(argv) != 2 or not argv[1]:
        sys.stderr.write("usage: claude_tool_relay.py <socket_path>\n")
        return 2
    sock_path = argv[1]
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    write_lock = threading.Lock()

    def write(response):
        if response is None:
            return
        data = _dump(response)
        with write_lock:
            try:
                stdout.write(data)
                stdout.flush()
            except BrokenPipeError:
                return

    def call(line):
        try:
            write(handle(sock_path, line))
        except (BrokenPipeError, KeyboardInterrupt, OSError, ValueError):
            write(_error(None, -32603, "Internal tool relay error"))

    try:
        with ThreadPoolExecutor(max_workers=32) as workers:
            pending = []
            try:
                while True:
                    line = stdin.readline(MAX_LINE + 1)
                    if not line:
                        break
                    if len(line) > MAX_LINE and not line.endswith(b"\n"):
                        while True:
                            rest = stdin.readline(MAX_LINE)
                            if not rest or rest.endswith(b"\n"):
                                break
                        write(_error(None, -32600, "Request too large"))
                    elif not line.strip():
                        continue
                    elif _parallel_call(line):
                        # MCP allows independent calls to complete out of order; only tools/call can block.
                        pending = [future for future in pending if not future.done()]
                        if len(pending) >= 64:
                            pending.pop(0).result()
                        pending.append(workers.submit(call, line))
                    else:
                        write(handle(sock_path, line))
            except (BrokenPipeError, KeyboardInterrupt):
                return 0
    except (BrokenPipeError, KeyboardInterrupt):
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
