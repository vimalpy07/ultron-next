"""Offline checks of local Ollama artifacts. No discovery, enrollment or inference."""
import hashlib
from pathlib import Path
import stat

from .inference_privacy import strict_json, valid_digest


MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
INDEX = "application/vnd.ollama.manifest.list.v2+json"
CONFIG = "application/vnd.docker.container.image.v1+json"
WEIGHT = "application/vnd.ollama.image.model"
PROJECTOR = "application/vnd.ollama.image.projector"
# Inert labels only. Blob lookup always uses the validated SHA-256 digest.
_SOURCE_LABELS = {WEIGHT: "model.gguf", PROJECTOR: "mmproj.gguf"}
MAX_METADATA = 4 * 1024 * 1024


def _require(condition):
    if not condition:
        raise ValueError("Invalid model artifacts")


def _descriptor(row):
    _require(type(row) is dict and set(row) - {"from"} == {"mediaType", "digest", "size"})
    _require(type(row["mediaType"]) is str and type(row["size"]) is int and row["size"] > 0)
    if "from" in row:
        _require(row["mediaType"] in _SOURCE_LABELS and row["from"] == _SOURCE_LABELS[row["mediaType"]])
    value = row["digest"]
    _require(type(value) is str and value.startswith("sha256:") and valid_digest(value[7:]))
    return value[7:]


def _blob(root, row, *, metadata=False, check_layer=None, observe_metadata=None):
    digest = _descriptor(row)
    # Never join a manifest-supplied path. Reject redirects outside the approved tree.
    directory = root / "blobs"
    candidate = directory / ("sha256-" + digest)
    for item in (directory, candidate):
        meta = item.lstat()
        _require(not stat.S_ISLNK(meta.st_mode)
                 and not getattr(meta, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    path = candidate.resolve(strict=True)
    _require(path.parent == root / "blobs" and path.name == "sha256-" + digest)
    info = path.stat()
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == row["size"])
    with path.open("rb") as source:
        if metadata:
            _require(info.st_size <= MAX_METADATA)
            data = source.read(MAX_METADATA + 1)
            _require(len(data) == info.st_size and hashlib.sha256(data).hexdigest() == digest)
            if observe_metadata is not None:
                observe_metadata(path, source, info)
            return data
        if check_layer is None:
            _require(hashlib.file_digest(source, "sha256").hexdigest() == digest)
        else:
            check_layer(path, source, digest)


def _manifest(raw, media):
    _require(type(raw) is bytes and 0 < len(raw) <= MAX_METADATA)
    obj = strict_json(raw)
    fields = {"config", "layers"} if media == MANIFEST else {"manifests"}
    _require(type(obj) is dict)
    if media == MANIFEST and ("runner" in obj or "format" in obj):
        _require(obj.get("runner") == "llamacpp" and obj.get("format") == "gguf")
        fields.update(("runner", "format"))
    _require(set(obj) == fields | {"schemaVersion", "mediaType"})
    _require(type(obj["schemaVersion"]) is int and obj["schemaVersion"] == 2
             and obj["mediaType"] == media)
    if media == MANIFEST:
        _require(_descriptor(obj["config"]) and obj["config"]["mediaType"] == CONFIG)
        _require(type(obj["layers"]) is list)
        ids = [_descriptor(row) for row in obj["layers"]]
        _require(len(set(ids)) == len(ids))
    return obj


def _verify(root, raw, expected, *, check_layer=None, serving_paths=None, observe_metadata=None):
    _require(valid_digest(expected) and root.is_absolute())
    root = root.resolve(strict=True)
    named = _manifest(raw, MANIFEST)
    layers = named["layers"]
    refs = [row for row in layers if row["mediaType"] == MANIFEST]
    indexes = [row for row in layers if row["mediaType"] == INDEX]
    if refs or indexes:
        # The legacy anchor includes the selected child and a multi-platform list.
        _require(len(refs) == len(indexes) == 1 and _descriptor(refs[0]) == expected)
        index = _manifest(_blob(root, indexes[0], metadata=True, observe_metadata=observe_metadata), INDEX)
        entries = index["manifests"]
        _require(type(entries) is list and 1 <= len(entries) <= 2)
        by_runner = {}
        for entry in entries:
            _require(type(entry) is dict and set(entry) == {"mediaType", "digest", "runner", "format"})
            runner = entry["runner"]
            _require((runner, entry["format"]) in (("llamacpp", "gguf"), ("mlx", "safetensors")))
            _require(entry["mediaType"] == MANIFEST and runner not in by_runner)
            _require(type(entry["digest"]) is str and entry["digest"].startswith("sha256:")
                     and valid_digest(entry["digest"][7:]) and entry["digest"] not in by_runner.values())
            by_runner[runner] = entry["digest"]
        _require(by_runner.get("llamacpp") == refs[0]["digest"])
        child = _manifest(_blob(root, refs[0], metadata=True, observe_metadata=observe_metadata), MANIFEST)
        _require(child.get("runner") == named.get("runner") == "llamacpp")
        _require(child["config"] == named["config"])
        _require(child["layers"] == [row for row in layers if row not in refs + indexes])
        layers = child["layers"]
    else:
        _require(hashlib.sha256(raw).hexdigest() == expected)

    config = strict_json(_blob(root, named["config"], metadata=True, observe_metadata=observe_metadata))
    _require(type(config) is dict and config.get("model_format") == "gguf")
    for key in ("remote_host", "remote_model"):
        _require(key not in config or config[key] == "")
    _require(sum(row["mediaType"] == WEIGHT for row in layers) == 1)
    if serving_paths is not None:
        by_type = (row for kind in (WEIGHT, PROJECTOR) for row in layers if row["mediaType"] == kind)
        _require(serving_paths == tuple(root / "blobs" / ("sha256-" + _descriptor(row))
                                        for row in by_type))
    for row in layers:
        _require(row["mediaType"] in {WEIGHT, PROJECTOR,
                                     "application/vnd.ollama.image.template",
                                     "application/vnd.ollama.image.license",
                                     "application/vnd.ollama.image.params"})
        _blob(root, row, check_layer=check_layer)
    return expected


def verified_digest(model_root: Path, named_manifest: bytes, expected: str) -> str | None:
    """Caller supplies the approved root, named bytes and candidate runnable digest."""
    try:
        return _verify(model_root, named_manifest, expected)
    except (OSError, RuntimeError, TypeError, ValueError, AttributeError):
        return None
