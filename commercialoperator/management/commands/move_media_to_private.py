import filecmp
import logging
import os
import shutil
import stat
import tempfile

from django.apps import apps
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import models
from django.template.defaultfilters import filesizeformat

from commercialoperator.components.main.models import private_storage

logger = logging.getLogger(__name__)


def safe_join(root, name):
    root = os.path.realpath(root)
    try:
        candidate = os.path.realpath(os.path.join(root, name))
        if os.path.commonpath((root, candidate)) != root or candidate == root:
            return None
    except ValueError:
        return None
    return candidate


def file_status(path):
    try:
        return os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None


def private_file_fields():
    for model in apps.get_app_config("commercialoperator").get_models():
        for field in model._meta.local_fields:
            if isinstance(field, models.FileField) and field.storage is private_storage:
                yield model, field


class Command(BaseCommand):
    help = (
        "Copy files referenced by private file fields from MEDIA_ROOT to "
        "PRIVATE_MEDIA_STORAGE_LOCATION. Dry-run unless --perform is given."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--perform", action="store_true", help="Copy files instead of only reporting."
        )

    def handle(self, *args, **options):
        media_root = os.path.realpath(settings.MEDIA_ROOT)
        private_root = os.path.realpath(settings.PRIVATE_MEDIA_STORAGE_LOCATION)
        try:
            common_root = os.path.commonpath((media_root, private_root))
        except ValueError as exc:
            raise CommandError(f"Cannot compare media roots: {exc}") from exc
        if common_root in (media_root, private_root):
            raise CommandError(
                "MEDIA_ROOT and PRIVATE_MEDIA_STORAGE_LOCATION must not be equal or nested."
            )
        if not os.path.isdir(media_root):
            raise CommandError(f"MEDIA_ROOT is not a directory: {media_root}")
        if os.path.exists(private_root) and not os.path.isdir(private_root):
            raise CommandError(
                f"Private media location is not a directory: {private_root}"
            )

        disk_path = private_root
        while not os.path.exists(disk_path):
            disk_path = os.path.dirname(disk_path)
        try:
            free_space = shutil.disk_usage(disk_path).free
        except OSError as exc:
            raise CommandError(f"Cannot determine target free space: {exc}") from exc

        dry_run = not options["perform"]
        mode = "DRY-RUN" if dry_run else "PERFORM"
        counts = {"migrated": 0, "skipped": 0, "missing": 0, "errors": 0}
        total = 0
        bytes_copied = 0
        processed_names = set()
        logger.info("[%s] Starting copy from %s to %s", mode, media_root, private_root)

        for model, field in private_file_fields():
            rows = model._base_manager.order_by("pk").values_list("pk", field.name)
            for pk, name in rows.iterator():
                total += 1
                bucket, outcome, detail, level = self.process_row(
                    name, media_root, private_root, dry_run, processed_names
                )
                counts[bucket] += 1
                if bucket == "migrated":
                    bytes_copied += detail
                    detail = ""
                line = (
                    f"[{mode}] {outcome} {model._meta.label}.{field.name} "
                    f"pk={pk} {name or ''}"
                )
                if detail:
                    line += f" - {detail}"
                logger.log(level, line)
                if options["verbosity"] >= 1:
                    self.stdout.write(line)

        summary = [
            f"==== move_media_to_private summary ({mode}) ====",
            f"MEDIA_ROOT: {media_root}",
            f"PRIVATE_MEDIA_STORAGE_LOCATION: {private_root}",
            f"Total file references: {total}",
            f"{'Would migrate' if dry_run else 'Migrated'}: {counts['migrated']}",
            f"Already exists / Skipped: {counts['skipped']}",
            f"Missing / Not found: {counts['missing']}",
            f"Errors: {counts['errors']}",
            f"{'Bytes to copy' if dry_run else 'Bytes copied'}: "
            f"{filesizeformat(bytes_copied)} ({bytes_copied} bytes)",
            f"Free space on target before copy: {filesizeformat(free_space)}",
        ]
        if dry_run:
            summary.append("Re-run with --perform to copy files.")
        for line in summary:
            logger.info("[%s] %s", mode, line)
            self.stdout.write(line)
        if counts["errors"]:
            raise CommandError(
                f"{counts['errors']} error(s) occurred during migration - see log"
            )

    def process_row(self, name, media_root, private_root, dry_run, processed_names):
        if not name:
            return "missing", "MISSING", "empty file name", logging.WARNING
        if name in processed_names:
            return "skipped", "SKIPPED", "duplicate reference", logging.DEBUG
        processed_names.add(name)

        source = safe_join(media_root, name)
        target = safe_join(private_root, name)
        if source is None or target is None:
            return "errors", "ERROR", "path escapes media root", logging.ERROR

        try:
            source_stat = file_status(source)
            target_stat = file_status(target)
            source_exists = source_stat is not None and stat.S_ISREG(source_stat.st_mode)
            if target_stat is not None and stat.S_ISREG(target_stat.st_mode):
                if not source_exists:
                    return "skipped", "EXISTS", "already in private media", logging.DEBUG
                if filecmp.cmp(source, target, shallow=False):
                    return (
                        "skipped", "EXISTS", "identical copy already in private media",
                        logging.DEBUG,
                    )
                return (
                    "errors", "ERROR", "target exists with different content - not overwritten",
                    logging.ERROR,
                )
            if target_stat is not None or os.path.lexists(target):
                return "errors", "ERROR", "target exists and is not a file", logging.ERROR
            if not source_exists:
                return (
                    "missing", "MISSING", "not found in media or private media",
                    logging.WARNING,
                )

            size = source_stat.st_size
            if dry_run:
                return "migrated", "WOULD_MIGRATE", size, logging.INFO

            os.makedirs(os.path.dirname(target), exist_ok=True)
            fd, temp_file = tempfile.mkstemp(
                prefix=".media-copy-", dir=os.path.dirname(target)
            )
            try:
                os.close(fd)
                shutil.copy2(source, temp_file)
                if os.path.getsize(temp_file) != size:
                    raise OSError("copied file size differs from source")
                # Linking publishes the complete file without overwriting a concurrent target.
                os.link(temp_file, target)
            finally:
                os.unlink(temp_file)
            return "migrated", "MIGRATED", size, logging.INFO
        except (OSError, ValueError) as exc:
            return "errors", "ERROR", str(exc), logging.ERROR
