"""Publish immutable local files and explicit replacements to Django storage."""

import hashlib
import os
import stat
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed, wait
from pathlib import Path

from django.core.files import File
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage

from .storage import cached_sha256, compare_remote, fingerprint

UPLOAD_BATCH_SIZE = 64
SMALL_UPLOAD_BYTES = 256 * 1024

# A page of small writes can run concurrently without buffering more than
# 16 MiB of payloads. Multipart uploads have their own internal parallelism.
uploads = ThreadPoolExecutor(max_workers=4, thread_name_prefix="upload")
small_uploads = ThreadPoolExecutor(max_workers=UPLOAD_BATCH_SIZE, thread_name_prefix="small-upload")


# api: ignore
class UploadQueue:
    """Drain completed transfers in completion order, retaining a page in flight."""

    def __init__(self, stack):
        self.stack = stack
        self.jobs = {}

    def __len__(self):
        return len(self.jobs)

    def submit(self, context, operation, *args, small=False, **kwargs):
        if self.stack is not None:
            # Register after the caller has acquired its upload claim. Even
            # a failed directory scan must finish PUTs before releasing it.
            self.stack.callback(wait, self.jobs)
            self.stack = None
        pool = small_uploads if small else uploads
        self.jobs[pool.submit(operation, *args, **kwargs)] = context

    def completed(self, keep=0):
        for job in as_completed(self.jobs):
            yield job, self.jobs.pop(job)
            if len(self.jobs) <= keep:
                break


def _destination(remote, name):
    path = Path(remote.path(name))
    # Check parents before mkdir or opening a file. The configured storage
    # root itself may be a symlink (for example /tmp on macOS).
    root = Path(remote.location)
    if path.parent.resolve() != root.resolve() / path.parent.relative_to(root):
        raise ValueError(name)
    return path


def _save_exact(remote, name, content, *, replace=False):
    saved = remote._save(name, content) if replace else remote.save(name, content)
    if saved != name:
        # A concurrent writer may have won since LIST. Django can then
        # create a new, uniquely suffixed object. Only remove our own result.
        remote.delete(saved)
        raise FileExistsError(name)


def replace_output(remote, name, source, existing, started, digest):
    if isinstance(remote, FileSystemStorage):
        import shutil

        from atomicwrites import atomic_write

        path = _destination(remote, name)
        if path.is_symlink():
            raise FileExistsError(name)
        if started is not None and path.stat().st_mtime > started:
            # Recover a crash after publication but before the checkpoint.
            return compare_remote(remote, name, digest)
        with atomic_write(path, mode="wb", overwrite=True) as target:
            shutil.copyfileobj(source, target)
        return
    if not hasattr(remote, "replace_existing"):
        from copy import copy

        # Django's save() picks a different filename on collision. A declared
        # replacement must keep the exact validated storage key. Set overwrite
        # options on a private copy so unrelated uploads keep their defaults.
        if hasattr(remote, "overwrite_files"):
            remote = copy(remote)
            remote.overwrite_files = True
        if hasattr(remote, "write_mode"):
            remote = copy(remote)
            remote.write_mode = "overwrite"
        _save_exact(remote, name, File(source, name=name), replace=True)
        return
    remote.replace_existing(name, File(source, name=name), existing.get(name) if existing else None, started, digest)


