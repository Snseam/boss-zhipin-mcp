import hashlib
import hmac
import re
import time
from typing import Literal

from fastmcp.server.auth import AccessToken, TokenVerifier
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.responses import Response

Scope = Literal["read", "write", "browser", "contact", "admin"]
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43,128}")


class ClientGrant(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    client_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    scopes: list[Scope] = Field(min_length=1)
    expires_at: int = Field(gt=0)


GRANTS = TypeAdapter(list[ClientGrant])


def parse_grants(raw):
    try:
        grants = GRANTS.validate_json(raw)
    except ValueError:
        raise ValueError(
            "Invalid client policy. Check clients.json or BOSS_CLIENTS_JSON fields."
        ) from None
    for field in ("client_id", "sha256"):
        if len({getattr(grant, field) for grant in grants}) != len(grants):
            raise ValueError(
                "Duplicate identity in clients.json. Use a unique ID and token per client."
            )
    return grants


def read_grants(path):
    try:
        return parse_grants(path.read_bytes())
    except OSError:
        raise ValueError("Cannot read clients.json. Check file access.") from None


class SecureTransport:
    def __init__(self, app, *, edge_host=None):
        self.app = app
        self.edge_host = edge_host

    def _secure(self, scope, headers):
        if self.edge_host is None:
            return scope["scheme"] == "https"
        if scope["method"] == "GET" and scope["path"] == "/healthz":
            return not headers.getlist("authorization")
        hosts = headers.getlist("host")
        return (
            len(hosts) == 1
            and hosts[0].lower() in (self.edge_host, f"{self.edge_host}:443")
            and headers.getlist("x-forwarded-proto") == ["https"]
        )

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            if not self._secure(scope, headers) or headers.getlist("origin"):
                return await Response(status_code=403)(scope, receive, send)
            if scope.get("query_string") or len(headers.getlist("authorization")) > 1:
                return await Response(status_code=400)(scope, receive, send)
        await self.app(scope, receive, send)


class ClientVerifier(TokenVerifier):
    def __init__(self, path, *, edge_host=None, policy=None):
        super().__init__()
        self.path = path
        self.edge_host = edge_host
        self._cached_raw: bytes | None = None
        self._cached_grants = None
        if edge_host is None:
            self._load_grants()
        else:
            self.grants = parse_grants(policy or "")
            if not any(
                g.expires_at > time.time() and "read" in g.scopes for g in self.grants
            ):
                raise ValueError("Set BOSS_CLIENTS_JSON with an unexpired read grant.")

    def _load_grants(self):
        try:
            raw = self.path.read_bytes()
        except OSError:
            self._cached_raw = self._cached_grants = None
            raise ValueError("Cannot read clients.json. Check file access.") from None
        if raw == self._cached_raw and self._cached_grants is not None:
            return self._cached_grants
        try:
            grants = parse_grants(raw)
        except ValueError:
            self._cached_raw = self._cached_grants = None
            raise
        self._cached_raw = raw
        self._cached_grants = grants
        return grants

    def get_middleware(self):
        return [
            Middleware(SecureTransport, edge_host=self.edge_host),
            *super().get_middleware(),
        ]

    async def verify_token(self, token):
        if not _TOKEN_RE.fullmatch(token):
            return None
        digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        try:
            grants = self.grants if self.edge_host is not None else self._load_grants()
        except ValueError:
            return None
        now = time.time()
        for grant in grants:
            if hmac.compare_digest(grant.sha256, digest) and now < grant.expires_at:
                return AccessToken(
                    token=token,
                    client_id=grant.client_id,
                    subject=grant.client_id,
                    scopes=grant.scopes,
                    expires_at=grant.expires_at,
                    claims={"credential_id": digest},
                )
        return None
