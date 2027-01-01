# API reference

- `django_filesystem_migrations` · [`Migration`](#migration) · [`Filesystem`](#filesystem)
- `files` · [`MigrationError`](#migrationerror) · [`trees_match`](#trees_match) · [`move_tree`](#move_tree) · [`local_outputs`](#local_outputs)
- `models` · [`ModelWithFilesystem`](#modelwithfilesystem) · [`File`](#file) · [`missing_files`](#missing_files)
- `s3` · [`S3Storage`](#s3storage)
- `storage` · [`LocalStorage`](#localstorage) · [`compare_remote`](#compare_remote)
- `uploads` · [`upload_file`](#upload_file)

### `Migration`

[`from django_filesystem_migrations import Migration`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/__init__.py#L19)

Describe one step between layouts. Give `source` either one version or a tuple of versions sharing a
successor. Each version needs a unique route to the latest layout. Use `source_path(row)` to locate a historical
directory when the normal path function cannot.

Both `forwards(row, source, destination)` and `backwards(row, source, destination)` receive paths in the
direction of travel. Make each operation safe to repeat after partial work. Return a pair of paths for
deferred cleanup or `None` when there is nothing to clean up.

`Migration(source, target, forwards, backwards=None, source_path=None)`

### `Filesystem`

[`from django_filesystem_migrations import Filesystem`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/__init__.py#L38)

Declare this on a concrete [`ModelWithFilesystem`](#modelwithfilesystem). Supply `path(row, version)` returning a local
`Path` and an ordered sequence of migrations. The final target becomes `current`. The `paths` mapping records
the next version for every source. Use `normalize` to map historical spellings to declared versions.

Django adds an indexed `fs_version` field defaulting to the latest version. Its width fits the longest version
with a minimum of ten characters. `help_text` describes this field. `modified_field` names an optional timestamp
to update with the version. Use `finish(row, original_version, source_dir, moved)` to reconcile file metadata
and perform verified cleanup after the last step, before the row is updated.

```python
Filesystem(
    *, path, migrations, help_text='', modified_field=None, normalize=str,
    finish=None,
)
```

#### `Filesystem.supports`

Check whether a version is recognized after applying `normalize`.

`supports(version: str) -> bool`

#### `Filesystem.plan`

Return ordered triples of destination version, operation and optional source locator for declared
versions. An unknown or disconnected version raises `ValueError`. A missing reverse operation raises
Django’s `IrreversibleError` before any files move.

`plan(version, target)`

#### `Filesystem.migrate`

Move the row to `target` or the current layout. An explicit `source_dir` overrides the first lookup.
Return the collected path pairs, or an empty list if no step was needed.

On failure the in-memory version is restored and the exception propagates. Completed filesystem operations
remain on disk. A saved row advances only if the database still holds its starting version. Reload the row
to check for a concurrent change or deletion.

`migrate(instance, *, target=None, source_dir=None)`

### `MigrationError`

[`from django_filesystem_migrations.files import MigrationError`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/files.py#L19)

A filesystem operation could not preserve the original data.

### `trees_match`

[`from django_filesystem_migrations.files import trees_match`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/files.py#L23)

Check that every source entry survived the move. Extra destination files are allowed.
Supply `preserved(source, destination_directory)` to locate a saved copy of a conflicting file.

`trees_match(old_dir, new_dir, *, preserved=None)`

### `move_tree`

[`from django_filesystem_migrations.files import move_tree`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/files.py#L57)

Try a rename first. A merge or cross-device move copies the tree and verifies the result,
leaving the original for the caller to clean up. A conflict raises [`MigrationError`](#migrationerror) unless
`preserve(source, destination_file)` saves the conflicting top-level file. Supply `preserved`
so [`trees_match()`](#trees_match) can find that copy.

`move_tree(old_dir, new_dir, *, preserve=None, preserved=None)`

### `local_outputs`

[`from django_filesystem_migrations.files import local_outputs`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/files.py#L146)

Yield keys and lstat results, optionally collecting links without following them.

```python
local_outputs(
    root, base, *, since=0, directories=None, aliases=None,
    valid_name=LocalStorage.valid_name, skip=None, priority=None,
)
```

### `ModelWithFilesystem`

[`from django_filesystem_migrations.models import ModelWithFilesystem`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/models.py#L14)

Inherit this abstract model and declare `filesystem = Filesystem(...)` on each concrete model.

#### `ModelWithFilesystem.fs_migration_needed`

Check whether the row’s recorded version differs from `filesystem.current`.

#### `ModelWithFilesystem.get_storage_path_for_version`

Compute a canonical directory without probing disk. Omit `version` for the latest layout or
pass `row.fs_version` for the layout recorded in the database.

`get_storage_path_for_version(version: str | None = None) -> Path`

### `File`

[`from django_filesystem_migrations.models import File`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/models.py#L35)

Inherit this abstract model to register files by their storage key. Add the relationship to the owner.
Saving a `path` populates `size` and fills an empty `mimetype`. Override `guess_mimetype(path)` to customize
detection. Supply file metadata explicitly on bulk inserts.

#### `File.publish`

Publish local bytes to a Django storage backend under the same key and return the hexadecimal
SHA-256 digest. This call waits for the upload. Identical existing content is accepted. Different content
raises `FileExistsError` unless `replace=True` and the backend supports replacement.

`publish(remote: Storage, *, replace: bool = False) -> str`

### `missing_files`

[`from django_filesystem_migrations.models import missing_files`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/models.py#L82)

Pass owner and file querysets, the foreign key attribute name and a batch of field dictionaries.
Return the IDs of owners with existing files and the missing records to insert. Finish scanning first, then
call this function and insert the rows in the same short transaction.

`missing_files(owners, files, owner_id: str, batch)`

### `S3Storage`

[`from django_filesystem_migrations.s3 import S3Storage`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/s3.py#L33)

Install the `s3` extra for S3 reads, verified uploads and conditional replacement.

`S3Storage(*, if_none_match: bool | None = None, **options)`

#### `S3Storage.existing_outputs`

Share a paginated listing of keys under `prefix` across a batch of uploads.

`existing_outputs(prefix, *, new=False, listed=None)`

#### `S3Storage.open_range`

Read bytes beginning at `start` up to but excluding `stop`.

`open_range(name, start, stop)`

### `LocalStorage`

[`from django_filesystem_migrations.storage import LocalStorage`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/storage.py#L19)

Provide a `remote` property and optionally override [`recorded()`](#localstoragerecorded) to expose a file catalog.
Writes stay local. A read-only open can use the remote when local bytes are missing. `exists()`, `size()`
and `children()` can consult the catalog without a network listing. `listdir(path)` combines the local
directory with immediate children from that catalog.

#### `LocalStorage.read_remote`

Applications with in-flight uploads can wait on a missing key here.

`read_remote(name, open_file)`

#### `LocalStorage.recorded`

Scope the optional file catalog (path, size) to the owner of this key.

`recorded(name: str) -> QuerySet | None`

#### `LocalStorage.chunks`

Read a sequential stream without restoring it into the local directory.

`chunks(name)`

#### `LocalStorage.restore_root`

By default a restored link can only reach this storage location.

`restore_root(path: Path) -> Path`

#### `LocalStorage.restore`

Restore missing local bytes and recreate relative links after restoring their targets. Use [`restore_root()`](#localstoragerestore_root) to limit link destinations.

`restore(name, *, recorded=True, authorize=None, regular_only=False)`

### `compare_remote`

[`from django_filesystem_migrations.storage import compare_remote`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/storage.py#L286)

Compare a pre-existing remote object against the local SHA-256.

`compare_remote(remote: Storage, name: str, expected: str) -> None`

### `upload_file`

[`from django_filesystem_migrations.uploads import upload_file`](https://github.com/ArchiveBox/django-filesystem-migrations/blob/main/django_filesystem_migrations/uploads.py#L103)

Publish from local storage, optionally using a worker's listing and file fingerprint.

```python
upload_file(
    storage, name, expected=None, existing=None, replacement=False,
    source_name=None, saved_hash=None, *, remote=None,
)
```
