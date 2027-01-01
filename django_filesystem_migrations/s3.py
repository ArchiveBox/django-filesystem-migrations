"""Optional django-storages backend with bounded transfers and conditional writes."""

import hashlib
import io
import os
from collections import OrderedDict
from contextlib import closing
from datetime import datetime
from threading import Lock
from typing import Any
from urllib.parse import urlsplit

from boto3.s3.transfer import create_transfer_manager
from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.utils import parse_timestamp
from django.core.files import File
from storages.backends.s3 import S3Storage as DjangoS3Storage
from storages.utils import clean_name

from .uploads import SMALL_UPLOAD_BYTES, UPLOAD_BATCH_SIZE


def parse_s3_timestamp(value):
    # Every LIST object has a LastModified. Avoid dateutil's general date
    # tokenizer for UTC ISO timestamps, keeping subsecond version precision.
    # HTTP header dates, epochs and other formats still use the SDK parser.
    if isinstance(value, str) and value.endswith("Z") and value[10:11] == "T":
        return datetime.fromisoformat(value)
    return parse_timestamp(value)


class S3Storage(DjangoS3Storage):
    """Install the `s3` extra for S3 reads, verified uploads and conditional replacement."""

    small_upload_bytes = SMALL_UPLOAD_BYTES
    # django-storages sets these attributes dynamically from backend options.
    bucket_name: str
    location: str
    region_name: str | None
    endpoint_url: str | None
    secret_key: str | None
    use_ssl: bool
    verify: bool | str | None
    gzip: bool
    _conflicts_lock = Lock()
    _client_lock = Lock()

    def __init__(self, *, if_none_match: bool | None = None, **options):
        options.setdefault("file_overwrite", True)
        options.setdefault("max_memory_size", 8 * 1024 * 1024)
        options.setdefault(
            "client_config",
            Config(
                s3={"addressing_style": options.get("addressing_style", "auto")},
                # Reuse the TLS connections across upload pages, with room
                # for the concurrent large transfers and control requests.
                max_pool_connections=UPLOAD_BATCH_SIZE + 8,
                connect_timeout=3,
                read_timeout=20,
                retries={"total_max_attempts": 2},
                request_checksum_calculation="when_required",
            ),
        )
        super().__init__(**options)
        self._conflicts = OrderedDict()

        # B2 rejects conditional creates with 501. Branded endpoints have
        # no provider suffix, so an explicit setting wins over detection.
        # Never downgrade a failed conditional write and retry it unconditionally.
        host = (urlsplit(self.endpoint_url or "").hostname or "").rstrip(".")
        parts = host.split(".")
        self._b2 = len(parts) == 4 and parts[0] == "s3" and bool(parts[1]) and parts[2:] == ["backblazeb2", "com"]
        self.if_none_match = not self._b2 if if_none_match is None else if_none_match

    def _create_session(self):
        session = super()._create_session()
        # Limit this parser to the storage session, including B2 clients
        # which return before conditional-write handlers are registered.
        session._session.get_component("response_parser_factory").set_parser_defaults(timestamp_parser=parse_s3_timestamp)
        if not self.if_none_match:
            return session

        # The managed transfer API rejects IfNoneMatch in ExtraArgs. Apply
        # the condition before signing, only to operations publishing a key.
        for operation in ("PutObject", "CompleteMultipartUpload"):
            session.events.register(f"before-parameter-build.s3.{operation}", self._create_only)
        return session

    @staticmethod
    def _create_only(params, **kwargs):
        params["IfNoneMatch"] = "*"

    @property
    def transfer_client(self):
        # Only the low-level client can be shared. Creating an entire boto3
        # session and resource per small-file worker retains hundreds of MB.
        # Keep the replacement client's mutable signing hooks separate.
        with self._client_lock:
            if not hasattr(self, "_transfer_client"):
                self._transfer_client = self._create_session().client(
                    "s3",
                    region_name=self.region_name,
                    use_ssl=self.use_ssl,
                    endpoint_url=self.endpoint_url,
                    config=self.client_config,
                    verify=self.verify,
                )
            return self._transfer_client

    def _save(self, name, content):
        # Concurrent PUTs share the client, so keep the original name on
        # the same thread that constructs this upload's parameters.
        self._connections.upload_name = name
        try:
            if (
                not getattr(self._connections, "replacing", False)
                and not self.gzip
                and "b" in getattr(content, "mode", "")
                and content.seekable()
            ):
                cleaned = clean_name(name)
                key = self._normalize_name(cleaned)
                # Django File.size stats the pathname, which may already
                # refer to a small replacement for a very large open file.
                plain_file = type(content) is File and type(content.file) is io.BufferedReader and type(content.file.raw) is io.FileIO
                size = os.fstat(content.fileno()).st_size if plain_file else content.size
                if size <= self.small_upload_bytes:
                    # The worker already parallelizes small writes. One PutObject
                    # avoids creating a second set of transfer threads per object.
                    content.seek(0)
                    self.transfer_client.put_object(
                        Bucket=self.bucket_name,
                        Key=key,
                        Body=content.read(),
                        **self._get_write_parameters(key, content),
                    )
                    return cleaned
                if plain_file:
                    # s3transfer buffers whole parts for file objects. Let each
                    # part open its own range on the inode the worker hashed,
                    # even if a replacement has since claimed the original path.
                    source = f"/proc/self/fd/{content.fileno()}"
                    if os.path.isfile(source):
                        params = self._get_write_parameters(key, content)
                        with create_transfer_manager(self.transfer_client, self.transfer_config) as manager:
                            manager.upload(source, self.bucket_name, key, extra_args=params).result()
                        return cleaned
            return super()._save(name, content)
        except ClientError as exc:
            # Another writer may have won since the prefix listing. Let the
            # worker compare that object, never retry an unconditional write.
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] == 412:
                raise FileExistsError(name) from exc
            raise
        finally:
            del self._connections.upload_name

    def existing_outputs(self, prefix, *, new=False, listed=None):
        """Share a paginated listing of keys under `prefix` across a batch of uploads."""
        if new:
            return {}
        return listed if listed is not None else dict(self.iter_objects(prefix))

    def listed_size(self, name, listed):
        # Alias keys and compressed representations have different byte sizes.
        if listed and not self.gzip and listed["Key"] == self._normalize_name(name):
            return listed.get("Size")
        return None

    def replace_existing(self, name, content, obj, started, digest):
        from django_filesystem_migrations.storage import compare_remote

        # An explicit replacement may supersede a newer upload. Always
        # require the listed ETag so an intervening write wins the race.
        if not obj or not obj.get("ETag") or (started is not None and obj["LastModified"].timestamp() > started):
            return compare_remote(self, name, digest)
        if self.replace(name, content, obj["ETag"]) != name:
            raise OSError(f"Storage changed the object key: {name}")

    def replace(self, name, content, etag):
        # boto3 runs multipart completion on another thread. Bind the ETag
        # to this transfer's thread-local client and exact key, never to
        # global session state or a thread-local variable on the caller.
        key = self._normalize_name(name)
        events = self.bucket.meta.client.meta.events

        def require_version(params, **kwargs):
            if params["Key"] == key and params["Bucket"] == self.bucket_name:
                params.pop("IfNoneMatch", None)
                if self._b2 and not self.if_none_match:
                    # B2 rejects If-Match on writes (501), but enforces it on
                    # HEAD. Callers must serialize writers on these buckets.
                    # Check just before publishing, even for multipart.
                    self.transfer_client.head_object(Bucket=self.bucket_name, Key=key, IfMatch=etag)
                else:
                    params["IfMatch"] = etag

        hooks = ("before-parameter-build.s3.PutObject", "before-parameter-build.s3.CompleteMultipartUpload")
        for hook in hooks:
            events.register_last(hook, require_version)
        try:
            self._connections.replacing = True
            return self.save(name, content)
        finally:
            self._connections.replacing = False
            for hook in hooks:
                events.unregister(hook, require_version)

    @property
    def bucket(self):
        # Django-storages caches one Bucket across threads, but boto3 resources
        # belong to their creating thread. Use its thread-local connection.
        connection: Any = self.connection
        return connection.Bucket(self.bucket_name)

    def _read(self, name, read, *, follow_links=True):
        # Different clients generate different NoSuchKey exception classes.
        # A missing key can fall through to a stored link, but a 403 must not.
        try:
            return read(name)
        except ClientError as exc:
            if exc.response["Error"]["Code"] in {"NoSuchKey", "404"}:
                raise FileNotFoundError(name) from exc
            raise

    def open_body(self, name, *, follow_links=True):
        def fetch(key):
            return self.transfer_client.get_object(Bucket=self.bucket_name, Key=self._normalize_name(key))["Body"]

        return closing(self._read(name, fetch, follow_links=follow_links))

    def open_stream(self, name, *, follow_links=True):
        # django-storages spools the entire GET. Keep its open path only when
        # decompression or request-specific parameters require it.
        if self.gzip or self.get_object_parameters(name):
            return None
        return self.open_body(name, follow_links=follow_links)

    def sha256(self, name):
        # Compare an existing key without spooling a whole video to disk.
        with self.open_body(name) as body:
            return self._body_digest(body)

    @staticmethod
    def _body_digest(body):
        digest = hashlib.sha256()
        for chunk in body.iter_chunks(chunk_size=1024 * 1024):
            digest.update(chunk)
        return digest.digest()

    def verify_existing(self, name, expected, listed):
        # A stored link has no listing for its target. Resolve every hop and
        # compare the actual bytes each time, just as for an unlisted race.
        if not listed or not listed.get("ETag") or listed["Key"] != self._normalize_name(name):
            if self.sha256(name) != expected:
                raise FileExistsError(name)
            return

        # Conflicts stay pending until one copy changes. Re-check the fresh
        # LIST and local digest on each pass, without downloading the same
        # rejected bytes forever. No cache hit can authorize success or eviction.
        key = listed["Key"]
        version = (key, listed["ETag"], listed.get("LastModified"), listed.get("Size"), expected)
        with self._conflicts_lock:
            if version in self._conflicts:
                self._conflicts.move_to_end(version)
                raise FileExistsError(name)
        response = self.transfer_client.get_object(Bucket=self.bucket_name, Key=key)
        with closing(response["Body"]) as body:
            if self._body_digest(body) == expected:
                return
        # A concurrent PUT may have won between LIST and GET. Remember only
        # rejections for the version actually observed by both requests.
        if response.get("ETag") == listed["ETag"]:
            with self._conflicts_lock:
                self._conflicts[version] = None
                if len(self._conflicts) > 4096:
                    self._conflicts.popitem(last=False)
        raise FileExistsError(name)

    def delete_versions(self, prefix, lost):
        # On B2 and versioned S3 buckets, an ordinary DELETE only adds a
        # marker. Delete the versions themselves, including already hidden
        # ones. Page from the start after deletion: the cursor can refer to
        # a version that has just been removed.
        client = self.transfer_client
        root = self._normalize_name(prefix).rstrip("/") + "/"
        while not lost.is_set():
            try:
                page = client.list_object_versions(Bucket=self.bucket_name, Prefix=root, MaxKeys=500)
            except ClientError as exc:
                if exc.response["Error"]["Code"] not in {"NotImplemented", "501", "UnsupportedOperation"}:
                    raise
                # Some S3-compatible stores support only unversioned objects.
                for name, _ in self.iter_objects(prefix):
                    if lost.is_set():
                        return
                    self.delete(name)
                if next(self.iter_objects(prefix), None) is not None:
                    raise OSError(f"Remote files remain in {prefix}")
                return

            objects = [
                {"Key": obj["Key"], "VersionId": obj["VersionId"]} for group in ("Versions", "DeleteMarkers") for obj in page.get(group, ())
            ]
            if not objects:
                return
            result = client.delete_objects(Bucket=self.bucket_name, Delete={"Objects": objects, "Quiet": True})
            if any(error.get("Code") not in {"NoSuchKey", "NoSuchVersion"} for error in result.get("Errors", ())):
                raise OSError(f"Could not delete all versions in {prefix}")

    def iter_objects(self, prefix):
        remote_prefix = self._normalize_name(prefix)
        # Share the low-level client across concurrent scans. Creating a
        # boto3 resource per thread retains a full session and connection pool.
        for obj in self._list_objects(remote_prefix):
            yield prefix + obj["Key"].removeprefix(remote_prefix), obj

    def _list_objects(self, remote_prefix):
        pages = self.transfer_client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket_name, Prefix=remote_prefix)
        for page in pages:
            yield from page.get("Contents", ())

    def open_range(self, name, start, stop):
        """Read bytes beginning at `start` up to but excluding `stop`."""

        def fetch(key):
            # Range reads run on the download pool. As with full reads,
            # share the client so each thread doesn't retain a boto3 resource
            # and its own connection pool for the lifetime of the web worker.
            return self.transfer_client.get_object(
                Bucket=self.bucket_name,
                Key=self._normalize_name(key),
                Range=f"bytes={start}-{stop - 1}",
            )["Body"]

        return self._read(name, fetch)
