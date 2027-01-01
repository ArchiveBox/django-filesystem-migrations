"""Shared model API for a row that owns a versioned directory."""

import mimetypes
from pathlib import Path
from typing import ClassVar

from django.core.files.storage import Storage
from django.db import models

from . import Filesystem
from .uploads import upload_file


class ModelWithFilesystem(models.Model):
    """Declare filesystem = Filesystem(...) on each concrete model."""

    filesystem: ClassVar[Filesystem]
    fs_version: str

    class Meta:
        abstract = True

    @property
    def fs_migration_needed(self) -> bool:
        return self.filesystem.normalize(self.fs_version) != self.filesystem.current

    def get_storage_path_for_version(self, version: str | None = None) -> Path:
        """Return the canonical path, without probing legacy directories."""
        return self.filesystem.path(self, self.filesystem.current if version is None else self.filesystem.normalize(version))


class File(models.Model):
    """A local file registered by its storage key. Subclasses supply ownership."""

    path = models.FileField(max_length=4096)
    mimetype = models.TextField(blank=True, default="")
    size = models.PositiveBigIntegerField(default=0)

    class Meta:
        abstract = True

    @staticmethod
    def guess_mimetype(path: str) -> str:
        return mimetypes.guess_file_type(path)[0] or "application/octet-stream"

    def publish(self, remote: Storage, *, replace: bool = False) -> str:
        """Publish the local bytes under the same key and return their SHA-256."""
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
