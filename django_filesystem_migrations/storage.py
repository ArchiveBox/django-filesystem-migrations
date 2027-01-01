"""Local files with optional read-through to the same key in Django storage."""

import hashlib
from pathlib import Path

from django.core.exceptions import SuspiciousFileOperation
from django.core.files.storage import FileSystemStorage, Storage
from django.db.models import QuerySet


class LocalStorage(FileSystemStorage):
    """Keep the writable location local. Resolve the remote only on a missing read."""

    _allow_overwrite: bool  # Set by FileSystemStorage.__init__.

    @property
    def remote(self) -> Storage | None:
        return None

    @staticmethod
    def valid_name(name: str) -> bool:
        return bool(name) and "\\" not in name and "\x00" not in name and all(part not in {"", ".", ".."} for part in name.split("/"))

    def generate_filename(self, filename) -> str:
        # Django normally rewrites spaces and punctuation. Existing objects
        # must keep exactly the same keys when registered through a FileField.
        filename = str(filename)
        if not self.valid_name(filename):
            raise SuspiciousFileOperation(filename)
        return filename

    def get_available_name(self, name, max_length=None) -> str:
        if max_length and len(name) > max_length:
            raise SuspiciousFileOperation(name)
        name = self.generate_filename(str(name))
        # FileSystemStorage retries collisions by asking for a new name.
        # Returning the same occupied key would spin forever. A remote-only
        # key is still free locally, so bypass the catalog here.
        if not self._allow_overwrite and super().exists(name):
            raise FileExistsError(name)
        return name

    def path(self, name):
        path = super().path(name)
        if name and (not self.valid_name(str(name).rstrip("/")) or not Path(path).resolve().is_relative_to(Path(self.location).resolve())):
            raise SuspiciousFileOperation(str(name))
        return path

    def open_remote(self, remote, name, mode):
        return remote.open(name, mode)

    def open(self, name, mode="rb"):
        try:
            return super().open(name, mode)
        except FileNotFoundError:
            if mode not in ("r", "rb", "rt"):
                raise
            remote = self.remote
            if remote is None:
                raise
            return self.open_remote(remote, name, mode)

    def recorded(self, name: str) -> QuerySet | None:
        """Scope the optional file catalog (path, size) to the owner of this key."""
        return None

    def exists(self, name):
        if super().exists(name):
            return True
        rows = self.recorded(name)
        return rows is not None and rows.filter(path=name).exists()

    def size(self, name):
        try:
            return super().size(name)
        except FileNotFoundError:
            rows = self.recorded(name)
            if rows is None:
                raise
            size = rows.filter(path=name).values_list("size", flat=True).first()
            if size is None:
                raise
            return size

    def children(self, name):
        directory = str(name).rstrip("/")
        prefix = directory + "/" if directory else ""
        # A paused generator must never pin a SQLite read cursor while the
        # caller fetches remote bytes. Exhaust one keyset page at a time.
        rows = self.recorded(name)
        if rows is None:
            return
        rows = rows.filter(path__startswith=prefix).order_by("pk").values_list("pk", "path", "size")
        remaining = rows
        while page := list(remaining[:500]):
            for _, key, size in page:
                # SQLite LIKE folds case. Object keys do not.
                if key.startswith(prefix):
                    yield key[len(prefix) :], size
            if len(page) < 500:
                break
            remaining = rows.filter(pk__gt=page[-1][0])


def compare_remote(remote: Storage, name: str, expected: str) -> None:
    """Compare a pre-existing remote object against the local SHA-256."""
    sha256 = getattr(remote, "sha256", None)
    if sha256 is not None:
        digest = sha256(name)
    else:
        with remote.open(name, "rb") as saved:
            # Django storage streams need only provide read(), not readinto().
            digest_bytes = hashlib.sha256()
            while chunk := saved.read(1024 * 1024):
                digest_bytes.update(chunk)
            digest = digest_bytes.digest()
    if digest != bytes.fromhex(expected):
        raise FileExistsError(name)


def fingerprint(info):
    # ctime catches same-size edits even when a subprocess restores mtime.
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def cached_sha256(signature: list[int], saved: tuple[int, int, str] | None) -> str | None:
    """Reuse a saved digest only for a file unchanged since the report began."""
    # ctime catches same-size edits even when a subprocess restores mtime.
    if saved and saved[0] == signature[2] and max(signature[3], signature[4]) < saved[1]:
        return saved[2]
    return None
