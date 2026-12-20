"""A local proxy that lets a yt-dlp run of the downloader reach only internet addresses.

The downloader gives yt-dlp a link the user pasted, and the page behind it decides where yt-dlp goes next:
redirects, playlists, segments, keys. yt-dlp resolves names itself, so checking the link and the addresses in its
answer does not cover a redirect or a name that resolves differently the second time. So every yt-dlp run of the
downloader gets its own PublicProxy on 127.0.0.1 with a free port (yt-dlp --proxy), and all its http and https connections
go through it. The downloader keeps the rest on that path: formats over other protocols are dropped from the answer
(downloader.http_formats), and the download gets an answer without the page address, so it does not read the page
again (downloader.download_answer):
- it takes only CONNECT host:port (https; ports 80 and 443 only, CONNECT_PORTS, others get 403) and requests with a
  full http:// address (plain http); anything else gets 400;
- it resolves the name itself (addresses: the downloader's rule, downloader.host_addresses), answers 403 if the host
  is this computer or the local network or if any of its IPs is not public, and connects to an IP it has just
  checked, so a second DNS answer cannot lead anywhere else. After connecting, the peer address is checked again
  (peer_ok);
- when yt-dlp hands a download to ffmpeg (a segment of a video, HLS it does not read itself), it passes the proxy in
  the http_proxy variable, and ffmpeg uses it for http and for https;
- TLS is not opened here: yt-dlp or ffmpeg check the site's certificate end to end, as without a proxy;
- a plain http request goes out with Connection: close and the Host of its address, and its answer gets
  Connection: close, so one connection carries one request to one checked host;
- limits: at most MAX_CONNECTIONS connections at once, a request head of at most HEAD_MAX bytes with
  HEAD_SECONDS for each read, connecting within CONNECT_SECONDS, and a connection with no bytes either way
  for IDLE_SECONDS is closed. close() ends every connection: a proxy lives as long as its yt-dlp run.
refused counts the refused hosts and unreachable the hosts that did not resolve or answer, so the downloader can
say "local address" or "no network" instead of a generic yt-dlp error (to yt-dlp both look like an answer from
the proxy: 403 or 502).
"""

from __future__ import annotations

import logging
import selectors
import socket
import threading
import time
from typing import Callable
from urllib.parse import urlsplit

log = logging.getLogger("server.downloader")

HEAD_MAX = 64 * 1024
HEAD_SECONDS = 30.0
CONNECT_SECONDS = 20.0          # s for connecting to all IPs of a host together
CONNECT_EACH = 10.0             # s for one IP, so a dead first address leaves time for the next one
IDLE_SECONDS = 600.0
MAX_CONNECTIONS = 64
# Ports a CONNECT tunnel may open: the web's. A tunnel to another port of a public host could reach its mail or
# any other service, and no video site needs that.
CONNECT_PORTS = (80, 443)
CHUNK = 256 * 1024
# Headers of one hop: they describe this connection to the proxy, not the request to the site. Upgrade is dropped
# too: a plain http connection through the proxy does not switch to another protocol.
HOP_HEADERS = frozenset(("connection", "keep-alive", "proxy-connection", "proxy-authorization", "proxy-authenticate",
                         "te", "trailer", "upgrade"))
REASONS = {400: "Bad Request", 403: "Forbidden", 502: "Bad Gateway", 503: "Service Unavailable"}


class Refused(Exception):
    """The host is this computer or the local network."""


