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

The rename example assumes one filesystem and a single worker per document. The application owns scheduling, permissions and progress reporting. For directories on separate filesystems or interrupted copies, see [move_tree](API.md#directory-operations).

The abstract `File` model records a storage key, MIME type and byte count. After writers finish, publish under the same key to a configured Django backend.

```python
from django.core.files.storage import storages

digest = attachment.publish(storages["remote"])
```

Publishing returns the SHA-256 digest. Moving a directory does not rewrite stored file keys. Applications that store paths in the database can update those references in the migration's final callback.

[API reference](API.md)
