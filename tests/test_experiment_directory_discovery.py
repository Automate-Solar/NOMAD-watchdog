from nomad_experiment_watcher.monitoring.folder_monitor import (
    ExperimentFolderHandler,
    discover_experiment_directories,
)


def test_only_progress_marked_experiment_folders_are_discovered(tmp_path):
    campaign = tmp_path / "Campaign_A"
    experiment_a = campaign / "Experiment_001"
    experiment_b = campaign / "Experiment_002"
    experiment_a.mkdir(parents=True)
    experiment_b.mkdir(parents=True)

    # Legacy files at campaign level must not make the campaign an experiment.
    (campaign / "experiment_details.json").write_text("{}", encoding="utf-8")
    (campaign / "experiment_manifest.json").write_text("{}", encoding="utf-8")
    (experiment_a / "experiment_progress.yaml").write_text(
        "experiment_id: Experiment_001\\nprogress:\\n  started: true\\n",
        encoding="utf-8",
    )
    (experiment_b / "experiment_progress.yaml").write_text(
        "experiment_id: Experiment_002\\nprogress:\\n  started: false\\n",
        encoding="utf-8",
    )

    discovered = discover_experiment_directories(tmp_path)

    assert discovered == [experiment_a.resolve(), experiment_b.resolve()]


def test_parent_progress_marker_is_ignored_when_nested_experiments_exist(tmp_path):
    campaign = tmp_path / "Campaign_A"
    experiment = campaign / "Experiment_001"
    experiment.mkdir(parents=True)

    (campaign / "experiment_progress.yaml").write_text(
        "experiment_id: campaign_container\\nprogress: {}\\n", encoding="utf-8"
    )
    (experiment / "experiment_progress.yaml").write_text(
        "experiment_id: Experiment_001\\nprogress: {}\\n", encoding="utf-8"
    )

    discovered = discover_experiment_directories(tmp_path)

    assert discovered == [experiment.resolve()]


def test_legacy_metadata_without_progress_file_is_not_discovered(tmp_path):
    campaign = tmp_path / "Campaign_A"
    campaign.mkdir()
    (campaign / "experiment_manifest.json").write_text("{}", encoding="utf-8")
    (campaign / "experiment_details.json").write_text("{}", encoding="utf-8")

    assert discover_experiment_directories(tmp_path) == []


def test_filesystem_event_does_not_discover_campaign_container(tmp_path):
    campaign = tmp_path / "Campaign_A"
    experiment = campaign / "Experiment_001"
    experiment.mkdir(parents=True)
    campaign_progress = campaign / "experiment_progress.yaml"
    campaign_progress.write_text(
        "experiment_id: campaign_container\\nprogress: {}\\n",
        encoding="utf-8",
    )
    (experiment / "experiment_progress.yaml").write_text(
        "experiment_id: Experiment_001\\nprogress: {}\\n",
        encoding="utf-8",
    )

    class FakeManager:
        def __init__(self):
            self.discovered = []

        def discover_experiment(self, path):
            self.discovered.append(path)

    manager = FakeManager()
    handler = ExperimentFolderHandler(manager, tmp_path)
    handler._discover_from_path(str(campaign_progress))

    assert manager.discovered == []
