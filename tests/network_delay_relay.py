"""One-client Snapcast delivery-delay relay. Run --help for live arguments."""

import argparse
from collections import deque
import ipaddress
import select
import socket
import sys
import threading
import time
import unittest


def serve_one(listen, upstream_address, allowed_ips, delay_ms, max_queued_bytes, log=print):
    """Forward one admitted TCP client, delaying only server-to-client bytes."""
    if delay_ms < 0 or max_queued_bytes < 1 or not allowed_ips:
        raise ValueError("delay, queue cap and client allowlist must be valid")
    client, peer = listen.accept()
    with client:
        if peer[0] not in allowed_ips:
            return "client denied"
        with socket.create_connection(upstream_address, timeout=5) as upstream:
            client.setblocking(False)
            upstream.setblocking(False)
            to_client = deque()
            to_server = bytearray()
            queued = 0
            client_read = server_read = True
            client_write = server_write = True
            delay = delay_ms / 1000
            while client_read or server_read or to_client or to_server:
                now = time.monotonic()
                readable = ([client] if client_read else []) + ([upstream] if server_read else [])
                writable = ([upstream] if to_server and server_write else [])
                if to_client and to_client[0][0] <= now and client_write:
                    writable.append(client)
                timeout = max(0, to_client[0][0] - now) if to_client and client not in writable else None
                if not readable and not writable and timeout is None:
                    break
                try:
                    ready_read, ready_write, _ = select.select(readable, writable, [], timeout)
                    for source in ready_read:
                        chunk = source.recv(65536)
                        if source is upstream:
                            if chunk:
                                if queued + len(chunk) > max_queued_bytes:
                                    return "queue limit exceeded"
                                queued += len(chunk)
                                to_client.append((time.monotonic() + delay, memoryview(chunk)))
                                log(time.monotonic_ns(), "ingress", len(chunk), queued)
                            else:
                                server_read = False
                        elif chunk:
                            if len(to_server) + len(chunk) > max_queued_bytes:
                                return "queue limit exceeded"
                            to_server.extend(chunk)
                        else:
                            client_read = False
                    if upstream in ready_write:
                        del to_server[:upstream.send(to_server)]
                    if client in ready_write:
                        deadline, chunk = to_client[0]
                        sent = client.send(chunk)
                        queued -= sent
                        log(time.monotonic_ns(), "egress", sent, queued)
                        if sent == len(chunk):
                            to_client.popleft()
                        else:
                            to_client[0] = (deadline, chunk[sent:])
                    if not server_read and not to_client and client_write:
                        client.shutdown(socket.SHUT_WR)
                        client_write = False
                    if not client_read and not to_server and server_write:
                        upstream.shutdown(socket.SHUT_WR)
                        server_write = False
                except OSError:
                    return "disconnected"
            return "disconnected"


class RelaySelfTest(unittest.TestCase):
    def run_pair(self, chunks, cap, delay_ms):
        upstream = socket.socket()
        upstream.bind(("127.0.0.1", 0))
        upstream.listen(1)
        listen = socket.socket()
        listen.bind(("127.0.0.1", 0))
        listen.listen(1)
        result = []
        received = []
        events = []
        first_ingress = threading.Event()

        def record(*event):
            events.append(event)
            if event[1] == "ingress":
                first_ingress.set()

        def fake_upstream():
            with upstream:
                conn, _ = upstream.accept()
                with conn:
                    conn.settimeout(2)
                    received.append(conn.recv(4))
                    conn.sendall(chunks[0])
                    if len(chunks) > 1:
                        if not first_ingress.wait(2):
                            return
                        conn.sendall(chunks[1])
                    time.sleep(0.3)

        def relay():
            result.append(serve_one(listen, upstream.getsockname(), {"127.0.0.1"}, delay_ms, cap, record))

        producer = threading.Thread(target=fake_upstream)
        worker = threading.Thread(target=relay)
        producer.start()
        worker.start()
        try:
            with socket.create_connection(listen.getsockname(), timeout=2) as client:
                client.settimeout(2)
                client.sendall(b"ping")
                start = time.monotonic()
                data = bytearray()
                while len(data) < sum(map(len, chunks)):
                    chunk = client.recv(65536)
                    if not chunk:
                        break
                    data.extend(chunk)
                elapsed = time.monotonic() - start
        finally:
            producer.join(3)
            worker.join(3)
            listen.close()
        self.assertFalse(producer.is_alive())
        self.assertFalse(worker.is_alive())
        self.assertEqual(received, [b"ping"])
        return bytes(data), elapsed, result[0], events

    def test_delay_order_and_disconnect(self):
        data, elapsed, reason, events = self.run_pair([b"first|", b"second|third"], 1024, 100)
        self.assertEqual(data, b"first|second|third")
        ingress = [event for event in events if event[1] == "ingress"]
        egress = [event for event in events if event[1] == "egress"]
        self.assertEqual([event[2] for event in ingress], [6, 12])
        self.assertEqual([event[2] for event in egress], [6, 12])
        for arrival, delivery in zip(ingress, egress):
            self.assertGreaterEqual((delivery[0] - arrival[0]) / 1e9, 0.08)
            self.assertLess((delivery[0] - arrival[0]) / 1e9, 0.8)
        self.assertLess(elapsed, 0.8)
        self.assertEqual(reason, "disconnected")

    def test_queue_cap(self):
        data, _, reason, events = self.run_pair([b"abcde", b"fghij"], 8, 1000)
        self.assertEqual(data, b"")
        self.assertEqual(reason, "queue limit exceeded")
        self.assertEqual([event[2:] for event in events], [(5, 5)])

    def test_allowlist_denies_before_upstream_connect(self):
        with socket.create_server(("127.0.0.1", 0)) as listen:
            result = []
            worker = threading.Thread(target=lambda: result.append(
                serve_one(listen, ("127.0.0.1", 1), {"192.0.2.1"}, 10, 16, lambda *_: None)))
            worker.start()
            with socket.create_connection(listen.getsockname(), timeout=2) as client:
                client.settimeout(2)
                self.assertEqual(client.recv(1), b"")
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(result, ["client denied"])


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        unittest.main(argv=sys.argv[:1])
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--bind-host", required=True, help="explicit IPv4 listener address")
        parser.add_argument("--bind-port", required=True, type=int)
        parser.add_argument("--upstream-host", required=True)
        parser.add_argument("--upstream-port", required=True, type=int)
        parser.add_argument("--allow-client-ip", required=True, action="append", help="exact admitted IPv4 address")
        parser.add_argument("--delay-ms", required=True, type=int)
        parser.add_argument("--max-queued-bytes", required=True, type=int)
        args = parser.parse_args()
        try:
            bind_ip = str(ipaddress.IPv4Address(args.bind_host))
            allowed = {str(ipaddress.IPv4Address(ip)) for ip in args.allow_client_ip}
        except ipaddress.AddressValueError as exc:
            parser.error(str(exc))
        if not (1 <= args.bind_port <= 65535 and 1 <= args.upstream_port <= 65535):
            parser.error("ports must be 1..65535")
        if args.delay_ms < 0 or args.max_queued_bytes < 1:
            parser.error("delay must be nonnegative and queue cap positive")
        with socket.create_server((bind_ip, args.bind_port), family=socket.AF_INET, backlog=1) as listen:
            try:
                reason = serve_one(listen, (args.upstream_host, args.upstream_port), allowed,
                                   args.delay_ms, args.max_queued_bytes)
            except OSError:
                sys.exit(1)
        sys.exit(0 if reason == "disconnected" else 1)