def _shut(sock: socket.socket | None) -> None:
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def _answer(sock: socket.socket, status: int) -> None:
    try:
        sock.sendall(f"HTTP/1.1 {status} {REASONS[status]}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                     .encode("ascii"))
    except OSError:
        pass


def read_head(sock: socket.socket, limit: int = HEAD_MAX) -> tuple[bytes, bytes] | None:
    """The head of an HTTP message up to and including the empty line, and the bytes read after it. None: the
    connection closed first or the head is longer than limit."""
    buf = b""
    while True:
        end = buf.find(b"\r\n\r\n")
        if end >= 0:
            return buf[:end + 4], buf[end + 4:]
        if len(buf) > limit:
            return None
        chunk = sock.recv(65536)
        if not chunk:
            return None
        buf += chunk


def authority(target: str) -> tuple[str, int]:
    """host and port of a CONNECT target: example.com:443, or an IPv6 address in brackets and a port. ValueError if
    it is not one."""
    if target.startswith("["):
        host, _, rest = target[1:].partition("]")
        if not rest.startswith(":"):
            raise ValueError(target)
        port = rest[1:]
    else:
        host, _, port = target.rpartition(":")
    if not host or not port.isdigit() or not 0 < int(port) < 65536 or any(c in host for c in "/@[] \t"):
        raise ValueError(target)
    return host, int(port)


def rewrite_request(head: bytes, target: str) -> bytes:
    """A request to the proxy (GET http://host/path HTTP/1.1) -> the request to the site (GET /path HTTP/1.1)
    without the headers of the hop to the proxy and with Connection: close. Host is the host of the address that
    was checked, never the client's own Host header."""
    lines = head.decode("latin-1").split("\r\n")
    method, _, version = lines[0].split(" ")
    u = urlsplit(target)
    path = (u.path or "/") + (f"?{u.query}" if u.query else "")
    out = [f"{method} {path} {version}", f"Host: {u.netloc}"]
    for line in lines[1:]:
        if not line:
            continue
        name = line.split(":", 1)[0].strip().lower()
        if name in HOP_HEADERS or name == "host":
            continue
        out.append(line)
    out += ["Connection: close", "", ""]
    return "\r\n".join(out).encode("latin-1")


def rewrite_answer(head: bytes) -> bytes:
    """The head of the site's answer with Connection: close instead of its own connection headers."""
    lines = head.decode("latin-1").split("\r\n")
    out = [lines[0]] + [x for x in lines[1:] if x and x.split(":", 1)[0].strip().lower() not in HOP_HEADERS]
    return "\r\n".join(out + ["Connection: close", "", ""]).encode("latin-1")


class PublicProxy:
    """One proxy on 127.0.0.1 for one yt-dlp run. addresses(host): the IPs to connect to, or None for a host that
    is refused; OSError when the name does not resolve. peer_ok(ip): the address of the connected peer is allowed."""

    def __init__(self, addresses: Callable[[str], list[str] | None], peer_ok: Callable[[str], bool] | None = None):
        if peer_ok is None:
            from .photos import public_ip     # not at the top: photos imports the downloader, which imports this

            peer_ok = public_ip
        self.addresses, self.peer_ok = addresses, peer_ok
        self.refused = 0
        self.unreachable = 0
        self.odd_port = 0
        self.closed = False
        self.lock = threading.Lock()
        self.socks: set[socket.socket] = set()
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self.server.bind(("127.0.0.1", 0))
            self.server.listen(32)
            self.server.settimeout(0.5)       # accept() wakes up to see close(): closing alone does not wake it on macOS
        except OSError:
            self.server.close()
            raise
        self.port = self.server.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self._accept, name="dl-proxy", daemon=True)
        self.thread.start()

    def __enter__(self) -> "PublicProxy":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        with self.lock:
            if self.closed:
                return
            self.closed = True
            socks = list(self.socks)
        for s in socks:
            _shut(s)          # the thread serving it notices and closes it
        self.thread.join(2)
        self.server.close()

    def _track(self, sock: socket.socket) -> bool:
        with self.lock:
            if self.closed:
                return False
            self.socks.add(sock)
            return True

    def _untrack(self, sock: socket.socket | None) -> None:
        if sock is None:
            return
        with self.lock:
            self.socks.discard(sock)
        try:
            sock.close()
        except OSError:
            pass

    def _accept(self) -> None:
        while not self.closed:
            try:
                client, _ = self.server.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            if not self.slots.acquire(blocking=False):
                _answer(client, 503)
                client.close()
                continue
            threading.Thread(target=self._serve, args=(client,), name="dl-proxy-conn", daemon=True).start()

    def _refuse(self, host: str) -> None:
        with self.lock:
            self.refused += 1
        log.warning("downloader: yt-dlp tried to reach this computer or the local network (%r), refused", host[:100])
        raise Refused(host)

    def _reach(self, host: str, port: int) -> socket.socket:
        """_open, counting a host that did not resolve or answer."""
        try:
            return self._open(host, port)
        except OSError:
            with self.lock:
                self.unreachable += 1
            raise

    def _open(self, host: str, port: int) -> socket.socket:
        """A connection to one of the checked IPs of host."""
        ips = self.addresses(host)
        if not ips:
            self._refuse(host)
        deadline = time.monotonic() + CONNECT_SECONDS
        err: OSError | None = None
        for ip in ips:
            if not self.peer_ok(ip):
                self._refuse(host)
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                sock = socket.create_connection((ip, port), min(left, CONNECT_EACH))
            except OSError as e:
                err = e
                continue
            try:
                peer = sock.getpeername()
                if not self.peer_ok(peer[0] if isinstance(peer, tuple) and peer else ""):
                    self._refuse(host)
            except BaseException:
                sock.close()
                raise
            return sock
        raise err or OSError("no address")

    def _serve(self, client: socket.socket) -> None:
        upstream = None
        answered = False
        try:
            if not self._track(client):
                return
            client.settimeout(HEAD_SECONDS)
            got = read_head(client)
            if got is None:
                return
            head, rest = got
            parts = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ")
            if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
                _answer(client, 400)
                return
            method, target, _ = parts
            if method == "CONNECT":
                try:
                    host, port = authority(target)
                except ValueError:
                    _answer(client, 400)
                    return
                if port not in CONNECT_PORTS:
                    with self.lock:
                        self.odd_port += 1
                    log.info("download proxy: a tunnel to port %d refused", port)
                    _answer(client, 403)
                    return
                upstream = self._reach(host, port)
                if not self._track(upstream):
                    return
                client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                answered = True
                if rest:
                    upstream.sendall(rest)
                self._relay(client, upstream, plain=False)
                return
            try:
                u = urlsplit(target)
                port = u.port or 80
            except ValueError:
                u, port = None, 0
            if u is None or u.scheme != "http" or not u.hostname or u.username or u.password:
                _answer(client, 400)
                return
            upstream = self._reach(u.hostname, port)
            if not self._track(upstream):
                return
            upstream.sendall(rewrite_request(head, target) + rest)
            answered = True
            self._relay(client, upstream, plain=True)
        except Refused:
            if not answered:
                _answer(client, 403)
        except (OSError, ValueError, UnicodeError):
            if not answered:
                _answer(client, 502)
        finally:
            self._untrack(upstream)
            self._untrack(client)
            self.slots.release()

    def _relay(self, client: socket.socket, upstream: socket.socket, plain: bool) -> None:
        """Bytes both ways until both sides are done or nothing moves for IDLE_SECONDS. plain: the first answer
        head from the site (after any 1xx) gets Connection: close."""
        sel = selectors.DefaultSelector()
        other = {client: upstream, upstream: client}
        for s in (client, upstream):
            s.settimeout(IDLE_SECONDS)       # sendall to a side that stopped reading cannot hang forever
            sel.register(s, selectors.EVENT_READ)
        pending = b"" if plain else None     # the answer head being collected, None once it went through
        last = time.monotonic()
        try:
            while sel.get_map():
                if self.closed:
                    return
                events = sel.select(timeout=5.0)
                if not events:
                    if time.monotonic() - last > IDLE_SECONDS:
                        return
                    continue
                for key, _ in events:
                    src = key.fileobj
                    dst = other[src]
                    data = src.recv(CHUNK)
                    last = time.monotonic()
                    if not data:
                        sel.unregister(src)
                        if src is upstream and pending:
                            dst.sendall(pending)
                        try:
                            dst.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                        if src is upstream:
                            return        # the site is done: the answer (or the tunnel) is over
                        continue
                    if src is upstream and pending is not None:
                        pending += data
                        data, pending = self._answer_head(pending)
                        if not data:
                            continue
                    dst.sendall(data)
        finally:
            sel.close()

    @staticmethod
    def _answer_head(buf: bytes) -> tuple[bytes, bytes | None]:
        """Bytes ready to send to yt-dlp and what is still collected (None once the final head went through).
        1xx heads go as they are; the first other head gets Connection: close."""
        out = b""
        while True:
            end = buf.find(b"\r\n\r\n")
            if end < 0:
                if len(buf) > HEAD_MAX:
                    raise ValueError("answer head too long")
                return out, buf
            head, buf = buf[:end + 4], buf[end + 4:]
            status = head.split(b" ", 2)[1:2]
            if status and status[0].startswith(b"1") and len(status[0]) == 3:
                out += head
                continue
            return out + rewrite_answer(head) + buf, None
