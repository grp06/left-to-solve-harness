"""The anonymous Streamable HTTP connection for Parallel Search and Fetch."""
import json
from urllib.error import HTTPError, URLError
from urllib.request import Request


URL = "https://mcp.parallel.ai/mcp"
PROTOCOL = "2025-06-18"
MAX_RESPONSE_BYTES = 256 * 1024
FREE_LIMIT = (
    "Parallel MCP reached its free rate limit. You can keep using local sources or "
    "get more access at https://platform.parallel.ai."
)


def messages(response):
    if response.headers.get_content_type() != "text/event-stream":
        yield json.loads(response.read(MAX_RESPONSE_BYTES))
        return
    data = []
    size = 0
    while line := response.readline(MAX_RESPONSE_BYTES + 1):
        size += len(line)
        if size > MAX_RESPONSE_BYTES:
            raise ValueError("Parallel MCP response exceeded 256 KiB")
        if line.startswith(b"data:"):
            data.append(line[5:].lstrip(b" ").rstrip(b"\r\n"))
        elif not line.strip() and data:
            yield json.loads(b"\n".join(data))
            data.clear()
    if data:
        yield json.loads(b"\n".join(data))


def tool_error(message):
    text = str(message).casefold()
    if any(indicator in text for indicator in ("rate limit", "rate_limit", "too many requests", "429")):
        return ValueError(FREE_LIMIT)
    return ValueError("Parallel MCP could not complete the request. You can keep using local sources.")


def call(opener, name, arguments):
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}

    def send(method, params, ident=None):
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        if ident is not None:
            payload["id"] = ident
        req = Request(URL, data=json.dumps(payload).encode(), headers=headers)
        with opener.open(req, timeout=70) as response:
            if method == "initialize" and (session := response.headers.get("Mcp-Session-Id")):
                headers["MCP-Session-Id"] = session
            if ident is None:
                return None
            for message in messages(response):
                if isinstance(message, dict) and message.get("id") == ident:
                    if "error" in message:
                        raise tool_error(message["error"])
                    return message.get("result")
        raise ValueError(f"Parallel MCP returned no response to {method}")

    try:
        initialized = send("initialize", {
            "protocolVersion": PROTOCOL, "capabilities": {},
            "clientInfo": {"name": "lean-proof-harness", "version": "0.1.0"},
        }, 1)
        protocol = initialized.get("protocolVersion") if isinstance(initialized, dict) else None
        if not isinstance(protocol, str) or not protocol:
            raise ValueError("Parallel MCP did not negotiate a protocol version")
        headers["MCP-Protocol-Version"] = protocol
        send("notifications/initialized", {})
        result = send("tools/call", {"name": name, "arguments": arguments}, 2)
        if not isinstance(result, dict):
            raise ValueError(f"Parallel MCP returned no result for {name}")
        if result.get("isError"):
            raise tool_error(result.get("content"))
        return result.get("structuredContent")
    except HTTPError as error:
        if error.code == 429:
            raise ValueError(FREE_LIMIT) from None
        raise ValueError(f"Parallel MCP returned HTTP {error.code}. You can keep using local sources.") from None
    except (URLError, TimeoutError):
        raise ValueError("Could not reach Parallel MCP. You can keep using local sources.") from None
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ValueError("Parallel MCP returned invalid JSON") from None
    finally:
        if "MCP-Session-Id" in headers:
            try:
                with opener.open(Request(URL, headers=headers, method="DELETE"), timeout=3):
                    pass
            except OSError:
                pass
