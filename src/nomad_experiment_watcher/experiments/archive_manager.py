from __future__ import annotations

import hashlib
import logging
import os
import re
import tempfile
import time
from datetime import datetime, timezone
import zipfile

from pathlib import Path

import yaml

from nomad_experiment_watcher.experiments.metadata import measurement_upload_eligibility, upload_eligibility


logger = logging.getLogger(__name__)


TEMPORARY_SUFFIXES = {
    ".tmp",
    ".part",
    ".partial",
    ".crdownload",
}


def _nomad_upload_allowed(
    experiment_directory: Path,
    measurement_type: str,
    experiment_id: str | None = None,
) -> tuple[bool, str]:
    progress_path = Path(experiment_directory) / "experiment_progress.yaml"
    if not progress_path.is_file():
        return False, "experiment_progress.yaml is missing."
    try:
        with progress_path.open("r", encoding="utf-8") as stream:
            document = yaml.safe_load(stream) or {}
    except (OSError, yaml.YAMLError) as error:
        return False, f"Could not read experiment progress: {error}"
    if not isinstance(document, dict):
        return False, "experiment_progress.yaml must contain a YAML mapping."
    return measurement_upload_eligibility(document, measurement_type, experiment_id)


def _normalise_folder_name(value: str) -> str:
    """Normalize descriptive orchestration folder names for suffix matching."""
    return re.sub(r"[^a-z0-9]+", "_", str(value).casefold()).strip("_")


def _matches_measurement_folder(
    folder_name: str,
    measurement_type: str,
    configured_suffixes: tuple[str, ...] = (),
) -> bool:
    """Match a technique folder by its trailing type token, not its full name.

    Orchestration permits descriptive experiment_type names and repeated
    occurrences (for example, 'CuS_sample_01_rgb' or 'RGB_capture_02').
    The final type token is recognized after underscores, spaces or hyphens.
    """
    normalized_name = _normalise_folder_name(folder_name)
    if not normalized_name:
        return False

    # Orchestration appends _02, _03, ... for repeated techniques.
    normalized_name = re.sub(r"_\d{2,}$", "", normalized_name)

    aliases = {measurement_type, *configured_suffixes}
    for alias in aliases:
        normalized_alias = _normalise_folder_name(alias)
        if not normalized_alias:
            continue
        if (
            normalized_name == normalized_alias
            or normalized_name.endswith(f"_{normalized_alias}")
        ):
            return True
    return False


