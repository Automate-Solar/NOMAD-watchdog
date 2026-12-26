"""Read experiment identity from orchestration-owned experiment_progress.yaml.

The watcher deliberately does not create or modify experiment metadata files.
Legacy JSON files are read only to preserve existing UUIDs and recover upload IDs.
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path

import yaml


_PROGRESS_FILENAME = "experiment_progress.yaml"
_NAMESPACE = uuid.UUID("6e5f6e0c-6b4a-4f4b-9a8e-3e4d0f47b9b1")


def _read_json(path: Path) -> dict:
    if not path.is_file():
        return {}
    with path.open("r", encoding="utf-8") as stream:
        value = json.load(stream)
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return value


class ExperimentMetadataManager:
    """Read experiment metadata without writing watcher-owned manifests."""

    def __init__(self, experiment_settings: dict | None = None):
        self.settings = experiment_settings or {}

    def initialize(self, experiment_directory: Path, existing_experiment: dict | None = None) -> dict:
        experiment_directory = Path(experiment_directory).resolve()
        progress_path = experiment_directory / _PROGRESS_FILENAME

        progress_document = {}
        if progress_path.is_file():
            try:
                with progress_path.open("r", encoding="utf-8") as stream:
                    progress_document = yaml.safe_load(stream) or {}
            except yaml.YAMLError as error:
                raise ValueError(
                    f"Invalid orchestration progress YAML: {progress_path}"
                ) from error
            if not isinstance(progress_document, dict):
                raise ValueError(
                    f"Expected a YAML mapping in {progress_path}"
                )

        # Legacy files are read-only compatibility/recovery inputs. The
        # watcher no longer creates experiment_details.json or a manifest.
        details = _read_json(experiment_directory / "experiment_details.json")
        legacy_manifest = _read_json(
            experiment_directory / "experiment_manifest.json"
        )

        folder_name = experiment_directory.name
        experiment_id = str(
            progress_document.get("experiment_id")
            or details.get("experiment_id")
            or legacy_manifest.get("experiment_id")
            or folder_name
        ).strip()
        if not experiment_id:
            raise ValueError(f"Missing experiment_id in {experiment_directory}")

        # Prefer an existing persisted identity. For newly discovered
        # experiments, UUID5 gives a stable identity across DB recreation.
        details_uuid = details.get("experiment_uuid")
        manifest_uuid = legacy_manifest.get("experiment_uuid")
        progress_uuid = progress_document.get("experiment_uuid")
        database_uuid = (
            existing_experiment.get("experiment_uuid")
            if existing_experiment else None
        )
        known_uuids = {
            str(value) for value in (
                details_uuid, manifest_uuid, progress_uuid, database_uuid
            )
            if value
        }
        if len(known_uuids) > 1:
            raise ValueError(
                f"Conflicting experiment UUIDs in {experiment_directory}"
            )
        experiment_uuid = (
            next(iter(known_uuids))
            if known_uuids
            else str(uuid.uuid5(_NAMESPACE, str(experiment_directory).casefold()))
        )

        nomad = legacy_manifest.get("nomad", {})
        if not isinstance(nomad, dict):
            nomad = {}

        return {
            "experiment_id": experiment_id,
            "experiment_uuid": experiment_uuid,
            "progress_path": progress_path,
            "progress_document": progress_document,
            "campaign_id": progress_document.get("campaign_id"),
            # Used only to recover an existing remote upload after a local
            # SQLite database is lost. Never write a replacement manifest.
            "legacy_nomad_upload_id": nomad.get("upload_id"),
        }
