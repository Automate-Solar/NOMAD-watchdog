from nomad_experiment_watcher.monitoring.folder_monitor import (
    discover_experiment_directories,
)


def test_campaign_level_legacy_manifest_does_not_create_campaign_experiment(tmp_path):
    campaign = tmp_path / "Cu-S_SULF_campaign"
    experiment_a = campaign / "Cu-S_SULF_sample_001"
    experiment_b = campaign / "Cu-S_SULF_sample_002"
    experiment_a.mkdir(parents=True)
    experiment_b.mkdir(parents=True)

    # Left behind by an older watcher version at the campaign container.
    (campaign / "experiment_manifest.json").write_text("{}", encoding="utf-8")
    (experiment_a / "experiment_progress.yaml").write_text(
        "experiment_id: sample_001\n", encoding="utf-8"
    )
    (experiment_b / "experiment_progress.yaml").write_text(
        "experiment_id: sample_002\n", encoding="utf-8"
    )

    discovered = discover_experiment_directories(tmp_path)

    assert discovered == [experiment_a.resolve(), experiment_b.resolve()]


def test_parent_progress_marker_is_ignored_when_nested_experiments_exist(tmp_path):
    campaign = tmp_path / "campaign"
    experiment = campaign / "experiment_001"
    experiment.mkdir(parents=True)

    (campaign / "experiment_progress.yaml").write_text(
        "experiment_id: campaign_container\n", encoding="utf-8"
    )
    (experiment / "experiment_progress.yaml").write_text(
        "experiment_id: experiment_001\n", encoding="utf-8"
    )

    discovered = discover_experiment_directories(tmp_path)

    assert discovered == [experiment.resolve()]


def test_legacy_flat_experiment_is_still_discovered(tmp_path):
    experiment = tmp_path / "legacy_experiment"
    experiment.mkdir()
    (experiment / "experiment_manifest.json").write_text("{}", encoding="utf-8")

    discovered = discover_experiment_directories(tmp_path)

    assert discovered == [experiment.resolve()]
