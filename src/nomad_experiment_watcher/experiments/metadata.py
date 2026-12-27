"""Experiment identity and NOMAD manifest management.

AUTOMATE-SDL owns experiment_progress.yaml. This watcher reads and uploads
that file unchanged, while maintaining experiment_manifest.json as a separate
operational status document consumed by the orchestration Control Center.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

import yaml


_PROGRESS_FILENAME = "experiment_progress.yaml"
_MANIFEST_FILENAME = "experiment_manifest.json"
_NAMESPACE = uuid.UUID("6e5f6e0c-6b4a-4f4b-9a8e-3e4d0f47b9b1")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def atomic_write_json(path: Path, data: dict) -> None:
    """Atomically replace a JSON status file without exposing partial writes."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_path = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=4, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, path)
    except Exception:
        if os.path.exists(temporary_path):
            os.unlink(temporary_path)
        raise


def _read_json(path: Path) -> dict:
    if not path.is_file():
        return {}
    with path.open("r", encoding="utf-8") as stream:
        value = json.load(stream)
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return value


def is_demo_experiment(*identifiers: str | None) -> bool:
    """Return True when an experiment or campaign identifier is a demo ID."""
    return any(re.search(r"(^|[-_])DEMO([-_]|$)", str(value), re.IGNORECASE)
               for value in identifiers if value)


def upload_eligibility(progress_document: dict, experiment_id: str | None = None) -> tuple[bool, str]:
    """Require deposition, post-processing and one characterization step."""
    campaign_id = progress_document.get("campaign_id")
    resolved_id = experiment_id or progress_document.get("experiment_id")
    if is_demo_experiment(resolved_id, campaign_id):
        return False, "Demo experiment or campaign IDs are excluded from NOMAD uploads."
    progress = progress_document.get("progress", {})
    steps = progress.get("steps", []) if isinstance(progress, dict) else []
    if not isinstance(steps, list):
        return False, "Workflow progress steps are missing or invalid."
    completed = {str(step.get("step_id", "")).strip().upper()
                 for step in steps if isinstance(step, dict) and step.get("done") is True}
    if "DEPOSITION" not in completed:
        return False, "Deposition is not completed."
    if "POST_PROCESSING" not in completed:
        return False, "Post-processing is not completed."
    if not (completed - {"DEPOSITION", "POST_PROCESSING"}):
        return False, "No characterization experiment has been completed."
    return True, "Deposition, post-processing and characterization are completed."


def expected_measurements_from_progress(progress_document: dict, configured: list | None = None) -> list[str]:
    """Derive measurement types from enabled characterization and post-processing."""
    configured_names = [str(value) for value in (configured or [])]
    lookup = {value.casefold(): value for value in configured_names}
    aliases = {"thorcam": "RGB", "thorlabs_camera": "RGB", "rgb": "RGB",
               "hyperspectral": "Hyperspectral", "xrd": "XRD", "rtp": "RTP",
               "sulfurization": "Sulfurization"}
    requested = []
    for item in progress_document.get("characterization", []) or []:
        if not isinstance(item, dict) or item.get("enabled", True) is False:
            continue
        raw = str(item.get("experiment_type") or item.get("technique") or "").strip()
        if raw:
            canonical = aliases.get(raw.casefold(), raw)
            requested.append(lookup.get(canonical.casefold(), canonical))
    synthesis = progress_document.get("synthesis") or {}
    post = (synthesis.get("post_processing") or {}) if isinstance(synthesis, dict) else {}
    if isinstance(post, dict) and post.get("enabled"):
        raw = str(post.get("method") or "").strip()
        if raw:
            canonical = aliases.get(raw.casefold(), raw)
            requested.append(lookup.get(canonical.casefold(), canonical))
    return list(dict.fromkeys(requested))


