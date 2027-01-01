"""Local files with optional read-through to the same key in Django storage."""

import hashlib
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from threading import BoundedSemaphore

from django.core.exceptions import SuspiciousFileOperation
from django.core.files.storage import FileSystemStorage, Storage
from django.db.models import QuerySet

# Bound simultaneous cold reads across requests, including restores.
DOWNLOAD_WORKERS = 4
_downloads = BoundedSemaphore(DOWNLOAD_WORKERS)


class LocalStorage(FileSystemStorage):
    """Provide a `remote` property and optionally override `recorded()` to expose a file catalog.
    Writes stay local. A read-only open can use the remote when local bytes are missing. `exists()`, `size()`
    and `children()` can consult the catalog without a network listing. `listdir(path)` combines the local
    directory with immediate children from that catalog.
    """

    temp_prefix = ".restore-"
    link_suffix: str | None = None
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

    @staticmethod
    def read_remote(name, open_file):
        """Applications with in-flight uploads can wait on a missing key here."""
        return open_file()

    def open_remote(self, remote, name, mode):
        return self.read_remote(name, lambda: remote.open(name, mode))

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

    def listdir(self, path):
        rows = self.recorded(path)
        try:
            dirs, files = super().listdir(path)
        except FileNotFoundError:
            if rows is None:
                raise
            dirs, files = [], []
        directories = {entry for entry in dirs if self.valid_name(entry)}
        names = {entry for entry in files if self.valid_name(entry)}
        if rows is not None:
            from django.db.models import Case, CharField, F, Value, When
            from django.db.models.functions import StrIndex, Substr

            # Only immediate children are needed, even for a deep tree.
            prefix = str(path).rstrip("/") + "/" if path else ""
            if prefix:
                # SQLite LIKE folds case, but these are literal object keys.
                rows = rows.alias(parent=Substr("path", 1, len(prefix))).filter(parent=prefix)
            slash = StrIndex("relative", Value("/"))
            rows = rows.annotate(relative=Substr("path", len(prefix) + 1), slash=slash)
            child = Case(When(slash__gt=0, then=Substr("relative", 1, slash)), default=F("relative"), output_field=CharField())
            for entry in rows.values_list(child, flat=True).distinct().iterator():
                name = entry.rstrip("/")
                if self.valid_name(name) and name not in names and name not in directories:
                    (directories if entry.endswith("/") else names).add(name)
        return sorted(directories), sorted(names)

    def chunks(self, name):
        """Read a sequential stream without restoring it into the local directory."""
        try:
            # LocalStorage.open falls through to a spooled remote file. Keep
            # misses here so sequential reads share the bounded GET stream.
            source = super().open(name, "rb")
        except FileNotFoundError:
            with _downloads, self._remote_chunks(name) as chunks:
                yield from chunks
        else:
            with source:
                yield from source.chunks()

    @contextmanager
    def _remote_chunks(self, name, *, follow_links=True):
        backend = self.remote
        if backend is None:
            raise FileNotFoundError(name)
        open_stream = getattr(backend, "open_stream", None)
        if open_stream is not None:
            # During restore a missing key can be a stored symlink. Look it
            # up before waiting on a publisher that may be our own worker.
            stream = self.read_remote(name, lambda: open_stream(name)) if follow_links else open_stream(name, follow_links=False)
            if stream is not None:
                with stream as body:
                    yield body.iter_chunks(chunk_size=1024 * 1024)
                return
        with self.open_remote(backend, name, "rb") as remote:
            yield remote.chunks()

    def restore_root(self, path: Path) -> Path:
        """By default a restored link can only reach this storage location."""
        return Path(self.location)

    def permitted_shared_file(self, root, path, current, *, links, authorize):
        return False

    def restore_link(self, name, target):
        destination = os.path.normpath(os.path.join(os.path.dirname(name), target))
        if not self.valid_name(destination):
            raise SuspiciousFileOperation(name)
        return destination

    def restore(self, name, *, recorded=True, authorize=None, regular_only=False):
        """Restore missing local bytes and recreate relative links after restoring their targets. Use `restore_root()` to limit link destinations."""
        path = Path(self.path(name))
        root = self.restore_root(path)
        if path.is_file() and not path.is_symlink() and path.resolve() == path:
            return path
        rows = self.recorded(name) if recorded else None
        if rows is not None and not rows.filter(path=name).exists() and not path.is_symlink():
            raise FileNotFoundError(name)
        # Link and body can be evicted independently. Resolve each edge using
        # the local directory entry first, then the remote one. Never copy a
        # target's bytes into the symlink name or create a file through a symlink.
        links = {}
        remote = self.remote
        for _ in range(16):
            if name in links:
                raise SuspiciousFileOperation("Cyclic storage link")
            current = Path(self.location) / name
            if not current.is_relative_to(root):
                # Ownership checks belong to the application and must run
                # before fetching any bytes from another owner's directory.
                if not self.permitted_shared_file(root, path, current, links=links, authorize=authorize):
                    raise PermissionError(name)
                break
            if current.parent.resolve() != current.parent or (regular_only and current.is_symlink()):
                raise SuspiciousFileOperation(name)
            if current.is_symlink():
                links[name] = os.readlink(current)
                name = self.restore_link(name, links[name])
                continue
            if current.is_file():
                break
            if isinstance(remote, FileSystemStorage):
                source = Path(remote.path(name))
                if source.parent.resolve() != source.parent:
                    raise SuspiciousFileOperation(name)
                if source.is_symlink():
                    if regular_only:
                        raise PermissionError(name)
                    links[name] = os.readlink(source)
                    name = self.restore_link(name, links[name])
                    continue
            try:
                with _downloads, self._remote_chunks(name, follow_links=False) as chunks:
                    if not current.parent.is_dir():
                        current.parent.mkdir(parents=True, exist_ok=True)
                    with tempfile.NamedTemporaryFile(dir=current.parent, prefix=self.temp_prefix, delete=False) as tmp:
                        try:
                            for chunk in chunks:
                                tmp.write(chunk)
                            tmp.close()
                            try:
                                os.link(tmp.name, current)
                            except FileExistsError:
                                if current.is_symlink() or not current.is_file():
                                    raise
                        finally:
                            os.unlink(tmp.name)
            except FileNotFoundError:
                if regular_only:
                    raise
                if linked_output := getattr(remote, "linked_output", None):
                    name = self.read_remote(name, lambda name=name, lookup=linked_output: lookup(name, links=links))
                elif remote is not None and self.link_suffix:
                    with remote.open(name + self.link_suffix, "rb") as stored:
                        links[name] = os.fsdecode(stored.read(4096))
                    name = self.restore_link(name, links[name])
                else:
                    raise
                continue
            break
        else:
            raise SuspiciousFileOperation("Excessive storage links")

        # A concurrent producer wins. Check the exact symlink before reusing
        # it, including when the reader began with a dangling local symlink.
        for alias, target in reversed(links.items()):
            link = Path(self.location) / alias
            if not link.parent.is_dir():
                link.parent.mkdir(parents=True, exist_ok=True)
            # A component followed by ".." may itself be a symlink. The
            # kernel must reach precisely the body we just validated.
            if link.parent.resolve() != link.parent or (link.parent / target).resolve() != current:
                raise SuspiciousFileOperation(alias)
            try:
                link.symlink_to(target)
            except FileExistsError:
                if not link.is_symlink() or os.readlink(link) != target:
                    raise
        return path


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


# api: ignore
def cached_sha256(signature: list[int], saved: tuple[int, int, str] | None) -> str | None:
    """Reuse a saved digest only for a file unchanged since the report began."""
    # ctime catches same-size edits even when a subprocess restores mtime.
    if saved and saved[0] == signature[2] and max(signature[3], signature[4]) < saved[1]:
        return saved[2]
    return None
