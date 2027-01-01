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


def test_merge_conflict_keeps_matching_link(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    for root, filename in ((old, "LICENSE"), (new, "pyproject.toml")):
        root.mkdir()
        (root / "link").symlink_to("content")
        copy2(ROOT / filename, root / "content")
    with pytest.raises(MigrationError):
        move_tree(old, new)
    assert (new / "link").readlink() == Path("content")


def test_merge_rejects_a_pipe(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    os.mkfifo(old / "pipe")
    with pytest.raises(MigrationError, match="Unsupported"):
        move_tree(old, new)
    assert not (new / "pipe").exists()


def test_upload_collision_and_symlink(tmp_path):
    from django_filesystem_migrations.uploads import upload_file

    local = FileSystemStorage(location=ROOT)
    remote = FileSystemStorage(location=tmp_path)
    key = "LICENSE"
    copy2(ROOT / key, tmp_path / key)
    # The local listing may predate a successful concurrent upload.
    assert upload_file(local, key, existing={}, remote=remote) == hashlib.sha256((ROOT / key).read_bytes()).hexdigest()
    assert list(tmp_path.iterdir()) == [tmp_path / key]
    (tmp_path / key).unlink()
    (tmp_path / key).symlink_to(ROOT / key)
    with pytest.raises(FileExistsError):
        upload_file(local, key, remote=remote)


def test_upload_link_respects_destination(tmp_path):
    from django_filesystem_migrations.uploads import upload_link

    class Storage(LocalStorage):
        @property
        def remote(self):
            return FileSystemStorage(location=tmp_path / "remote")

    storage = Storage(location=ROOT)
    root = Path(storage.remote.location)
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "redirect").symlink_to(outside)
    with pytest.raises(ValueError):
        upload_link(storage, "redirect/nested/link", "../../remote/LICENSE", None, native=True, replacement=False, suffix=".link")
    assert not (outside / "nested").exists()
    (root / "LICENSE.link").write_text("LICENSE")
    copy2(ROOT / "LICENSE", root / "LICENSE")
    with pytest.raises(FileExistsError):
        upload_link(storage, "LICENSE", "LICENSE", None, native=False, replacement=False, suffix=".link")


def test_stale_listing_does_not_leave_alternate_key():
    from django.core.files.storage import InMemoryStorage

    from django_filesystem_migrations.uploads import upload_file

    remote = InMemoryStorage()
    local = FileSystemStorage(location=ROOT)
    first = upload_file(local, "LICENSE", existing={}, remote=remote)
    assert upload_file(local, "LICENSE", existing={}, remote=remote) == first
    assert remote.listdir("") == ([], ["LICENSE"])


def test_merge_rejects_file_at_destination(tmp_path):
    source = tmp_path / "old"
    source.mkdir()
    target = Path(copy2(ROOT / "LICENSE", tmp_path))
    with pytest.raises(MigrationError):
        move_tree(source, target)
    assert target.read_bytes() == (ROOT / "LICENSE").read_bytes()


def test_stream_restore_and_evict(tmp_path):
    from django_filesystem_migrations.files import local_outputs, remove_uploaded

    remote = FileSystemStorage(location=tmp_path / "remote")

    class Storage(LocalStorage):
        @property
        def remote(self):
            return remote

    local = tmp_path / "local"
    storage = Storage(location=local)
    remote_root = Path(remote.location)
    remote_root.mkdir()
    copy2(ROOT / "LICENSE", remote_root)
    (remote_root / "terms").symlink_to("LICENSE")
    original = (ROOT / "LICENSE").read_bytes()
    assert b"".join(storage.chunks("LICENSE")) == original
    assert not local.exists()
    link = storage.restore("terms")
    assert link.is_symlink() and link.read_bytes() == original
    body = local / "LICENSE"
    aliases = {}
    entries = dict(local_outputs(local, local, aliases=aliases))
    assert set(entries) == {"LICENSE"}
    assert aliases["terms"][0] == "LICENSE"
    assert not remove_uploaded(body, entries["LICENSE"], hashlib.sha256((ROOT / "README.md").read_bytes()).hexdigest())
    assert body.read_bytes() == original
    assert remove_uploaded(body, entries["LICENSE"], hashlib.sha256(original).hexdigest(), aliases=[(link, local, "LICENSE")])
    assert not link.is_symlink() and not body.exists()
    assert (remote_root / "terms").read_bytes() == original
    (remote_root / "external").symlink_to("../LICENSE")
    with pytest.raises(SuspiciousFileOperation):
        storage.restore("external")
    assert not (local / "external").is_symlink()


def test_upload_queue_finishes_writes_before_releasing_the_owner(tmp_path):
    from contextlib import ExitStack

    from django_filesystem_migrations.uploads import UploadQueue, upload_file

    local = LocalStorage(location=ROOT)
    destination = FileSystemStorage(location=tmp_path)
    names = ["LICENSE", "pyproject.toml", "README.md"]

    def check_published():
        for name in names:
            assert (tmp_path / name).read_bytes() == (ROOT / name).read_bytes()

    with ExitStack() as stack:
        queue = UploadQueue(stack)
        stack.callback(check_published)
        for name in names:
            queue.submit(name, upload_file, local, name, remote=destination)
        for future, name in queue.completed(keep=1):
            assert future.result() == hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
        assert len(queue) == 1
        # An interrupted scan leaves the final write to the exit stack.
