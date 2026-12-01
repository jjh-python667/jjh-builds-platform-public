import hashlib
import hmac
from ipaddress import ip_address

from fastapi import HTTPException, Request


def client_hash(request: Request) -> str:
    host = request.client.host if request.client else ""
    if host in request.app.state.settings.trusted_proxies:
        forwarded = request.headers.get("X-Forwarded-For", "").partition(",")[0].strip()
        try:
            host = str(ip_address(forwarded))
        except ValueError:
            host = request.client.host
    salt = request.app.state.settings.ip_hash_salt.get_secret_value()
    return hashlib.sha256((salt + host).encode("utf-8")).hexdigest()


def require_api_key(request: Request):
    provided = request.headers.getlist("X-API-Key")
    expected = request.app.state.settings.api_key.get_secret_value().encode("utf-8")
    if len(provided) != 1 or not hmac.compare_digest(provided[0].encode("utf-8"), expected):
        raise HTTPException(status_code=401, detail="Unauthorized")
