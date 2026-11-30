"""The ``kei`` model-profile backend of the eval runner.

A ``backend: kei`` profile names a Kei model profile, not an endpoint. The
runner resolves its endpoint, model and provider credential from
``kei-proxy serve`` over the owner-only Unix socket: ``GET
/v1/model-profiles`` to find a profile by display name, then ``GET
/v1/model-config?profile_id=``, the same route a deployed harness reads its
model from. These tests run a fake daemon on a real Unix socket.
"""

import json
from datetime import datetime, timezone
import os
import shutil
import socketserver
import tempfile
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from haikeilabs.agentware.evals import main as eval_main
from haikeilabs.agentware.evals.models import ModelBackend
from haikeilabs.agentware.evals.profiles import (
    ProfileError,
    load_profiles,
    resolve_endpoint,
    resolve_profile,
)

TOKEN = "kei-runtime-token-do-not-print"
CREDENTIAL = "provider-key-do-not-print"
# What a daemon still returns in GET /v1/model-config: deprecated by Kei ADR-051.
LISTING_KEY = "listing-key-do-not-print"
ENDPOINT = "https://models.internal.example/v1"
GEMINI_ID = "11111111-1111-4111-8111-111111111111"
BEDROCK_A = "22222222-2222-4222-8222-222222222222"
BEDROCK_B = "33333333-3333-4333-8333-333333333333"
AGENT_ID = "44444444-4444-4444-8444-444444444444"

PROFILE_LIST = [
    {
        "profile_id": GEMINI_ID,
        "display_name": "gemini-flash",
        "default_model": "gemini-flash",
        "endpoint": ENDPOINT,
        "auth_type": "api_key",
        "status": "active",
        "is_default": True,
    },
    {
        "profile_id": BEDROCK_A,
        "display_name": "qwen3-coder-480b",
        "default_model": "qwen.a",
        "endpoint": ENDPOINT,
        "auth_type": "api_key",
        "status": "active",
        "is_default": False,
    },
    {
        "profile_id": BEDROCK_B,
        "display_name": "qwen3-coder-480b",
        "default_model": "qwen.b",
        "endpoint": ENDPOINT,
        "auth_type": "api_key",
        "status": "active",
        "is_default": False,
    },
]


