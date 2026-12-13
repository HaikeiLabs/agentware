"""Model profiles for eval runs (EV-C1 §3).

A native profile names an OpenAI-compatible endpoint by the *environment
variable* that holds its base URL, never the URL itself, so profile files can
live in public repos without leaking private hostnames or addresses.

A ``backend: kei`` profile names a Kei model profile instead (by id or display
name); its endpoint, model and provider credential come from ``kei-proxy
serve`` at run time (see ``kei_backend``).
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from haikeilabs.agentware.evals.models import ModelBackend

if TYPE_CHECKING:
    # Imported lazily at run time so native profiles load without httpx.
    from haikeilabs.agentware.evals.kei_backend import KeiModelCredential

KEI_BACKEND = "kei"
KEI_WIRES = (ModelBackend.OPENAI, ModelBackend.VLLM, ModelBackend.LLAMACPP)
"""Request dialects a Kei-resolved endpoint can speak (``kei_wire``)."""


class ProfileError(RuntimeError):
    """A profile file or profile is missing, malformed, or unresolvable."""


@dataclass(frozen=True)
class ModelProfile:
    name: str
    backend: ModelBackend
    """The request dialect; for a Kei profile, its ``kei_wire``."""
    model: str
    """Empty for a Kei profile until resolved: Kei names the model."""
    base_url_env: str
    """Empty for a Kei profile."""
    concurrency: int = 1
    opencode_model: str = ""
    temperature: float = 0.0
    """Sampling temperature for every request (EV-C1 §3); 0 = greedy."""
    seed: int | None = None
    """Sampling seed sent with every request; ``None`` sends none."""
    top_p: float | None = None
    """Nucleus sampling cutoff sent with every request; ``None`` sends none."""
    top_k: int | None = None
    """Top-k cutoff sent with every request; ``None`` sends none."""
    thinking: bool | None = None
    """Turns the model's reasoning on or off on every request; ``None``
    leaves the server's default."""
    reasoning_effort: str | None = None
    """``reasoning_effort`` sent with every request (OpenAI-compatible
    backends only); ``None`` sends none and leaves the server's default."""
    kei_model_profile: str = ""
    """The Kei model profile (id or display name); set only for ``backend: kei``."""
    kei_agent_id: str = ""
    """Scopes the Kei lookup to this agent; empty means the runtime's own agent."""

    @property
    def is_kei(self) -> bool:
        return bool(self.kei_model_profile)

    def base_url(self, environ: Mapping[str, str] | None = None) -> str:
        """Resolve the base URL from ``base_url_env``.

        Raises ``ProfileError`` when the variable is unset or empty -- a run
        without an endpoint is blocked, not scored.
        """
        env = os.environ if environ is None else environ
        value = env.get(self.base_url_env, "").strip()
        if not value:
            raise ProfileError(
                f"profile {self.name!r}: environment variable {self.base_url_env} is not set"
            )
        return value.rstrip("/")


@dataclass(frozen=True)
class ResolvedEndpoint:
    """Where a profile's requests go, resolved at run time."""

    base_url: str
    model: str
    source: str
    """How to name the endpoint in messages: ``$VAR`` or the Kei profile, never the URL."""
    credential: "KeiModelCredential | None" = field(default=None, repr=False)
    """A Kei profile's model key; ``None`` for a native profile (no key)."""

    @property
    def api_key(self) -> str:
        """The key to send now ('' if none). A key read by reference is read
        again after 15 minutes; a failed read raises ``ProfileError``."""
        if self.credential is None:
            return ""
        from haikeilabs.agentware.evals.kei_backend import KeiModelError

        try:
            return self.credential.current()
        except KeiModelError as exc:
            raise ProfileError(f"{self.source}: {exc}") from None

    @property
    def credential_source(self) -> str:
        """``reference``, ``listing`` (deprecated), or '' (no key)."""
        return self.credential.source if self.credential else ""

    @property
    def secrets(self) -> tuple[str, ...]:
        """Values to scrub from every report, transcript and message."""
        extra: list[str] = []
        if self.credential:
            extra = [*sorted(self.credential.seen), self.credential.secret_ref]
        return tuple(v for v in (self.base_url, *extra) if v)


