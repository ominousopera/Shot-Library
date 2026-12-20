"""How the Claude bridge recognizes this service.

The bridge calls 127.0.0.1:<port> without sign-in. When our service is not running, any program on the Mac,
including one from another user account, can take this port and answer the bridge anything.
So that the bridge can tell our service apart, the service has its own key: 32 random bytes in the file
data/service.key with permissions 0600. The key is created on the first start and never changes. If the file is
left empty or damaged, or is gone while the data folder already holds user.db from earlier starts, a new key is
made and the bridge installer must be run again: the log says so.

The key itself never goes over the network. The bridge sends a random number (nonce) in
GET /api/health?nonce=…, the service answers with HMAC-SHA256 of its port and this number (port_proof) and
reports the port (port). The bridge knows the key from its settings (the installer writes them after reading
this file) and checks the answer against the port it connected to itself. Another program on the port does not
know the key and cannot give a matching answer. Forwarding the number to our service on another port and
returning its answer does not help either: the service signs the port its socket listens on (not the Host
header), and the signature will not match.
The port is taken from the socket address, not from the settings, so that the signature
stays true when the server is started with --port.

It does not protect against a program running under the user's own account: such a program reads both data/
and the bridge settings. That is not the goal: such a program can do anything anyway.
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import logging
import os
import re
from pathlib import Path

log = logging.getLogger("server.identity")

KEY_FILE = "service.key"
NONCE_RE = re.compile(r"[0-9a-f]{32,64}")
PORT_LABEL = b"shot-library-health-port:"
KEY_RE = re.compile(rb"[0-9a-f]{64}")


def key_path(data_dir: Path) -> Path:
    return data_dir / KEY_FILE


def _parse(raw: bytes) -> bytes | None:
    raw = raw.strip()
    return bytes.fromhex(raw.decode("ascii")) if KEY_RE.fullmatch(raw) else None


def load_or_create(data_dir: Path, used_before: bool = False) -> bytes | None:
    """Service key; created (0600) if there is no file, made again if the file is empty or damaged (a process
    died between creating the file and writing the key). If the data folder is not writable: None.
    The service runs, but a bridge with a key in its settings will not recognize it and will say so.
    used_before: the data folder already held user.db when the service opened it. A missing key is then a lost
    one, not a first start, and the log says the bridge installer must be run again."""
    p = key_path(data_dir)
    try:
        raw = p.read_bytes()
    except FileNotFoundError:
        return _write(p, damaged=False, lost=used_before)
    except OSError as e:
        log.warning("service key %s can't be read: %s. Check the permissions of the data folder.", p, e)
        return None
    key = _parse(raw)
    if key is None:
        return _write(p, damaged=True)
    if p.stat().st_mode & 0o077:
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
    return key


def _write(p: Path, damaged: bool, lost: bool = False) -> bytes | None:
    """Writes a new key under an exclusive lock on the file itself. Two services starting at once take turns:
    the second one finds the key the first one wrote and uses it. A process that dies while writing releases
    the lock, and the next start finds the file incomplete and writes it again."""
    try:
        fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as e:
        log.warning("service key %s can't be written: %s. Check the permissions of the data folder.", p, e)
        return None
    with os.fdopen(fd, "r+b") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX)
        except OSError:
            pass              # a file system without locks: written without one
        try:
            key = _parse(f.read())
            if key is not None:
                return key        # another process has just written it
            key = os.urandom(32)
            f.seek(0)
            f.truncate()
            f.write(key.hex().encode("ascii") + b"\n")
            f.flush()
            os.fsync(f.fileno())
            os.fchmod(f.fileno(), 0o600)
        except OSError as e:
            log.warning("service key %s can't be written: %s. Check the permissions of the data folder.", p, e)
            return None
    if damaged or lost:
        log.warning("service key %s was %s, so the service made a new one. Press Update in Settings (or run sh "
                    "mcp/setup.sh in the project folder) so the Claude bridge gets the new key, then quit Claude with "
                    "Cmd+Q and open it again (in Claude Code in Terminal, start a new session).",
                    p, "empty or damaged" if damaged else "missing")
    return key


def port_proof(key: bytes, port: int, nonce: str) -> str:
    """Signature of the port and the number: "shot-library-health-port:<port>:<nonce>"."""
    return hmac.new(key, PORT_LABEL + f"{int(port)}:{nonce}".encode("ascii"), hashlib.sha256).hexdigest()