class FakeDaemon:
    """``kei-proxy serve``'s model routes on a Unix socket."""

    def __init__(self, socket_path: str) -> None:
        self.socket_path = socket_path
        self.requests: list[dict[str, Any]] = []
        self.configs: dict[str, dict[str, Any]] = {
            GEMINI_ID: {
                "model": "gemini-flash",
                "endpoint": ENDPOINT,
                "credential": LISTING_KEY,
                "is_default": True,
            },
            BEDROCK_A: {
                "model": "qwen.a",
                "endpoint": ENDPOINT,
                "credential": LISTING_KEY,
                "is_default": False,
            },
        }
        self.status_override: tuple[int, dict[str, Any]] | None = None
        # POST /v1/credentials:release: "allow", "deny", "route-missing" (404: a
        # daemon without the route) or "old-daemon" (400: the route exists but
        # does not know the model target).
        self.release = "allow"
        self.release_bodies: list[dict[str, Any]] = []
        self.expires_at = "2999-01-01T00:00:00Z"
        daemon = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - http.server API
                url = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                daemon.requests.append(
                    {
                        "path": url.path,
                        "query": query,
                        "authorization": self.headers.get("Authorization", ""),
                    }
                )
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    return self._send(401, {"error": {"code": "invalid_runtime_token"}})
                if daemon.status_override is not None:
                    return self._send(*daemon.status_override)
                if url.path == "/v1/model-profiles":
                    return self._send(200, {"model_profiles": PROFILE_LIST})
                if url.path == "/v1/model-config":
                    config = daemon.configs.get(query.get("profile_id", ""))
                    return self._send(200, config or {"status": "no_profile"})
                return self._send(404, {"error": {"code": "not_found"}})

            def do_POST(self) -> None:  # noqa: N802 - http.server API
                url = urlsplit(self.path)
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                daemon.requests.append(
                    {
                        "path": url.path,
                        "query": {},
                        "authorization": self.headers.get("Authorization", ""),
                    }
                )
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    return self._send(401, {"error": {"code": "invalid_runtime_token"}})
                if url.path != "/v1/credentials:release" or daemon.release == "route-missing":
                    return self._send(404, {"error": {"code": "not_found"}})
                daemon.release_bodies.append(body)
                if daemon.release == "old-daemon":
                    return self._send(400, {"error": {"code": "invalid_request"}})
                schema = "kei.credential-release-response/v1"
                if daemon.release == "deny":
                    return self._send(
                        200,
                        {"schema": schema, "decision": "deny", "reason_code": "model_not_assigned"},
                    )
                profile_id = body["model"]["profile_id"]
                keyless = daemon.configs.get(profile_id, {}).get("credential") == ""
                credential = {
                    "kind": "model_api_key",
                    "profile_id": profile_id,
                    "auth_type": "none" if keyless else "api_key",
                    "access_token": "" if keyless else CREDENTIAL,
                    "expires_at": daemon.expires_at,
                }
                return self._send(
                    200, {"schema": schema, "decision": "allow", "credential": credential}
                )

            def _send(self, status: int, body: dict[str, Any]) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args: Any) -> None:
                pass

            def address_string(self) -> str:
                return "unix"

        self.server = socketserver.ThreadingUnixStreamServer(socket_path, Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def daemon() -> Iterator[FakeDaemon]:
    # A short directory: macOS caps Unix socket paths at 104 bytes.
    directory = tempfile.mkdtemp(prefix="kei", dir="/tmp")
    fake = FakeDaemon(os.path.join(directory, "runtime.sock"))
    try:
        yield fake
    finally:
        fake.close()
        shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture
def kei_env(daemon: FakeDaemon) -> dict[str, str]:
    return {"KEI_RUNTIME_SOCKET_PATH": daemon.socket_path, "KEI_RUNTIME_TOKEN": TOKEN}


def _profiles(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "model-profiles.yaml"
    path.write_text(body)
    return path


def _kei(tmp_path: Path, fields: str) -> Path:
    return _profiles(tmp_path, f"profiles:\n  p: {{backend: kei, {fields}}}\n")


class TestKeiProfileSchema:
    def test_kei_profile_needs_no_endpoint_variable(self, tmp_path: Path) -> None:
        profile = resolve_profile(
            _kei(tmp_path, "kei_model_profile: gemini-flash, concurrency: 2, seed: 42"), "p"
        )
        assert profile.is_kei
        assert profile.kei_model_profile == "gemini-flash"
        assert profile.kei_agent_id == ""
        # The request dialect at the resolved endpoint; OpenAI-compatible by default.
        assert profile.backend is ModelBackend.OPENAI
        assert (profile.concurrency, profile.seed) == (2, 42)

    def test_wire_and_agent_id(self, tmp_path: Path) -> None:
        profile = resolve_profile(
            _kei(tmp_path, f"kei_model_profile: sparks, kei_wire: vllm, kei_agent_id: {AGENT_ID}"),
            "p",
        )
        assert profile.backend is ModelBackend.VLLM
        assert profile.kei_agent_id == AGENT_ID

    def test_native_profiles_are_not_kei(self, tmp_path: Path) -> None:
        path = _profiles(tmp_path, "profiles:\n  p: {backend: vllm, model: m, base_url_env: E}\n")
        assert not resolve_profile(path, "p").is_kei

    @pytest.mark.parametrize(
        "fields, message",
        [
            ("model: m", "kei_model_profile"),
            ("kei_model_profile: ''", "kei_model_profile"),
            ("kei_model_profile: x, base_url_env: E", "base_url_env"),
            ("kei_model_profile: x, kei_wire: anthropic", "kei_wire"),
            ("kei_model_profile: x, kei_wire: kei", "kei_wire"),
            ("kei_model_profile: x, kei_agent_id: not-a-uuid", "kei_agent_id"),
        ],
    )
    def test_rejects_bad_kei_profiles(self, tmp_path: Path, fields: str, message: str) -> None:
        with pytest.raises(ProfileError, match=message):
            load_profiles(_kei(tmp_path, fields))

    def test_kei_fields_on_a_native_profile_are_rejected(self, tmp_path: Path) -> None:
        path = _profiles(
            tmp_path,
            "profiles:\n  p: {backend: vllm, model: m, base_url_env: E, kei_model_profile: x}\n",
        )
        with pytest.raises(ProfileError, match="backend: kei"):
            load_profiles(path)


class TestResolveEndpoint:
    def test_native_profile_reads_its_env_variable(self, tmp_path: Path) -> None:
        path = _profiles(tmp_path, "profiles:\n  p: {backend: vllm, model: m, base_url_env: E}\n")
        endpoint = resolve_endpoint(resolve_profile(path, "p"), {"E": "http://x:1/v1/"})
        assert (endpoint.base_url, endpoint.model, endpoint.api_key) == ("http://x:1/v1", "m", "")
        assert endpoint.source == "$E"

    def test_by_display_name(
        self, tmp_path: Path, daemon: FakeDaemon, kei_env: dict[str, str]
    ) -> None:
        profile = resolve_profile(_kei(tmp_path, "kei_model_profile: gemini-flash"), "p")
        endpoint = resolve_endpoint(profile, kei_env)
        assert (endpoint.base_url, endpoint.model, endpoint.api_key) == (
            ENDPOINT,
            "gemini-flash",
            CREDENTIAL,
        )
        assert endpoint.source == "Kei model profile 'gemini-flash'"
        assert endpoint.credential_source == "release"
        assert [r["path"] for r in daemon.requests] == [
            "/v1/model-profiles",
            "/v1/model-config",
            "/v1/credentials:release",
        ]
        assert daemon.requests[1]["query"] == {"profile_id": GEMINI_ID}
        assert daemon.release_bodies == [
            {
                "schema": "kei.credential-release-request/v1",
                "model": {"profile_id": GEMINI_ID},
                "resource": f"model:{GEMINI_ID}",
                "caller": {
                    "harness": "agentware-evals",
                    "origin": "automation",
                    "session_ref": "eval-run",
                },
            }
        ]
        assert all(r["authorization"] == f"Bearer {TOKEN}" for r in daemon.requests)

    def test_by_profile_id_skips_the_list(
        self, tmp_path: Path, daemon: FakeDaemon, kei_env: dict[str, str]
    ) -> None:
        profile = resolve_profile(
            _kei(tmp_path, f"kei_model_profile: {BEDROCK_A}, kei_agent_id: {AGENT_ID}"), "p"
        )
        endpoint = resolve_endpoint(profile, kei_env)
        assert endpoint.model == "qwen.a"
        assert [r["path"] for r in daemon.requests] == [
            "/v1/model-config",
            "/v1/credentials:release",
        ]
        assert daemon.requests[0]["query"] == {"profile_id": BEDROCK_A, "agent_id": AGENT_ID}

    def test_agent_id_scopes_the_list(
        self, tmp_path: Path, daemon: FakeDaemon, kei_env: dict[str, str]
    ) -> None:
        profile = resolve_profile(
            _kei(tmp_path, f"kei_model_profile: gemini-flash, kei_agent_id: {AGENT_ID}"), "p"
        )
        resolve_endpoint(profile, kei_env)
        assert [r["query"] for r in daemon.requests] == [
            {"agent_id": AGENT_ID},
            {"profile_id": GEMINI_ID, "agent_id": AGENT_ID},
            {},
        ]

    def test_shared_display_name_needs_the_profile_id(
        self, tmp_path: Path, kei_env: dict[str, str]
    ) -> None:
        profile = resolve_profile(_kei(tmp_path, "kei_model_profile: qwen3-coder-480b"), "p")
        with pytest.raises(ProfileError, match="2 assigned profiles") as exc:
            resolve_endpoint(profile, kei_env)
        assert BEDROCK_A in str(exc.value) and BEDROCK_B in str(exc.value)

    def test_unknown_display_name_lists_the_assigned_ones(
        self, tmp_path: Path, kei_env: dict[str, str]
    ) -> None:
        profile = resolve_profile(_kei(tmp_path, "kei_model_profile: sparks"), "p")
        with pytest.raises(ProfileError, match="not assigned") as exc:
            resolve_endpoint(profile, kei_env)
        assert "gemini-flash" in str(exc.value)

    @pytest.mark.parametrize(
        "status, body, message",
        [
            (200, {"status": "no_profile"}, "no_profile"),
            (200, {"status": "profile_revoked"}, "profile_revoked"),
            (200, {"model": "m"}, "malformed"),
            (500, {"error": {"code": "credential_unavailable"}}, "credential_unavailable"),
        ],
    )
    def test_daemon_refusals_block(
        self,
        tmp_path: Path,
        daemon: FakeDaemon,
        kei_env: dict[str, str],
        status: int,
        body: dict[str, Any],
        message: str,
    ) -> None:
        daemon.status_override = (status, body)
        profile = resolve_profile(_kei(tmp_path, f"kei_model_profile: {GEMINI_ID}"), "p")
        with pytest.raises(ProfileError, match=message):
            resolve_endpoint(profile, kei_env)

    def test_pinned_model_must_match_the_kei_profile(
        self, tmp_path: Path, kei_env: dict[str, str]
    ) -> None:
        pinned = _kei(tmp_path, f"kei_model_profile: {GEMINI_ID}, model: gemini-pro")
        with pytest.raises(ProfileError, match="resolves to model 'gemini-flash'") as exc:
            resolve_endpoint(resolve_profile(pinned, "p"), kei_env)
        assert CREDENTIAL not in str(exc.value) and "models.internal" not in str(exc.value)
        matching = _kei(tmp_path, f"kei_model_profile: {GEMINI_ID}, model: gemini-flash")
        assert resolve_endpoint(resolve_profile(matching, "p"), kei_env).model == "gemini-flash"

    def test_release_deny_fails_closed_without_falling_back(
        self, tmp_path: Path, daemon: FakeDaemon, kei_env: dict[str, str]
    ) -> None:
        daemon.release = "deny"
        profile = resolve_profile(_kei(tmp_path, f"kei_model_profile: {GEMINI_ID}"), "p")
        with pytest.raises(ProfileError, match="denied the model credential release") as exc:
            resolve_endpoint(profile, kei_env)
        assert "model_not_assigned" in str(exc.value)
        assert LISTING_KEY not in str(exc.value)

    def test_missing_release_route_falls_back_to_model_config(
        self, tmp_path: Path, daemon: FakeDaemon, kei_env: dict[str, str]
    ) -> None:
        daemon.release = "route-missing"
        profile = resolve_profile(_kei(tmp_path, f"kei_model_profile: {GEMINI_ID}"), "p")
        endpoint = resolve_endpoint(profile, kei_env)
        assert endpoint.api_key == LISTING_KEY
        assert endpoint.credential_source == "model-config"

    def test_route_without_the_model_target_fails_closed(
        self, tmp_path: Path, daemon: FakeDaemon, kei_env: dict[str, str]
    ) -> None:
        # kei-proxy before model release has the route but rejects the model
        # target with 400 invalid_request: not route-not-found, so no fallback.
        daemon.release = "old-daemon"
        profile = resolve_profile(_kei(tmp_path, f"kei_model_profile: {GEMINI_ID}"), "p")
        with pytest.raises(ProfileError, match="400 \\(invalid_request\\)"):
            resolve_endpoint(profile, kei_env)

    def test_an_expired_key_is_released_again(
        self, tmp_path: Path, daemon: FakeDaemon, kei_env: dict[str, str]
    ) -> None:
        daemon.expires_at = "2000-01-01T00:00:00Z"
        profile = resolve_profile(_kei(tmp_path, f"kei_model_profile: {GEMINI_ID}"), "p")
        endpoint = resolve_endpoint(profile, kei_env)
        assert len(daemon.release_bodies) == 1
        daemon.expires_at = "2999-01-01T00:00:00Z"
        assert endpoint.api_key == CREDENTIAL
        assert len(daemon.release_bodies) == 2
        assert endpoint.api_key == CREDENTIAL  # not expired any more: no new release
        assert len(daemon.release_bodies) == 2
        # A deny on the re-release stops the run: it never reuses the old key.
        assert endpoint.credential is not None
        endpoint.credential.expires_at = datetime(2000, 1, 1, tzinfo=timezone.utc)
        daemon.release = "deny"
        with pytest.raises(ProfileError, match="model_not_assigned"):
            _ = endpoint.api_key

    def test_auth_type_none_has_no_credential(
        self, tmp_path: Path, daemon: FakeDaemon, kei_env: dict[str, str]
    ) -> None:
        daemon.configs[GEMINI_ID] = {
            "model": "qwen3.8-27b",
            "endpoint": ENDPOINT,
            "credential": "",
            "is_default": False,
        }
        profile = resolve_profile(_kei(tmp_path, f"kei_model_profile: {GEMINI_ID}"), "p")
        assert resolve_endpoint(profile, kei_env).api_key == ""

    def test_socket_path_must_be_explicit(self, tmp_path: Path) -> None:
        profile = resolve_profile(_kei(tmp_path, "kei_model_profile: gemini-flash"), "p")
        with pytest.raises(ProfileError, match="KEI_RUNTIME_SOCKET_PATH"):
            resolve_endpoint(profile, {"KEI_RUNTIME_TOKEN": TOKEN})

    def test_missing_token(self, tmp_path: Path, daemon: FakeDaemon) -> None:
        profile = resolve_profile(_kei(tmp_path, f"kei_model_profile: {GEMINI_ID}"), "p")
        with pytest.raises(ProfileError, match="KEI_RUNTIME_TOKEN"):
            resolve_endpoint(profile, {"KEI_RUNTIME_SOCKET_PATH": daemon.socket_path})
        assert daemon.requests == []

    def test_wrong_token_never_echoes_it(self, tmp_path: Path, daemon: FakeDaemon) -> None:
        profile = resolve_profile(_kei(tmp_path, f"kei_model_profile: {GEMINI_ID}"), "p")
        env = {"KEI_RUNTIME_SOCKET_PATH": daemon.socket_path, "KEI_RUNTIME_TOKEN": "wrong-token"}
        with pytest.raises(ProfileError, match="invalid_runtime_token") as exc:
            resolve_endpoint(profile, env)
        assert "wrong-token" not in str(exc.value)

    def test_daemon_down(self, tmp_path: Path) -> None:
        profile = resolve_profile(_kei(tmp_path, f"kei_model_profile: {GEMINI_ID}"), "p")
        env = {
            "KEI_RUNTIME_SOCKET_PATH": "/tmp/kei-missing/runtime.sock",
            "KEI_RUNTIME_TOKEN": TOKEN,
        }
        with pytest.raises(ProfileError, match="unreachable"):
            resolve_endpoint(profile, env)

    def test_credential_is_not_in_repr(self, tmp_path: Path, kei_env: dict[str, str]) -> None:
        profile = resolve_profile(_kei(tmp_path, f"kei_model_profile: {GEMINI_ID}"), "p")
        endpoint = resolve_endpoint(profile, kei_env)
        assert CREDENTIAL not in repr(endpoint)
        assert TOKEN not in repr(endpoint)
        assert set(endpoint.secrets) == {ENDPOINT, CREDENTIAL}


class _WireResp:
    def __init__(self, body: dict[str, Any]) -> None:
        self._data = json.dumps(body).encode()

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> "_WireResp":
        return self

    def __exit__(self, *exc: object) -> None:
        return None


class TestCli:
    REPLY = {"choices": [{"message": {"content": "done"}, "finish_reason": "stop"}]}

    def _suite(self, tmp_path: Path) -> Path:
        path = tmp_path / "suite.json"
        path.write_text(
            json.dumps(
                {
                    "schema": "agentware.eval-suite.v1",
                    "suite": "s.kei",
                    "kind": "agent",
                    "system_prompt": "be brief",
                    "tools": [],
                    "cases": [{"id": "a", "prompt": "p", "expect": {"tool": None}}],
                }
            )
        )
        return path

    def test_kei_profile_runs_on_the_resolved_model_without_leaking(
        self,
        tmp_path: Path,
        kei_env: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        for key, value in kei_env.items():
            monkeypatch.setenv(key, value)
        sent: list[Any] = []

        def urlopen(req: Any, timeout: float = 0) -> _WireResp:
            sent.append(req)
            return _WireResp(self.REPLY)

        monkeypatch.setattr("haikeilabs.agentware.evals.models.urllib.request.urlopen", urlopen)
        profiles = _kei(tmp_path, "kei_model_profile: gemini-flash")
        out = tmp_path / "out"
        transcripts = tmp_path / "transcripts.jsonl"
        argv = [
            "--suite",
            str(self._suite(tmp_path)),
            "--model-profile",
            "p",
            "--profiles",
            str(profiles),
            "--out",
            str(out),
            "--transcripts",
            str(transcripts),
        ]
        assert eval_main.main(argv) == 0
        assert len(sent) == 2  # preflight + the case
        assert all(req.full_url == f"{ENDPOINT}/chat/completions" for req in sent)
        assert all(req.get_header("Authorization") == f"Bearer {CREDENTIAL}" for req in sent)
        assert all(json.loads(req.data)["model"] == "gemini-flash" for req in sent)
        benchmark = json.loads((out / "benchmark.json").read_text())
        assert benchmark["model"] == "gemini-flash"
        captured = capsys.readouterr()
        assert "model credential: released via POST /v1/credentials:release" in captured.out
        written = "".join(p.read_text() for p in out.rglob("*") if p.is_file())
        for text in (captured.out, captured.err, written, transcripts.read_text()):
            assert CREDENTIAL not in text
            assert LISTING_KEY not in text
            assert TOKEN not in text
            assert "models.internal.example" not in text

    def test_a_denied_re_release_blocks_the_run(
        self,
        tmp_path: Path,
        daemon: FakeDaemon,
        kei_env: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        for key, value in kei_env.items():
            monkeypatch.setenv(key, value)
        daemon.expires_at = "2000-01-01T00:00:00Z"
        calls: list[Any] = []

        def urlopen(req: Any, timeout: float = 0) -> _WireResp:
            calls.append(req)
            # The assignment is revoked after the preflight.
            daemon.release = "deny"
            return _WireResp(self.REPLY)

        monkeypatch.setattr("haikeilabs.agentware.evals.models.urllib.request.urlopen", urlopen)
        profiles = _kei(tmp_path, "kei_model_profile: gemini-flash")
        out = tmp_path / "out"
        argv = [
            "--suite",
            str(self._suite(tmp_path)),
            "--model-profile",
            "p",
            "--profiles",
            str(profiles),
            "--out",
            str(out),
        ]
        assert eval_main.main(argv) == 2
        assert len(calls) == 1  # the preflight only: no case reached the model
        assert not out.exists()
        err = capsys.readouterr().err
        assert "model_not_assigned" in err and CREDENTIAL not in err

    def test_unresolvable_kei_profile_is_blocked(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.delenv("KEI_RUNTIME_SOCKET_PATH", raising=False)
        profiles = _kei(tmp_path, "kei_model_profile: gemini-flash")
        out = tmp_path / "out"
        argv = [
            "--suite",
            str(self._suite(tmp_path)),
            "--model-profile",
            "p",
            "--profiles",
            str(profiles),
            "--out",
            str(out),
        ]
        assert eval_main.main(argv) == 2
        assert not out.exists()
        assert "KEI_RUNTIME_SOCKET_PATH" in capsys.readouterr().err

    def test_unreachable_model_names_the_kei_profile_not_the_url(
        self,
        tmp_path: Path,
        kei_env: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        for key, value in kei_env.items():
            monkeypatch.setenv(key, value)

        def urlopen(req: Any, timeout: float = 0) -> _WireResp:
            raise OSError("refused")

        monkeypatch.setattr("haikeilabs.agentware.evals.models.urllib.request.urlopen", urlopen)
        profiles = _kei(tmp_path, "kei_model_profile: gemini-flash")
        argv = [
            "--suite",
            str(self._suite(tmp_path)),
            "--model-profile",
            "p",
            "--profiles",
            str(profiles),
            "--out",
            str(tmp_path / "out"),
        ]
        assert eval_main.main(argv) == 2
        err = capsys.readouterr().err
        assert "Kei model profile 'gemini-flash'" in err
        assert "models.internal.example" not in err and CREDENTIAL not in err
