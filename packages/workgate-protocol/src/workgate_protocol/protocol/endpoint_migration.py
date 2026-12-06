"""Validation, wire models, and mutual identity proof for executor endpoint migration."""

import hashlib
import hmac
import json
import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .ids import ExecutorId

EXECUTOR_ENDPOINT_PROOF_PATH = "/executor/v1/endpoint-proof"
EXECUTOR_CAPABILITY_ENDPOINT_MIGRATION = "endpoint-migration.v1"

_ENDPOINT_PROOF_DOMAIN = "workgate-executor-endpoint-v1"
_HOST_RE = re.compile(r"^[a-z0-9.-]+$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def https_origin(value: str) -> str:
    """Validate and normalize one strict HTTPS origin without credentials or path."""
    if not isinstance(value, str) or not value or len(value) > 512:
        raise ValueError("executor migration requires an HTTPS origin")
    if (
        not value.isascii()
        or any(ch.isspace() or ord(ch) < 33 for ch in value)
        or "\\" in value
    ):
        raise ValueError("executor migration requires an HTTPS origin")
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or "?" in value
        or "#" in value
        or "%" in parsed.netloc
        or parsed.port == 0
    ):
        raise ValueError(
            "executor migration requires an HTTPS origin without credentials or path"
        )
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    elif _HOST_RE.fullmatch(host) is None:
        raise ValueError("invalid executor migration host")
    port = parsed.port
    port_suffix = f":{port}" if port not in {None, 443} else ""
    return f"https://{host}{port_suffix}"


def valid_proof_field(value: object) -> bool:
    """Return whether a nonce or HMAC proof is a 64-char lowercase hex string."""
    return isinstance(value, str) and _HEX64_RE.fullmatch(value) is not None


def endpoint_identity_proof(
    verifier: str,
    executor_id: str,
    origin: str,
    nonce: str,
    role: Literal["executor", "control"],
) -> str:
    """Return an HMAC-SHA256 mutual identity proof keyed by the credential verifier."""
    message = json.dumps(
        [_ENDPOINT_PROOF_DOMAIN, role, executor_id, origin, nonce],
        separators=(",", ":"),
    ).encode("utf-8")
    return hmac.new(
        verifier.encode("utf-8"), message, hashlib.sha256
    ).hexdigest()


class ExecutorEndpointProofRequest(BaseModel):
    """Unauthenticated proof challenge proving executor identity before bearer use."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    executor_id: ExecutorId
    origin: str = Field(min_length=1, max_length=512)
    nonce: str = Field(min_length=64, max_length=64)
    proof: str = Field(min_length=64, max_length=64)

    @field_validator("origin")
    @classmethod
    def _validate_origin(cls, value: str) -> str:
        return https_origin(value)

    @field_validator("nonce", "proof")
    @classmethod
    def _validate_hex64(cls, value: str) -> str:
        if not valid_proof_field(value):
            raise ValueError("proof fields must be 64-character lowercase hex")
        return value


class ExecutorEndpointProofResponse(BaseModel):
    """Control proof response demonstrating possession of the enrolled verifier."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    proof: str = Field(min_length=64, max_length=64)

    @field_validator("proof")
    @classmethod
    def _validate_hex64(cls, value: str) -> str:
        if not valid_proof_field(value):
            raise ValueError("proof must be 64-character lowercase hex")
        return value


class ExecutorEndpointMigrationOffer(BaseModel):
    """Authenticated control offer directing an executor to verify and migrate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    target: str = Field(min_length=1, max_length=512)
    executor_id: ExecutorId

    @field_validator("target")
    @classmethod
    def _validate_target(cls, value: str) -> str:
        return https_origin(value)