def upload_file(storage, name, expected=None, existing=None, replacement=False, source_name=None, saved_hash=None, *, remote=None) -> str:
    """Publish from local storage, optionally using a worker's listing and file fingerprint."""
    if remote is None:
        remote = storage.remote
    path = Path(storage.path(source_name or name))
    if expected is None:
        expected = fingerprint(path.lstat())
    # A local miss here must never re-upload the remote fallback.
    with path.open("rb") as source:
        if fingerprint(os.fstat(source.fileno())) != expected:
            raise OSError(f"Changed before upload: {name}")
        if existing is None and hasattr(remote, "existing_outputs"):
            if replacement:
                # A direct File.publish has no worker listing. Obtain the
                # current ETag for the replacement's conditional write.
                existing = remote.existing_outputs(name)
            elif getattr(remote, "if_none_match", False) and not getattr(remote, "link_suffix", None):
                # The conditional PUT detects collisions without a HEAD.
                # Separate link markers cannot be protected by that PUT.
                existing = {}
        # A takeover can leave large, different versions on two nodes.
        # Reject unequal lengths from the fresh LIST before reading either
        # file. Equal sizes still require digest verification. Aliases have
        # no direct listing and explicit reruns can replace a different size.
        listed_size = None
        if isinstance(existing, Mapping) and existing and hasattr(remote, "listed_size"):
            listed_size = remote.listed_size(name, existing.get(name))
            if not replacement and listed_size is not None and listed_size != expected[2]:
                raise FileExistsError(name)
        if isinstance(remote, FileSystemStorage):
            # A native link is mutable and can point outside the bucket.
            # Never follow it to compare bytes or report a successful PUT.
            destination = _destination(remote, name)
            try:
                info = destination.lstat()
            except FileNotFoundError:
                exists = False
            else:
                if stat.S_ISLNK(info.st_mode):
                    raise FileExistsError(name)
                exists = True
                # A backend can expose an existing object as a stream.
                # Only a regular file has a byte count suitable for comparison.
                if stat.S_ISREG(info.st_mode):
                    listed_size = info.st_size
        else:
            exists = name in existing if existing is not None else remote.exists(name)
        digest = None if exists else cached_sha256(expected, saved_hash)
        if digest is None:
            saved_hash = None
            digest = hashlib.file_digest(source, "sha256").hexdigest()
            source.seek(0)
        if exists and replacement:
            # A multipart completion can outlive the client. Replacing its
            # already correct output on every pass repeats the same timeout
            # and prevents the transfer from completing. Compare only direct
            # files of matching size, never follow a stored symlink to decide
            # a replacement. Different bytes still require the original ETag.
            same_size = listed_size == expected[2]
            if same_size:
                try:
                    compare_remote(remote, name, digest)
                except FileExistsError:
                    same_size = False
            if not same_size:
                replace_output(remote, name, source, existing, None, digest)
        elif exists and isinstance(existing, Mapping) and (verify := getattr(remote, "verify_existing", None)):
            verify(name, bytes.fromhex(digest), existing.get(name))
        elif exists:
            compare_remote(remote, name, digest)
        else:
            try:
                _save_exact(remote, name, File(source, name=name))
            except FileExistsError:
                # Conditional writes can fail after the SDK consumed the body.
                if saved_hash:
                    source.seek(0)
                    digest = hashlib.file_digest(source, "sha256").hexdigest()
                compare_remote(remote, name, digest)

    if fingerprint(path.lstat()) != expected:
        raise OSError(f"Changed during upload: {name}")
    return digest


# api: ignore
def upload_link(storage, name, target, existing, *, native, replacement, suffix):
    """Preserve symlink text independently of whether the target is cached here."""

    remote = storage.remote
    data = os.fsencode(target)
    digest = hashlib.sha256(data).hexdigest()
    if isinstance(remote, FileSystemStorage) and native:
        # Only verified relative symlinks can be native on another
        # filesystem. A copied absolute symlink could read that host's own files.
        path = _destination(remote, name)
        if Path(target).is_absolute() or not (path.parent / target).resolve().is_relative_to(Path(remote.location).resolve()):
            raise ValueError(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.symlink_to(target)
        except FileExistsError:
            if not path.is_symlink():
                raise
            if os.readlink(path) != target:
                if not replacement:
                    raise
                from tempfile import TemporaryDirectory

                # Never write through the old symlink, even momentarily. Rename
                # within the same filesystem so readers see either whole target.
                with TemporaryDirectory(dir=path.parent) as tmp:
                    pending = Path(tmp) / "symlink"
                    pending.symlink_to(target)
                    pending.replace(path)
        return digest

    # Object stores can represent a symlink as one small
    # object. Keep the exact target, even for a chain, directory, cycle or
    # broken symlink. Only readers resolve it, checking containment at each hop.
    link = name + suffix
    # A direct object would mask the link. Some listings include a None
    # placeholder at the logical name for a link with no direct object.
    if isinstance(remote, FileSystemStorage):
        # Marker files are regular objects too. Check both paths without
        # following any link already present at the destination.
        direct = os.path.lexists(_destination(remote, name))
        if _destination(remote, link).is_symlink():
            raise FileExistsError(link)
    elif existing is None:
        direct = remote.exists(name)
    else:
        direct = name in existing and (not isinstance(existing, Mapping) or existing[name] is not None)
    if direct:
        raise FileExistsError(name)
    if link in existing if existing is not None else remote.exists(link):
        if replacement:
            replace_output(remote, link, ContentFile(data), existing, None, digest)
        else:
            compare_remote(remote, link, digest)
    else:
        _save_exact(remote, link, ContentFile(data))
    return digest
