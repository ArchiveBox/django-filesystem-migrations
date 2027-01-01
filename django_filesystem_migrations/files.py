"""Merge layout directories without replacing conflicting output files."""

import filecmp
import logging
import os
import shutil
import stat
from collections.abc import Callable
from hashlib import file_digest, sha256
from pathlib import Path

from atomicwrites import atomic_write

from .storage import LocalStorage, fingerprint

logger = logging.getLogger(__name__)


class MigrationError(RuntimeError):
    """A filesystem operation could not preserve the original data."""


def trees_match(old_dir: Path, new_dir: Path, *, preserved: Callable[[Path, Path], Path | None] | None = None) -> bool:
    """Check that every source entry survived the move. Extra destination files are allowed.
    Supply `preserved(source, destination_directory)` to locate a saved copy of a conflicting file.
    """
    if old_dir.is_symlink():
        try:
            return new_dir.exists() and old_dir.resolve() == new_dir.resolve()
        except OSError:
            return False
    if not old_dir.exists():
        return True
    if not new_dir.is_dir() or new_dir.is_symlink():
        return False

    for source in old_dir.rglob("*"):
        destination = new_dir / source.relative_to(old_dir)
        if source.is_symlink():
            copied = destination.is_symlink() and destination.readlink() == source.readlink()
        elif source.is_dir():
            copied = destination.is_dir() and not destination.is_symlink()
        elif source.is_file():
            copied = destination.is_file() and not destination.is_symlink() and filecmp.cmp(source, destination, shallow=False)
            if not copied and preserved and source.parent == old_dir:
                history = preserved(source, new_dir)
                copied = (
                    history is not None and history.is_file() and not history.is_symlink() and filecmp.cmp(source, history, shallow=False)
                )
        else:
            return False
        if not copied:
            return False
    return True


def move_tree(
    old_dir: Path,
    new_dir: Path,
    *,
    preserve: Callable[[Path, Path], Path] | None = None,
    preserved: Callable[[Path, Path], Path | None] | None = None,
) -> tuple[Path, Path] | None:
    """Try a rename first. A merge or cross-device move copies the tree and verifies the result,
    leaving the original for the caller to clean up. A conflict raises `MigrationError` unless
    `preserve(source, destination_file)` saves the conflicting top-level file. Supply `preserved`
    so `trees_match()` can find that copy.
    """
    if old_dir == new_dir:
        return None
    if old_dir.is_symlink():
        if not trees_match(old_dir, new_dir):
            raise MigrationError(f"Legacy output symlink does not point to the expected target: {old_dir}")
        return old_dir, new_dir
    if not old_dir.exists():
        return None
    if new_dir.is_symlink() or (new_dir.exists() and not new_dir.is_dir()):
        raise MigrationError(f"Migration would overwrite a different output: {new_dir}")
    if not new_dir.exists():
        new_dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            old_dir.rename(new_dir)
        except OSError:
            pass
        else:
            return old_dir, new_dir

    def copy_file_without_overwriting(source: str, destination: str):
        # copytree delegates special entries to this callback too. Opening a
        # pipe can block the whole worker before verification ever runs.
        if not stat.S_ISREG(os.lstat(source).st_mode):
            raise MigrationError(f"Unsupported file type: {source}")
        path = Path(destination)
        if os.path.lexists(path):
            if not path.is_symlink() and path.is_file():
                if filecmp.cmp(source, destination, shallow=False):
                    return destination
                if preserve and Path(source).parent == old_dir:
                    return str(preserve(Path(source), path))
            raise MigrationError(f"Migration would overwrite a different output: {path}")
        # Publish only a complete copy. A partial destination would look like
        # a genuine conflict on retry. Keep staging files outside the row tree.
        with (
            open(source, "rb") as source_file,
            atomic_write(
                destination,
                mode="wb",
                overwrite=False,
                dir=new_dir.parent,
                prefix=f".{new_dir.name}.migration-{sha256(os.fsencode(destination)).hexdigest()[:16]}-",
            ) as staged,
        ):
            shutil.copyfileobj(source_file, staged, length=1024 * 1024)
            staged.flush()
            shutil.copystat(source, staged.name)
        return destination

    # copytree follows pre-existing destination directory symlinks. Refuse
    # them before copying, including when a previous run was interrupted.
    matching_links: dict[Path, set[str]] = {}
    for source in old_dir.rglob("*"):
        destination = new_dir / source.relative_to(old_dir)
        if source.is_symlink():
            if destination.is_symlink() and destination.readlink() == source.readlink():
                # Leaving an identical link untouched preserves the existing
                # destination even if a later file conflicts or the process dies.
                matching_links.setdefault(source.parent, set()).add(source.name)
            elif os.path.lexists(destination):
                raise MigrationError(f"Migration would overwrite a different output: {destination}")
        elif destination.is_symlink():
            raise MigrationError(f"Migration would overwrite a different output: {destination}")

    shutil.copytree(
        old_dir,
        new_dir,
        copy_function=copy_file_without_overwriting,
        dirs_exist_ok=True,
        symlinks=True,
        ignore=lambda directory, names: matching_links.get(Path(directory), set()),
    )
    if not trees_match(old_dir, new_dir, preserved=preserved):
        raise MigrationError(f"Migration incomplete: {old_dir}")
    return old_dir, new_dir


