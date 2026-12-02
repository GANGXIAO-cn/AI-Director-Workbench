"""Frozen image inputs and the ordered attachment record for each dispatch."""
from dataclasses import asdict, dataclass, replace
import fcntl
import json
import os
from pathlib import Path

from PIL import Image, features

from .storage import canonical, write_atomic


@dataclass(frozen=True)
class RequestImage:
    role: str
    sourceName: str
    sourceSha256: str
    name: str
    sha256: str

    @classmethod
    def original(cls, entry, name):
        if Path(name).name in ("", ".", ".."):
            raise ValueError("图片附件名称无效")
        return cls(entry["role"], entry["name"], entry.get("sourceSha256", entry["sha256"]),
                   Path(name).name, entry["sha256"])


def assessment_version(store, digest, *, detail):
    """Name-independent conversion recipe. Increment the revision when encoder options change."""
    from .imageassess import ASSESS_EDGE, assess_attachment
    store.blob_path(digest)  # Validate the digest before using it as a cache key.
    recipe = f"assessment-v1-{detail}-{ASSESS_EDGE}-{Image.__version__}-{features.version_codec('jpg')}"
    folder = store.root / "image-cache" / "recipes" / recipe / digest[:2]
    folder.mkdir(parents=True, exist_ok=True)
    index = folder / digest
    def cached():
        if index.is_file():
            entry = json.loads(index.read_bytes())
            if store.blob_path(entry['sha256']).is_file():
                return entry
    result = cached()
    if result:
        return result
    with (folder / "conversion.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = cached()
        if result:
            return result
        image = assess_attachment("image", store.read_blob(digest), preserve_detail=detail)
        result = dict(sha256=store.put_blob(image['data']), suffix=Path(image['name']).suffix)
        write_atomic(index, canonical(result))
        return result


def detail_image(store, entry, stem):
    version = assessment_version(store, entry["sha256"], detail=True)
    return replace(RequestImage.original(entry, stem), name=Path(stem).name + version['suffix'],
                   sha256=version['sha256'])


def compact_image(store, entry, stem):
    version = assessment_version(store, entry["sha256"], detail=False)
    return replace(RequestImage.original(entry, stem), name=Path(stem).name + version['suffix'],
                   sha256=version['sha256'])


def assessment_entry(store, asset, stem, role='image'):
    version = assessment_version(store, asset['sha256'], detail=False)
    return dict(role=role, name=stem+version['suffix'], data=store.read_blob(version['sha256']),
                sourceSha256=asset['sha256'])


def executor_images(store, executor, request):
    """Only known read-only transports receive a shared path. Others get their own writable file."""
    paths = []
    for image in request.images:
        if not isinstance(image, RequestImage):
            paths.append(image)
            continue
        source = store.blob_path(image.sha256)
        if not source.is_file():
            raise FileNotFoundError(source)
        if getattr(executor, 'reads_blob_bytes', False):
            path = source
        elif getattr(executor, 'shared_image_reader', False):
            # Suffix and candidate name are used by CLI transports. Keep aliases outside writable run dirs.
            path = store.root / 'image-cache' / 'names' / image.sha256 / image.name
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                path.symlink_to(os.path.relpath(source, path.parent))
            except FileExistsError:
                if not path.is_symlink() or path.resolve() != source:
                    raise ValueError(f'图片引用与原件不一致：{path.name}')
        else:
            path = store.materialize_blob(image.sha256, request.workdir / image.name)
        paths.append(path)
    return replace(request, images=paths) if request.images else request


def record(db, store, project, owner, request):
    images = [dict(asdict(i), format=Path(i.name).suffix.lstrip(".").lower()) for i in request.images]
    if images or request.attempt > 1:
        scope = request.workdir.relative_to(store.root / 'runs').as_posix()
        db.execute("INSERT INTO request_image_dispatch(project_id,owner,scope,attempt,images) VALUES(?,?,?,?,?)",
                   (project, owner, scope, request.attempt, canonical(images).decode()))


def dispatches(db, owner):
    return [dict(scope=scope, attempt=attempt, images=json.loads(images))
            for scope, attempt, images in db.execute(
                "SELECT scope,attempt,images FROM request_image_dispatch WHERE owner=? ORDER BY id", (owner,))]


def referenced_hashes(db):
    for (images,) in db.execute("SELECT images FROM request_image_dispatch"):
        for item in json.loads(images):
            yield item['sourceSha256']
            yield item['sha256']
