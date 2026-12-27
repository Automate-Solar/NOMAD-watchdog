from pathlib import Path
import json
import zipfile

import yaml

from nomad_experiment_watcher.database import WatcherDatabase
from nomad_experiment_watcher.experiments.archive_manager import (
    ArchiveManager,
    _matches_measurement_folder,
)
from nomad_experiment_watcher.experiments.metadata import ExperimentMetadataManager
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
    assert (data / "CuS_campaign") not in discovered


def test_metadata_manager_creates_manifest_inside_experiment_folder(tmp_path):
    experiment_dir = tmp_path / "Campaign_A" / "Experiment_001"
    _write_progress(experiment_dir, "Experiment_001")

    metadata = ExperimentMetadataManager({}).initialize(experiment_dir)

    assert metadata["experiment_id"] == "Experiment_001"
    assert metadata["campaign_id"] == "CMP_TEST"
    assert metadata["progress_path"] == experiment_dir / "experiment_progress.yaml"
    assert len(metadata["experiment_uuid"]) == 36
    assert (experiment_dir / "experiment_progress.yaml").is_file()
    manifest_path = experiment_dir / "experiment_manifest.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["experiment_id"] == "Experiment_001"
    assert manifest["experiment_status"] == "NOT_STARTED"
    assert manifest["nomad"]["upload_status"] == "NOT_CREATED"
    assert manifest["orchestration"]["progress_file"] == "experiment_progress.yaml"
    assert manifest["orchestration"]["steps"] == []
    assert not (experiment_dir / "experiment_details.json").exists()
    assert not (experiment_dir.parent / "experiment_manifest.json").exists()


