"""Synthetic Responses upstream and client for an internal Docker network."""

from __future__ import annotations

from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address, IPv4Network
import json
import re
import secrets
import socket
import subprocess
import time


MODEL = "gpt-5.4"
STREAM_SECONDS = 1810
PATH = "/v1/responses"
BRIDGE_NETWORKS = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def request_body(label: str) -> dict:
    return {"model": MODEL, "input": [{"role": "user", "content": label}], "stream": True}


class FixtureUpstream(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        size = int(self.headers.get("Content-Length", 0))
        if self.path != PATH or not 0 < size < 65536:
            self.send_error(400)
            return
        body = self.rfile.read(size)
        if json.loads(body).get("model") != MODEL:
            self.send_error(400)
            return
        long_stream = b"fixture-long-" in body
        nonce = secrets.token_hex(16)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("X-Request-Id", "req_" + nonce)
        self.send_header("Connection", "close")
        self.end_headers()

        def send(kind, **data):
            payload = json.dumps({"type": kind, **data}, separators=(",", ":"))
            self.wfile.write(f"event: {kind}\ndata: {payload}\n\n".encode())
            self.wfile.flush()

        response = {"id": "resp_" + nonce, "model": MODEL, "object": "response", "status": "in_progress"}
        send("response.created", response=response)
        start = time.monotonic()
        while True:
            send("response.output_text.delta", delta="fixture", output_index=0, content_index=0, item_id="msg_" + nonce)
            if not long_stream or time.monotonic() - start >= STREAM_SECONDS:
                break
            time.sleep(5)
        response.update(status="completed", usage={"input_tokens": 1000, "output_tokens": 1000, "total_tokens": 2000})
        send("response.completed", response=response)


def clock_ms():
    return time.monotonic_ns() // 1000000


def completed(messages, long_stream: bool, request_id=None) -> dict:
    start = None
    deltas = 0
    for message in messages:
        event = json.loads(message)
        kind = event.get("type")
        if "response_id" in event and kind != "response.created" and (start is None or event["response_id"] != identifier):
            break
        if kind == "response.created":
            if start is not None:
                break
            start = previous = clock_ms()
            gap = 0
            identifier = event["response"]["id"]
            if not re.fullmatch(r"resp_[a-f0-9]{32}", identifier) or event.get("response_id", identifier) != identifier:
                break
        elif kind == "response.output_text.delta":
            if (start is None or event.get("delta") != "fixture"
                    or event.get("item_id") != "msg_" + identifier[5:]):
                break
            current = clock_ms()
            gap = max(gap, current - previous)
            previous = current
            deltas += 1
        elif kind == "response.completed" and start is not None:
            end = clock_ms()
            gap = max(gap, end - previous)
            response = event["response"]
            if (response["id"] == identifier and response["status"] == "completed"
                    and response.get("model") == MODEL and response["usage"].get("input_tokens") == 1000
                    and response["usage"].get("output_tokens") == 1000 and response["usage"].get("total_tokens") == 2000
                    and deltas >= (360 if long_stream else 1)
                    and gap <= 35000 and (not long_stream or end - start >= 1800000)):
                return {"request_id": request_id or identifier, "start_ms": start, "end_ms": end,
                        "max_gap_ms": gap, "deltas": deltas}
            break
        elif kind in {"response.failed", "error", "response.incomplete"}:
            break
    raise RuntimeError("incomplete blue-green Responses stream")


def events(lines):
    for line in lines:
        if line.startswith(b"data:") and line[5:].strip() != b"[DONE]":
            yield line[5:].strip()


class Traffic:
    def __init__(self, host: str, key: str):
        address = IPv4Address(host)
        if not (address.is_loopback or any(address in network for network in BRIDGE_NETWORKS)):
            raise ValueError("expected internal fixture address")
        self.host = host
        self.headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}

    def stream(self, instance: str, long_stream=False) -> dict:
        label = ("fixture-long-sse-" if long_stream else "fixture-charge-") + secrets.token_hex(10)
        connection = HTTPConnection(self.host, 8080, timeout=35)
        try:
            connection.request("POST", PATH, json.dumps(request_body(label)), self.headers)
            reply = connection.getresponse()
            if reply.status != 200 or reply.getheader("X-Sub2API-Instance") != instance:
                raise RuntimeError("incorrect SSE route")
            return completed(events(reply), long_stream, "client:" + reply.getheader("X-Client-Request-ID"))
        finally:
            connection.close()

    def websocket(self, instance: str) -> dict:
        import websocket

        with socket.create_connection((self.host, 8080), timeout=35) as direct:
            client = websocket.create_connection(f"ws://{self.host}:8080{PATH}", header=self.headers, socket=direct,
                                                 suppress_origin=True, redirect_limit=0, timeout=35)
            try:
                if client.getstatus() != 101 or client.getheaders().get("x-sub2api-instance") != instance:
                    raise RuntimeError("incorrect WebSocket route")
                client.send(json.dumps({"type": "response.create", **request_body("fixture-long-ws")}))
                return completed(iter(client.recv, ""), True)
            finally:
                client.close(timeout=3)

    def http2(self, instance: str, long_stream=False) -> dict:
        label = "fixture-long-h2-" if long_stream else "fixture-h2-"
        payload = json.dumps(request_body(label + secrets.token_hex(10))).encode()
        with subprocess.Popen([
            "curl", "-q", "--noproxy", "*", "--fail", "--silent", "--no-buffer", "--max-time",
            "1900" if long_stream else "30", "--include",
            "--http2-prior-knowledge", "-H", "Authorization: " + self.headers["Authorization"],
            "-H", "Content-Type: application/json", "--data-binary", "@-", f"http://{self.host}:8082{PATH}",
        ], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as client:
            try:
                client.stdin.write(payload)
                client.stdin.close()
                if client.stdout.readline().strip() != b"HTTP/2 200":
                    raise RuntimeError("incorrect HTTP/2 status")
                headers = {}
                for line in client.stdout:
                    if not line.strip():
                        break
                    key, value = line.decode().split(":", 1)
                    headers[key.lower()] = value.strip()
                if headers.get("x-sub2api-instance") != instance:
                    raise RuntimeError("incorrect HTTP/2 route")
                record = completed(events(client.stdout), long_stream, "client:" + headers["x-client-request-id"])
                if client.wait(timeout=10):
                    raise RuntimeError("HTTP/2 stream interrupted")
                return record
            finally:
                if client.poll() is None:
                    client.kill()


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 9080), FixtureUpstream).serve_forever()
