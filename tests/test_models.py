"""Exercise the public model API with standalone Django and real storage."""

import hashlib
from pathlib import Path
from shutil import copy2

import pytest
from django.core.files import File as DjangoFile
from django.core.files.storage import FileSystemStorage
from django.db import connection, models, transaction
from django.test.utils import isolate_apps

from django_filesystem_migrations import Filesystem, Migration

ROOT = Path(__file__).resolve().parents[1]


@isolate_apps()
def test_publish_attachment(tmp_path):
    from django_filesystem_migrations.models import File, ModelWithFilesystem, missing_files

    local = FileSystemStorage(location=tmp_path / "local")
    remote = FileSystemStorage(location=tmp_path / "remote")

    def directory(document, version):
        return Path(local.location) / version / str(document.pk)

    def rename(document, source, destination):
        assert not connection.in_atomic_block
        destination.parent.mkdir(exist_ok=True)
        source.rename(destination)

    class Document(ModelWithFilesystem):
        filesystem = Filesystem(path=directory, migrations=[Migration("1", "2", rename, backwards=rename)])

        class Meta:
            app_label = "tests"

    class Attachment(File):
        document = models.ForeignKey(Document, on_delete=models.CASCADE)
        path = models.FileField(storage=local)

        class Meta:
            app_label = "tests"

    from django_filesystem_migrations.storage import LocalStorage

    class Catalog(LocalStorage):
        def recorded(self, name):
            return Attachment.objects.all()

    with connection.schema_editor() as editor:
        editor.create_model(Document)
        editor.create_model(Attachment)
    try:
        document = Document.objects.create(fs_version="1")
        original = directory(document, "1")
        original.mkdir(parents=True)
        copy2(ROOT / "LICENSE", original)
        document.filesystem.migrate(document)
        document.refresh_from_db()
        assert document.fs_version == document.filesystem.current == "2"
        directory_now = document.get_storage_path_for_version()
        assert (directory_now / "LICENSE").read_bytes() == (ROOT / "LICENSE").read_bytes()

        attachment = Attachment(document=document)
        key = (directory_now / "pyproject.toml").relative_to(local.location).as_posix()
        with (ROOT / "pyproject.toml").open("rb") as stream:
            attachment.path.save(key, DjangoFile(stream))
        attachment.refresh_from_db()
        assert attachment.size == (ROOT / "pyproject.toml").stat().st_size
        assert attachment.mimetype
        attachment.mimetype = "application/toml"
        attachment.save(update_fields=iter(["mimetype", "path"]))
        attachment.refresh_from_db()
        assert attachment.mimetype == "application/toml"
        catalog = Catalog(location=local.location)
        for root in ("", "/"):
            assert list(catalog.children(root)) == [(key, attachment.size)]
        assert catalog.listdir("") == (["1", "2"], [])
        assert catalog.listdir(str(Path(key).parent)) == ([], ["LICENSE", "pyproject.toml"])

        # A second pass can race with a previous insert and owner deletion.
        # Only the live document's new file should remain to be inserted.
        deleted = Document.objects.create()
        other = {"document_id": deleted.pk, "path": key}
        deleted.delete()
        new = {"document_id": document.pk, "path": (Path(key).parent / "LICENSE").as_posix()}
        batch = [other, {"document_id": document.pk, "path": key}, new, new]
        with transaction.atomic():
            registered, fresh = missing_files(Document.objects.all(), Attachment.objects.all(), "document_id", batch)
            assert registered == {document.pk}
            assert fresh == [new]
        assert not remote.exists(key)
        digest = hashlib.sha256((ROOT / "pyproject.toml").read_bytes()).hexdigest()
        assert attachment.publish(remote) == digest
        assert attachment.publish(remote) == digest
        assert Path(remote.path(key)).read_bytes() == (ROOT / "pyproject.toml").read_bytes()
        copy2(ROOT / "LICENSE", attachment.path.path)
        with pytest.raises(FileExistsError):
            attachment.publish(remote)
        attachment.publish(remote, replace=True)
        assert Path(remote.path(key)).read_bytes() == (ROOT / "LICENSE").read_bytes()
    finally:
        with connection.schema_editor() as editor:
            editor.delete_model(Attachment)
            editor.delete_model(Document)


@isolate_apps()
def test_version_alias_and_field_length():
    from django_filesystem_migrations.models import ModelWithFilesystem

    class Document(ModelWithFilesystem):
        filesystem = Filesystem(
            path=lambda row, version: ROOT / version,
            migrations=[Migration("version-2025", "version-2026", lambda *args: None)],
            normalize=lambda value: "version-2026" if value == "latest" else value,
        )

        class Meta:
            app_label = "tests"

    assert Filesystem.__type_params__[0].__bound__ is models.Model
    document = Document(fs_version="latest")
    assert not document.fs_migration_needed
    assert document.get_storage_path_for_version(document.fs_version) == document.get_storage_path_for_version()
    assert document.filesystem.migrate(document, target="latest") == []
    assert Document._meta.get_field("fs_version").max_length >= len("version-2026")
