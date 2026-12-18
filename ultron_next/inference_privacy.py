"""Offline privacy decisions. No provider, clock, process or configuration access."""
from dataclasses import dataclass
from enum import StrEnum
import json
import re


TRUST_FILENAME = "inference-trust.local.json"


class Locality(StrEnum):
    LOCAL = "local"
    REMOTE = "remote"
    UNKNOWN = "unknown"
    CONTRADICTORY = "contradictory"


class Reason(StrEnum):
    ALLOW = "allow"
    MISSING = "missing_evidence"
    UNTRUSTED = "untrusted_runtime"
    STATUS = "invalid_cloud_status"
    CLOUD = "cloud_enabled"
    REMOTE = "remote_model"
    CONFLICT = "contradictory_model"
    UNKNOWN = "unknown_locality"
    UNAPPROVED = "unapproved_identity"
    CAPABILITY = "missing_capability"
    STALE = "stale_verification"


@dataclass(frozen=True)
class Decision:
    locality: Locality
    reason: Reason

    @property
    def allowed(self):
        return self.reason is Reason.ALLOW and self.locality is Locality.LOCAL


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate field")
        result[key] = value
    return result


def strict_json(raw):
    """Parse the original JSON before a decoder can discard duplicate keys."""
    def invalid(_):
        raise ValueError("Non-finite number")

    if type(raw) not in (str, bytes):
        raise ValueError("Expected JSON")
    try:
        return json.loads(raw, object_pairs_hook=_unique, parse_constant=invalid)
    except (ValueError, RecursionError):
        raise ValueError("Invalid JSON") from None


def parse_cloud_status(raw) -> bool | None:
    try:
        status = strict_json(raw)
    except ValueError:
        return None
    if type(status) is not dict or set(status) != {"cloud"}:
        return None
    cloud = status["cloud"]
    if type(cloud) is not dict or set(cloud) - {"disabled", "source"}:
        return None
    if "source" in cloud and type(cloud["source"]) is not str:
        return None
    flag = cloud.get("disabled")
    return flag if type(flag) is bool else None


def valid_digest(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def _name(value):
    # Version 1 accepts simple, explicit, lowercase tags. No aliases or URLs.
    return (type(value) is str and len(value) <= 120 and
            re.fullmatch(r"[a-z0-9][a-z0-9_.-]*:[a-z0-9][a-z0-9_.-]*", value)
            is not None and not _remote_name(value))


def _remote_name(name):
    return isinstance(name, str) and bool(re.search(r"(^|[:./_-])cloud($|[:./_-])", name, re.I))


@dataclass(frozen=True)
class ModelId:
    name: str
    digest: str


@dataclass(frozen=True)
class TrustRecord:
    """Operator approval only. A digest does not authenticate the publisher."""
    executable_sha256: str
    models: tuple[ModelId, ...]

    def __post_init__(self):
        if (not valid_digest(self.executable_sha256) or type(self.models) is not tuple
                or not self.models or any(type(m) is not ModelId or not _name(m.name)
                                          or not valid_digest(m.digest) for m in self.models)
                or len({m.name for m in self.models}) != len(self.models)
                or len({m.digest for m in self.models}) != len(self.models)):
            raise ValueError("Invalid trust record")


def parse_trust(raw) -> TrustRecord:
    record = strict_json(raw)
    if (type(record) is not dict or set(record) != {"version", "executable_sha256", "models"}
            or type(record["version"]) is not int or record["version"] != 1
            or type(record["models"]) is not list):
        raise ValueError("Invalid trust record")
    models = []
    for row in record["models"]:
        if type(row) is not dict or set(row) != {"name", "digest"}:
            raise ValueError("Invalid model entry")
        models.append(ModelId(row["name"], row["digest"]))
    return TrustRecord(record["executable_sha256"], tuple(models))


@dataclass(frozen=True)
class RuntimeId:
    pid: int
    started_ns: int
    executable_sha256: str


@dataclass(frozen=True)
class RuntimeEvidence:
    identity: RuntimeId
    trusted: bool
    cloud_disabled: bool | None


@dataclass(frozen=True)
class ModelEvidence:
    identity: ModelId
    capabilities: frozenset[str]
    remote: bool | None  # None means metadata inspection was inconclusive.
    verified_local_digest: str | None  # From local artifact verification only.


@dataclass(frozen=True)
class Verification:
    """One in-memory observation. The caller supplies monotonic times and generation."""
    runtime: RuntimeEvidence
    model: ModelEvidence
    checked_ns: int
    expires_ns: int
    generation: int


def _valid_runtime_id(identity):
    return (type(identity) is RuntimeId and type(identity.pid) is int and identity.pid > 0
            and type(identity.started_ns) is int and identity.started_ns > 0
            and valid_digest(identity.executable_sha256))


def runtime_failure(runtime, trust) -> Reason | None:
    if type(runtime) is not RuntimeEvidence or type(trust) is not TrustRecord:
        return Reason.MISSING
    identity = runtime.identity
    if (not _valid_runtime_id(identity) or runtime.trusted is not True
            or identity.executable_sha256 != trust.executable_sha256):
        return Reason.UNTRUSTED
    if type(runtime.cloud_disabled) is not bool:
        return Reason.STATUS
    return None if runtime.cloud_disabled else Reason.CLOUD


def classify(model) -> Locality:
    if type(model) is not ModelEvidence or type(model.identity) is not ModelId:
        return Locality.UNKNOWN
    name, digest = model.identity.name, model.identity.digest
    local = valid_digest(model.verified_local_digest)
    if model.remote is True or _remote_name(name):
        return Locality.CONTRADICTORY if local else Locality.REMOTE
    if local and valid_digest(digest) and model.verified_local_digest != digest:
        return Locality.CONTRADICTORY
    if model.remote is not False or not local or not _name(name) or not valid_digest(digest):
        return Locality.UNKNOWN
    return Locality.LOCAL


def evaluate(check, trust, *, operation, runtime_id, model_id, now_ns, generation) -> Decision:
    """Compare a verified snapshot to fresh identities and an invalidation counter."""
    if type(check) is not Verification:
        return Decision(Locality.UNKNOWN, Reason.MISSING)
    model = check.model
    locality = classify(model)
    failure = runtime_failure(check.runtime, trust)
    if failure:
        return Decision(locality, failure)
    if locality != Locality.LOCAL:
        return Decision(locality, {Locality.REMOTE: Reason.REMOTE,
                                   Locality.CONTRADICTORY: Reason.CONFLICT,
                                   Locality.UNKNOWN: Reason.UNKNOWN}[locality])
    if model.identity not in trust.models:
        return Decision(locality, Reason.UNAPPROVED)
    times = (now_ns, check.checked_ns, check.expires_ns, generation, check.generation)
    if (any(type(x) is not int or x < 0 for x in times)
            or not check.checked_ns <= now_ns < check.expires_ns
            or check.generation != generation
            or not _valid_runtime_id(runtime_id) or type(model_id) is not ModelId
            or not _name(model_id.name) or not valid_digest(model_id.digest)
            or runtime_id != check.runtime.identity or model_id != model.identity):
        return Decision(locality, Reason.STALE)
    caps = model.capabilities
    if (type(operation) is not str or operation not in ("conversation", "planning", "memory", "vision")
            or type(caps) is not frozenset or any(type(c) is not str or not c for c in caps)
            or "completion" not in caps or (operation == "vision" and "vision" not in caps)):
        return Decision(locality, Reason.CAPABILITY)
    return Decision(locality, Reason.ALLOW)
