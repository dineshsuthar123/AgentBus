"""Resolve RS256 verification keys from the configured identity provider."""

from __future__ import annotations

import json
from threading import Lock
from time import monotonic
from typing import Callable
from urllib.parse import urlsplit

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey

_MAX_DOCUMENT = 64 * 1024
_MAX_KEYS = 32
_FETCH_SECONDS = 4.0
_PRIVATE_RSA_FIELDS = {"d", "p", "q", "dp", "dq", "qi", "oth"}


def key_id(value: object) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= 256 and all(33 <= ord(char) <= 126 for char in value)


def check_token_lifetime(claims: dict, maximum_seconds: int = 3600) -> None:
    issued, expires = claims["iat"], claims["exp"]
    if type(issued) is not int or type(expires) is not int or not 0 < expires - issued <= maximum_seconds or issued < 0:
        raise jwt.InvalidTokenError("Invalid signed token lifetime")
    if "nbf" in claims and (type(claims["nbf"]) is not int or not 0 <= claims["nbf"] < expires):
        raise jwt.InvalidTokenError("Invalid signed token validity start")


def _unique_object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise jwt.InvalidTokenError("Ambiguous signing key document")
        result[name] = value
    return result


class SigningKeys:
    """Bounded, issuer-specific key cache with serialized refresh."""

    def __init__(
        self, url: str, *, lifetime: float = 120, refresh_interval: float = 1,
        clock: Callable[[], float] = monotonic,
    ):
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
            raise ValueError("Configure a trusted JWKS endpoint")
        if not 0 < refresh_interval < lifetime <= 120:
            raise ValueError("Invalid JWKS refresh bounds")
        self.url = url
        self._clock = clock
        self._lifetime = lifetime
        self._refresh_interval = refresh_interval
        self._snapshot: tuple[float, dict[str, RSAPublicKey]] = (float("-inf"), {})
        self._next_refresh = float("-inf")
        self._refresh_lock = Lock()

    def key(self, kid: str) -> RSAPublicKey:
        if not key_id(kid):
            raise jwt.InvalidTokenError("Invalid signing key identifier")
        current = self._cached(kid)
        if current is not None:
            return current
        if not self._refresh_lock.acquire(timeout=_FETCH_SECONDS + 1):
            raise jwt.InvalidTokenError("Signing keys temporarily unavailable")
        try:
            current = self._cached(kid)
            if current is not None:
                return current
            now = self._clock()
            if now < self._next_refresh:
                raise jwt.InvalidTokenError("Signing key is unavailable")
            try:
                keys = self._fetch()
            finally:
                self._next_refresh = self._clock() + self._refresh_interval
            self._snapshot = (self._clock() + self._lifetime, keys)
            if kid not in keys:
                raise jwt.InvalidTokenError("Signing key is unavailable")
            return keys[kid]
        finally:
            self._refresh_lock.release()

    def _cached(self, kid: str) -> RSAPublicKey | None:
        expiry, keys = self._snapshot
        return keys.get(kid) if self._clock() < expiry else None

    def _fetch(self) -> dict[str, RSAPublicKey]:
        deadline = monotonic() + _FETCH_SECONDS
        try:
            payload = bytearray()
            headers = {"Accept": "application/jwk-set+json, application/json", "Accept-Encoding": "identity"}
            with httpx.Client(timeout=_FETCH_SECONDS, follow_redirects=False, trust_env=False) as client:
                with client.stream("GET", self.url, headers=headers) as response:
                    response.raise_for_status()
                    media = response.headers.get("content-type", "").partition(";")[0].strip().lower()
                    if media not in {"application/jwk-set+json", "application/json"} or response.headers.get("content-encoding", "identity").lower() != "identity":
                        raise jwt.InvalidTokenError("Unsupported signing key document format")
                    for chunk in response.iter_raw():
                        if len(payload) + len(chunk) > _MAX_DOCUMENT or monotonic() > deadline:
                            raise jwt.InvalidTokenError("Signing key document exceeds limits")
                        payload.extend(chunk)
            return self._parse(json.loads(payload, object_pairs_hook=_unique_object))
        except (httpx.HTTPError, OSError, ValueError, TypeError, RecursionError, OverflowError) as exc:
            raise jwt.InvalidTokenError("Signing keys temporarily unavailable") from exc

    @staticmethod
    def _parse(document: object) -> dict[str, RSAPublicKey]:
        entries = document.get("keys") if isinstance(document, dict) else None
        if not isinstance(entries, list) or len(entries) > _MAX_KEYS:
            raise jwt.InvalidTokenError("Invalid signing key document")
        keys: dict[str, RSAPublicKey] = {}
        for entry in entries:
            if not isinstance(entry, dict):
                raise jwt.InvalidTokenError("Invalid signing key document")
            if entry.get("kty") != "RSA" or entry.get("use") not in (None, "sig") or entry.get("alg") not in (None, "RS256"):
                continue
            kid = entry.get("kid")
            if kid is None:
                continue
            if not key_id(kid) or kid in keys or _PRIVATE_RSA_FIELDS.intersection(entry):
                raise jwt.InvalidTokenError("Invalid or ambiguous signing key")
            if entry.get("key_ops") not in (None, ["verify"]):
                continue
            n, e = entry.get("n"), entry.get("e")
            if not isinstance(n, str) or len(n) > 1400 or not isinstance(e, str) or len(e) > 12:
                raise jwt.InvalidTokenError("Invalid signing key parameters")
            key = jwt.PyJWK.from_dict({"kty": "RSA", "n": n, "e": e}, algorithm="RS256").key
            if not isinstance(key, RSAPublicKey) or not 2048 <= key.key_size <= 8192:
                raise jwt.InvalidTokenError("Unsupported signing key length")
            keys[kid] = key
        # An empty set explicitly retires every key.
        return keys