class ExperimentMetadataManager:
    """Read orchestration metadata and maintain NOMAD operational manifest."""

    def __init__(self, experiment_settings: dict | None = None):
        self.settings = experiment_settings or {}

    def initialize(
        self,
        experiment_directory: Path,
        existing_experiment: dict | None = None,
    ) -> dict:
        experiment_directory = Path(experiment_directory).resolve()
        progress_path = experiment_directory / _PROGRESS_FILENAME
        manifest_path = experiment_directory / _MANIFEST_FILENAME

        if not progress_path.is_file():
            raise FileNotFoundError(
                f"Missing required experiment progress file: {progress_path}"
            )
        try:
            with progress_path.open("r", encoding="utf-8") as stream:
                progress_document = yaml.safe_load(stream) or {}
        except yaml.YAMLError as error:
            raise ValueError(
                f"Invalid orchestration progress YAML: {progress_path}"
            ) from error
        if not isinstance(progress_document, dict):
            raise ValueError(f"Expected a YAML mapping in {progress_path}")

        # The old manifest is read before being extended so that upload IDs,
        # processing state, entry IDs and any Control Center metadata survive.
        manifest = _read_json(manifest_path)
        folder_name = experiment_directory.name
        experiment_id = str(
            progress_document.get("experiment_id")
            or manifest.get("experiment_id")
            or folder_name
        ).strip()
        if not experiment_id:
            raise ValueError(f"Missing experiment_id in {experiment_directory}")

        known_uuids = {
            str(value)
            for value in (
                manifest.get("experiment_uuid"),
                progress_document.get("experiment_uuid"),
                existing_experiment.get("experiment_uuid")
                if existing_experiment else None,
            )
            if value
        }
        if len(known_uuids) > 1:
            raise ValueError(f"Conflicting experiment UUIDs in {experiment_directory}")

        experiment_uuid = (
            next(iter(known_uuids))
            if known_uuids
            else str(uuid.uuid5(_NAMESPACE, str(experiment_directory).casefold()))
        )

        expected_measurements = expected_measurements_from_progress(
            progress_document, self.settings.get("expected_measurements", [])
        )

        manifest.setdefault("schema_version", "1.0")
        manifest.setdefault("created_at", utc_now())
        manifest["local_path"] = str(experiment_directory)
        manifest["experiment_id"] = experiment_id
        manifest["experiment_uuid"] = experiment_uuid
        progress = progress_document.get("progress", {})
        if not isinstance(progress, dict):
            raise ValueError(f"Expected a progress mapping in {progress_path}")
        if progress.get("done") is True:
            manifest["experiment_status"] = "COMPLETED"
        elif progress.get("stopped") is True:
            manifest["experiment_status"] = "STOPPED"
        elif progress.get("started") is True:
            manifest["experiment_status"] = "RUNNING"
        else:
            manifest["experiment_status"] = "NOT_STARTED"
        manifest["expected_measurements"] = list(expected_measurements)

        nomad = manifest.setdefault("nomad", {})
        if not isinstance(nomad, dict):
            nomad = {}
            manifest["nomad"] = nomad
        nomad.setdefault("upload_id", None)
        nomad.setdefault("upload_status", "NOT_CREATED")
        nomad.setdefault("processing_status", "NOT_STARTED")
        nomad.setdefault("upload_error", None)
        nomad.setdefault("last_upload_attempt", None)
        eligible, eligibility_reason = upload_eligibility(progress_document, experiment_id)
        nomad["upload_eligible"] = eligible
        nomad["upload_eligibility_reason"] = eligibility_reason

        measurements = manifest.setdefault("measurements", {})
        if not isinstance(measurements, dict):
            measurements = {}
            manifest["measurements"] = measurements
        measurements = {str(name): item for name, item in measurements.items()
                        if str(name) in {str(value) for value in expected_measurements}}
        manifest["measurements"] = measurements
        for measurement in expected_measurements:
            item = measurements.setdefault(str(measurement), {})
            if not isinstance(item, dict):
                item = {}
                measurements[str(measurement)] = item
            item.setdefault("detected", False)
            item.setdefault("uploaded", False)
            item.setdefault("processed", False)
            item.setdefault("entry_id", None)

        # Link the two orchestration-facing files without copying progress
        # flags into the manifest or modifying the progress YAML.
        orchestration = manifest.setdefault("orchestration", {})
        if not isinstance(orchestration, dict):
            orchestration = {}
            manifest["orchestration"] = orchestration
        orchestration["progress_file"] = _PROGRESS_FILENAME
        orchestration["progress_file_exists"] = progress_path.is_file()
        orchestration["steps"] = progress.get("steps", [])

        manifest.setdefault("updated_at", utc_now())
        atomic_write_json(manifest_path, manifest)

        return {
            "experiment_id": experiment_id,
            "experiment_uuid": experiment_uuid,
            "progress_path": progress_path,
            "progress_document": progress_document,
            "campaign_id": progress_document.get("campaign_id"),
            "manifest_path": manifest_path,
            "legacy_nomad_upload_id": nomad.get("upload_id"),
            "upload_eligible": eligible,
            "upload_eligibility_reason": eligibility_reason,
        }

    def synchronize_manifest(
        self,
        experiment_directory: Path,
        experiment: dict,
        archive_states: list[dict],
        progress_upload_state: dict | None = None,
    ) -> dict:
        """Refresh NOMAD status in the manifest; preserve orchestration fields."""
        experiment_directory = Path(experiment_directory).resolve()
        manifest_path = experiment_directory / _MANIFEST_FILENAME
        manifest = _read_json(manifest_path)

        manifest["schema_version"] = manifest.get("schema_version", "1.0")
        manifest["experiment_id"] = experiment.get(
            "experiment_id", experiment_directory.name
        )
        manifest["experiment_uuid"] = experiment["experiment_uuid"]
        manifest["local_path"] = str(experiment_directory)
        manifest.setdefault("created_at", utc_now())
        # The orchestration progress YAML is authoritative for lifecycle state.
        progress_path = experiment_directory / _PROGRESS_FILENAME
        if not progress_path.is_file():
            raise FileNotFoundError(
                f"Missing required experiment progress file: {progress_path}"
            )
        with progress_path.open("r", encoding="utf-8") as stream:
            progress_document = yaml.safe_load(stream) or {}
        expected_measurements = expected_measurements_from_progress(
            progress_document, self.settings.get("expected_measurements", [])
        )
        manifest["expected_measurements"] = list(expected_measurements)
        progress = progress_document.get("progress", {})
        if not isinstance(progress, dict):
            raise ValueError(f"Expected a progress mapping in {progress_path}")
        if progress.get("done") is True:
            manifest["experiment_status"] = "COMPLETED"
        elif progress.get("stopped") is True:
            manifest["experiment_status"] = "STOPPED"
        elif progress.get("started") is True:
            manifest["experiment_status"] = "RUNNING"
        else:
            manifest["experiment_status"] = "NOT_STARTED"

        states_by_type = {
            state["measurement_type"]: state for state in archive_states
        }
        measurement_manifest = manifest.setdefault("measurements", {})
        if not isinstance(measurement_manifest, dict):
            measurement_manifest = {}
        measurement_manifest = {str(name): item for name, item in measurement_manifest.items()
                                if str(name) in {str(value) for value in expected_measurements}}
        manifest["measurements"] = measurement_manifest

        for measurement_type in expected_measurements:
            name = str(measurement_type)
            item = measurement_manifest.setdefault(name, {})
            if not isinstance(item, dict):
                item = {}
                measurement_manifest[name] = item

            state = states_by_type.get(name)
            detected = bool(
                state and (state.get("source_file_count") or 0) > 0
            )
            uploaded = bool(
                state
                and state.get("upload_status") == "UPLOADED"
                and state.get("uploaded_checksum")
                and state.get("uploaded_checksum") == state.get("archive_checksum")
            )
            item.setdefault("processed", False)
            item.setdefault("entry_id", None)
            item["detected"] = detected
            item["uploaded"] = uploaded
            item["upload_status"] = (
                state.get("upload_status", "NOT_UPLOADED")
                if state else "NOT_DETECTED"
            )
            item["source_file_count"] = (
                state.get("source_file_count", 0) if state else 0
            )
            item["archive_status"] = (
                state.get("archive_status", "NOT_CREATED")
                if state else "NOT_CREATED"
            )
            item["archive_path"] = state.get("archive_path") if state else None
            item["last_uploaded"] = state.get("last_uploaded") if state else None
            item["upload_error"] = state.get("upload_error") if state else None

        nomad = manifest.setdefault("nomad", {})
        if not isinstance(nomad, dict):
            nomad = {}
            manifest["nomad"] = nomad

        eligible, eligibility_reason = upload_eligibility(
            progress_document, experiment.get("experiment_id")
        )
        nomad["upload_eligible"] = eligible
        nomad["upload_eligibility_reason"] = eligibility_reason
        upload_id = experiment.get("nomad_upload_id")
        db_upload_status = experiment.get("nomad_upload_status", "NOT_CREATED")
        detected_states = [
            measurement_manifest[str(name)]
            for name in expected_measurements
            if measurement_manifest.get(str(name), {}).get("detected")
        ]

        if upload_id:
            if detected_states and all(item.get("uploaded") for item in detected_states):
                aggregate_upload_status = "UPLOADED"
            elif any(item.get("uploaded") for item in detected_states):
                aggregate_upload_status = "PARTIALLY_UPLOADED"
            elif any(item.get("upload_status") == "FAILED" for item in detected_states):
                aggregate_upload_status = "FAILED"
            elif any(item.get("upload_status") == "UPLOADING" for item in detected_states):
                aggregate_upload_status = "UPLOADING"
            else:
                aggregate_upload_status = "CREATED"
        else:
            aggregate_upload_status = db_upload_status or "NOT_CREATED"

        nomad["upload_id"] = upload_id
        nomad["upload_status"] = aggregate_upload_status
        nomad["processing_status"] = experiment.get(
            "processing_status",
            nomad.get("processing_status", "NOT_STARTED"),
        )
        nomad["upload_error"] = experiment.get("nomad_upload_error")
        nomad["last_upload_attempt"] = experiment.get("nomad_upload_attempted_at")

        orchestration = manifest.setdefault("orchestration", {})
        if not isinstance(orchestration, dict):
            orchestration = {}
            manifest["orchestration"] = orchestration
        orchestration["progress_file"] = _PROGRESS_FILENAME
        orchestration["progress_file_exists"] = (
            experiment_directory / _PROGRESS_FILENAME
        ).is_file()
        orchestration["steps"] = progress.get("steps", [])
        if progress_upload_state:
            orchestration["progress_file_upload_status"] = progress_upload_state.get(
                "upload_status", "NOT_UPLOADED"
            )
            orchestration["progress_file_upload_error"] = progress_upload_state.get(
                "upload_error"
            )
            orchestration["progress_file_last_uploaded"] = progress_upload_state.get(
                "last_uploaded"
            )
        else:
            orchestration.setdefault(
                "progress_file_upload_status", "NOT_UPLOADED"
            )

        manifest["updated_at"] = utc_now()
        atomic_write_json(manifest_path, manifest)
        return manifest
