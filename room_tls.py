"""Local room certificate and a single-port HTTP/HTTPS asyncio listener."""
import asyncio
import fcntl
import hashlib
import ipaddress
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys
import tempfile


def _names(addresses):
    names = set()
    targets = list(addresses) + ["127.0.0.1", "::1", "localhost"]
    for value in targets:
        value = str(value).rstrip(".")
        try:
            address = ipaddress.ip_address(value)
            if not address.is_unspecified and "%" not in value:
                names.add(("IP", str(address)))
            continue
        except ValueError:
            pass
        if not value or len(value) > 253:
            continue
        labels = value.lower().split(".")
        if all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels):
            names.add(("DNS", ".".join(labels)))
    return sorted(names)


def make_context(addresses):
    """Return (server SSLContext, printable SHA-256 fingerprint). No system trust changes."""
    sans = _names(addresses)
    directory = Path.home() / "Library" / "Application Support" / "local.macroomaudio.demo" / "TLS"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = hashlib.sha256(repr(sans).encode("ascii")).hexdigest()[:24]
    bundle = directory / ("room-" + stamp + ".pem")
    openssl = "/usr/bin/openssl"
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.set_alpn_protocols(["http/1.1"])
    with (directory / "create.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        fresh = bundle.is_file() and subprocess.run(
            [openssl, "x509", "-checkend", "86400", "-noout", "-in", str(bundle)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5).returncode == 0
        if fresh:
            try:
                context.load_cert_chain(str(bundle))
            except (OSError, ssl.SSLError):
                fresh = False
        if not fresh:
            with tempfile.TemporaryDirectory(prefix=".generate-", dir=directory) as temp:
                tmp = Path(temp)
                config = tmp / "request.cnf"
                rows = [f"{kind}.{i} = {name}" for i, (kind, name) in enumerate(sans, 1)]
                config.write_text(
                    "[req]\nprompt = no\ndistinguished_name = subject\nx509_extensions = ext\n"
                    "[subject]\nCN = Mac Room Audio\n[ext]\nbasicConstraints = critical,CA:FALSE\n"
                    "extendedKeyUsage = serverAuth\n"
                    "subjectAltName = @sans\n[sans]\n" + "\n".join(rows) + "\n", encoding="ascii")
                cert, key = tmp / "certificate.pem", tmp / "key.pem"
                proc = subprocess.run(
                    [openssl, "req", "-new", "-x509", "-newkey", "rsa:2048", "-sha256",
                     "-nodes", "-days", "365", "-config", str(config),
                     "-out", str(cert), "-keyout", str(key)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30)
                if proc.returncode:
                    raise OSError("Room certificate generation failed: " + proc.stderr.decode(errors="replace")[-250:])
                combined = tmp / "room.pem"
                with os.fdopen(os.open(combined, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
                    f.write(cert.read_bytes() + key.read_bytes())
                context.load_cert_chain(str(combined))
                os.replace(combined, bundle)
        text = bundle.read_text(encoding="ascii").split("-----END CERTIFICATE-----")[0] + "-----END CERTIFICATE-----"
        digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(text)).hexdigest().upper()
    return context, ":".join(digest[i:i+2] for i in range(0, len(digest), 2))


class _MixedServer:
    def __init__(self, listener, handle, context):
        self.sockets = (listener,)
        self.listener = listener
        self.handle = handle
        self.context = context
        self.loop = asyncio.get_running_loop()
        self.closing = False
        self.last_tls_notice = float('-inf')
        self.setups = set()
        self.clients = set()
        self.transports = set()
        self.accept = self.loop.create_task(self._accept())

    async def _accept(self):
        while True:
            sock, _ = await self.loop.sock_accept(self.listener)
            if len(self.setups) + len(self.clients) >= 64:
                sock.close()
                continue
            sock.setblocking(False)
            task = self.loop.create_task(self._connect(sock))
            self.setups.add(task)
            task.add_done_callback(self.setups.discard)

    async def _first(self, sock):
        try:
            return sock.recv(1, socket.MSG_PEEK)
        except BlockingIOError:
            pass
        ready = self.loop.create_future()

        def readable():
            if not ready.done():
                ready.set_result(None)

        fd = sock.fileno()
        self.loop.add_reader(fd, readable)
        try:
            await asyncio.wait_for(ready, timeout=4)
            return sock.recv(1, socket.MSG_PEEK)
        finally:
            self.loop.remove_reader(fd)

    async def _connect(self, sock):
        transport = None
        tls = False
        peer = sock.getpeername()[0]
        try:
            first = await self._first(sock)
            if not first or self.closing:
                return
            # Modern TLS starts with a handshake record (0x16); room HTTP requests use GET or POST.
            tls = first == b"\x16"
            if not tls and first not in (b"G", b"P"):
                return
            reader = asyncio.StreamReader(limit=16_384)
            protocol = asyncio.StreamReaderProtocol(reader)
            args = {"ssl": self.context, "ssl_handshake_timeout": 5} if tls else {}
            transport, _ = await self.loop.connect_accepted_socket(lambda: protocol, sock, **args)
            if self.closing:
                transport.abort()
                return
            self.transports.add(transport)
            writer = asyncio.StreamWriter(transport, protocol, reader, self.loop)
            # Keep a strong reader reference throughout the connection.
            client = self.loop.create_task(self._run_client(reader, writer, transport))
            self.clients.add(client)
            client.add_done_callback(self.clients.discard)
        except (OSError, asyncio.TimeoutError) as exc:
            if tls and self.loop.time() - self.last_tls_notice > 10:
                self.last_tls_notice = self.loop.time()
                print(f"HTTPS handshake from {peer} did not finish ({type(exc).__name__}). "
                      "Check the local room certificate prompt in that browser.", file=sys.stderr, flush=True)
            if transport is not None:
                transport.abort()
        finally:
            if transport is None:
                sock.close()

    async def _run_client(self, reader, writer, transport):
        try:
            await self.handle(reader, writer)
        finally:
            self.transports.discard(transport)
            writer.close()

    def close(self):
        if self.closing:
            return
        self.closing = True
        self.accept.cancel()
        self.listener.close()
        for task in tuple(self.setups) + tuple(self.clients):
            task.cancel()
        for transport in tuple(self.transports):
            transport.abort()

    async def wait_closed(self):
        await asyncio.gather(self.accept, *self.setups, *self.clients, return_exceptions=True)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.close()
        await self.wait_closed()


async def serve_mixed(room_handle, host, port, ssl_context):
    """Serve HTTP, HTTPS, WS and WSS on one TCP listener."""
    results = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    family, kind, protocol, _, address = results[0]
    sock = socket.socket(family, kind, protocol)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(address)
        sock.listen(64)
        sock.setblocking(False)
        return _MixedServer(sock, room_handle, ssl_context)
    except BaseException:
        sock.close()
        raise