def resolve_endpoint(
    profile: ModelProfile, environ: Mapping[str, str] | None = None
) -> ResolvedEndpoint:
    """Resolve ``profile`` to an endpoint; ``ProfileError`` blocks the run."""
    env = os.environ if environ is None else environ
    if not profile.is_kei:
        return ResolvedEndpoint(
            base_url=profile.base_url(env), model=profile.model, source=f"${profile.base_url_env}"
        )
    # Imported here so native profiles load without httpx (live captures run dependency-light).
    from haikeilabs.agentware.evals.kei_backend import KeiModelError, resolve_kei_model
    try:
        config = resolve_kei_model(
            profile.kei_model_profile, agent_id=profile.kei_agent_id, env=env
        )
    except KeiModelError as exc:
        raise ProfileError(f"profile {profile.name!r}: {exc}") from None
    if profile.model and profile.model != config.model:
        # An optional pin: a benchmark labelled with one model must not score another.
        raise ProfileError(
            f"profile {profile.name!r} pins model {profile.model!r}, but Kei model profile "
            f"{profile.kei_model_profile!r} resolves to model {config.model!r}"
        )
    return ResolvedEndpoint(
        base_url=config.endpoint,
        model=config.model,
        source=f"Kei model profile {profile.kei_model_profile!r}",
        credential=config.credential,
    )


# Values OpenAI-compatible servers take for ``reasoning_effort`` (OpenAI's
# API, vLLM, Workers AI); each server accepts its own subset.
REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh"})


def _kei_fields(name: str, raw: dict[str, Any]) -> tuple[ModelBackend, str, str]:
    """``(wire, kei_model_profile, kei_agent_id)`` of a ``backend: kei`` profile."""
    selector = raw.get("kei_model_profile")
    if not isinstance(selector, str) or not selector.strip():
        raise ProfileError(f"profile {name!r}: kei_model_profile must be a non-empty string")
    if "base_url_env" in raw:
        raise ProfileError(
            f"profile {name!r}: base_url_env is not used with backend: kei "
            "(kei-proxy resolves the endpoint)"
        )
    wire_name = raw.get("kei_wire", ModelBackend.OPENAI.value)
    wire = next((w for w in KEI_WIRES if w.value == wire_name), None)
    if wire is None:
        raise ProfileError(
            f"profile {name!r}: kei_wire must be one of {[w.value for w in KEI_WIRES]}"
        )
    agent_id = raw.get("kei_agent_id", "")
    if agent_id:
        # Imported here so native profiles load without httpx (live captures run
        # dependency-light); only a profile carrying kei_agent_id needs it.
        from haikeilabs.agentware.evals.kei_backend import is_profile_id
        if not isinstance(agent_id, str) or not is_profile_id(agent_id):
            raise ProfileError(f"profile {name!r}: kei_agent_id must be an agent UUID")
    return wire, selector.strip(), agent_id


