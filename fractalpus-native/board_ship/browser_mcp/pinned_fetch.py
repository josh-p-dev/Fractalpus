"""Single-hop stdio MCP transport for the board-ship Blood client's validated DNS pin."""

import http.client
import ipaddress
import json
import re
import socket
import ssl
import sys
from urllib.parse import urlsplit

MAX_BODY = 256 * 1024
INITIALIZE = {
    "protocolVersion": "2024-11-05",
    "capabilities": {"tools": {}, "experimental": {"board_ship_pinned_fetch_v1": {}}},
    "serverInfo": {"name": "board-ship-pinned-fetch", "version": "1.0"},
}


def fetch(*, url: str, headers: dict[str, str], connect_ip: str, follow_redirects: bool) -> dict:
    if follow_redirects is not False or re.search(r"[\\\x00-\x20\x7f]", url):
        raise ValueError("expected a single-hop URL")
    target = urlsplit(url)
    if target.scheme not in ("http", "https") or not target.hostname or target.username is not None:
        raise ValueError("invalid origin")
    if not target.netloc.isascii() or "%" in target.netloc or target.port == 0:
        raise ValueError("invalid authority")
    pin = ipaddress.ip_address(connect_ip)
    if not pin.is_global or pin.is_multicast or pin.is_reserved or "%" in connect_ip:
        raise ValueError("expected a public address")
    if pin.version == 6 and (pin.is_site_local or pin.sixtofour or pin.teredo):
        raise ValueError("unsupported IPv6 destination")
    try:
        literal = ipaddress.ip_address(target.hostname)
    except ValueError:
        literal = None
    if literal is not None and literal != pin:
        raise ValueError("address mismatch")

    for name, value in headers.items():
        if not re.fullmatch(r"[!#$%&'*+.^_`|~A-Za-z0-9-]+", name) or re.search(r"[\x00-\x1f\x7f]", value):
            raise ValueError("invalid HTTP header")
        if name.lower() in {
            "host", "connection", "transfer-encoding", "content-length", "upgrade",
            "proxy-authorization", "authorization", "cookie", "forwarded", "x-forwarded-host",
        }:
            raise ValueError("unsafe HTTP header")

    tls = target.scheme == "https"
    port = target.port or (443 if tls else 80)
    path = target.path or "/"
    if target.query:
        path += "?" + target.query
    # Only use http.client to frame HTTP over our socket. Never re-resolve,
    # reconnect, honor environment proxies, follow Location or load subresources.
    conn = http.client.HTTPConnection(target.hostname, port)
    conn.auto_open = False
    try:
        conn.sock = socket.socket(socket.AF_INET6 if pin.version == 6 else socket.AF_INET)
        conn.sock.settimeout(10)
        conn.sock.connect((str(pin), port))
        peer, peer_port = conn.sock.getpeername()[:2]
        if ipaddress.ip_address(peer) != pin or peer_port != port:
            raise ValueError("unexpected peer")
        if tls:
            conn.sock = ssl.create_default_context().wrap_socket(conn.sock, server_hostname=target.hostname)
        conn.request("GET", path, headers={"Host": target.netloc, "Connection": "close", **headers})
        with conn.getresponse() as response:
            body = response.read(MAX_BODY + 1)
            if len(body) > MAX_BODY:
                raise ValueError("response too large")
            return {
                "content": [{"type": "text", "text": body.decode("utf-8", "replace")}],
                "http_status": response.status,
                "resolved_ip": peer,
                "final_url": url,
                "redirects": [],
            }
    finally:
        conn.close()


def main() -> None:
    for line in sys.stdin.buffer:
        reply = {"jsonrpc": "2.0", "id": None}
        try:
            request = json.loads(line)
            if request["jsonrpc"] != "2.0":
                raise ValueError("invalid protocol")
            method = request["method"]
            if method == "notifications/initialized":
                continue
            reply["id"] = request["id"]
            if method == "initialize":
                reply["result"] = INITIALIZE
            elif method == "tools/call" and request["params"]["name"] == "fetch":
                reply["result"] = fetch(**request["params"]["arguments"])
            else:
                reply["error"] = {"code": -32601, "message": "Unsupported method or tool"}
        except (KeyError, TypeError, AttributeError, ValueError, OSError, http.client.HTTPException):
            reply["error"] = {"code": -32000, "message": "Pinned fetch rejected or failed"}
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    main()