def test_manifest_creation_copies_all_progress_steps(tmp_path):
    experiment_dir = tmp_path / "Campaign_A" / "Experiment_With_Steps"
    _write_progress(experiment_dir, "Experiment_With_Steps")
    progress_path = experiment_dir / "experiment_progress.yaml"
    progress = yaml.safe_load(progress_path.read_text(encoding="utf-8"))
    progress["progress"]["steps"] = [
        {"step_id": "DEPOSITION", "name": "Deposition", "started": False, "stopped": False, "done": False},
        {"step_id": "POST_PROCESSING", "name": "Sulfurization", "started": False, "stopped": False, "done": False},
        {"step_id": "THORLABS_CAMERA", "name": "Thorlabs Camera characterization", "started": False, "stopped": False, "done": False},
    ]
    progress_path.write_text(yaml.safe_dump(progress, sort_keys=False), encoding="utf-8")

    ExperimentMetadataManager({}).initialize(experiment_dir)

    manifest = json.loads(
        (experiment_dir / "experiment_manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["orchestration"]["steps"] == progress["progress"]["steps"]


def test_manifest_status_tracks_progress_flags_on_each_sync(tmp_path):
    experiment_dir = tmp_path / "Campaign_A" / "Experiment_Active"
    _write_progress(experiment_dir, "Experiment_Active")
    progress_path = experiment_dir / "experiment_progress.yaml"
    metadata_manager = ExperimentMetadataManager({})
    metadata = metadata_manager.initialize(experiment_dir)

    progress_path.write_text(
        "experiment_id: Experiment_Active\nprogress:\n  started: true\n  stopped: false\n  done: false\n",
        encoding="utf-8",
    )
    experiment = {
        "experiment_id": "Experiment_Active",
        "experiment_uuid": metadata["experiment_uuid"],
        "nomad_upload_id": None,
        "nomad_upload_status": "NOT_CREATED",
    }
    manifest = metadata_manager.synchronize_manifest(
        experiment_directory=experiment_dir,
        experiment=experiment,
        archive_states=[],
    )
    assert manifest["experiment_status"] == "RUNNING"

    progress_path.write_text(
        "experiment_id: Experiment_Active\nprogress:\n  started: true\n  stopped: false\n  done: true\n",
        encoding="utf-8",
    )
    manifest = metadata_manager.synchronize_manifest(
        experiment_directory=experiment_dir,
        experiment=experiment,
        archive_states=[],
    )
    assert manifest["experiment_status"] == "COMPLETED"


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


def test_progress_yaml_is_uploaded_raw_and_only_when_changed(tmp_path):
    database = WatcherDatabase(tmp_path / "watcher.db")
    experiment_uuid = "9f5e5a9c-7a32-4b6a-a4a0-b9c5c13b0c57"
    experiment_path = tmp_path / "data" / "Campaign" / "Experiment"
    experiment_path.mkdir(parents=True)
    database.register_experiment(
        experiment_uuid=experiment_uuid,
        experiment_id="Experiment",
        local_path=experiment_path,
    )
    database.set_nomad_upload_id(experiment_uuid, "upload-test")
    progress_path = experiment_path / "experiment_progress.yaml"
    progress_path.write_text(
        """schema_version: '2.0'
experiment_id: Experiment
progress:
  steps:
    - {step_id: DEPOSITION, done: true}
    - {step_id: POST_PROCESSING, done: true}
    - {step_id: HYPERSPECTRAL, done: true}
""",
        encoding="utf-8",
    )

    class FakeUploader:
        def __init__(self):
            self.calls = []

        def upload_file(self, **kwargs):
            self.calls.append(kwargs)
            return {"verified": True}

    uploader = FakeUploader()
    archive_manager = ArchiveManager(
        database=database,
        measurement_types={},
        uploader=uploader,
    )

    archive_manager.upload_progress_file_if_needed(
        experiment_uuid, experiment_path
    )
    archive_manager.upload_progress_file_if_needed(
        experiment_uuid, experiment_path
    )

    assert len(uploader.calls) == 1
    assert uploader.calls[0]["remote_directory"] == ""
    assert uploader.calls[0]["auto_decompress"] is False
    assert Path(uploader.calls[0]["local_path"]).name == "experiment_progress.yaml"
    assert database.get_progress_upload_state(experiment_uuid)["upload_status"] == "UPLOADED"

    progress_path.write_text(
        """schema_version: '2.0'
experiment_id: Experiment
progress:
  started: true
  steps:
    - {step_id: DEPOSITION, done: true}
    - {step_id: POST_PROCESSING, done: true}
    - {step_id: HYPERSPECTRAL, done: true}
""",
        encoding="utf-8",
    )
    archive_manager.upload_progress_file_if_needed(
        experiment_uuid, experiment_path
    )
    assert len(uploader.calls) == 2


def test_multiple_rgb_source_folders_are_archived_together(tmp_path):
    database = WatcherDatabase(tmp_path / "watcher.db")
    experiment_uuid = "9f5e5a9c-7a32-4b6a-a4a0-b9c5c13b0c58"
    experiment_path = tmp_path / "data" / "Campaign" / "Experiment"
    (experiment_path / "CuS_sample_001_rgb").mkdir(parents=True)
    (experiment_path / "ThorCam_Capture_01_thorcam").mkdir()
    (experiment_path / "CuS_sample_001_rgb" / "frame_a.tif").write_bytes(b"rgb-a")
    (experiment_path / "ThorCam_Capture_01_thorcam" / "frame_b.tif").write_bytes(b"rgb-b")
    (experiment_path / "XRD").mkdir()
    (experiment_path / "XRD" / "pattern.xy").write_bytes(b"xrd")
    (experiment_path / "experiment_progress.yaml").write_text(
        """schema_version: '2.0'
progress: {}
""",
        encoding="utf-8",
    )
    database.register_experiment(
        experiment_uuid=experiment_uuid,
        experiment_id="Experiment",
        local_path=experiment_path,
    )

    manager = ArchiveManager(
        database=database,
        measurement_types={"RGB": ".rgbzip"},
        measurement_folder_suffixes={"RGB": ["rgb", "thorcam"]},
        quiet_period_seconds=0,
        stability_period_seconds=0,
    )
    for _ in range(3):
        manager.process_measurement(
            experiment_uuid=experiment_uuid,
            experiment_directory=experiment_path,
            measurement_type="RGB",
            extension=".rgbzip",
        )

    archive_path = (
        experiment_path
        / ".nomad_upload_staging"
        / "Experiment.rgbzip"
    )
    assert archive_path.is_file()
    with zipfile.ZipFile(archive_path) as archive:
        names = set(archive.namelist())
    assert "CuS_sample_001_rgb/frame_a.tif" in names
    assert "ThorCam_Capture_01_thorcam/frame_b.tif" in names
    assert "experiment_progress.yaml" not in names
    assert "XRD/pattern.xy" not in names


def test_manifest_synchronization_exposes_nomad_upload_state(tmp_path):
    experiment_dir = tmp_path / "Campaign_A" / "Experiment_003"
    _write_progress(experiment_dir, "Experiment_003")
    progress = yaml.safe_load((experiment_dir / "experiment_progress.yaml").read_text(encoding="utf-8"))
    progress["characterization"] = [{"technique": "RGB", "enabled": True}]
    progress["progress"]["steps"] = [
        {"step_id": "DEPOSITION", "done": True},
        {"step_id": "POST_PROCESSING", "done": True},
        {"step_id": "RGB", "done": False},
    ]
    (experiment_dir / "experiment_progress.yaml").write_text(yaml.safe_dump(progress), encoding="utf-8")
    manager = ExperimentMetadataManager({"expected_measurements": ["RGB", "XRD"]})
    (experiment_dir / "experiment_manifest.json").write_text(
        json.dumps({"expected_measurements": ["RGB", "XRD"], "measurements": {"XRD": {"detected": True}}}),
        encoding="utf-8",
    )
    metadata = manager.initialize(experiment_dir)

    manifest = manager.synchronize_manifest(
        experiment_directory=experiment_dir,
        experiment={
            "experiment_id": "Experiment_003",
            "experiment_uuid": metadata["experiment_uuid"],
            "nomad_upload_id": "nomad-upload-123",
            "nomad_upload_status": "CREATED",
            "nomad_upload_error": None,
            "nomad_upload_attempted_at": "2026-12-26T10:00:00+00:00",
            "processing_status": "PROCESSING",
        },
        archive_states=[
            {
                "measurement_type": "RGB",
                "source_file_count": 2,
                "upload_status": "UPLOADED",
                "uploaded_checksum": "abc",
                "archive_checksum": "abc",
                "archive_status": "GENERATED",
                "archive_path": "/cache/Experiment_003.rgbzip",
                "last_uploaded": "2026-12-26T10:01:00+00:00",
                "upload_error": None,
            }
        ],
        progress_upload_state={
            "upload_status": "UPLOADED",
            "upload_error": None,
            "last_uploaded": "2026-12-26T10:02:00+00:00",
        },
    )

    assert manifest["nomad"]["upload_id"] == "nomad-upload-123"
    assert manifest["nomad"]["upload_status"] == "PARTIALLY_UPLOADED"
    assert manifest["nomad"]["processing_status"] == "PROCESSING"
    assert manifest["measurements"]["RGB"]["uploaded"] is True
    assert manifest["expected_measurements"] == ["Deposition", "RGB"]
    assert manifest["orchestration"]["steps"] == progress["progress"]["steps"]
    assert "XRD" not in manifest["measurements"]
    assert manifest["orchestration"]["progress_file_upload_status"] == "UPLOADED"
    assert manifest["orchestration"]["progress_file_last_uploaded"]



def test_measurement_folder_matching_follows_orchestration_suffix_convention():
    assert _matches_measurement_folder("CuS_sample_001_rgb", "RGB")
    assert _matches_measurement_folder("Formal Name - RGB", "RGB")
    assert _matches_measurement_folder("Formal_RGB_02", "RGB")
    assert _matches_measurement_folder(
        "ThorCam_Capture_01_thorcam", "RGB", ("thorcam",)
    )
    assert _matches_measurement_folder(
        "CuS_sample_01_hyperspectral", "Hyperspectral"
    )
    # Deposition is its own NOMAD measurement.
    assert _matches_measurement_folder(
        "Sn-Bi-S_SULF_D295nm_deposition", "Deposition", ("deposition", "sputtering")
    )
    assert _matches_measurement_folder(
        "Sn-Bi-S_SULF_D295nm_sputtering", "Deposition", ("deposition", "sputtering")
    )
    # Both post-processing folder names map to the Sulfurization measurement.
    assert _matches_measurement_folder(
        "Sn-Bi-S_SULF_D295nm_Post-processing", "Sulfurization",
        ("sulfurization", "post-processing")
    )
    assert _matches_measurement_folder(
        "Sn-Bi-S_SULF_D295nm_Sulfurization", "Sulfurization",
        ("sulfurization", "post-processing")
    )
    assert not _matches_measurement_folder("rgb_calibration_backup", "RGB")
    assert not _matches_measurement_folder("notrgb", "RGB")


def test_upload_eligibility_starts_when_deposition_is_complete():
    from nomad_experiment_watcher.experiments.metadata import upload_eligibility

    document = {"experiment_id": "EXP_001", "progress": {"steps": [
        {"step_id": "DEPOSITION", "done": False},
        {"step_id": "POST_PROCESSING", "done": False},
        {"step_id": "HYPERSPECTRAL", "done": False},
    ]}}
    assert upload_eligibility(document)[0] is False
    document["progress"]["steps"][0]["done"] = True
    assert upload_eligibility(document)[0] is True


def test_measurement_uploads_are_gated_by_their_own_workflow_steps():
    from nomad_experiment_watcher.experiments.metadata import (
        measurement_upload_eligibility,
    )

    document = {"experiment_id": "EXP_001", "progress": {"steps": [
        {"step_id": "DEPOSITION", "done": True},
        {"step_id": "POST_PROCESSING", "done": False},
        {"step_id": "HYPERSPECTRAL", "done": False},
    ]}}
    assert measurement_upload_eligibility(document, "Deposition")[0] is True
    assert measurement_upload_eligibility(document, "Sulfurization")[0] is False
    assert measurement_upload_eligibility(document, "Hyperspectral")[0] is False

    document["progress"]["steps"][1]["done"] = True
    assert measurement_upload_eligibility(document, "Sulfurization")[0] is True
    assert measurement_upload_eligibility(document, "Hyperspectral")[0] is False


def test_expected_measurements_include_deposition_workflow_step():
    from nomad_experiment_watcher.experiments.metadata import (
        expected_measurements_from_progress,
    )

    document = {
        "progress": {"steps": [
            {"step_id": "DEPOSITION", "done": False},
            {"step_id": "POST_PROCESSING", "done": False},
        ]},
        "characterization": [{"technique": "Hyperspectral", "enabled": True}],
    }
    assert expected_measurements_from_progress(document) == [
        "Deposition", "Hyperspectral"
    ]


def test_demo_ids_are_never_nomad_eligible():
    from nomad_experiment_watcher.experiments.metadata import upload_eligibility
    document = {"experiment_id": "DEMO-ORCH-001", "campaign_id": "CMP_REAL",
        "progress": {"steps": [
            {"step_id": "DEPOSITION", "done": True},
            {"step_id": "POST_PROCESSING", "done": True},
            {"step_id": "HYPERSPECTRAL", "done": True},
        ]}}
    eligible, reason = upload_eligibility(document)
    assert eligible is False
    assert "demo" in reason.lower()
    document["experiment_id"] = "EXP_001"
    document["campaign_id"] = "DEMO-PARALLEL-001"
    assert upload_eligibility(document)[0] is False
