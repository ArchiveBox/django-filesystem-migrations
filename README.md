# django-filesystem-migrations

Manage some files linked to a row in django, and handle moving/tranforming the files over time just like django migrations do for the database.
Great for apps that have to manage a bunch of filesystem data alongside their database and decide to change the layout over time.

Files can be upgraded one row at a time in a background worker, and reads to unmigrated records are smoothly translated between old version and new version until the migration is complete.

Install from GitHub with `uv add git+https://github.com/ArchiveBox/django-filesystem-migrations.git`. Requires Python 3.13+ and Django 5.2+.

```python
from pathlib import Path

from django.conf import settings
from django.db import models
from django_filesystem_migrations import Filesystem, Migration
from django_filesystem_migrations.models import File, ModelWithFilesystem


def directory(document, version):
    return Path(settings.MEDIA_ROOT) / version / str(document.pk)


def rename(document, source, destination):
    if destination.is_dir() and not source.exists():
        return
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    source.rename(destination)


class Document(ModelWithFilesystem):
    """Your model, can be anything. Attach filesystem field to it + a path + migrations"""

    filesystem = Filesystem(
        path=directory,
        migrations=[Migration("1", "2", rename, backwards=rename)],
    )


class Attachment(File):
    document = models.ForeignKey(Document, on_delete=models.CASCADE)
```

Django manages the model fields through its usual schema migrations. New rows default to the latest layout. When adopting an existing directory tree, set each existing row's `fs_version` to the version actually on disk.

```python
# Read the current row's files without moving them.
directory_now = document.get_storage_path_for_version(document.fs_version)

# Run outside a database transaction, once per document.
document.filesystem.migrate(document)
document.filesystem.migrate(document, target="1")
```

