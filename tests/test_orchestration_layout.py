from pathlib import Path

import yaml

from nomad_experiment_watcher.experiments.metadata import (
    ExperimentMetadataManager,
)
from nomad_experiment_watcher.monitoring.folder_monitor import (
    discover_experiment_directories,
)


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
