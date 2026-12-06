"""Durable executor endpoint migration state, recovery, and selection."""

import asyncio
import logging
import math
import time
from contextlib import suppress
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from workgate_core.persistence import StateStore
from workgate_protocol.protocol.credentials import executor_credential_verifier
from workgate_protocol.protocol.endpoint_migration import https_origin

from ..profile import ExecutorProfile, ExecutorProfileStore

_MIGRATION_MAX_BYTES = 16 * 1024
EXECUTOR_ENDPOINT_MIGRATION_RETRY_S = 120.0
logger = logging.getLogger(__name__)


class InvalidEndpointMigrationError(RuntimeError):
    """The durable endpoint migration record exists but is malformed."""


class ExecutorEndpointMigrationRecord(BaseModel):
    """Durable decision record pairing a verified source and target HTTPS origin."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1] = 1
    identity: str = Field(min_length=1, max_length=128)
    source: str = Field(min_length=1, max_length=512)
    target: str = Field(min_length=1, max_length=512)
    selected: str = Field(min_length=1, max_length=512)
    retry_after: float = 0.0

    @model_validator(mode="after")
    def _validate_endpoints(self) -> ExecutorEndpointMigrationRecord:
        source = https_origin(self.source)
        target = https_origin(self.target)
        if source == target:
            raise ValueError(
                "endpoint migration source and target must be distinct HTTPS origins"
            )
        if self.selected not in {source, target}:
            raise ValueError(
                "endpoint migration selected origin must match source or target"
            )
        if not math.isfinite(self.retry_after) or self.retry_after < 0:
            raise ValueError("endpoint migration retry_after must be finite")
        return self

    def alternate_for(self, current_origin: str) -> str | None:
        """Return the other verified origin when current_origin matches one side."""
        try:
            normalized = https_origin(current_origin)
        except ValueError:
            return None
        if normalized == self.target:
            return self.source
        if normalized == self.source:
            return self.target
        return None


def _identity_fingerprint(profile: ExecutorProfile) -> str:
    return executor_credential_verifier(profile.credential)


class ExecutorEndpointMigrationStore:
    """Persist and recover executor endpoint migration state atomically."""

    def __init__(
        self,
        state_store: StateStore,
        profile_store: ExecutorProfileStore,
    ) -> None:
        self.state_store = state_store
        self.profile_store = profile_store

    def read(
        self, profile: ExecutorProfile | None = None
    ) -> ExecutorEndpointMigrationRecord | None:
        """Load the active migration record when it still matches the enrolled profile."""
        active_profile = (
            profile if profile is not None else self.profile_store.load()
        )
        if active_profile is None:
            return None
        path = self.state_store.layout.executor_endpoint_migration_path
        with self.state_store.transaction(path):
            payload = self.state_store.read_json(
                path, max_bytes=_MIGRATION_MAX_BYTES
            )
        if payload is None:
            return None
        try:
            record = ExecutorEndpointMigrationRecord.model_validate(payload)
        except ValueError as exc:
            raise InvalidEndpointMigrationError(
                f"Invalid executor endpoint migration record: {path}"
            ) from exc
        if record.identity != _identity_fingerprint(active_profile):
            return None
        if active_profile.control_url not in {record.source, record.target}:
            return None
        return record

    def recover(
        self,
    ) -> tuple[ExecutorProfile | None, ExecutorEndpointMigrationRecord | None]:
        """Reconcile the persisted profile with an interrupted migration write."""
        profile = self.profile_store.load()
        if profile is None:
            return None, None
        record = self.read(profile)
        if record is None:
            return profile, None
        if profile.control_url != record.selected:
            updated = profile.model_copy(
                update={"control_url": record.selected}
            )
            self.profile_store.save(updated)
            profile = updated
        return profile, record

    def select(
        self,
        source: str,
        target: str,
        selected: str,
        *,
        retry_after: float = 0.0,
    ) -> tuple[ExecutorProfile, ExecutorEndpointMigrationRecord]:
        """Persist the durable migration decision first, then update the profile."""
        norm_source = https_origin(source)
        norm_target = https_origin(target)
        norm_selected = https_origin(selected)
        if norm_source == norm_target or norm_selected not in {
            norm_source,
            norm_target,
        }:
            raise ValueError("invalid executor endpoint selection")
        profile = self.profile_store.load()
        if profile is None:
            raise RuntimeError("executor profile is missing")
        if profile.control_url not in {norm_source, norm_target}:
            raise ValueError(
                "executor profile control_url does not match migration endpoints"
            )
        record = ExecutorEndpointMigrationRecord(
            identity=_identity_fingerprint(profile),
            source=norm_source,
            target=norm_target,
            selected=norm_selected,
            retry_after=retry_after,
        )
        path = self.state_store.layout.executor_endpoint_migration_path
        with self.state_store.transaction(path):
            self.state_store.write_json(path, record.model_dump(mode="json"))
        recovered_profile, recovered_record = self.recover()
        if recovered_profile is None or recovered_record is None:
            raise RuntimeError(
                "could not recover executor endpoint migration state"
            )
        return recovered_profile, recovered_record

    def clear(self) -> None:
        """Remove any prior endpoint migration record after fresh pairing."""
        path = self.state_store.layout.executor_endpoint_migration_path
        with self.state_store.transaction(path):
            path.unlink(missing_ok=True)


class EndpointMigrationController:
    """Coordinate authenticated migration offers and dual-HTTPS failover for a live client."""

    def __init__(
        self,
        store: ExecutorEndpointMigrationStore,
        client: Any,
        profile: ExecutorProfile,
        *,
        retry_after: float = 0.0,
    ) -> None:
        self._store = store
        self._client = client
        self._profile = profile
        self._retry_after = retry_after
        self._failover_probe_at = 0.0

    @property
    def active_profile(self) -> ExecutorProfile:
        return self._profile

    def hello_fields(self) -> tuple[str | None, bool]:
        """Return (connected_control_url, endpoint_migration_ready) for reconnect hello."""
        connected_control_url: str | None = None
        with suppress(ValueError):
            connected_control_url = https_origin(self._profile.control_url)
        ready = (
            connected_control_url is not None
            and time.time() >= self._retry_after
        )
        return connected_control_url, ready

    async def handle_migration(self, offer: Any) -> bool:
        """Verify an offered HTTPS target before persisting and switching."""
        if (
            offer.executor_id != self._profile.executor_id
            or offer.target == self._profile.control_url
            or time.time() < self._retry_after
        ):
            return False
        try:
            await self._client.verify_endpoint_proof(offer.target)
            await self._client.verify_validate(offer.target)
            updated_profile, _ = await asyncio.to_thread(
                self._store.select,
                self._profile.control_url,
                offer.target,
                offer.target,
            )
        except Exception:
            self._retry_after = (
                time.time() + EXECUTOR_ENDPOINT_MIGRATION_RETRY_S
            )
            logger.warning(
                "Executor endpoint migration failed; retaining existing endpoint"
            )
            return False
        self._profile = updated_profile
        self._client.switch_profile(updated_profile)
        return True

    async def handle_failover(self, exc: Any) -> bool:
        """Fail over to the previously verified alternate HTTPS origin when reachable."""
        record = await asyncio.to_thread(self._store.read, self._profile)
        if record is None:
            return False
        alternate = record.alternate_for(self._profile.control_url)
        if alternate is None:
            return False
        now_mono = time.monotonic()
        if exc.retryable and now_mono < self._failover_probe_at:
            return False
        try:
            await self._client.verify_validate(alternate)
            retry_after = time.time() + EXECUTOR_ENDPOINT_MIGRATION_RETRY_S
            updated_profile, _ = await asyncio.to_thread(
                self._store.select,
                record.source,
                record.target,
                alternate,
                retry_after=retry_after,
            )
        except Exception:
            self._failover_probe_at = time.monotonic() + 10.0
            return False
        self._profile = updated_profile
        self._retry_after = retry_after
        self._client.switch_profile(updated_profile)
        return True
