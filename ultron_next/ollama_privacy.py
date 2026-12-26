"""Enforce owner-enrolled local inference before an Ollama request is sent."""
import asyncio
import ctypes as c
from collections import OrderedDict
import hashlib
import os
from pathlib import Path
import re
import stat
from subprocess import TimeoutExpired
from threading import Event, Lock
from time import monotonic_ns

import httpx

from . import inference_privacy as policy, model_integrity
from .ollama_runtime import inspect_enrollment


CACHE_LIFETIME_NS = 60_000_000_000
CACHE_ENTRIES = 4
_FILE_ATTRIBUTES = stat.FILE_ATTRIBUTE_REPARSE_POINT


class PrivacyDenied(ValueError):
    def __init__(self, reason=policy.Reason.MISSING):
        super().__init__("Local Ollama privacy verification failed.")
        self.reason = reason


def _file_stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns, info.st_nlink, info.st_mode,
            getattr(info, "st_file_attributes", 0))


def _change_time(source):
    if os.name != "nt":
        return None
    # Windows stat ctime is creation time. FileBasicInfo also tracks data/metadata changes.
    import msvcrt

    basic = (c.c_longlong * 5)()
    handle = c.c_void_p(msvcrt.get_osfhandle(source.fileno()))
    if not c.windll.kernel32.GetFileInformationByHandleEx(handle, 0, c.byref(basic), c.sizeof(basic)):
        raise OSError("Cannot read model file change time")
    return basic[3]


def _unchanged(stamps):
    for path, stamp in stamps.items():
        info = path.lstat()
        if (getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTES
                or stat.S_ISLNK(info.st_mode) or path.resolve(strict=True) != path
                or _file_stamp(info) != stamp[0]):
            return False
        if stamp[1] is not None:
            with path.open("rb") as source:
                if _change_time(source) != stamp[1]:
                    return False
    return True


def _model_references(metadata, root):
    """Compare the daemon's GGUF weights and projector paths to verified descriptors."""
    paths = []
    for line in metadata["modelfile"].splitlines():
        if not line.startswith("FROM "):
            continue
        match = re.fullmatch(r"FROM (.+)[\\/]blobs[\\/]sha256-([0-9a-f]{64})", line)
        if not match or Path(match[1]) != root:
            raise PrivacyDenied(policy.Reason.UNKNOWN)
        paths.append(root / "blobs" / ("sha256-" + match[2]))
    if not paths or len(set(paths)) != len(paths):
        raise PrivacyDenied(policy.Reason.UNKNOWN)
    return tuple(paths)


def _artifacts(root, model, references, cached, stop):
    family, tag = model.name.split(":")
    manifest = root / "manifests/registry.ollama.ai/library" / family / tag
    if manifest.resolve(strict=True) != manifest:
        raise PrivacyDenied(policy.Reason.UNKNOWN)
    now = monotonic_ns()
    recent = cached and now < cached[0] and _unchanged(cached[1])
    seen = {}

    def check_layer(path, stream, digest):
        before = (_file_stamp(path.lstat()), _change_time(stream))
        if before[0] != _file_stamp(os.fstat(stream.fileno())):
            raise PrivacyDenied(policy.Reason.STALE)
        if not recent or cached[1].get(path) != before:
            sha = hashlib.sha256()
            while chunk := stream.read(1024 * 1024):
                if stop.is_set():
                    raise PrivacyDenied(policy.Reason.STALE)
                sha.update(chunk)
            if sha.hexdigest() != digest:
                raise PrivacyDenied(policy.Reason.CONFLICT)
        if _change_time(stream) != before[1]:
            raise PrivacyDenied(policy.Reason.STALE)
        seen[path] = before

    # Metadata is small and is re-read and hashed even on cache hits.
    def observe_metadata(path, source, info):
        stamp = _file_stamp(info)
        if stamp != _file_stamp(os.fstat(source.fileno())):
            raise PrivacyDenied(policy.Reason.STALE)
        seen[path] = (stamp, _change_time(source))

    info = manifest.lstat()
    with manifest.open("rb") as source:
        raw = source.read(model_integrity.MAX_METADATA + 1)
        observe_metadata(manifest, source, info)
    if stop.is_set() or not _unchanged(seen):
        raise PrivacyDenied(policy.Reason.STALE)
    digest = model_integrity._verify(root, raw, model.digest, check_layer=check_layer, serving_paths=references,
                                    observe_metadata=observe_metadata)
    if not _unchanged(seen):
        raise PrivacyDenied(policy.Reason.STALE)
    expires = cached[0] if recent and seen == cached[1] else monotonic_ns() + CACHE_LIFETIME_NS
    return digest, (expires, seen)


