"""Shared model API for a row that owns a versioned directory."""

import mimetypes
from pathlib import Path
from typing import ClassVar

from django.core.files.storage import Storage
from django.db import models

from . import Filesystem
from .uploads import upload_file


class ModelWithFilesystem(models.Model):
    """Inherit this abstract model and declare `filesystem = Filesystem(...)` on each concrete model."""

    filesystem: ClassVar[Filesystem]
    fs_version: str

    class Meta:
        abstract = True

    @property
    def fs_migration_needed(self) -> bool:
        """Check whether the row’s recorded version differs from `filesystem.current`."""
        return self.filesystem.normalize(self.fs_version) != self.filesystem.current

    def get_storage_path_for_version(self, version: str | None = None) -> Path:
        """Compute a canonical directory without probing disk. Omit `version` for the latest layout or
        pass `row.fs_version` for the layout recorded in the database.
        """
        return self.filesystem.path(self, self.filesystem.current if version is None else self.filesystem.normalize(version))


class File(models.Model):
    """Inherit this abstract model to register files by their storage key. Add the relationship to the owner.
    Saving a `path` populates `size` and fills an empty `mimetype`. Override `guess_mimetype(path)` to customize
    detection. Supply file metadata explicitly on bulk inserts.
    """

    path = models.FileField(max_length=4096)
    mimetype = models.TextField(blank=True, default="")
    size = models.PositiveBigIntegerField(default=0)

    class Meta:
        abstract = True

    @staticmethod
    def guess_mimetype(path: str) -> str:
        return mimetypes.guess_file_type(path)[0] or "application/octet-stream"

    def publish(self, remote: Storage, *, replace: bool = False) -> str:
        """Publish local bytes to a Django storage backend under the same key and return the hexadecimal
        SHA-256 digest. This call waits for the upload. Identical existing content is accepted. Different content
        raises `FileExistsError` unless `replace=True` and the backend supports replacement.
        """
        if not self.path.name:
            raise ValueError("Missing file path")
        return upload_file(self.path.storage, self.path.name, replacement=replace, remote=remote)

    def save(self, *args, **kwargs):
        # FileField.save() commits the bytes before calling the model's save().
        # Manifest imports use bulk_create, so they never touch file contents.
        fields = kwargs.get("update_fields")
        if fields is not None:
            # Materialize a one-shot iterable once, before testing membership.
            fields = kwargs["update_fields"] = set(fields)
        if self.path and self.path.name and (fields is None or "path" in fields):
            # Backfill can register manifest entries before their bytes are
            # available. An unrelated metadata save must retain that size.
            try:
                self.size = self.path.size
            except FileNotFoundError:
                if self._state.adding:
                    raise
            self.mimetype = self.mimetype or self.guess_mimetype(self.path.name)
            if fields is not None:
                fields.update(("size", "mimetype"))
        super().save(*args, **kwargs)


def missing_files(owners, files, owner_id: str, batch):
    """Pass owner and file querysets, the foreign key attribute name and a batch of field dictionaries.
    Return the IDs of owners with existing files and the missing records to insert. Finish scanning first, then
    call this function and insert the rows in the same short transaction.
    """
    # The caller finishes all filesystem work before locking. A deletion or a
    # layout change between scan and registration must only skip that owner.
    ids = {item[owner_id] for item in batch}
    live = set(owners.select_for_update().filter(pk__in=ids).order_by("pk").values_list("pk", flat=True))
    if not live:
        return set(), []
    rows = files.filter(**{f"{owner_id}__in": live})
    # Even if this batch is entirely new, other keys in the same directory
    # mean a publisher must reconcile it before assuming an empty destination.
    registered = set(rows.order_by().values_list(owner_id, flat=True).distinct())
    paths = {item["path"] for item in batch if item[owner_id] in live}
    present = set(rows.filter(path__in=paths).values_list(owner_id, "path")) if registered else set()
    fresh = []
    for item in batch:
        key = item[owner_id], item["path"]
        if key[0] in live and key not in present:
            fresh.append(item)
            present.add(key)
    return registered, fresh
