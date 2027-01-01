# API reference

## ModelWithFilesystem

Import `ModelWithFilesystem` and `File` from `django_filesystem_migrations.models`. Both are abstract. Applications choose their concrete tables and relationships.

Declare `filesystem = Filesystem(...)` on the concrete model. Django adds an indexed `fs_version` character field with the current version as its default. The field fits the longest declared version, with a minimum width of 10 characters. Use `row.fs_migration_needed` to compare that field with `row.filesystem.current`.

`row.get_storage_path_for_version(version=None)` computes the path for a layout. Omitting the version returns the latest layout's path. Pass `row.fs_version` for the layout recorded on the row.

## Filesystem and Migration

Import both from `django_filesystem_migrations`.

```python
Filesystem(*, path, migrations, help_text="", modified_field=None,
           normalize=str, finish=None)
Migration(source, target, forwards, backwards=None, source_path=None)
```

- `path(row, version)` returns a local `Path`. The last migration's target defines `current`.
- `source` is a version string or tuple of versions sharing a successor. Each source must have one route to the current version. `paths` maps each source to its next version.
- `normalize(version)` maps historical spellings to declared versions for `supports()` and `migrate()`.
- `source_path(row)` can locate a historical path for a forward step.
- `forwards(row, source, destination)` and `backwards(row, source, destination)` receive paths in the direction of travel. Return a pair of paths for deferred cleanup or `None`. Make steps safe to repeat after partial work.
- `finish(row, original_version, source_dir, moved)` runs after the last step and before the database update. Use it for metadata reconciliation and verified cleanup.
- `modified_field` names an optional timestamp updated alongside `fs_version`. `help_text` configures the Django field.

`filesystem.supports(version)` checks whether a version is known. `filesystem.plan(version, target)` takes declared versions and returns ordered triples of destination version, operation and optional source locator. Unknown versions or disconnected routes raise `ValueError`. Missing reverse operations raise Django's `IrreversibleError` before any files move.

`filesystem.migrate(row, *, target=None, source_dir=None)` defaults to the current version. An explicit source directory overrides the first step's lookup. The method returns the collected path pairs. A no-op returns an empty list. On failure it restores the in-memory version and propagates the exception. Completed filesystem changes remain on disk. A saved row advances only if the database still records its starting version. Reload the row to check for a concurrent change or deletion.

## Directory operations

`django_filesystem_migrations.files.move_tree(old_dir, new_dir, *, preserve=None, preserved=None)` tries a rename, then copies and checks the source entries if a merge or cross-device move is needed. A copy leaves the source for the caller to clean up. Conflicting files raise `MigrationError` unless a top-level file has an explicit preservation rule.

`trees_match(old_dir, new_dir, *, preserved=None)` checks that each source entry survived. Additional destination files are allowed. `preserve(source, destination_file)` saves a conflicting file. `preserved(source, destination_directory)` locates that saved copy for verification.

## File and LocalStorage

`File.path` is a Django FileField. Saving a path populates `size` and fills an empty `mimetype`. Override `guess_mimetype(path)` to customize detection. Bulk inserts must supply their metadata.

`file.publish(remote, *, replace=False)` reads local bytes, publishes the same key to a Django storage backend and returns a hexadecimal SHA-256 digest. Identical existing content is accepted. Different content raises `FileExistsError` by default. Replacement depends on backend support. Publication runs synchronously in the calling worker.

Subclass `django_filesystem_migrations.storage.LocalStorage` to provide a `remote` property and optionally `recorded(name)`, a queryset scoped to the owner of that key. Writes stay local. Missing read-only opens can fall through to the remote. `exists()`, `size()` and `children()` can consult the file catalog without a network listing.

`local.listdir(path)` combines local entries with immediate children in the catalog. `local.chunks(name)` streams a local or remote file. `local.restore(name)` materializes missing bytes and recreates relative links after their targets are present. Override `restore_root(path)` to restrict links to an owner's directory.

The optional `s3` extra provides `django_filesystem_migrations.s3.S3Storage`. Its `open_range(name, start, stop)` reads from `start` up to but excluding `stop`. Use `existing_outputs(prefix)` to share one paginated listing across a batch of uploads.

`django_filesystem_migrations.models.missing_files(owners, files, owner_id, batch)` takes two querysets, the foreign key attribute name and a batch of field dictionaries. It returns the IDs of owners with existing files and the missing records to insert. Finish scanning first, then call it and insert the returned rows in the same short transaction.
