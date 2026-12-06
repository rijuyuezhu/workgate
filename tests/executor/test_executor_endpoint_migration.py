"""Tests for authenticated executor endpoint migration and dual-HTTPS failover."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse

from workgate_control.control.executor_transport import (
    ExecutorTransport,
    ExecutorTransportError,
)
from workgate_control.control.http.executor_routes import executor_routes
from workgate_control.control.state import ControlState, ExecutorTrustRecord
from workgate_core.config.settings import Settings
from workgate_core.persistence import FileStateStore
from workgate_core.version import __version__
from workgate_executor.executor.connection import (
    ExecutorConnection,
    ExecutorOwnerActionRequired,
)
from workgate_executor.executor.control_client import (
    ExecutorControlClient,
    ExecutorControlError,
)
from workgate_executor.executor.hello import build_executor_hello
from workgate_executor.executor.pairing import persist_profile_and_validate
from workgate_executor.executor.profile import (
    ExecutorProfile,
    ExecutorProfileStore,
)
from workgate_executor.executor.source.endpoint_migration import (
    ExecutorEndpointMigrationRecord,
    ExecutorEndpointMigrationStore,
    InvalidEndpointMigrationError,
)
from workgate_protocol.protocol.credentials import (
    executor_credential_verifier,
    new_executor_credential,
)
from workgate_protocol.protocol.endpoint_migration import (
    EXECUTOR_CAPABILITY_ENDPOINT_MIGRATION,
    EXECUTOR_ENDPOINT_PROOF_PATH,
    ExecutorEndpointMigrationOffer,
    ExecutorEndpointProofRequest,
    ExecutorEndpointProofResponse,
    endpoint_identity_proof,
    https_origin,
    valid_proof_field,
)
from workgate_protocol.protocol.errors import ProtocolErrorCode
from workgate_protocol.protocol.executor import (
    EXECUTOR_HELLO_PATH,
    ExecutorHelloRequest,
    ExecutorHelloResponse,
    ExecutorRuntimeOwnership,
    ExecutorRuntimeSummary,
)
from workgate_protocol.protocol.ids import new_executor_id
from workgate_protocol.protocol.pairing import PairPollSuccess


def _make_profile(
    control_url: str = "https://old.example",
    *,
    executor_id: str | None = None,
    credential: str | None = None,
) -> ExecutorProfile:
    return ExecutorProfile(
        control_url=control_url,
        executor_id=executor_id or new_executor_id(),
        credential=credential or new_executor_credential(),
    )


def _make_hello(
    *,
    connected_control_url: str | None = "https://old.example",
    endpoint_migration_ready: bool = True,
    capable: bool = True,
    version: str = __version__,
) -> ExecutorHelloRequest:
    caps = ("sessions.v1",)
    if capable:
        caps = (*caps, EXECUTOR_CAPABILITY_ENDPOINT_MIGRATION)
    return ExecutorHelloRequest(
        runtime=ExecutorRuntimeSummary(
            workgate_version=version,
            platform="Linux",
            ownership=ExecutorRuntimeOwnership.SOURCE,
        ),
        capabilities=caps,
        default_workdir="/tmp",
        sessions=(),
        shells=(),
        jobs=(),
        connected_control_url=connected_control_url,
        endpoint_migration_ready=endpoint_migration_ready,
    )


def _enroll_executor(
    state_dir: Path,
    profile: ExecutorProfile,
    *,
    migration_url: str | None = None,
) -> tuple[ControlState, ExecutorTransport, Starlette]:
    store = FileStateStore(lambda: state_dir)
    control_state = ControlState(store)
    control_state.start()
    control_state.put_executor(
        ExecutorTrustRecord(
            executor_id=profile.executor_id,
            name="dom",
            credential_verifier=executor_credential_verifier(
                profile.credential
            ),
            created_at=1,
        )
    )
    transport = ExecutorTransport(
        control_state,
        max_pending_commands=8,
        heartbeat_interval_s=1,
        offline_after_s=5,
        poll_timeout_s=1,
        executor_migration_url=migration_url,
    )
    transport.start()
    app = Starlette(routes=executor_routes(transport))
    return control_state, transport, app


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://Example.COM/", "https://example.com"),
        ("https://example.com:443", "https://example.com"),
        ("https://example.com:8443/", "https://example.com:8443"),
        ("https://[2001:db8::1]:443", "https://[2001:db8::1]"),
        ("https://[2001:db8::1]:8443", "https://[2001:db8::1]:8443"),
    ],
)
def test_https_origin_normalizes_valid_origins(raw: str, expected: str) -> None:
    assert https_origin(raw) == expected


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "http://example.com",
        "https://user:pass@example.com",
        "https://example.com/path",
        "https://example.com?a=1",
        "https://example.com#frag",
        "https://example.com:0",
        "https://example.com\\evil",
        "https://example.com ",
        "https://exa%20mple.com",
        "https://bad_host.example.com",
        "https://exämple.com",
        "https://" + "a" * 510 + ".com",
    ],
)
def test_https_origin_rejects_invalid_values(bad: str) -> None:
    with pytest.raises(ValueError):
        https_origin(bad)


def test_settings_validates_executor_migration_url() -> None:
    settings = Settings(executor_migration_url="https://New.Example:443/")
    assert settings.executor_migration_url == "https://new.example"
    assert Settings(executor_migration_url="").executor_migration_url is None
    with pytest.raises(ValueError):
        Settings(executor_migration_url="http://new.example")
    with pytest.raises(ValueError):
        Settings(executor_migration_url="https://new.example/prefix")
    with pytest.raises(ValueError):
        Settings(executor_migration_url=123)  # type: ignore[arg-type]


def test_proof_models_and_field_validation() -> None:
    assert valid_proof_field("a" * 64)
    assert not valid_proof_field("A" * 64)
    assert not valid_proof_field("a" * 63)
    assert not valid_proof_field(123)

    executor_id = new_executor_id()
    req = ExecutorEndpointProofRequest(
        executor_id=executor_id,
        origin="https://NEW.example:443/",
        nonce="0" * 64,
        proof="f" * 64,
    )
    assert req.origin == "https://new.example"
    assert ExecutorEndpointProofResponse(proof="a" * 64).proof == "a" * 64
    offer = ExecutorEndpointMigrationOffer(
        target="https://NEW.example/", executor_id=executor_id
    )
    assert offer.target == "https://new.example"
    with pytest.raises(ValueError):
        ExecutorEndpointProofResponse(proof="Z" * 64)
    with pytest.raises(ValueError):
        ExecutorEndpointProofRequest(
            executor_id=executor_id,
            origin="https://new.example",
            nonce="Z" * 64,
            proof="f" * 64,
        )


def test_migration_store_select_recover_clear_and_invalidation(
    tmp_path: Path,
) -> None:
    state_store = FileStateStore(lambda: tmp_path)
    profile_store = ExecutorProfileStore(state_store)
    migration_store = ExecutorEndpointMigrationStore(state_store, profile_store)

    assert migration_store.read() is None
    assert migration_store.recover() == (None, None)

    profile = _make_profile("https://old.example")
    profile_store.save(profile)
    assert migration_store.recover() == (profile, None)

    updated, record = migration_store.select(
        "https://old.example",
        "https://new.example",
        "https://new.example",
        retry_after=10.0,
    )
    assert updated.control_url == "https://new.example"
    assert profile_store.load() == updated
    assert record.alternate_for("https://new.example") == "https://old.example"
    assert record.alternate_for("https://old.example") == "https://new.example"
    assert record.alternate_for("https://other.example") is None
    assert record.alternate_for("http://127.0.0.1:8000") is None

    # Simulate an interrupted write where profile.json still has the old URL.
    profile_store.save(profile)
    recovered_profile, recovered_record = migration_store.recover()
    assert recovered_profile is not None
    assert recovered_profile.control_url == "https://new.example"
    assert recovered_record == record
    assert profile_store.load() == recovered_profile

    # A manual switch to an unrelated origin invalidates the old migration record.
    manual = profile.model_copy(update={"control_url": "https://other.example"})
    profile_store.save(manual)
    assert migration_store.read() is None

    # A fresh credential (re-pairing) invalidates the old migration record.
    repaired = _make_profile(
        "https://new.example", executor_id=profile.executor_id
    )
    profile_store.save(repaired)
    assert migration_store.read() is None

    # Corrupt record raises InvalidEndpointMigrationError.
    profile_store.save(updated)
    state_store.layout.executor_endpoint_migration_path.write_text(
        json.dumps({"version": 1, "bad": True}), encoding="utf-8"
    )
    with pytest.raises(InvalidEndpointMigrationError):
        migration_store.read()

    migration_store.clear()
    assert not state_store.layout.executor_endpoint_migration_path.exists()

    with pytest.raises(ValueError):
        migration_store.select(
            "https://same.example",
            "https://same.example",
            "https://same.example",
        )
    with pytest.raises(ValueError):
        ExecutorEndpointMigrationRecord(
            identity="sha256:" + "0" * 64,
            source="https://old.example",
            target="https://new.example",
            selected="https://other.example",
        )
    with pytest.raises(ValueError):
        ExecutorEndpointMigrationRecord(
            identity="sha256:" + "0" * 64,
            source="https://old.example",
            target="https://new.example",
            selected="https://new.example",
            retry_after=float("inf"),
        )


@pytest.mark.asyncio
async def test_persist_profile_and_validate_clears_prior_migration(
    tmp_path: Path,
) -> None:
    state_store = FileStateStore(lambda: tmp_path / "exec")
    profile_store = ExecutorProfileStore(state_store)
    migration_store = ExecutorEndpointMigrationStore(state_store, profile_store)
    old_profile = _make_profile("https://old.example")
    profile_store.save(old_profile)
    migration_store.select(
        "https://old.example", "https://new.example", "https://new.example"
    )
    assert state_store.layout.executor_endpoint_migration_path.exists()

    new_profile = _make_profile("https://fresh.example")
    _, transport, app = _enroll_executor(tmp_path / "control", new_profile)
    try:

        def _client_factory(prof: ExecutorProfile) -> ExecutorControlClient:
            return ExecutorControlClient(
                prof,
                client=httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url=prof.control_url,
                    headers={"Authorization": f"Bearer {prof.credential}"},
                ),
            )

        saved = await persist_profile_and_validate(
            control_url="https://fresh.example",
            pairing_result=PairPollSuccess(
                executor_id=new_profile.executor_id,
                credential=new_profile.credential,
            ),
            profile_store=profile_store,
            client_factory=_client_factory,
        )
        assert saved.control_url == "https://fresh.example"
        assert not state_store.layout.executor_endpoint_migration_path.exists()
    finally:
        await transport.aclose()


@pytest.mark.asyncio
async def test_control_endpoint_proof_hello_and_heartbeat_compat(
    tmp_path: Path,
) -> None:
    profile = _make_profile("https://old.example")
    control_state, transport, app = _enroll_executor(
        tmp_path / "control", profile, migration_url="https://new.example"
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://old.example",
            headers={"Authorization": f"Bearer {profile.credential}"},
        ) as client:
            # Legacy v5.1.0 executor (no capability) gets NO endpoint_migration key.
            legacy_hello = _make_hello(
                capable=False, connected_control_url=None
            )
            res = await client.post(
                EXECUTOR_HELLO_PATH, json=legacy_hello.model_dump(mode="json")
            )
            assert res.status_code == 200
            body = res.json()
            assert "endpoint_migration" not in body
            assert (
                await client.post("/executor/v1/heartbeat", json={})
            ).status_code == 204

            # Capable executor on old origin receives migration offer + heartbeat re-hello hint.
            capable_hello = _make_hello(
                connected_control_url="https://old.example",
                endpoint_migration_ready=True,
                capable=True,
            )
            res = await client.post(
                EXECUTOR_HELLO_PATH, json=capable_hello.model_dump(mode="json")
            )
            assert res.status_code == 200
            parsed = ExecutorHelloResponse.model_validate(res.json())
            assert parsed.endpoint_migration == ExecutorEndpointMigrationOffer(
                target="https://new.example",
                executor_id=profile.executor_id,
            )
            hb = await client.post("/executor/v1/heartbeat", json={})
            assert hb.status_code == 200

            # Already on target origin -> no offer, 204 heartbeat.
            on_target = _make_hello(
                connected_control_url="https://new.example",
                endpoint_migration_ready=True,
                capable=True,
            )
            res = await client.post(
                EXECUTOR_HELLO_PATH, json=on_target.model_dump(mode="json")
            )
            assert res.status_code == 200
            assert "endpoint_migration" not in res.json()
            assert (
                await client.post("/executor/v1/heartbeat", json={})
            ).status_code == 204

        # Mutual proof verification without Authorization header.
        verifier = executor_credential_verifier(profile.credential)
        nonce = "1" * 64
        worker_proof = endpoint_identity_proof(
            verifier,
            profile.executor_id,
            "https://new.example",
            nonce,
            "executor",
        )
        expected_control = endpoint_identity_proof(
            verifier,
            profile.executor_id,
            "https://new.example",
            nonce,
            "control",
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://new.example",
        ) as anon:
            ok = await anon.post(
                EXECUTOR_ENDPOINT_PROOF_PATH,
                json={
                    "executor_id": profile.executor_id,
                    "origin": "https://new.example",
                    "nonce": nonce,
                    "proof": worker_proof,
                },
            )
            assert ok.status_code == 200
            assert ok.json() == {"proof": expected_control}

            # Wrong origin rejected with 401.
            bad_origin = await anon.post(
                EXECUTOR_ENDPOINT_PROOF_PATH,
                json={
                    "executor_id": profile.executor_id,
                    "origin": "https://evil.example",
                    "nonce": nonce,
                    "proof": worker_proof,
                },
            )
            assert bad_origin.status_code == 401

            # Wrong proof rejected with 401.
            bad_proof = await anon.post(
                EXECUTOR_ENDPOINT_PROOF_PATH,
                json={
                    "executor_id": profile.executor_id,
                    "origin": "https://new.example",
                    "nonce": nonce,
                    "proof": "0" * 64,
                },
            )
            assert bad_proof.status_code == 401

            # Malformed payload rejected with 422.
            bad_json = await anon.post(EXECUTOR_ENDPOINT_PROOF_PATH, json={})
            assert bad_json.status_code == 422

        # Revoked executor rejected.
        control_state.revoke_executor(profile.executor_id, revoked_at=2.0)
        with pytest.raises(ExecutorTransportError) as exc_info:
            transport.endpoint_proof(
                ExecutorEndpointProofRequest(
                    executor_id=profile.executor_id,
                    origin="https://new.example",
                    nonce=nonce,
                    proof=worker_proof,
                )
            )
        assert (
            exc_info.value.error.code is ProtocolErrorCode.UNAUTHORIZED_EXECUTOR
        )
    finally:
        await transport.aclose()


@pytest.mark.asyncio
async def test_client_verify_endpoint_proof_and_validate_and_forged_rejection(
    tmp_path: Path,
) -> None:
    profile = _make_profile("https://old.example")
    _, transport, app = _enroll_executor(
        tmp_path / "control", profile, migration_url="https://new.example"
    )
    seen_proof_auth: list[str | None] = []

    async def _forged_proof(_request: object) -> JSONResponse:
        return JSONResponse({"proof": "0" * 64})

    from starlette.routing import Route

    forged_app = Starlette(
        routes=[
            Route(EXECUTOR_ENDPOINT_PROOF_PATH, _forged_proof, methods=["POST"])
        ]
    )

    def _probe_factory(
        origin: str, headers: dict[str, str]
    ) -> httpx.AsyncClient:
        if not headers:
            seen_proof_auth.append(headers.get("Authorization"))
        target_app = app if origin == "https://new.example" else forged_app
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=target_app),
            base_url=origin,
            headers=headers,
        )

    client = ExecutorControlClient(
        profile,
        client=httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=profile.control_url,
            headers={"Authorization": f"Bearer {profile.credential}"},
        ),
        probe_client_factory=_probe_factory,
    )
    try:
        await client.verify_endpoint_proof("https://new.example")
        assert seen_proof_auth == [None]
        await client.verify_validate("https://new.example")

        with pytest.raises(ExecutorControlError, match="does not belong"):
            await client.verify_endpoint_proof("https://forged.example")
    finally:
        await client.aclose()
        await transport.aclose()


@pytest.mark.asyncio
async def test_connection_migrates_and_fails_over_between_verified_origins(
    tmp_path: Path,
) -> None:
    state_store = FileStateStore(lambda: tmp_path / "exec")
    profile_store = ExecutorProfileStore(state_store)
    migration_store = ExecutorEndpointMigrationStore(state_store, profile_store)
    profile = _make_profile("https://old.example")
    profile_store.save(profile)

    migrated_event = asyncio.Event()
    failover_event = asyncio.Event()
    active_origin = {"url": "https://old.example"}
    fail_new = {"enabled": False}
    seen_origins: list[str] = []

    class _DualOriginClient:
        async def hello(
            self, message: ExecutorHelloRequest
        ) -> ExecutorHelloResponse:
            origin = active_origin["url"]
            seen_origins.append(origin)
            if origin == "https://old.example":
                if not migrated_event.is_set():
                    return ExecutorHelloResponse(
                        heartbeat_interval_s=1,
                        offline_after_s=5,
                        poll_timeout_s=1,
                        required_workgate_version=__version__,
                        runtime_update_required=False,
                        endpoint_migration=ExecutorEndpointMigrationOffer(
                            target="https://new.example",
                            executor_id=profile.executor_id,
                        ),
                    )
                failover_event.set()
                return ExecutorHelloResponse(
                    heartbeat_interval_s=1,
                    offline_after_s=5,
                    poll_timeout_s=1,
                    required_workgate_version=__version__,
                    runtime_update_required=False,
                )
            if fail_new["enabled"]:
                raise ExecutorControlError(
                    "new origin unreachable",
                    status_code=503,
                    request_kind="hello",
                )
            migrated_event.set()
            return ExecutorHelloResponse(
                heartbeat_interval_s=1,
                offline_after_s=5,
                poll_timeout_s=1,
                required_workgate_version=__version__,
                runtime_update_required=False,
            )

        async def heartbeat(self):
            return None

        async def poll(self, *, timeout_s: float):
            if (
                active_origin["url"] == "https://new.example"
                and not fail_new["enabled"]
            ):
                fail_new["enabled"] = True
                raise ExecutorControlError(
                    "new origin dropped",
                    status_code=503,
                    request_kind="poll",
                )
            await asyncio.sleep(0.05)
            return None

        async def submit_result(self, result) -> None:
            return None

        async def aclose(self) -> None:
            return None

    async def _migrate(offer: ExecutorEndpointMigrationOffer) -> bool:
        updated, _ = migration_store.select(
            active_origin["url"], offer.target, offer.target
        )
        active_origin["url"] = updated.control_url
        return True

    async def _failover(exc: ExecutorControlError) -> bool:
        record = migration_store.read()
        if record is None:
            return False
        alternate = record.alternate_for(active_origin["url"])
        if alternate is None:
            return False
        updated, _ = migration_store.select(
            record.source, record.target, alternate, retry_after=9999999999.0
        )
        active_origin["url"] = updated.control_url
        return True

    async def _fast_sleep(_delay: float) -> None:
        await asyncio.sleep(0.01)

    conn = ExecutorConnection(
        _DualOriginClient(),
        hello_factory=lambda: _make_hello(
            connected_control_url=active_origin["url"]
        ),
        execute=lambda _cmd: None,
        max_concurrent_commands=2,
        endpoint_migration_handler=_migrate,
        endpoint_failover_handler=_failover,
        sleep=_fast_sleep,
    )
    conn.start()
    try:
        await asyncio.wait_for(migrated_event.wait(), timeout=3.0)
        await asyncio.wait_for(failover_event.wait(), timeout=3.0)
        assert seen_origins[:3] == [
            "https://old.example",
            "https://new.example",
            "https://old.example",
        ]
        persisted = profile_store.load()
        assert persisted is not None
        assert persisted.control_url == "https://old.example"
    finally:
        await conn.aclose()


@pytest.mark.asyncio
async def test_connection_escalates_owner_action_when_failover_cannot_recover() -> (
    None
):
    class _UnauthorizedClient:
        async def hello(
            self, message: ExecutorHelloRequest
        ) -> ExecutorHelloResponse:
            raise ExecutorControlError(
                "unauthorized",
                status_code=401,
                request_kind="hello",
            )

        async def heartbeat(self):
            return None

        async def poll(self, *, timeout_s: float):
            return None

        async def submit_result(self, result) -> None:
            return None

        async def aclose(self) -> None:
            return None

    async def _failover_false(_exc: ExecutorControlError) -> bool:
        return False

    conn = ExecutorConnection(
        _UnauthorizedClient(),
        hello_factory=lambda: _make_hello(),
        execute=lambda _cmd: None,
        max_concurrent_commands=1,
        endpoint_failover_handler=_failover_false,
    )
    conn.start()
    try:
        err = await asyncio.wait_for(conn.wait_owner_action(), timeout=3.0)
        assert isinstance(err, ExecutorOwnerActionRequired)
    finally:
        await conn.aclose()


def test_build_executor_hello_sets_endpoint_migration_capability(
    tmp_path: Path,
) -> None:
    from workgate_core.config.executor import resolve_executor_config

    config = resolve_executor_config(
        Settings(state_dir=tmp_path, data_dir=tmp_path)
    )
    without_url = build_executor_hello(config)
    assert (
        EXECUTOR_CAPABILITY_ENDPOINT_MIGRATION not in without_url.capabilities
    )
    assert without_url.connected_control_url is None

    with_url = build_executor_hello(
        config,
        connected_control_url="https://old.example",
        endpoint_migration_ready=True,
    )
    assert EXECUTOR_CAPABILITY_ENDPOINT_MIGRATION in with_url.capabilities
    assert with_url.connected_control_url == "https://old.example"
    assert with_url.endpoint_migration_ready is True


@pytest.mark.asyncio
async def test_client_probe_error_paths_and_switch_profile() -> None:
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route

    profile = _make_profile("https://old.example")

    async def _bad_json(_request: object) -> PlainTextResponse:
        return PlainTextResponse("not-json", status_code=200)

    async def _reject(_request: object) -> JSONResponse:
        return JSONResponse({"detail": "denied"}, status_code=401)

    bad_json_app = Starlette(
        routes=[
            Route(EXECUTOR_ENDPOINT_PROOF_PATH, _bad_json, methods=["POST"])
        ]
    )
    reject_app = Starlette(
        routes=[
            Route(EXECUTOR_ENDPOINT_PROOF_PATH, _reject, methods=["POST"]),
            Route("/executor/v1/validate", _reject, methods=["POST"]),
        ]
    )

    class _FailingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(
            self, request: httpx.Request
        ) -> httpx.Response:
            raise httpx.ConnectError("boom", request=request)

    def _probe_factory(
        origin: str, headers: dict[str, str]
    ) -> httpx.AsyncClient:
        if origin == "https://badjson.example":
            transport: httpx.AsyncBaseTransport = httpx.ASGITransport(
                app=bad_json_app
            )
        elif origin == "https://reject.example":
            transport = httpx.ASGITransport(app=reject_app)
        else:
            transport = _FailingTransport()
        return httpx.AsyncClient(
            transport=transport, base_url=origin, headers=headers
        )

    client = ExecutorControlClient(profile, probe_client_factory=_probe_factory)
    try:
        with pytest.raises(
            ExecutorControlError, match="invalid endpoint proof"
        ):
            await client.verify_endpoint_proof("https://badjson.example")
        with pytest.raises(ExecutorControlError, match="HTTP 401"):
            await client.verify_endpoint_proof("https://reject.example")
        with pytest.raises(ExecutorControlError, match="ConnectError"):
            await client.verify_endpoint_proof("https://down.example")
        with pytest.raises(ExecutorControlError, match="HTTP 401"):
            await client.verify_validate("https://reject.example")
        with pytest.raises(ExecutorControlError, match="ConnectError"):
            await client.verify_validate("https://down.example")

        switched = profile.model_copy(
            update={"control_url": "https://new.example"}
        )
        client.switch_profile(switched)
        assert client._refresh_needed is True
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_endpoint_migration_controller_lifecycle(tmp_path: Path) -> None:
    from workgate_executor.executor.source.endpoint_migration import (
        EndpointMigrationController,
    )

    state_store = FileStateStore(lambda: tmp_path / "exec")
    profile_store = ExecutorProfileStore(state_store)
    migration_store = ExecutorEndpointMigrationStore(state_store, profile_store)
    profile = _make_profile("https://old.example")
    profile_store.save(profile)

    class _FakeClient:
        def __init__(self) -> None:
            self.fail_proof = False
            self.fail_validate = False
            self.switched: list[ExecutorProfile] = []

        async def verify_endpoint_proof(self, origin: str) -> None:
            if self.fail_proof:
                raise ExecutorControlError("proof failed")

        async def verify_validate(self, origin: str) -> None:
            if self.fail_validate:
                raise ExecutorControlError("validate failed")

        def switch_profile(self, prof: ExecutorProfile) -> None:
            self.switched.append(prof)

    client = _FakeClient()
    controller = EndpointMigrationController(migration_store, client, profile)

    assert controller.hello_fields() == ("https://old.example", True)
    assert (
        await controller.handle_failover(ExecutorControlError("net")) is False
    )
    assert (
        await controller.handle_migration(
            ExecutorEndpointMigrationOffer(
                target="https://old.example", executor_id=profile.executor_id
            )
        )
        is False
    )
    client.fail_proof = True
    offer = ExecutorEndpointMigrationOffer(
        target="https://new.example", executor_id=profile.executor_id
    )
    assert await controller.handle_migration(offer) is False
    assert controller.hello_fields() == ("https://old.example", False)
    assert await controller.handle_migration(offer) is False

    controller._retry_after = 0.0
    client.fail_proof = False
    assert await controller.handle_migration(offer) is True
    assert controller.active_profile.control_url == "https://new.example"
    assert len(client.switched) == 1

    client.fail_validate = True
    retryable_err = ExecutorControlError("down", status_code=503)
    assert await controller.handle_failover(retryable_err) is False
    assert await controller.handle_failover(retryable_err) is False

    client.fail_validate = False
    auth_err = ExecutorControlError("unauthorized", status_code=401)
    assert await controller.handle_failover(auth_err) is True
    assert controller.active_profile.control_url == "https://old.example"
    assert len(client.switched) == 2
