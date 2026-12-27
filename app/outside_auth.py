"""Outside access through the VPS: the print server's admin page checks the Pocket ID token itself.

When the print server is published to the internet, a public VPS (Caddy with oauth2-proxy
signing in through Pocket ID) sends requests home through a WireGuard tunnel to
a gateway container, which NATs them onto the LAN. To the print server every such request
comes from the gateway's LAN address. Those requests must carry a Pocket ID ID
token in ``Authorization: Bearer``: signature against Pocket ID's keys, issuer,
audience, expiry, and the user in the print server's group. 401, 403, or 503 when Pocket ID
can't be reached; never let through. Every other LAN address works as before,
and the admin page's own login still follows.

Settings: /etc/printserver/outside-auth.conf (root:printserver 0640: the admin page reads it
and can't change it), written from the Proxmox host only, never from a web page::

    GATEWAY_IP=192.168.1.40
    ISSUER=https://id.example.com
    AUDIENCE=<client ID of the VPS's oauth2-proxy in Pocket ID>
    GROUP=printserver
    JWKS_URL=...   optional; Pocket ID's jwks_uri when not ISSUER/.well-known/jwks.json

No file: the print server isn't published, nothing is checked. A file with a missing or
bad setting: load() raises and the admin page doesn't start.
"""

from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass

try:  # Debian's python3-jwt and python3-cryptography; needed only once the file exists
    import jwt
    from jwt import PyJWKClient
except ImportError:  # pragma: no cover
    jwt = None

LOOPBACK = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}


def conf_path() -> str:
    return os.environ.get("PRINTSERVER_OUTSIDE_AUTH_CONF") or "/etc/printserver/outside-auth.conf"


@dataclass
class OutsideAuth:
    gateway_ip: str
    issuer: str
    audience: str
    group: str
    jwks: object  # jwt.PyJWKClient


def load(path: str | None = None) -> OutsideAuth | None:
    path = path or conf_path()
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return None
    c: dict[str, str] = {}
    for line in text.splitlines():
        m = re.match(r"^\s*([A-Z_]+)\s*=\s*(.*?)\s*$", line)
        if m:
            c[m.group(1)] = m.group(2)
    if jwt is None:
        raise ValueError(f"{path} exists, but PyJWT is not installed (apt install python3-jwt python3-cryptography)")
    for k in ("GATEWAY_IP", "ISSUER", "AUDIENCE", "GROUP"):
        if not c.get(k):
            raise ValueError(f"{path}: {k} is missing")
    try:
        # As Caddy writes it: FD00::0:1 would otherwise never match, and nothing would be checked.
        gateway = str(ipaddress.ip_address(c["GATEWAY_IP"].removeprefix("::ffff:")))
    except ValueError:
        raise ValueError(f"{path}: GATEWAY_IP is not an IP address") from None
    issuer = c["ISSUER"].rstrip("/")
    if not issuer.startswith("https://"):
        raise ValueError(f"{path}: ISSUER must be https")
    # Keys cached an hour; an unknown key ID fetches them again at once.
    jwks = jwt.PyJWKClient(c.get("JWKS_URL") or f"{issuer}/.well-known/jwks.json",
                       cache_keys=True, lifespan=3600, timeout=10)
    return OutsideAuth(gateway, issuer, c["AUDIENCE"], c["GROUP"], jwks)


def client_ip(remote_addr: str, headers) -> str:
    """The socket's address, or behind the container's Caddy (which replaces
    any X-Forwarded-For a client sends) the last X-Forwarded-For entry."""
    if remote_addr in LOOPBACK:
        xff = [p.strip() for p in (headers.get("X-Forwarded-For") or "").split(",") if p.strip()]
        if xff:
            return xff[-1].removeprefix("::ffff:")
    return remote_addr.removeprefix("::ffff:")


def check(cfg: OutsideAuth | None, remote_addr: str, headers):
    """None: carry on. {'user': {...}}: came through the gateway, token good.
    (status, message): answer with that instead. Blocking (it may fetch
    Pocket ID's keys): call it from a thread in async code."""
    if cfg is None or client_ip(remote_addr, headers) != cfg.gateway_ip:
        return None
    m = re.match(r"^Bearer\s+(\S+)$", headers.get("Authorization") or "", re.I)
    if not m:
        return 401, "Sign-in through Pocket ID required"
    token = m.group(1)
    try:
        key = cfg.jwks.get_signing_key_from_jwt(token)
    except jwt.PyJWKClientError as exc:
        # Pocket ID's keys couldn't be fetched (refused, timed out: PyJWKClientConnectionError
        # from PyJWT 2.8, "Fail to fetch data" before it) or weren't a key set: never let through.
        text = str(exc)
        if (type(exc).__name__ == "PyJWKClientConnectionError" or text.startswith("Fail to fetch data")
                or text.startswith("The JWKS endpoint")):
            return 503, "Cannot reach Pocket ID to check the sign-in"
        return 401, "Pocket ID sign-in is not valid"
    except jwt.PyJWTError:
        return 401, "Pocket ID sign-in is not valid"
    try:
        # The issuer is checked here rather than by PyJWT, which takes only one
        # before 2.9 (Debian 12 and Ubuntu 24.04 have older ones).
        claims = jwt.decode(
            token, key.key,
            algorithms=["RS256", "ES256", "EdDSA"],
            audience=cfg.audience,
            leeway=30,
            options={"require": ["sub", "exp", "iat", "iss"]},
        )
    except jwt.PyJWTError:
        return 401, "Pocket ID sign-in is not valid"
    if claims.get("iss") not in (cfg.issuer, cfg.issuer + "/"):
        return 401, "Pocket ID sign-in is not valid"
    groups = claims.get("groups") if isinstance(claims.get("groups"), list) else []
    if cfg.group not in groups:
        return 403, "Not in the print server's Pocket ID group"
    return {"user": {"sub": claims["sub"], "email": claims.get("email"),
                     "name": claims.get("name") or claims.get("preferred_username")}}


def info(cfg: OutsideAuth | None) -> dict | None:
    """What Settings shows, read-only: None when the print server isn't published."""
    if cfg is None:
        return None
    return {"gateway_ip": cfg.gateway_ip, "group": cfg.group, "issuer": cfg.issuer}
