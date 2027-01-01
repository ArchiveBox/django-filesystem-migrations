# django-filesystem-migrations

Give each Django row a directory and move it between layouts while the application keeps running. A worker or management command can upgrade one row at a time. Existing rows can still find files in their old directories until each move succeeds.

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
    # A previous run may have renamed the directory before the database update.
    if destination.is_dir() and not source.exists():
        return
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    source.rename(destination)


class Document(ModelWithFilesystem):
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

The rename example assumes one filesystem and a single worker per document. The application owns scheduling, permissions and progress reporting. For directories on separate filesystems or interrupted copies, see [move_tree](API.md#directory-operations).

The abstract `File` model records a storage key, MIME type and byte count. After writers finish, publish under the same key to a configured Django backend.

```python
from django.core.files.storage import storages

digest = attachment.publish(storages["remote"])
```

Publishing returns the SHA-256 digest. Moving a directory does not rewrite stored file keys. Applications that store paths in the database can update those references in the migration's final callback.

[API reference](API.md)