def _model_in_tags(data, name):
    rows = data.get("models")
    if type(rows) is not list or any(type(row) is not dict for row in rows):
        raise PrivacyDenied()
    matches = [row for row in rows if row.get("name") == name]
    if len(matches) != 1:
        raise PrivacyDenied(policy.Reason.UNKNOWN)
    row = matches[0]
    if row.get("model", name) != name or not policy.valid_digest(row.get("digest")):
        raise PrivacyDenied(policy.Reason.UNKNOWN)
    _deny_remote(row)
    return policy.ModelId(name, row["digest"])


def _deny_remote(metadata):
    for key in ("remote_host", "remote_model"):
        if key in metadata and metadata[key] != "":
            raise PrivacyDenied(policy.Reason.REMOTE)


class PrivacyGate:
    def __init__(self):
        self._cache = OrderedDict()
        self._lock = Lock()
        self._generation = 0
        self._active = set()

    def _invalidate(self):
        with self._lock:
            self._generation += 1
            self._cache.clear()
            active = list(self._active)
        for stop in active:
            stop.set()

    def recheck(self, generation):
        """Reject an authorization invalidated after it returned but before dispatch."""
        with self._lock:
            if type(generation) is not int or self._generation != generation:
                raise PrivacyDenied(policy.Reason.STALE)

    async def authorize(self, session, *, model, operation, check=None):
        stop = Event()
        with self._lock:
            self._active.add(stop)
            generation = self._generation
        try:
            await self._authorize(session, model, operation, check, stop, generation)
            return generation
        except PrivacyDenied:
            self._invalidate()
            raise
        except (OSError, TypeError, ValueError, AttributeError, KeyError, RuntimeError,
                TimeoutExpired, httpx.HTTPError):
            self._invalidate()
            raise PrivacyDenied() from None
        finally:
            with self._lock:
                self._active.discard(stop)
            stop.set()

    async def _authorize(self, session, name, operation, check, stop, generation):
        if stop.is_set():
            raise PrivacyDenied(policy.Reason.STALE)
        if check:
            check()
        enrollment = await asyncio.to_thread(inspect_enrollment)
        if stop.is_set():
            raise PrivacyDenied(policy.Reason.STALE)
        if not any(model.name == name for model in enrollment.trust.models):
            raise PrivacyDenied(policy.Reason.UNAPPROVED)
        cloud = policy.parse_cloud_status(await session.metadata("status"))
        runtime = policy.RuntimeEvidence(enrollment.runtime, True, cloud)
        reason = policy.runtime_failure(runtime, enrollment.trust)
        if reason:
            raise PrivacyDenied(reason)
        model = _model_in_tags(policy.strict_json(await session.metadata("tags")), name)
        if model not in enrollment.trust.models:
            raise PrivacyDenied(policy.Reason.UNAPPROVED)
        shown = await session.show(name)
        _deny_remote(shown)
        capabilities = shown.get("capabilities")
        if type(capabilities) is not list or any(type(value) is not str for value in capabilities):
            raise PrivacyDenied(policy.Reason.CAPABILITY)
        references = _model_references(shown, enrollment.model_root)
        key = (enrollment, model, references)
        with self._lock:
            cached = self._cache.get(key)
        if stop.is_set():
            raise PrivacyDenied(policy.Reason.STALE)
        if check:
            check()
        verified, snapshot = await asyncio.to_thread(
            _artifacts, enrollment.model_root, model, references, cached, stop)
        if stop.is_set():
            raise PrivacyDenied(policy.Reason.STALE)
        evidence = policy.ModelEvidence(model, frozenset(capabilities), False, verified)
        observed = monotonic_ns()

        # Recheck cheap evidence after potentially slow file verification.
        latest = _model_in_tags(policy.strict_json(await session.metadata("tags")), name)
        cloud = policy.parse_cloud_status(await session.metadata("status"))
        current = await asyncio.to_thread(inspect_enrollment)
        if current != enrollment or latest != model or not _unchanged(snapshot[1]):
            raise PrivacyDenied(policy.Reason.STALE)
        runtime = policy.RuntimeEvidence(current.runtime, True, cloud)
        now = monotonic_ns()
        with self._lock:
            current_generation = self._generation
        decision = policy.evaluate(
            policy.Verification(runtime, evidence, observed, snapshot[0], generation),
            current.trust, operation=operation, runtime_id=current.runtime, model_id=latest,
            now_ns=now, generation=current_generation)
        if not decision.allowed:
            raise PrivacyDenied(decision.reason)
        if check:
            check()
        with self._lock:
            if self._generation != generation:
                raise PrivacyDenied(policy.Reason.STALE)
            self._cache[key] = snapshot
            self._cache.move_to_end(key)
            while len(self._cache) > CACHE_ENTRIES:
                self._cache.popitem(last=False)


GATE = PrivacyGate()