The rename example assumes one filesystem and a single worker per document. The application owns scheduling, permissions and progress reporting. For directories on separate filesystems or interrupted copies, see [move_tree](#move_tree).

The abstract `File` model records a storage key, MIME type and byte count. After writers finish, publish under the same key to a configured Django backend.

```python
from django.core.files.storage import storages

digest = attachment.publish(storages["remote"])
```

Publishing returns the SHA-256 digest. Moving a directory does not rewrite stored file keys. Applications that store paths in the database can update those references in the migration's final callback.

## API Reference

- `django_filesystem_migrations` · [`Operation`](#operation) · [`Migration`](#migration) · [`Filesystem`](#filesystem)
- `files` · [`MigrationError`](#migrationerror) · [`trees_match`](#trees_match) · [`move_tree`](#move_tree) · [`local_outputs`](#local_outputs) · [`remove_uploaded`](#remove_uploaded)
- `models` · [`ModelWithFilesystem`](#modelwithfilesystem) · [`File`](#file) · [`missing_files`](#missing_files)
- `s3` · [`parse_s3_timestamp`](#parse_s3_timestamp) · [`S3Storage`](#s3storage)
- `storage` · [`LocalStorage`](#localstorage) · [`compare_remote`](#compare_remote) · [`fingerprint`](#fingerprint) · [`cached_sha256`](#cached_sha256)
- `uploads` · [`UploadQueue`](#uploadqueue) · [`replace_output`](#replace_output) · [`upload_file`](#upload_file) · [`upload_link`](#upload_link)

### `Operation`

[`from django_filesystem_migrations import Operation`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/__init__.py#L15)

```python
type Operation[T] = Callable[[T, Path, Path], tuple[Path, Path] | None]
```

### `Migration`

[`from django_filesystem_migrations import Migration`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/__init__.py#L19)

```python
@dataclass(frozen=True)
class Migration[T]:
    source: str | tuple[str, ...]
    target: str
    forwards: Operation[T]
    backwards: Operation[T] | None = None
    source_path: Callable[[T], Path] | None = None
```

Describe one step between layouts. Give `source` either one version or a tuple of versions sharing a
successor. Each version needs a unique route to the latest layout. Use `source_path(row)` to locate a historical
directory when the normal path function cannot.

Both `forwards(row, source, destination)` and `backwards(row, source, destination)` receive paths in the
direction of travel. Make each operation safe to repeat after partial work. Return a pair of paths for
deferred cleanup or `None` when there is nothing to clean up.

### `Filesystem`

[`from django_filesystem_migrations import Filesystem`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/__init__.py#L38)

```python
class Filesystem[T: Model]:
    def __init__(
        self,
        *,
        path: Callable[[T, str], Path],
        migrations: Sequence[Migration[T]],
        help_text: str = "",
        modified_field: str | None = None,
        normalize: Callable[[str], str] = str,
        finish: Callable[[T, str, Path | None, list[tuple[Path, Path]]], None] | None = None,
    ): ...

    def contribute_to_class(self, cls: type[T], name: str) -> None: ...

    def supports(self, version: str) -> bool: ...

    def plan(self, version: str, target: str) -> list[tuple[str, Operation[T], Callable[[T], Path] | None]]: ...

    def migrate(self, instance: T, *, target: str | None = None, source_dir: Path | None = None) -> list[tuple[Path, Path]]: ...
```

Declare this on a concrete [`ModelWithFilesystem`](#modelwithfilesystem). Supply `path(row, version)` returning a local
`Path` and an ordered sequence of migrations. The final target becomes `current`. The `paths` mapping records
the next version for every source. Use `normalize` to map historical spellings to declared versions.

Django adds an indexed `fs_version` field defaulting to the latest version. Its width fits the longest version
with a minimum of ten characters. `help_text` describes this field. `modified_field` names an optional timestamp
to update with the version. Use `finish(row, original_version, source_dir, moved)` to reconcile file metadata
and perform verified cleanup after the last step, before the row is updated.

#### `Filesystem.supports`

```python
def supports(self, version: str) -> bool: ...
```

Check whether a version is recognized after applying `normalize`.

#### `Filesystem.plan`

```python
def plan(self, version: str, target: str) -> list[tuple[str, Operation[T], Callable[[T], Path] | None]]: ...
```

Return ordered triples of destination version, operation and optional source locator for declared
versions. An unknown or disconnected version raises `ValueError`. A missing reverse operation raises
Django’s `IrreversibleError` before any files move.

#### `Filesystem.migrate`

```python
def migrate(self, instance: T, *, target: str | None = None, source_dir: Path | None = None) -> list[tuple[Path, Path]]: ...
```

Move the row to `target` or the current layout. An explicit `source_dir` overrides the first lookup.
Return the collected path pairs, or an empty list if no step was needed.

On failure the in-memory version is restored and the exception propagates. Completed filesystem operations
remain on disk. A saved row advances only if the database still holds its starting version. Reload the row
to check for a concurrent change or deletion.

### `MigrationError`

[`from django_filesystem_migrations.files import MigrationError`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/files.py#L19)

```python
class MigrationError(RuntimeError): ...
```

A filesystem operation could not preserve the original data.

### `trees_match`

[`from django_filesystem_migrations.files import trees_match`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/files.py#L23)

```python
def trees_match(old_dir: Path, new_dir: Path, *, preserved: Callable[[Path, Path], Path | None] | None = None) -> bool: ...
```

Check that every source entry survived the move. Extra destination files are allowed.
Supply `preserved(source, destination_directory)` to locate a saved copy of a conflicting file.

### `move_tree`

[`from django_filesystem_migrations.files import move_tree`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/files.py#L57)

```python
def move_tree(
    old_dir: Path,
    new_dir: Path,
    *,
    preserve: Callable[[Path, Path], Path] | None = None,
    preserved: Callable[[Path, Path], Path | None] | None = None,
) -> tuple[Path, Path] | None: ...
```

Try a rename first. A merge or cross-device move copies the tree and verifies the result,
leaving the original for the caller to clean up. A conflict raises [`MigrationError`](#migrationerror) unless
`preserve(source, destination_file)` saves the conflicting top-level file. Supply `preserved`
so [`trees_match()`](#trees_match) can find that copy.

### `local_outputs`

[`from django_filesystem_migrations.files import local_outputs`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/files.py#L146)

```python
def local_outputs(root, base, *, since=0, directories=None, aliases=None, valid_name=LocalStorage.valid_name, skip=None, priority=None): ...
```

Yield keys and lstat results, optionally collecting links without following them.

### `remove_uploaded`

[`from django_filesystem_migrations.files import remove_uploaded`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/files.py#L201)

```python
def remove_uploaded(path, info, digest, *, aliases=(), temp_prefix=".evict-"): ...
```

### `ModelWithFilesystem`

[`from django_filesystem_migrations.models import ModelWithFilesystem`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/models.py#L14)

```python
class ModelWithFilesystem(models.Model):
    @property
    def fs_migration_needed(self) -> bool: ...

    def get_storage_path_for_version(self, version: str | None = None) -> Path: ...
```

Inherit this abstract model and declare `filesystem = Filesystem(...)` on each concrete model.

#### `ModelWithFilesystem.fs_migration_needed`

```python
@property
def fs_migration_needed(self) -> bool: ...
```

Check whether the row’s recorded version differs from `filesystem.current`.

#### `ModelWithFilesystem.get_storage_path_for_version`

```python
def get_storage_path_for_version(self, version: str | None = None) -> Path: ...
```

Compute a canonical directory without probing disk. Omit `version` for the latest layout or
pass `row.fs_version` for the layout recorded in the database.

### `File`

[`from django_filesystem_migrations.models import File`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/models.py#L35)

```python
class File(models.Model):
    @staticmethod
    def guess_mimetype(path: str) -> str: ...

    def publish(self, remote: Storage, *, replace: bool = False) -> str: ...

    def save(self, *args, **kwargs): ...
```

Inherit this abstract model to register files by their storage key. Add the relationship to the owner.
Saving a `path` populates `size` and fills an empty `mimetype`. Override `guess_mimetype(path)` to customize
detection. Supply file metadata explicitly on bulk inserts.

#### `File.publish`

```python
def publish(self, remote: Storage, *, replace: bool = False) -> str: ...
```

Publish local bytes to a Django storage backend under the same key and return the hexadecimal
SHA-256 digest. This call waits for the upload. Identical existing content is accepted. Different content
raises `FileExistsError` unless `replace=True` and the backend supports replacement.

### `missing_files`

[`from django_filesystem_migrations.models import missing_files`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/models.py#L82)

```python
def missing_files(owners, files, owner_id: str, batch): ...
```

Pass owner and file querysets, the foreign key attribute name and a batch of field dictionaries.
Return the IDs of owners with existing files and the missing records to insert. Finish scanning first, then
call this function and insert the rows in the same short transaction.

### `parse_s3_timestamp`

[`from django_filesystem_migrations.s3 import parse_s3_timestamp`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/s3.py#L24)

```python
def parse_s3_timestamp(value): ...
```

### `S3Storage`

[`from django_filesystem_migrations.s3 import S3Storage`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/s3.py#L33)

```python
class S3Storage(DjangoS3Storage):
    def __init__(self, *, if_none_match: bool | None = None, **options): ...

    @property
    def transfer_client(self): ...

    def existing_outputs(self, prefix, *, new=False, listed=None): ...

    def listed_size(self, name, listed): ...

    def replace_existing(self, name, content, obj, started, digest): ...

    def replace(self, name, content, etag): ...

    @property
    def bucket(self): ...

    def open_body(self, name, *, follow_links=True): ...

    def open_stream(self, name, *, follow_links=True): ...

    def sha256(self, name): ...

    def verify_existing(self, name, expected, listed): ...

    def delete_versions(self, prefix, lost): ...

    def iter_objects(self, prefix): ...

    def open_range(self, name, start, stop): ...
```

Install the `s3` extra for S3 reads, verified uploads and conditional replacement.

#### `S3Storage.existing_outputs`

```python
def existing_outputs(self, prefix, *, new=False, listed=None): ...
```

Share a paginated listing of keys under `prefix` across a batch of uploads.

#### `S3Storage.open_range`

```python
def open_range(self, name, start, stop): ...
```

Read bytes beginning at `start` up to but excluding `stop`.

### `LocalStorage`

[`from django_filesystem_migrations.storage import LocalStorage`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/storage.py#L19)

```python
class LocalStorage(FileSystemStorage):
    @property
    def remote(self) -> Storage | None: ...

    @staticmethod
    def valid_name(name: str) -> bool: ...

    def generate_filename(self, filename) -> str: ...

    def get_available_name(self, name, max_length=None) -> str: ...

    def path(self, name): ...

    @staticmethod
    def read_remote(name, open_file): ...

    def open_remote(self, remote, name, mode): ...

    def open(self, name, mode="rb"): ...

    def recorded(self, name: str) -> QuerySet | None: ...

    def exists(self, name): ...

    def size(self, name): ...

    def children(self, name): ...

    def listdir(self, path): ...

    def chunks(self, name): ...

    def restore_root(self, path: Path) -> Path: ...

    def permitted_shared_file(self, root, path, current, *, links, authorize): ...

    def restore_link(self, name, target): ...

    def restore(self, name, *, recorded=True, authorize=None, regular_only=False): ...
```

Provide a `remote` property and optionally override [`recorded()`](#localstoragerecorded) to expose a file catalog.
Writes stay local. A read-only open can use the remote when local bytes are missing. `exists()`, `size()`
and `children()` can consult the catalog without a network listing. `listdir(path)` combines the local
directory with immediate children from that catalog.

#### `LocalStorage.read_remote`

```python
@staticmethod
def read_remote(name, open_file): ...
```

Applications with in-flight uploads can wait on a missing key here.

#### `LocalStorage.recorded`

```python
def recorded(self, name: str) -> QuerySet | None: ...
```

Scope the optional file catalog (path, size) to the owner of this key.

#### `LocalStorage.chunks`

```python
def chunks(self, name): ...
```

Read a sequential stream without restoring it into the local directory.

#### `LocalStorage.restore_root`

```python
def restore_root(self, path: Path) -> Path: ...
```

By default a restored link can only reach this storage location.

#### `LocalStorage.restore`

```python
def restore(self, name, *, recorded=True, authorize=None, regular_only=False): ...
```

Restore missing local bytes and recreate relative links after restoring their targets. Use [`restore_root()`](#localstoragerestore_root) to limit link destinations.

### `compare_remote`

[`from django_filesystem_migrations.storage import compare_remote`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/storage.py#L286)

```python
def compare_remote(remote: Storage, name: str, expected: str) -> None: ...
```

Compare a pre-existing remote object against the local SHA-256.

### `fingerprint`

[`from django_filesystem_migrations.storage import fingerprint`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/storage.py#L302)

```python
def fingerprint(info): ...
```

### `cached_sha256`

[`from django_filesystem_migrations.storage import cached_sha256`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/storage.py#L307)

```python
def cached_sha256(signature: list[int], saved: tuple[int, int, str] | None) -> str | None: ...
```

Reuse a saved digest only for a file unchanged since the report began.

### `UploadQueue`

[`from django_filesystem_migrations.uploads import UploadQueue`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/uploads.py#L25)

```python
class UploadQueue:
    def __init__(self, stack): ...

    def __len__(self): ...

    def submit(self, context, operation, *args, small=False, **kwargs): ...

    def completed(self, keep=0): ...
```

Drain completed transfers in completion order, retaining a page in flight.

### `replace_output`

[`from django_filesystem_migrations.uploads import replace_output`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/uploads.py#L70)

```python
def replace_output(remote, name, source, existing, started, digest): ...
```

### `upload_file`

[`from django_filesystem_migrations.uploads import upload_file`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/uploads.py#L102)

```python
def upload_file(
    storage, name, expected=None, existing=None, replacement=False, source_name=None, saved_hash=None, *, remote=None
) -> str: ...
```

Publish from local storage, optionally using a worker's listing and file fingerprint.

### `upload_link`

[`from django_filesystem_migrations.uploads import upload_link`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/uploads.py#L187)

```python
def upload_link(storage, name, target, existing, *, native, replacement, suffix): ...
```

Preserve symlink text independently of whether the target is cached here.
