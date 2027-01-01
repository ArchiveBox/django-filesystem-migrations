"""Filesystem layout migrations for individual Django model rows."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast

from django.db.migrations.exceptions import IrreversibleError
from django.db.models import CharField, Model
from django.utils import timezone

if TYPE_CHECKING:
    from .models import ModelWithFilesystem

type Operation[T] = Callable[[T, Path, Path], tuple[Path, Path] | None]


@dataclass(frozen=True)
class Migration[T]:
    """Describe one step between layouts. Give `source` either one version or a tuple of versions sharing a
    successor. Each version needs a unique route to the latest layout. Use `source_path(row)` to locate a historical
    directory when the normal path function cannot.

    Both `forwards(row, source, destination)` and `backwards(row, source, destination)` receive paths in the
    direction of travel. Make each operation safe to repeat after partial work. Return a pair of paths for
    deferred cleanup or `None` when there is nothing to clean up.
    """

    source: str | tuple[str, ...]
    target: str
    forwards: Operation[T]
    backwards: Operation[T] | None = None
    # A historical layout can have several on-disk spellings. Ordinary reads
    # should not have to probe them just to calculate the canonical path.
    source_path: Callable[[T], Path] | None = None


class Filesystem[T: Model]:
    """Declare this on a concrete `ModelWithFilesystem`. Supply `path(row, version)` returning a local
    `Path` and an ordered sequence of migrations. The final target becomes `current`. The `paths` mapping records
    the next version for every source. Use `normalize` to map historical spellings to declared versions.

    Django adds an indexed `fs_version` field defaulting to the latest version. Its width fits the longest version
    with a minimum of ten characters. `help_text` describes this field. `modified_field` names an optional timestamp
    to update with the version. Use `finish(row, original_version, source_dir, moved)` to reconcile file metadata
    and perform verified cleanup after the last step, before the row is updated.
    """

    def __init__(
        self,
        *,
        path: Callable[[T, str], Path],
        migrations: Sequence[Migration[T]],
        help_text: str = "",
        modified_field: str | None = None,
        normalize: Callable[[str], str] = str,
        finish: Callable[[T, str, Path | None, list[tuple[Path, Path]]], None] | None = None,
    ):
        self.path = path
        self.help_text = help_text
        self.modified_field = modified_field
        self.normalize = normalize
        self.finish = finish
        if not migrations:
            raise ValueError("At least one filesystem migration is required")
        self.current = migrations[-1].target
        self._steps: dict[str, Migration[T]] = {}
        for migration in migrations:
            for version in (migration.source,) if isinstance(migration.source, str) else migration.source:
                if version in self._steps or version == self.current:
                    raise ValueError(f"Ambiguous filesystem migration from {version}")
                self._steps[version] = migration
        self.paths = {version: step.target for version, step in self._steps.items()}
        for version in self.paths:
            self._route(version)

    def contribute_to_class(self, cls: type[T], name: str) -> None:
        # Django binds declarations when it builds the concrete model. Only
        # then do we know this model's current layout. A plain CharField keeps
        # the same migration state as a hand-written field with this default.
        setattr(cls, name, self)
        # Retain the original width for existing short versions. A longer
        # source must also fit when an application reverses the migration.
        width = max(10, len(self.current), *(len(version) for version in self.paths))
        cls.add_to_class("fs_version", CharField(max_length=width, db_index=True, default=self.current, help_text=self.help_text))

    def supports(self, version: str) -> bool:
        """Check whether a version is recognized after applying `normalize`."""
        version = self.normalize(version)
        return version == self.current or version in self.paths

    def _route(self, version: str) -> list[str]:
        route = [version]
        while version != self.current:
            if version not in self.paths or self.paths[version] in route:
                raise ValueError(f"No filesystem migration path from {version} to {self.current}")
            version = self.paths[version]
            route.append(version)
        return route

    def plan(self, version: str, target: str) -> list[tuple[str, Operation[T], Callable[[T], Path] | None]]:
        # A historical alias may share a successor with another version. Only
        # reverse an explicit ancestor chain, never move sideways via a merge.
        """Return ordered triples of destination version, operation and optional source locator for declared
        versions. An unknown or disconnected version raises `ValueError`. A missing reverse operation raises
        Django’s `IrreversibleError` before any files move.
        """
        route = self._route(version)
        if target in route:
            return [(self.paths[v], self._steps[v].forwards, self._steps[v].source_path) for v in route[: route.index(target)]]
        route = self._route(target)
        if version not in route:
            raise ValueError(f"No filesystem migration path from {version} to {target}")
        result = []
        for previous in reversed(route[: route.index(version)]):
            step = self._steps[previous]
            if step.backwards is None:
                raise IrreversibleError(f"Cannot reverse filesystem migration from {previous} to {step.target}")
            result.append((previous, step.backwards, None))
        return result

    def migrate(self, instance: T, *, target: str | None = None, source_dir: Path | None = None) -> list[tuple[Path, Path]]:
        """Move the row to `target` or the current layout. An explicit `source_dir` overrides the first lookup.
        Return the collected path pairs, or an empty list if no step was needed.

        On failure the in-memory version is restored and the exception propagates. Completed filesystem operations
        remain on disk. A saved row advances only if the database still holds its starting version. Reload the row
        to check for a concurrent change or deletion.
        """
        # Django creates fs_version in contribute_to_class. Keep the runtime
        # bound importable before the app registry builds concrete models.
        row = cast("ModelWithFilesystem", instance)
        original = row.fs_version
        version = self.normalize(original)
        target = self.current if target is None else self.normalize(target)
        steps = self.plan(version, target)
        if not steps:
            return []

        # The caller owns scheduling. Never hold a cursor, row lock or database
        # transaction over potentially slow copies or remote storage lookups.
        moved = []
        source = source_dir
        try:
            for destination, operation, locate in steps:
                if source is None:
                    source = locate(instance) if locate else self.path(instance, version)
                pair = operation(instance, source, self.path(instance, destination))
                if pair is not None:
                    moved.append(pair)
                version = destination
                row.fs_version = version
                source = None
            if self.finish:
                self.finish(instance, original, source_dir, moved)
            if instance.pk is not None:
                updates: dict[str, object] = {"fs_version": target}
                if self.modified_field:
                    updates[self.modified_field] = timezone.now()
                # Only advance a row still at our starting version. A peer may
                # have finished it, or retention may have removed it entirely.
                rows = type(instance)._base_manager.db_manager(instance._state.db)
                changed = rows.filter(pk=instance.pk, fs_version=original).update(**updates)
                if changed and self.modified_field:
                    setattr(instance, self.modified_field, updates[self.modified_field])
            return moved
        except BaseException:
            # The same in-memory instance can be retried after an interruption.
            row.fs_version = original
            raise