def local_outputs(root, base, *, since=0, directories=None, aliases=None, valid_name=LocalStorage.valid_name, skip=None, priority=None):
    """Yield keys and lstat results, optionally collecting links without following them."""
    if not root.resolve(strict=True).is_relative_to(base.resolve()):
        raise ValueError(f"Invalid storage directory: {root}")
    # Validate the shared prefix once. Building a Path and recomputing its
    # relative name for every file dominates a warm reconciliation.
    relative = root.relative_to(base)
    if relative.parts and not valid_name(relative.as_posix()):
        return
    pending = [(root, relative.as_posix() + "/" if relative.parts else "")]
    while pending:
        directory, prefix = pending.pop()
        signature = None
        if directories is not None:
            # A nested addition leaves ancestor timestamps untouched.
            # Revisit child directories even on a parent cache hit.
            info = os.lstat(directory)
            if not stat.S_ISDIR(info.st_mode):
                continue
            signature = fingerprint(info)
            cached = directories.get(directory)
            if cached and cached[0] == signature:
                pending.extend(reversed(cached[1]))
                continue
        dirs = []
        # Close the directory before yielding a batch to a slow remote PUT.
        # DirEntry keeps the native path for lstat without resolving symlinks.
        with os.scandir(directory) as entries:
            children = list(entries)
        for entry in children:
            if skip is not None and skip(prefix, entry):
                continue
            if not valid_name(entry.name):
                continue
            if entry.is_dir(follow_symlinks=False):
                dirs.append((entry.path, prefix + entry.name + "/"))
            elif aliases is not None and entry.is_symlink():
                # lstat/readlink also work after cache eviction. Following the
                # symlink would lose paths whose targets exist only remotely
                # and could walk outside this directory or into a directory loop.
                relative = entry.path[len(os.fspath(root)) + 1 :]
                aliases[relative] = (os.readlink(entry.path), fingerprint(os.lstat(entry.path)))
            elif entry.is_file(follow_symlinks=False):
                info = os.lstat(entry.path)
                if stat.S_ISREG(info.st_mode) and info.st_ctime_ns >= since:
                    yield prefix + entry.name, info
        if directory == root and priority is not None:
            dirs.sort(key=lambda item: priority(os.path.basename(item[0])))
        if directories is not None:
            # Save the pre-listing signature so a concurrent create invalidates
            # the entry. A full scan does not need this cache.
            directories[directory] = signature, dirs
        pending.extend(reversed(dirs))


def remove_uploaded(path, info, digest, *, aliases=(), temp_prefix=".evict-"):
    from uuid import uuid4

    # Rename changes ctime. Pin the local inode and compare its contents
    # across the rename so a writer restoring size and mtime cannot fool us.
    # This only runs for eviction and never reads from the bucket.
    with path.open("rb") as source:
        if fingerprint(os.fstat(source.fileno())) != fingerprint(info):
            return False
        if file_digest(source, "sha256").hexdigest() != digest:
            return False
        if fingerprint(os.fstat(source.fileno())) != fingerprint(info):
            return False
        # Browsing links are local views of a single uploaded body. Retire
        # them first so an interruption cannot leave links without a target.
        for alias, root, target in aliases:
            try:
                if alias.parent.resolve() != alias.parent or os.readlink(alias) != target:
                    continue
                alias.unlink()
            except FileNotFoundError:
                continue
            for directory in alias.parents:
                if directory == root:
                    break
                try:
                    directory.rmdir()
                except OSError:
                    break
        staged = path.with_name(f"{temp_prefix}{uuid4().hex}")
        path.rename(staged)
        removed = False
        try:
            current = staged.lstat()
            if fingerprint(current)[:-1] != fingerprint(info)[:-1] or current.st_nlink != 1:
                return False
            source.seek(0)
            if file_digest(source, "sha256").hexdigest() != digest or fingerprint(staged.lstat()) != fingerprint(current):
                return False
            staged.unlink()
            removed = True
            return True
        finally:
            if not removed:
                # Never overwrite another producer's replacement. Keep the
                # displaced entry for recovery if the original path is busy.
                try:
                    os.link(staged, path, follow_symlinks=False)
                except OSError:
                    logger.exception("Retained concurrent write to %s at %s", path, staged)
                else:
                    staged.unlink()
