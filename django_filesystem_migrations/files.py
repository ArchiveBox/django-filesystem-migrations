"""Merge layout directories without replacing conflicting output files."""

import filecmp
import os
import shutil
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path

from atomicwrites import atomic_write


class MigrationError(RuntimeError):
    """A filesystem operation could not preserve the original data."""


def trees_match(old_dir: Path, new_dir: Path, *, preserved: Callable[[Path, Path], Path | None] | None = None) -> bool:
    """Every source entry must survive. A merge may also have destination-only files."""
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
    """Rename if possible, otherwise copy and verify. Cleanup follows metadata conversion."""
    if old_dir == new_dir:
        return None
    if old_dir.is_symlink():
        if not trees_match(old_dir, new_dir):
            raise MigrationError(f"Legacy output symlink does not point to the expected target: {old_dir}")
        return old_dir, new_dir
    if not old_dir.exists():
        return None
    if new_dir.is_symlink():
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
    for source in old_dir.rglob("*"):
        destination = new_dir / source.relative_to(old_dir)
        if source.is_symlink():
            if destination.is_symlink() and destination.readlink() == source.readlink():
                destination.unlink()
            elif os.path.lexists(destination):
                raise MigrationError(f"Migration would overwrite a different output: {destination}")
        elif destination.is_symlink():
            raise MigrationError(f"Migration would overwrite a different output: {destination}")

    shutil.copytree(old_dir, new_dir, copy_function=copy_file_without_overwriting, dirs_exist_ok=True, symlinks=True)
    if not trees_match(old_dir, new_dir, preserved=preserved):
        raise MigrationError(f"Migration incomplete: {old_dir}")
    return old_dir, new_dir
