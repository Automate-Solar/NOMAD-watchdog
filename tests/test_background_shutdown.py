from nomad_experiment_watcher.monitoring.folder_monitor import FolderMonitor


def test_background_stop_file_requests_clean_monitor_shutdown(tmp_path, monkeypatch):
    run_directory = tmp_path / "run"
    run_directory.mkdir()
    (run_directory / "watcher.stop").write_text("stop", encoding="ascii")
    monkeypatch.setenv("NOMAD_WATCHER_HOME", str(tmp_path))

    monitor = FolderMonitor(
        root_directory=tmp_path,
        experiment_manager=object(),
        scan_interval_seconds=60,
        use_filesystem_events=False,
    )
    monitor.scan_directory = lambda: None

    monitor.start()

    assert monitor.stop_event.is_set()