def _profile(name: str, raw: Any) -> ModelProfile:
    if not isinstance(raw, dict):
        raise ProfileError(f"profile {name!r}: must be a mapping")
    kei_model_profile = kei_agent_id = ""
    if raw.get("backend") == KEI_BACKEND:
        backend, kei_model_profile, kei_agent_id = _kei_fields(name, raw)
        model = raw.get("model", "")
        if not isinstance(model, str):
            raise ProfileError(f"profile {name!r}: model must be a string")
    else:
        if "kei_model_profile" in raw or "kei_agent_id" in raw or "kei_wire" in raw:
            raise ProfileError(f"profile {name!r}: kei_* fields need backend: kei")
        for key in ("backend", "model", "base_url_env"):
            if not isinstance(raw.get(key), str) or not raw[key]:
                raise ProfileError(f"profile {name!r}: {key} must be a non-empty string")
        try:
            backend = ModelBackend(raw["backend"])
        except ValueError as exc:
            choices = [b.value for b in ModelBackend] + [KEI_BACKEND]
            raise ProfileError(f"profile {name!r}: backend must be one of {choices}") from exc
        model = raw["model"]
    concurrency = raw.get("concurrency", 1)
    if not isinstance(concurrency, int) or isinstance(concurrency, bool) or concurrency < 1:
        raise ProfileError(f"profile {name!r}: concurrency must be a positive integer")
    opencode_model = raw.get("opencode_model", "")
    if not isinstance(opencode_model, str):
        raise ProfileError(f"profile {name!r}: opencode_model must be a string")
    temperature = raw.get("temperature", 0.0)
    if (
        not isinstance(temperature, (int, float))
        or isinstance(temperature, bool)
        or temperature < 0
    ):
        raise ProfileError(f"profile {name!r}: temperature must be a number >= 0")
    seed = raw.get("seed")
    if seed is not None and (not isinstance(seed, int) or isinstance(seed, bool) or seed < 0):
        raise ProfileError(f"profile {name!r}: seed must be a non-negative integer")
    top_p = raw.get("top_p")
    if top_p is not None and (
        not isinstance(top_p, (int, float)) or isinstance(top_p, bool) or not 0 < top_p <= 1
    ):
        raise ProfileError(f"profile {name!r}: top_p must be a number in (0, 1]")
    top_k = raw.get("top_k")
    if top_k is not None and (not isinstance(top_k, int) or isinstance(top_k, bool) or top_k < 1):
        raise ProfileError(f"profile {name!r}: top_k must be a positive integer")
    thinking = raw.get("thinking")
    if thinking is not None and not isinstance(thinking, bool):
        raise ProfileError(f"profile {name!r}: thinking must be true or false")
    reasoning_effort = raw.get("reasoning_effort")
    if reasoning_effort is not None:
        if reasoning_effort not in REASONING_EFFORTS:
            raise ProfileError(
                f"profile {name!r}: reasoning_effort must be one of {sorted(REASONING_EFFORTS)}"
            )
        if backend in (ModelBackend.ANTHROPIC, ModelBackend.OLLAMA):
            raise ProfileError(
                f"profile {name!r}: reasoning_effort needs an OpenAI-compatible backend, "
                f"not {backend.value}"
            )
    return ModelProfile(
        name=name,
        backend=backend,
        model=model,
        base_url_env=raw.get("base_url_env", ""),
        concurrency=concurrency,
        opencode_model=opencode_model,
        temperature=float(temperature),
        seed=seed,
        top_p=None if top_p is None else float(top_p),
        top_k=top_k,
        thinking=thinking,
        reasoning_effort=reasoning_effort,
        kei_model_profile=kei_model_profile,
        kei_agent_id=kei_agent_id,
    )


def load_profiles(path: str | Path) -> dict[str, ModelProfile]:
    """Load every profile from a ``model-profiles.yaml`` file.

    Keys other than the ones the runner reads are ignored, so a profile file
    shared with other runners (e.g. the skills runner) can carry their fields.
    """
    profile_path = Path(path)
    try:
        import yaml  # provided by the [evals] extra; imported lazily so the
        # CLI's argument handling works without it
    except ImportError as exc:
        raise ProfileError(
            "PyYAML is required to load model profiles; install the package with the [evals] extra"
        ) from exc
    try:
        data = yaml.safe_load(profile_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ProfileError(f"{profile_path}: cannot read profiles: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ProfileError(f"{profile_path}: not valid YAML: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("profiles"), dict):
        raise ProfileError(f"{profile_path}: expected a top-level 'profiles' mapping")
    return {str(name): _profile(str(name), raw) for name, raw in data["profiles"].items()}


def resolve_profile(path: str | Path, name: str) -> ModelProfile:
    profiles = load_profiles(path)
    if name not in profiles:
        raise ProfileError(f"unknown model profile {name!r}; known: {sorted(profiles)}")
    return profiles[name]
