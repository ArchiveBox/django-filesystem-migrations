import hashlib
import os
from pathlib import Path
from shutil import copy2

import pytest
from django.core.exceptions import SuspiciousFileOperation
from django.core.files.storage import FileSystemStorage

from django_filesystem_migrations.files import MigrationError, move_tree, trees_match
from django_filesystem_migrations.storage import LocalStorage, cached_sha256, compare_remote, fingerprint

ROOT = Path(__file__).resolve().parents[1]


def test_merge_preserves_extra_files_and_rechecks_source(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    copy2(ROOT / "LICENSE", source)
    copy2(ROOT / "pyproject.toml", target)
    (source / "license-link").symlink_to("LICENSE")
    for _ in range(2):
        assert move_tree(source, target) == (source, target)
        assert trees_match(source, target)
        assert (target / "license-link").readlink() == Path("LICENSE")
        assert (target / "pyproject.toml").read_bytes() == (ROOT / "pyproject.toml").read_bytes()
    copy2(ROOT / "pyproject.toml", source / "LICENSE")
    assert not trees_match(source, target)
    with pytest.raises(MigrationError, match="overwrite"):
        move_tree(source, target)
    assert (target / "LICENSE").read_bytes() == (ROOT / "LICENSE").read_bytes()


def test_merge_refuses_destination_directory_symlink(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    (source / "licenses").mkdir(parents=True)
    copy2(ROOT / "LICENSE", source / "licenses")
    target.mkdir()
    (tmp_path / "other").mkdir()
    (target / "licenses").symlink_to(tmp_path / "other", target_is_directory=True)
    with pytest.raises(MigrationError, match="overwrite"):
        move_tree(source, target)
    assert not list((tmp_path / "other").iterdir())


def test_storage_keeps_keys_and_prefers_local_bytes(tmp_path):
    class Storage(LocalStorage):
        @property
        def remote(self):
            return FileSystemStorage(location=tmp_path / "remote")

    storage = Storage(location=tmp_path / "local")
    key = "licenses/MIT (2026).txt"
    with (ROOT / "LICENSE").open("rb") as stream:
        assert storage.remote.save(key, stream) == key
    original = (ROOT / "LICENSE").read_bytes()
    with storage.open(key) as saved:
        assert saved.read() == original
    assert not Path(storage.path(key)).exists()
    with (ROOT / "pyproject.toml").open("rb") as stream:
        assert storage.save(key, stream) == key
    with storage.open(key) as saved:
        assert saved.read() == (ROOT / "pyproject.toml").read_bytes()
    with pytest.raises(FileExistsError):
        storage.get_available_name(key)
    with pytest.raises(FileExistsError), (ROOT / "LICENSE").open("rb") as stream:
        storage.save(key, stream)
    assert Path(storage.path(key)).read_bytes() == (ROOT / "pyproject.toml").read_bytes()
    compare_remote(storage.remote, key, hashlib.sha256(original).hexdigest())
    with pytest.raises(FileExistsError):
        compare_remote(storage.remote, key, hashlib.sha256((ROOT / "pyproject.toml").read_bytes()).hexdigest())
    with pytest.raises(SuspiciousFileOperation):
        storage.open("../LICENSE")
    overwrite = Storage(location=storage.location, allow_overwrite=True)
    with (ROOT / "LICENSE").open("rb") as stream:
        assert overwrite.save(key, stream) == key
    assert Path(storage.path(key)).read_bytes() == original


def test_same_size_edit_with_restored_mtime_invalidates_digest(tmp_path):
    from time import time_ns

    path = Path(copy2(ROOT / "LICENSE", tmp_path))
    data = path.read_bytes()
    info = path.stat()
    digest = hashlib.sha256(data).hexdigest()
    saved = len(data), time_ns(), digest
    assert cached_sha256(fingerprint(info), saved) == digest
    path.write_bytes(data.upper())
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert cached_sha256(fingerprint(path.stat()), saved) is None
