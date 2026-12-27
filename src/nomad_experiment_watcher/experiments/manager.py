import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from nomad_experiment_watcher.experiments.metadata import (
    ExperimentMetadataManager,
)

logger = logging.getLogger(__name__)


class ExperimentManager:
    """Discovers experiments and coordinates their NOMAD identity."""

    def __init__(
        self,
        database,
        experiment_settings,
        nomad_uploader=None,
        coauthor_group_id: str | None = None,
        upload_retry_interval_seconds: float = 300,
        nomad_factory=None,
        nomad_client=None,
    ):
        self.database = database
        self.metadata_manager = ExperimentMetadataManager(experiment_settings)
        self.nomad_uploader = nomad_uploader
        self.upload_retry_interval_seconds = max(
            0.0, float(upload_retry_interval_seconds)
        )
        self._lock = threading.RLock()
        self.coauthor_group_id = coauthor_group_id
        # Track uploads for which Coauthor access has been verified.
        self._coauthor_verified_upload_ids: set[str] = set()
        self.nomad_factory = nomad_factory
        self.nomad_client = nomad_client
        self._last_connection_check = 0.0

    def maintain_nomad_connection(self) -> None:
        """Health-check NOMAD and reconnect after startup or runtime outages."""
        if self.nomad_factory is None:
            return

        now = time.monotonic()
        interval = max(15.0, self.upload_retry_interval_seconds)
        if now - self._last_connection_check < interval:
            return
        self._last_connection_check = now

        if self.nomad_client is not None and self.nomad_uploader is not None:
            try:
                self.nomad_client.get_current_user()
                return
            except Exception:
                logger.warning(
                    "NOMAD connection is no longer healthy; attempting reconnection.",
                    exc_info=True,
                )
                try:
                    self.nomad_client.close()
                except Exception:
                    logger.debug("Could not close stale NOMAD client.", exc_info=True)
                self.nomad_client = None
                self.nomad_uploader = None
                self._coauthor_verified_upload_ids.clear()

        try:
            client, uploader = self.nomad_factory()
            if client is None or uploader is None:
                return
            self.nomad_client = client
            self.nomad_uploader = uploader
            self._coauthor_verified_upload_ids.clear()
            logger.info("NOMAD connection restored; uploads are enabled.")
        except Exception:
            logger.exception(
                "NOMAD reconnection failed; local monitoring will continue."
            )

    def _ensure_coauthor_access(self, upload_id: str) -> None:
        """
        Ensure the configured NOMAD group has coauthor access.

        Failed attempts are logged and retried during subsequent
        experiment scans. They do not invalidate a successfully
        created NOMAD upload.
        """

        if self.nomad_uploader is None:
            return

        if not self.coauthor_group_id:
            return

        if upload_id in self._coauthor_verified_upload_ids:
            return

        try:
            self.nomad_uploader.ensure_coauthor_group(
                upload_id=upload_id,
                group_id=self.coauthor_group_id,
            )

            self._coauthor_verified_upload_ids.add(upload_id)

            logger.info(
                "Coauthor access verified for NOMAD upload %s.",
                upload_id,
            )

        except Exception:
            logger.exception(
                "Could not assign coauthor access to NOMAD upload %s. "
                "The watcher will retry during a future scan.",
                upload_id,
            )
    def _ensure_nomad_upload(self, experiment: dict) -> None:
        """Create one NOMAD upload for a registered experiment, if needed."""
        experiment_uuid = experiment["experiment_uuid"]
        experiment_id = experiment["experiment_id"]

        if experiment.get("nomad_upload_id"):
            self._ensure_coauthor_access(
                experiment["nomad_upload_id"]
            )
            return

        if self.nomad_uploader is None:
            current_status = experiment.get(
                "nomad_upload_status", "NOT_CREATED"
            )
            if current_status in ("NOT_CREATED", "NOT_CONFIGURED"):
                self.database.update_nomad_upload_state(
                    experiment_uuid,
                    "NOT_CONFIGURED",
                    error_message="NOMAD credentials/client are not configured.",
                )
            return

        # Avoid repeatedly creating remote uploads during a prolonged outage.
        attempted_at = experiment.get("nomad_upload_attempted_at")
        if attempted_at and self.upload_retry_interval_seconds > 0:
            try:
                previous = datetime.fromisoformat(attempted_at)
                if previous.tzinfo is None:
                    previous = previous.replace(tzinfo=timezone.utc)
                elapsed = (
                    datetime.now(timezone.utc) - previous
                ).total_seconds()
                if elapsed < self.upload_retry_interval_seconds:
                    return
            except (TypeError, ValueError):
                logger.warning(
                    "Invalid NOMAD upload attempt timestamp for %s; "
                    "retrying creation.",
                    experiment_id,
                )

        self.database.update_nomad_upload_state(
            experiment_uuid,
            "CREATING",
            error_message=None,
            record_attempt=True,
        )

        try:
            logger.info(
                "Creating NOMAD upload for newly discovered experiment: %s",
                experiment_id,
            )
            upload_id = self.nomad_uploader.create_upload(
                upload_name=experiment_id,
                auto_decompress=False,
            )

            if not isinstance(upload_id, str) or not upload_id.strip():
                raise RuntimeError(
                    "NOMAD did not return a valid upload ID."
                )

            self.database.set_nomad_upload_id(
                experiment_uuid=experiment_uuid,
                upload_id=upload_id,
            )

            logger.info(
                "NOMAD upload created for %s. Upload ID saved locally.",
                experiment_id,
            )
            # Assign coauthor access immediately after upload creation.
            self._ensure_coauthor_access(upload_id)

        except Exception as error:
            self.database.update_nomad_upload_state(
                experiment_uuid,
                "FAILED",
                error_message=str(error),
            )
            logger.exception(
                "Could not create NOMAD upload for %s. "
                "The watcher will retry after the configured interval.",
                experiment_id,
            )

    def synchronize_manifest(self, experiment_directory: str | Path) -> None:
        """Refresh the orchestration-facing NOMAD manifest from SQLite."""
        experiment_directory = Path(experiment_directory).resolve()
        experiment = self.database.get_experiment_by_path(experiment_directory)
        if experiment is None:
            logger.warning(
                "Cannot synchronize manifest; experiment is not registered: %s",
                experiment_directory,
            )
            return

        archive_states = self.database.get_archive_states(
            experiment["experiment_uuid"]
        )
        progress_upload_state = self.database.get_progress_upload_state(
            experiment["experiment_uuid"]
        )
        self.metadata_manager.synchronize_manifest(
            experiment_directory=experiment_directory,
            experiment=experiment,
            archive_states=archive_states,
            progress_upload_state=progress_upload_state,
        )

    def discover_experiment(self, experiment_directory):
        with self._lock:
            experiment_directory = Path(
                experiment_directory
            ).resolve()

            if not experiment_directory.is_dir():
                return False

            logger.info(
                "Discovering experiment: %s",
                experiment_directory.name,
            )

            existing_experiment = self.database.get_experiment_by_path(
                experiment_directory
            )
            metadata = self.metadata_manager.initialize(
                experiment_directory,
                existing_experiment=existing_experiment,
            )

            is_new = self.database.register_experiment(
                experiment_uuid=metadata["experiment_uuid"],
                experiment_id=metadata["experiment_id"],
                local_path=str(experiment_directory),
            )

            if is_new:
                logger.info(
                    "New experiment registered: %s",
                    metadata["experiment_id"],
                )
            else:
                logger.debug(
                    "Experiment already registered: %s",
                    metadata["experiment_id"],
                )

            experiment = self.database.get_experiment_by_path(
                experiment_directory
            )
            if experiment is None:
                raise RuntimeError(
                    "Experiment registration succeeded but the record "
                    f"could not be retrieved: {experiment_directory}"
                )

            # Recover a legacy upload ID only after verifying that the
            # remote upload still exists. New progress files remain owned
            # exclusively by the orchestrator; this watcher creates no manifest.
            legacy_upload_id = metadata.get("legacy_nomad_upload_id")
            if (metadata.get("upload_eligible") and not experiment.get("nomad_upload_id") and legacy_upload_id and self.nomad_uploader):
                try:
                    self.nomad_uploader.client.get_upload(legacy_upload_id)
                    self.database.set_nomad_upload_id(
                        experiment_uuid=metadata["experiment_uuid"],
                        upload_id=legacy_upload_id,
                    )
                    experiment = self.database.get_experiment_by_path(
                        experiment_directory
                    )
                    logger.info(
                        "Recovered existing NOMAD upload %s for %s.",
                        legacy_upload_id,
                        metadata["experiment_id"],
                    )
                except Exception:
                    logger.warning(
                        "Could not verify legacy NOMAD upload %s for %s; "
                        "it will not be adopted.",
                        legacy_upload_id,
                        metadata["experiment_id"],
                        exc_info=True,
                    )

            if metadata.get("upload_eligible"):
                self._ensure_nomad_upload(experiment)
            else:
                logger.info("NOMAD upload deferred for %s: %s", metadata["experiment_id"], metadata.get("upload_eligibility_reason"))

            # The Control Center reads this manifest to display NOMAD state.
            self.synchronize_manifest(experiment_directory)
            return is_new

    def get_experiments(self):
        return self.database.get_all_experiments()