class ArchiveManager:
    """
    Generates validated ZIP archives for experiment measurement
    directories and optionally uploads them to NOMAD.

    Local archive generation does not depend on NOMAD availability.

    NOMAD behaviour:
      - One NOMAD upload is created per experiment.
      - Its upload ID is stored in the SQLite database.
      - Each measurement archive is uploaded into a directory
        named after its measurement type.
      - A verified archive is not uploaded again unless its
        checksum changes.
      - Failed uploads are retried during subsequent scans.

    File stability:
      - Source changes must first remain quiet for the configured
        quiet period.
      - Individual files must also remain unchanged across scans
        for the configured stability period.
    """

    def __init__(
        self,
        database,
        measurement_types: dict[str, str],
        measurement_folder_suffixes: dict[str, list[str]] | None = None,
        quiet_period_seconds: float = 300,
        stability_period_seconds: float = 60,
        compression_level: int = 6,
        uploader=None,
        coauthor_group_id: str | None = None,
        upload_retry_interval_seconds: float = 60,
    ):
        self.database = database

        self.measurement_types = dict(measurement_types)
        self.measurement_folder_suffixes = {
            measurement_type: tuple(
                str(suffix).casefold()
                for suffix in suffixes
                if str(suffix).strip()
            )
            for measurement_type, suffixes in (
                measurement_folder_suffixes or {}
            ).items()
        }

        self.quiet_period_seconds = float(
            quiet_period_seconds
        )

        self.stability_period_seconds = float(
            stability_period_seconds
        )

        self.compression_level = int(compression_level)

        self.uploader = uploader
        self.upload_retry_interval_seconds = max(
            1.0, float(upload_retry_interval_seconds)
        )

        self.coauthor_group_id = (
            coauthor_group_id.strip()
            if isinstance(coauthor_group_id, str)
            and coauthor_group_id.strip()
            else None
        )

        # Remember uploads whose group permissions were verified
        # during this application session.
        self._shared_upload_ids = set()

        if self.quiet_period_seconds < 0:
            raise ValueError(
                "quiet_period_seconds cannot be negative."
            )

        if self.stability_period_seconds < 0:
            raise ValueError(
                "stability_period_seconds cannot be negative."
            )

        if not 0 <= self.compression_level <= 9:
            raise ValueError(
                "compression_level must be between 0 and 9."
            )

        # In-memory observation history:
        #
        # {
        #   "/path/to/file": {
        #       "size": 1234,
        #       "mtime_ns": 123456789,
        #       "unchanged_since": 12345.6
        #   }
        # }
        #
        # This is deliberately not stored in SQLite. After a watcher
        # restart, files must be observed again before being treated
        # as stable.
        self._file_observations: dict[str, dict] = {}

    # ------------------------------------------------------------------
    # SOURCE FILE COLLECTION
    # ------------------------------------------------------------------

    def collect_files(
        self,
        measurement_directory: str | Path,
    ) -> list[Path]:
        """
        Recursively collect source files.

        Temporary/incomplete files are excluded.
        Returned paths are sorted by relative path for consistency.
        """
        measurement_directory = Path(
            measurement_directory
        )

        if not measurement_directory.is_dir():
            return []

        files = []

        for path in measurement_directory.rglob("*"):
            if not path.is_file():
                continue

            if path.suffix.lower() in TEMPORARY_SUFFIXES:
                continue

            files.append(path)

        return sorted(
            files,
            key=lambda path: path.relative_to(
                measurement_directory
            ).as_posix(),
        )

    # ------------------------------------------------------------------
    # SOURCE FINGERPRINT
    # ------------------------------------------------------------------

    def calculate_fingerprint(
        self,
        measurement_directory: str | Path,
        files: list[Path],
    ) -> str:
        """
        Calculate a SHA-256 fingerprint from:

          - Relative file path
          - File size
          - File modification time in nanoseconds

        This is a metadata fingerprint, not a content checksum.
        It avoids reading every byte of potentially large source files
        during every scan.
        """
        measurement_directory = Path(
            measurement_directory
        )

        digest = hashlib.sha256()

        for path in files:
            stat = path.stat()

            relative_path = path.relative_to(
                measurement_directory
            ).as_posix()

            record = (
                f"{relative_path}|"
                f"{stat.st_size}|"
                f"{stat.st_mtime_ns}\n"
            )

            digest.update(
                record.encode("utf-8")
            )

        return digest.hexdigest()

    # ------------------------------------------------------------------
    # FILE STABILITY
    # ------------------------------------------------------------------

    def files_are_stable(
        self,
        files: list[Path],
        scope_directory: str | Path | None = None,
    ) -> bool:
        """
        Return True only when every file has been observed unchanged
        for at least stability_period_seconds.

        Cleanup is restricted to the supplied measurement directory,
        so observations belonging to other measurement types survive.
        """
        now = time.monotonic()

        all_stable = True
        active_paths = set()

        for path in files:
            path_key = str(path.resolve())
            active_paths.add(path_key)

            try:
                stat = path.stat()
            except OSError:
                self._file_observations.pop(path_key, None)
                all_stable = False
                continue

            current_size = stat.st_size
            current_mtime_ns = stat.st_mtime_ns

            previous = self._file_observations.get(path_key)

            if previous is None:
                self._file_observations[path_key] = {
                    "size": current_size,
                    "mtime_ns": current_mtime_ns,
                    "unchanged_since": now,
                }
                all_stable = False
                continue

            unchanged = (
                previous["size"] == current_size
                and previous["mtime_ns"] == current_mtime_ns
            )

            if not unchanged:
                self._file_observations[path_key] = {
                    "size": current_size,
                    "mtime_ns": current_mtime_ns,
                    "unchanged_since": now,
                }
                all_stable = False
                continue

            unchanged_duration = (
                now - previous["unchanged_since"]
            )

            if unchanged_duration < self.stability_period_seconds:
                all_stable = False

        # Remove stale observations only inside this measurement folder.
        if scope_directory is not None:
            scope = Path(scope_directory).resolve()

            for old_path in list(self._file_observations):
                try:
                    Path(old_path).relative_to(scope)
                except ValueError:
                    continue

                if old_path not in active_paths:
                    self._file_observations.pop(old_path, None)

        return all_stable

    # ------------------------------------------------------------------
    # ARCHIVE CHECKSUM
    # ------------------------------------------------------------------

    @staticmethod
    def calculate_checksum(
        archive_path: str | Path,
    ) -> str:
        """Calculate the SHA-256 checksum of a generated archive."""
        archive_path = Path(archive_path)

        digest = hashlib.sha256()

        with archive_path.open("rb") as file_handle:
            for chunk in iter(
                lambda: file_handle.read(1024 * 1024),
                b"",
            ):
                digest.update(chunk)

        return digest.hexdigest()

    # ------------------------------------------------------------------
    # GENERATE AND VALIDATE ZIP ARCHIVE
    # ------------------------------------------------------------------

    def generate_archive(
        self,
        measurement_directory: str | Path,
        files: list[Path],
        archive_path: str | Path,
        expected_fingerprint: str,
        source_directories: list[Path] | None = None,
    ) -> str | None:
        """
        Generate a ZIP archive safely.

        Steps:
          1. Write to a temporary file in the destination directory.
          2. Validate the ZIP structure and member count.
          3. Recalculate the source fingerprint.
          4. Keep the old archive if source files changed.
          5. Calculate the ZIP checksum.
          6. Atomically replace the previous archive.

        Returns:
            SHA-256 checksum on success.
            None if source files changed during packaging.
        """
        measurement_directory = Path(
            measurement_directory
        )

        archive_path = Path(archive_path)

        archive_path.parent.mkdir(
            parents=True,
            exist_ok=True,
        )

        temporary_fd, temporary_name = tempfile.mkstemp(
            dir=archive_path.parent,
            prefix=f".{archive_path.name}.",
            suffix=".tmp",
        )

        os.close(temporary_fd)

        temporary_path = Path(temporary_name)

        try:
            # ------------------------------------------------------
            # 1. Write temporary ZIP
            # ------------------------------------------------------

            with zipfile.ZipFile(
                temporary_path,
                mode="w",
                compression=zipfile.ZIP_DEFLATED,
                compresslevel=self.compression_level,
            ) as archive:

                for source_file in files:
                    relative_path = source_file.relative_to(
                        measurement_directory
                    )

                    archive.write(
                        source_file,
                        arcname=relative_path.as_posix(),
                    )

            # ------------------------------------------------------
            # 2. Validate temporary ZIP
            # ------------------------------------------------------

            with zipfile.ZipFile(
                temporary_path,
                mode="r",
            ) as archive:

                bad_file = archive.testzip()

                if bad_file is not None:
                    raise ValueError(
                        "ZIP validation failed for member: "
                        f"{bad_file}"
                    )

                archive_members = archive.namelist()

                if len(archive_members) != len(files):
                    raise ValueError(
                        "Archive member count does not match "
                        f"source file count: {len(archive_members)} "
                        f"versus {len(files)}"
                    )

            # ------------------------------------------------------
            # 3. Recheck source fingerprint
            # ------------------------------------------------------

            if source_directories is None:
                current_files = self.collect_files(measurement_directory)
            else:
                current_files = [
                    source_file
                    for source_directory in source_directories
                    for source_file in self.collect_files(source_directory)
                ]

            current_fingerprint = self.calculate_fingerprint(
                measurement_directory,
                current_files,
            )

            if current_fingerprint != expected_fingerprint:
                logger.warning(
                    "Source files changed while packaging %s. "
                    "Temporary archive will be discarded.",
                    archive_path.name,
                )

                return None

            # ------------------------------------------------------
            # 4. Flush temporary archive to disk
            # ------------------------------------------------------

            try:
                with temporary_path.open("r+b") as file_handle:
                    file_handle.flush()
                    os.fsync(file_handle.fileno())

            except OSError as error:
                logger.warning(
                    "Could not fsync temporary archive %s: %s",
                    temporary_path,
                    error,
                )

            # ------------------------------------------------------
            # 5. Calculate checksum before replacement
            # ------------------------------------------------------

            checksum = self.calculate_checksum(
                temporary_path
            )

            # ------------------------------------------------------
            # 6. Atomic replacement
            # ------------------------------------------------------

            os.replace(
                temporary_path,
                archive_path,
            )

            logger.info(
                "Archive replaced successfully: %s",
                archive_path,
            )

            return checksum

        finally:
            # Remove the temporary file if it still exists.
            if temporary_path.exists():
                try:
                    temporary_path.unlink()
                except OSError:
                    logger.warning(
                        "Could not remove temporary archive: %s",
                        temporary_path,
                    )
    def ensure_upload_group_access(
        self,
        upload_id: str,
    ) -> None:
        """
        Ensure the configured research group has coauthor access
        to the specified NOMAD upload.
        """

        if not self.coauthor_group_id:
            return

        if upload_id in self._shared_upload_ids:
            return

        self.uploader.ensure_coauthor_group(
            upload_id=upload_id,
            group_id=self.coauthor_group_id,
        )

        self._shared_upload_ids.add(upload_id)

        logger.info(
            "Group coauthor access verified for upload %s.",
            upload_id,
        )
    # ------------------------------------------------------------------
    # NOMAD UPLOAD MANAGEMENT
    # ------------------------------------------------------------------

    def upload_archive_if_needed(
        self,
        experiment_uuid: str,
        measurement_type: str,
        archive_path: str | Path,
    ) -> None:
        """
        Upload an archive to NOMAD when required.

        Upload is skipped when:
          - No uploader is configured.
          - The local archive does not exist.
          - The database has no matching archive state.
          - The local checksum does not match the generated checksum
            recorded in the database (in this case the state is marked
            FAILED).
          - The archive has already been uploaded and verified with
            the same checksum.

        The experiment's existing NOMAD upload ID is reused.
        """
        if self.uploader is None:
            return

        archive_path = Path(archive_path)

        try:
            # ------------------------------------------------------
            # 1. Confirm local archive exists
            # ------------------------------------------------------

            if not archive_path.is_file():
                logger.warning(
                    "Cannot upload missing archive: %s",
                    archive_path,
                )
                return

            # ------------------------------------------------------
            # 2. Retrieve archive state
            # ------------------------------------------------------

            state = self.database.get_archive_state(
                experiment_uuid,
                measurement_type,
            )

            if state is None:
                logger.warning(
                    "Archive state not found. Upload skipped for "
                    "%s / %s",
                    experiment_uuid,
                    measurement_type,
                )
                return

            next_attempt = state.get("next_upload_attempt")
            if state.get("upload_status") == "FAILED" and next_attempt:
                try:
                    retry_at = datetime.fromisoformat(next_attempt)
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=timezone.utc)
                    if datetime.now(timezone.utc) < retry_at:
                        logger.debug(
                            "Upload retry is backed off until %s for %s / %s",
                            retry_at.isoformat(),
                            experiment_uuid,
                            measurement_type,
                        )
                        return
                except ValueError:
                    logger.warning(
                        "Invalid retry timestamp for %s / %s; retrying.",
                        experiment_uuid,
                        measurement_type,
                    )

            # ------------------------------------------------------
            # 3. Confirm local archive matches generated checksum
            # ------------------------------------------------------

            current_checksum = self.calculate_checksum(
                archive_path
            )

            stored_checksum = state.get(
                "archive_checksum"
            )

            if not stored_checksum:
                logger.error(
                    "Database archive checksum is missing. "
                    "Upload skipped: %s",
                    archive_path,
                )
                return

            if current_checksum != stored_checksum:
                error_message = (
                    "Local archive checksum does not match the "
                    "checksum stored in the database."
                )

                logger.error(
                    "%s Archive: %s",
                    error_message,
                    archive_path,
                )

                self.database.mark_archive_upload_failed(
                    experiment_uuid=experiment_uuid,
                    measurement_type=measurement_type,
                    error_message=error_message,
                    retry_base_seconds=self.upload_retry_interval_seconds,
                )

                return

            # ------------------------------------------------------
            # 5. Retrieve experiment
            # ------------------------------------------------------

            experiment = self.database.get_experiment(
                experiment_uuid
            )

            if experiment is None:
                raise ValueError(
                    "Experiment not found in database: "
                    f"{experiment_uuid}"
                )

            experiment_id = experiment.get("experiment_id", experiment_uuid)
            allowed, reason = _nomad_upload_allowed(
                archive_path.parent.parent, measurement_type, experiment_id
            )
            if not allowed:
                logger.info("NOMAD archive upload deferred for %s: %s", experiment_id, reason)
                return

            upload_id = experiment.get("nomad_upload_id")

            # ------------------------------------------------------
            # 6. Require the upload created during experiment discovery
            # ------------------------------------------------------

            if not upload_id:
                logger.warning(
                    "NOMAD upload ID is not available for experiment %s. "
                    "Archive upload is deferred until experiment discovery "
                    "successfully creates the upload.",
                    experiment_id,
                )
                return

            if (
                state.get("upload_status") == "UPLOADED"
                and state.get("uploaded_checksum") == current_checksum
            ):
                # A prior cleanup may have failed. Remove the staged copy
                # without contacting NOMAD or transferring it again.
                try:
                    archive_path.unlink(missing_ok=True)
                except OSError:
                    logger.warning(
                        "Could not remove already-uploaded staged archive: %s",
                        archive_path,
                        exc_info=True,
                    )
                return

            # Ensure access before uploading the archive. This also runs
            # for previously uploaded archives, so a failed group assignment
            # can be retried on a later scan without retransferring the file.
            try:
                self.ensure_upload_group_access(upload_id)
            except Exception:
                logger.exception(
                    "Could not assign coauthor group to NOMAD upload %s. "
                    "This archive will be retried during a future scan.",
                    upload_id,
                )
                return

            # ------------------------------------------------------
            # 7. Mark upload as started
            # ------------------------------------------------------

            self.database.mark_archive_upload_started(
                experiment_uuid=experiment_uuid,
                measurement_type=measurement_type,
            )

            # ------------------------------------------------------
            # 8. Upload into the measurement-specific directory
            # ------------------------------------------------------

            logger.info(
                "Uploading %s archive for experiment %s",
                measurement_type,
                experiment_id,
            )

            result = self.uploader.upload_file(
                upload_id=upload_id,
                local_path=archive_path,
                remote_directory=measurement_type,
                auto_decompress=False,
            )

            # ------------------------------------------------------
            # 9. Require successful remote verification
            # ------------------------------------------------------

            if not isinstance(result, dict):
                raise RuntimeError(
                    "NOMAD uploader returned an unexpected result."
                )

            if result.get("verified") is not True:
                raise RuntimeError(
                    "NOMAD accepted the upload request, but remote "
                    "file verification did not succeed."
                )

            # ------------------------------------------------------
            # 10. Confirm local archive did not change during upload
            # ------------------------------------------------------

            final_checksum = self.calculate_checksum(
                archive_path
            )

            if final_checksum != current_checksum:
                raise RuntimeError(
                    "Local archive changed during NOMAD upload."
                )

            # ------------------------------------------------------
            # 11. Record successful upload
            # ------------------------------------------------------

            self.database.mark_archive_uploaded(
                experiment_uuid=experiment_uuid,
                measurement_type=measurement_type,
                uploaded_checksum=current_checksum,
            )

            # Retain the archive until both remote verification and the
            # SQLite state update succeed. If deletion fails, the next scan
            # will see UPLOADED and retry this cleanup without re-uploading.
            try:
                archive_path.unlink(missing_ok=True)
            except OSError:
                logger.warning(
                    "Upload succeeded, but could not remove staged archive: %s",
                    archive_path,
                    exc_info=True,
                )

            logger.info(
                "NOMAD upload verified successfully: %s / %s",
                experiment_id,
                measurement_type,
            )

        except Exception as error:
            # Upload errors must not stop local archive monitoring.
            logger.exception(
                "NOMAD upload failed for %s / %s. "
                "The watcher will retry during a future scan.",
                experiment_uuid,
                measurement_type,
            )

            try:
                self.database.mark_archive_upload_failed(
                    experiment_uuid=experiment_uuid,
                    measurement_type=measurement_type,
                    error_message=str(error),
                    retry_base_seconds=self.upload_retry_interval_seconds,
                )

            except Exception:
                logger.exception(
                    "Could not record upload failure in the database "
                    "for %s / %s",
                    experiment_uuid,
                    measurement_type,
                )

    # ------------------------------------------------------------------
    # PROCESS ONE MEASUREMENT DIRECTORY
    # ------------------------------------------------------------------

    def process_measurement(
        self,
        experiment_uuid: str,
        experiment_directory: str | Path,
        measurement_type: str,
        extension: str,
    ) -> None:
        """
        Process one measurement directory.

        This method:
          - Detects source changes.
          - Updates database state.
          - Waits for quiet and file stability periods.
          - Generates and validates the archive.
          - Attempts NOMAD upload.
          - Retries failed uploads on later scans.
        """
        experiment_directory = Path(
            experiment_directory
        ).resolve()

        suffixes = self.measurement_folder_suffixes.get(
            measurement_type,
            (),
        )
        child_directories = [
            path for path in experiment_directory.iterdir()
            if path.is_dir()
        ]
        source_directories = sorted(
            (
                path for path in child_directories
                if _matches_measurement_folder(
                    path.name,
                    measurement_type,
                    suffixes,
                )
            ),
            key=lambda path: path.name.casefold(),
        )

        if not source_directories:
            return

        # Preserve the established archive layout for a single source.
        # When several folders map to one measurement (e.g. rgb + thorcam),
        # include each folder name in the ZIP to avoid filename collisions.
        if len(source_directories) == 1:
            measurement_directory = source_directories[0]
            files = self.collect_files(measurement_directory)
        else:
            measurement_directory = experiment_directory
            files = [
                path
                for source_directory in source_directories
                for path in self.collect_files(source_directory)
            ]
            logger.info(
                "Combining %d source folders for %s in %s: %s",
                len(source_directories),
                measurement_type,
                experiment_directory.name,
                ", ".join(path.name for path in source_directories),
            )

        if not files:
            return

        # ----------------------------------------------------------
        # 2. Calculate source fingerprint
        # ----------------------------------------------------------

        fingerprint = self.calculate_fingerprint(
            measurement_directory,
            files,
        )

        archive_path = (
            experiment_directory
            / ".nomad_upload_staging"
            / f"{experiment_directory.name}{extension}"
        )

        # ----------------------------------------------------------
        # 3. Retrieve current state
        # ----------------------------------------------------------

        state = self.database.get_archive_state(
            experiment_uuid,
            measurement_type,
        )

        if (
            state is not None
            and state.get("archive_path")
            != str(archive_path.resolve())
        ):
            self.database.set_archive_path(
                experiment_uuid=experiment_uuid,
                measurement_type=measurement_type,
                archive_path=archive_path,
            )
            state["archive_path"] = str(archive_path.resolve())

        now = time.time()

        # ----------------------------------------------------------
        # 4. First discovery or source modification
        # ----------------------------------------------------------

        if (
            state is None
            or state.get("source_fingerprint") != fingerprint
        ):
            archive_status = (
                "OUTDATED"
                if archive_path.exists()
                else "WAITING_FOR_FILES"
            )

            self.database.update_archive_state(
                experiment_uuid=experiment_uuid,
                measurement_type=measurement_type,
                archive_path=archive_path,
                source_fingerprint=fingerprint,
                archive_status=archive_status,
                last_source_change=now,
                source_file_count=len(files),
            )

            logger.info(
                "%s archive requires generation for %s",
                measurement_type,
                experiment_directory.name,
            )

            # Wait for the quiet period before generating.
            return

        # ----------------------------------------------------------
        # 5. Archive is current: retry upload if necessary
        # ----------------------------------------------------------

        archive_was_uploaded = (
            state.get("generated_fingerprint") == fingerprint
            and state.get("upload_status") == "UPLOADED"
            and state.get("uploaded_checksum")
            and state.get("uploaded_checksum") == state.get("archive_checksum")
        )

        if archive_was_uploaded and not archive_path.exists():
            # Successful staged archives are intentionally removed. Avoid
            # rebuilding the same archive on every periodic scan.
            return

        archive_is_current = (
            state.get("generated_fingerprint") == fingerprint
            and archive_path.is_file()
        )

        if archive_is_current:
            # This method checks the checksum and upload status.
            # It returns immediately if the same archive is already
            # uploaded and verified.
            self.upload_archive_if_needed(
                experiment_uuid=experiment_uuid,
                measurement_type=measurement_type,
                archive_path=archive_path,
            )

            return

        # ----------------------------------------------------------
        # 6. Wait for quiet period
        # ----------------------------------------------------------

        last_change = state.get(
            "last_source_change"
        )

        if last_change is None:
            return

        quiet_duration = now - float(last_change)

        if quiet_duration < self.quiet_period_seconds:
            return

        # ----------------------------------------------------------
        # 7. Wait until every file is observed stable
        # ----------------------------------------------------------

        if len(source_directories) == 1:
            files_stable = self.files_are_stable(
                files,
                scope_directory=source_directories[0],
            )
        else:
            # Evaluate every source directory on every scan. Do not use
            # all(generator), which short-circuits and delays observations
            # for later folders by one scan each.
            stability_results = [
                self.files_are_stable(
                    self.collect_files(source_directory),
                    scope_directory=source_directory,
                )
                for source_directory in source_directories
            ]
            files_stable = all(stability_results)

        if not files_stable:
            return

        logger.info(
            "Generating %s archive for %s",
            measurement_type,
            experiment_directory.name,
        )

        # ----------------------------------------------------------
        # 8. Generate and validate archive
        # ----------------------------------------------------------

        checksum = self.generate_archive(
            measurement_directory=measurement_directory,
            files=files,
            archive_path=archive_path,
            expected_fingerprint=fingerprint,
            source_directories=source_directories,
        )

        if checksum is None:
            # Source changed during packaging. A future scan will
            # detect the new fingerprint and restart the quiet period.
            return

        # ----------------------------------------------------------
        # 9. Record successful archive generation
        # ----------------------------------------------------------

        self.database.mark_archive_generated(
            experiment_uuid=experiment_uuid,
            measurement_type=measurement_type,
            archive_checksum=checksum,
            generated_fingerprint=fingerprint,
        )

        logger.info(
            "Archive generated successfully: %s",
            archive_path,
        )

        # ----------------------------------------------------------
        # 10. Upload the newly generated archive
        # ----------------------------------------------------------

        self.upload_archive_if_needed(
            experiment_uuid=experiment_uuid,
            measurement_type=measurement_type,
            archive_path=archive_path,
        )

    # ------------------------------------------------------------------
    # UPLOAD ORCHESTRATION-OWNED PROGRESS FILE (RAW YAML, NOT ARCHIVED)
    # ------------------------------------------------------------------

    def upload_progress_file_if_needed(
        self,
        experiment_uuid: str,
        experiment_directory: str | Path,
    ) -> None:
        """Upload experiment_progress.yaml unchanged when its content changes."""
        if self.uploader is None:
            return

        progress_path = Path(experiment_directory) / "experiment_progress.yaml"
        if not progress_path.is_file():
            return

        try:
            experiment = self.database.get_experiment(experiment_uuid)
            if not experiment:
                raise ValueError(f"Experiment not found: {experiment_uuid}")
            allowed, reason = _nomad_upload_allowed(
                experiment_directory, experiment.get("experiment_id")
            )
            if not allowed:
                logger.info("NOMAD progress upload deferred for %s: %s", experiment.get("experiment_id"), reason)
                return
            upload_id = experiment.get("nomad_upload_id")
            if not upload_id:
                logger.info(
                    "Progress-file upload deferred; NOMAD upload ID is not ready for %s.",
                    experiment.get("experiment_id", experiment_uuid),
                )
                return

            checksum = self.calculate_checksum(progress_path)
            self.database.prepare_progress_upload(
                experiment_uuid=experiment_uuid,
                file_path=progress_path,
                file_checksum=checksum,
            )
            state = self.database.get_progress_upload_state(experiment_uuid)
            if state and (
                state.get("upload_status") == "UPLOADED"
                and state.get("uploaded_checksum") == checksum
            ):
                return
            if state and state.get("upload_status") == "FAILED":
                next_attempt = state.get("next_upload_attempt")
                if next_attempt:
                    try:
                        retry_at = datetime.fromisoformat(next_attempt)
                        if retry_at.tzinfo is None:
                            retry_at = retry_at.replace(tzinfo=timezone.utc)
                        if datetime.now(timezone.utc) < retry_at:
                            return
                    except ValueError:
                        logger.warning(
                            "Invalid progress-file retry timestamp for %s; retrying.",
                            experiment_uuid,
                        )

            self.ensure_upload_group_access(upload_id)
            self.database.mark_progress_upload_started(experiment_uuid)

            logger.info(
                "Uploading orchestration progress YAML without compression: %s",
                progress_path,
            )
            result = self.uploader.upload_file(
                upload_id=upload_id,
                local_path=progress_path,
                remote_directory="",
                auto_decompress=False,
            )
            if not isinstance(result, dict) or result.get("verified") is not True:
                raise RuntimeError(
                    "NOMAD accepted the progress-file request, but remote verification failed."
                )

            if self.calculate_checksum(progress_path) != checksum:
                raise RuntimeError(
                    "experiment_progress.yaml changed during NOMAD upload; "
                    "the latest version will be uploaded on the next scan."
                )

            self.database.mark_progress_uploaded(
                experiment_uuid=experiment_uuid,
                uploaded_checksum=checksum,
            )
            logger.info(
                "Orchestration progress YAML uploaded and verified: %s",
                progress_path,
            )
        except Exception as error:
            logger.exception(
                "Could not upload orchestration progress YAML for %s.",
                experiment_uuid,
            )
            try:
                self.database.mark_progress_upload_failed(
                    experiment_uuid=experiment_uuid,
                    error_message=str(error),
                    retry_base_seconds=self.upload_retry_interval_seconds,
                )
            except Exception:
                logger.exception(
                    "Could not record progress-file upload failure for %s.",
                    experiment_uuid,
                )

    # ------------------------------------------------------------------
    # SCAN ALL MEASUREMENT DIRECTORIES FOR ONE EXPERIMENT
    # ------------------------------------------------------------------

    def scan_experiment(
        self,
        experiment_directory: str | Path,
    ) -> None:
        """
        Process every configured measurement type for one experiment.

        An error in one measurement does not stop the other
        measurement types from being processed.
        """
        experiment_directory = Path(
            experiment_directory
        ).resolve()

        experiment = self.database.get_experiment_by_path(
            experiment_directory
        )

        if experiment is None:
            logger.warning(
                "Experiment is not registered in the database: %s",
                experiment_directory,
            )
            return

        experiment_uuid = experiment["experiment_uuid"]

        for measurement_type, extension in (
            self.measurement_types.items()
        ):
            try:
                self.process_measurement(
                    experiment_uuid=experiment_uuid,
                    experiment_directory=experiment_directory,
                    measurement_type=measurement_type,
                    extension=extension,
                )

            except Exception:
                logger.exception(
                    "Archive processing failed for %s / %s",
                    experiment_directory.name,
                    measurement_type,
                )

        # The progress file is owned by the orchestrator and is uploaded
        # directly as YAML. It is never placed inside a ZIP archive.
        self.upload_progress_file_if_needed(
            experiment_uuid=experiment_uuid,
            experiment_directory=experiment_directory,
        )
