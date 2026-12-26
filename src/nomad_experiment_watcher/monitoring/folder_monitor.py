from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path

from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

logger = logging.getLogger(__name__)
PROGRESS_FILENAME = "experiment_progress.yaml"


def _is_hidden_path(path: Path, root: Path) -> bool:
    try:
        relative = path.relative_to(root)
    except ValueError:
        return True
    return any(part.startswith(".") for part in relative.parts)


def discover_experiment_directories(root_directory: str | Path) -> list[Path]:
    """Find experiment roots in campaign/experiment and standalone layouts.

    Current layout:
      data/<CAMPAIGN>/<EXPERIMENT>/experiment_progress.yaml
      data/standalone/<EXPERIMENT>/experiment_progress.yaml

    A legacy flat layout is also recognised during migration.
    """
    root = Path(root_directory).resolve()
    if not root.is_dir():
        return []

    # experiment_progress.yaml is the sole discovery marker. Campaign
    # containers and legacy metadata files must never be interpreted as
    # experiments. Each discovered directory owns its own progress file.
    progress_roots = {
        marker_path.parent.resolve()
        for marker_path in root.rglob(PROGRESS_FILENAME)
        if not _is_hidden_path(marker_path.parent.resolve(), root)
    }

    # If a progress marker exists on a parent as well as in nested experiment
    # folders, keep only the deepest marked folders.
    found = {
        candidate
        for candidate in progress_roots
        if not any(
            candidate in other.parents
            for other in progress_roots
            if other != candidate
        )
    }

    return sorted(found, key=lambda item: str(item).casefold())


class ExperimentFolderHandler(FileSystemEventHandler):
    def __init__(self, experiment_manager, root_directory):
        self.experiment_manager = experiment_manager
        self.root_directory = Path(root_directory).resolve()

    def _discover_from_path(self, raw_path: str) -> None:
        path = Path(raw_path).resolve()
        if _is_hidden_path(path, self.root_directory):
            return

        if path.is_file() and path.name == PROGRESS_FILENAME:
            candidates = [path.parent]
        else:
            candidates = []
            current = path if path.is_dir() else path.parent
            while current != self.root_directory and self.root_directory in current.parents:
                if (current / PROGRESS_FILENAME).is_file():
                    candidates.append(current)
                    break
                current = current.parent

        # Filesystem events can arrive for a progress file in a campaign
        # container too. Apply the same deepest-progress-root rule used by
        # periodic scans before allowing metadata creation.
        valid_roots = set(discover_experiment_directories(self.root_directory))
        for experiment_dir in candidates:
            experiment_dir = experiment_dir.resolve()
            if experiment_dir not in valid_roots:
                logger.debug(
                    "Ignoring progress marker in a campaign/container directory: %s",
                    experiment_dir,
                )
                continue
            try:
                self.experiment_manager.discover_experiment(experiment_dir)
            except Exception:
                logger.exception("Failed to initialize experiment: %s", experiment_dir)

    def on_created(self, event):
        self._discover_from_path(event.src_path)

    def on_modified(self, event):
        if not event.is_directory and Path(event.src_path).name == PROGRESS_FILENAME:
            self._discover_from_path(event.src_path)

    def on_moved(self, event):
        self._discover_from_path(event.dest_path)


class FolderMonitor:
    def __init__(
        self,
        root_directory,
        experiment_manager,
        archive_manager=None,
        scan_interval_seconds=30,
        use_filesystem_events=True,
    ):
        self.root_directory = Path(root_directory).resolve()
        self.experiment_manager = experiment_manager
        self.archive_manager = archive_manager
        self.scan_interval_seconds = scan_interval_seconds
        self.use_filesystem_events = use_filesystem_events
        self.stop_event = threading.Event()
        self.observer = None

    def scan_directory(self):
        logger.info("Scanning experimental data root: %s", self.root_directory)

        # NOMAD may start after this watcher. Recover the connection without
        # requiring a Windows service/task restart.
        self.experiment_manager.maintain_nomad_connection()
        if self.archive_manager:
            self.archive_manager.uploader = self.experiment_manager.nomad_uploader
            self.archive_manager.coauthor_group_id = (
                self.experiment_manager.coauthor_group_id
            )

        experiment_directories = discover_experiment_directories(
            self.root_directory
        )

        for experiment_directory in experiment_directories:
            try:
                self.experiment_manager.discover_experiment(experiment_directory)
                if self.archive_manager:
                    self.archive_manager.scan_experiment(experiment_directory)

                # Archive/progress upload state may have changed during this scan.
                # Publish the latest state for the orchestration Control Center.
                self.experiment_manager.synchronize_manifest(experiment_directory)
            except Exception:
                logger.exception(
                    "Error processing experiment folder: %s",
                    experiment_directory,
                )

    def start(self):
        logger.info("Starting experiment folder monitor.")
        if self.use_filesystem_events:
            handler = ExperimentFolderHandler(
                self.experiment_manager,
                self.root_directory,
            )
            self.observer = Observer()
            self.observer.schedule(
                handler,
                str(self.root_directory),
                recursive=True,
            )
            self.observer.start()
            logger.info("Recursive filesystem event monitoring enabled.")

        # The PowerShell stop script creates this file to request a clean
        # shutdown. The launcher sets NOMAD_WATCHER_HOME to the project root.
        project_root = Path(
            os.getenv("NOMAD_WATCHER_HOME", Path.cwd())
        ).expanduser().resolve()
        stop_file = project_root / "run" / "watcher.stop"

        self.scan_directory()
        next_scan = time.monotonic() + self.scan_interval_seconds

        while not self.stop_event.is_set():
            if stop_file.is_file():
                logger.info("Background stop request detected: %s", stop_file)
                self.stop()
                break

            wait_seconds = min(
                1.0,
                max(0.0, next_scan - time.monotonic()),
            )
            self.stop_event.wait(wait_seconds)

            if (
                not self.stop_event.is_set()
                and time.monotonic() >= next_scan
            ):
                self.scan_directory()
                next_scan = time.monotonic() + self.scan_interval_seconds

    def stop(self):
        logger.info("Stopping experiment folder monitor.")
        self.stop_event.set()
        if self.observer:
            self.observer.stop()
            self.observer.join(timeout=10)
