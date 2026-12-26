from pathlib import Path

import yaml

from nomad_experiment_watcher.experiments.metadata import (
    ExperimentMetadataManager,
)
from nomad_experiment_watcher.monitoring.folder_monitor import (
    discover_experiment_directories,
)
from nomad_experiment_watcher.database import WatcherDatabase


def _write_progress(path: Path, experiment_id: str) -> None:
    path.mkdir(parents=True)
    (path / "experiment_progress.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "2.0",
                "experiment_id": experiment_id,
                "campaign_id": "CMP_TEST",
                "progress": {
                    "started": False,
                    "stopped": False,
                    "done": False,
                    "steps": [],
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )


def test_discovers_campaign_experiments_and_standalone(tmp_path):
    data = tmp_path / "data"
    campaign_exp = data / "CuS_campaign" / "CuS_sample_001"
    standalone_exp = data / "standalone" / "CuS_standalone_001"
    _write_progress(campaign_exp, "CuS_sample_001")
    _write_progress(standalone_exp, "CuS_standalone_001")

    discovered = set(discover_experiment_directories(data))

    assert discovered == {campaign_exp.resolve(), standalone_exp.resolve()}
    assert data / "CuS_campaign" not in discovered


def test_metadata_manager_reads_progress_without_creating_manifest(tmp_path):
    experiment_dir = tmp_path / "Campaign_A" / "Experiment_001"
    _write_progress(experiment_dir, "Experiment_001")

    metadata = ExperimentMetadataManager({}).initialize(experiment_dir)

    assert metadata["experiment_id"] == "Experiment_001"
    assert metadata["campaign_id"] == "CMP_TEST"
    assert metadata["progress_path"] == experiment_dir / "experiment_progress.yaml"
    assert len(metadata["experiment_uuid"]) == 36
    assert (experiment_dir / "experiment_progress.yaml").is_file()
    assert not (experiment_dir / "experiment_manifest.json").exists()
    assert not (experiment_dir / "experiment_details.json").exists()


def test_progress_identity_is_stable_without_watcher_metadata(tmp_path):
    experiment_dir = tmp_path / "Campaign_A" / "Experiment_002"
    _write_progress(experiment_dir, "Experiment_002")

    manager = ExperimentMetadataManager({})
    first = manager.initialize(experiment_dir)
    second = manager.initialize(experiment_dir)

    assert first["experiment_uuid"] == second["experiment_uuid"]


def test_progress_upload_state_is_persistent_and_resets_on_file_change(tmp_path):
    database = WatcherDatabase(tmp_path / "watcher.db")
    experiment_uuid = "9f5e5a9c-7a32-4b6a-a4a0-b9c5c13b0c55"
    experiment_path = tmp_path / "data" / "Campaign" / "Experiment"
    experiment_path.mkdir(parents=True)

    database.register_experiment(
        experiment_uuid=experiment_uuid,
        experiment_id="Experiment",
        local_path=experiment_path,
    )
    progress_path = experiment_path / "experiment_progress.yaml"

    database.prepare_progress_upload(
        experiment_uuid, progress_path, "checksum-one"
    )
    database.mark_progress_uploaded(experiment_uuid, "checksum-one")
    state = database.get_progress_upload_state(experiment_uuid)
    assert state["upload_status"] == "UPLOADED"
    assert state["uploaded_checksum"] == "checksum-one"

    database.prepare_progress_upload(
        experiment_uuid, progress_path, "checksum-two"
    )
    state = database.get_progress_upload_state(experiment_uuid)
    assert state["upload_status"] == "NOT_UPLOADED"
    assert state["uploaded_checksum"] is None


def test_failed_progress_upload_gets_retry_backoff(tmp_path):
    database = WatcherDatabase(tmp_path / "watcher.db")
    experiment_uuid = "9f5e5a9c-7a32-4b6a-a4a0-b9c5c13b0c56"
    experiment_path = tmp_path / "data" / "standalone" / "Experiment"
    experiment_path.mkdir(parents=True)
    database.register_experiment(
        experiment_uuid=experiment_uuid,
        experiment_id="Experiment",
        local_path=experiment_path,
    )
    database.prepare_progress_upload(
        experiment_uuid,
        experiment_path / "experiment_progress.yaml",
        "checksum",
    )

    database.mark_progress_upload_failed(
        experiment_uuid,
        "simulated failure",
        retry_base_seconds=30,
        retry_max_seconds=300,
    )
    state = database.get_progress_upload_state(experiment_uuid)
    assert state["upload_status"] == "FAILED"
    assert state["upload_attempts"] == 1
    assert state["next_upload_attempt"]
