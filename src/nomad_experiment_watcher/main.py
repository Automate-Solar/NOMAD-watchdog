from __future__ import annotations

import logging
import signal
import sys
import os

from pathlib import Path
from dotenv import load_dotenv

from nomad_experiment_watcher.config import load_config
from nomad_experiment_watcher.database import WatcherDatabase
from nomad_experiment_watcher.experiments.manager import ExperimentManager
from nomad_experiment_watcher.experiments.archive_manager import ArchiveManager
from nomad_experiment_watcher.monitoring.folder_monitor import FolderMonitor
from nomad_experiment_watcher.nomad.client import NomadClient
from nomad_experiment_watcher.nomad.uploader import NomadUploader



# ==============================================================
# LOGGING
# ==============================================================

def setup_logging(config):
    """Configure file and console logging."""

    config.log_path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    logging.basicConfig(
        level=getattr(
            logging,
            config.log_level,
            logging.INFO,
        ),
        format=(
            "%(asctime)s | %(levelname)s | "
            "%(name)s | %(message)s"
        ),
        handlers=[
            logging.FileHandler(
                config.log_path,
                encoding="utf-8",
            ),
            logging.StreamHandler(sys.stdout),
        ],
    )


def find_project_root() -> Path:
    """
    Locate the NOMAD Experiment Watcher project root.

    Supports:
    - Running from the repository directory.
    - Running through an installed package in a virtual environment.
    - Running through Windows Task Scheduler or PowerShell scripts.

    An explicit NOMAD_WATCHER_HOME environment variable
    takes priority.
    """

    candidates = []

    # 1. Explicit project-root override
    configured_root = os.getenv("NOMAD_WATCHER_HOME")

    if configured_root:
        candidates.append(Path(configured_root).expanduser())

    # 2. Current working directory
    candidates.append(Path.cwd())

    # 3. Inspect the Python executable's ancestors.
    # For a project-local venv this includes the repository root:
    # Project/.venv/Scripts/python.exe -> Project
    executable = Path(sys.executable).resolve()
    candidates.extend(executable.parents)

    # 4. Inspect the installed package location and its ancestors.
    package_file = Path(__file__).resolve()
    candidates.extend(package_file.parents)

    # Search each candidate and its parent directories
    checked = set()

    for candidate in candidates:

        candidate = candidate.resolve()

        for root in (candidate, *candidate.parents):

            if root in checked:
                continue

            checked.add(root)

            config_file = root / "config" / "config.yaml"

            if config_file.is_file():
                return root

    raise FileNotFoundError(
        "Could not locate the NOMAD Experiment Watcher project root. "
        "Expected config/config.yaml. "
        "Set NOMAD_WATCHER_HOME to the repository directory."
    )


# ==============================================================
# NOMAD INITIALIZATION
# ==============================================================


def initialize_nomad(config, logger):
    """
    Initialize the NOMAD client and uploader.

    Reads the base URL from config.yaml and the PAT
    from the environment.
    """

    nomad_client = None

    try:
        logger.info("Initializing NOMAD client...")

        # Read NOMAD configuration.
        nomad_settings = config.nomad_settings or {}

        base_url = nomad_settings.get("base_url")

        if not base_url or not str(base_url).strip():
            raise ValueError(
                "NOMAD base_url is missing. "
                "Check nomad.base_url in config/config.yaml."
            )

        base_url = str(base_url).strip().rstrip("/")

        # Do not log the PAT.
        logger.info(
            "Using configured NOMAD base URL: %s",
            base_url,
        )

        # IMPORTANT: Explicitly pass the configured URL.
        token_env_var = str(
            nomad_settings.get("token_env_var", "NOMAD_PAT")
        ).strip()
        token = os.getenv(token_env_var)
        if not token:
            raise ValueError(
                f"{token_env_var} is not configured. "
                "Check the configured env_file and token_env_var."
            )

        nomad_client = NomadClient(
            base_url=base_url,
            token=token,
            timeout=float(nomad_settings.get("request_timeout_seconds", 30)),
            verify_ssl=bool(nomad_settings.get("verify_ssl", True)),
        )

        logger.info("NOMAD client initialized.")

        # --------------------------------------------------
        # Initialize uploader
        # --------------------------------------------------

        verification_settings = nomad_settings.get(
            "upload_verification",
            {},
        )

        nomad_uploader = NomadUploader(
            client=nomad_client,
            logger=logger,
            verification_settings=verification_settings,
        )

        logger.info("NOMAD uploader initialized.")

        logger.info(
            "Remote upload verification enabled: %s",
            verification_settings.get("enabled", True),
        )

        # --------------------------------------------------
        # Verify connectivity and authentication
        # --------------------------------------------------

        nomad_client.get_current_user()

        logger.info(
            "NOMAD server connectivity and PAT authentication "
            "verified successfully."
        )

        return nomad_client, nomad_uploader

    except Exception:
        logger.exception(
            "NOMAD initialization failed."
        )

        if nomad_client is not None:
            try:
                nomad_client.close()
            except Exception:
                logger.exception(
                    "Could not close NOMAD client."
                )

        return None, None


# ==============================================================
# NOMAD GROUP SHARING CONFIGURATION
# ==============================================================

def get_coauthor_group_id(config, logger):
    """
    Read the Coauthor group ID from config.yaml.

    Coauthor and Reviewer permissions are deliberately kept
    separate. This function does not use reviewer_group_id
    as a fallback.
    """

    nomad_settings = config.nomad_settings or {}

    sharing_settings = nomad_settings.get(
        "sharing",
        {},
    )

    if not sharing_settings.get("enabled", False):
        logger.info(
            "Automatic NOMAD group sharing is disabled."
        )
        return None

    coauthor_group_id = sharing_settings.get(
        "coauthor_group_id"
    )

    if not coauthor_group_id:
        logger.warning(
            "Automatic group sharing is enabled, but "
            "coauthor_group_id is missing from config.yaml."
        )
        return None

    coauthor_group_id = str(coauthor_group_id).strip()

    if not coauthor_group_id:
        logger.warning(
            "The configured coauthor_group_id is empty."
        )
        return None

    logger.info(
        "Automatic NOMAD Coauthor group sharing is enabled."
    )

    logger.info(
        "Configured Coauthor group ID: %s",
        coauthor_group_id,
    )

    return coauthor_group_id


# ==============================================================
# MAIN APPLICATION
# ==============================================================

def main():

    # ----------------------------------------------------------
    # 1. Load project configuration
    # ----------------------------------------------------------

    project_root = find_project_root()

    print(f"Project root: {project_root}")

    config_path = project_root / "config" / "config.yaml"
    print(f"Configuration file: {config_path}")
    config = load_config(config_path)

    # The environment file and PAT variable are configurable. Resolve
    # relative env-file paths against the project root.
    nomad_settings = config.nomad_settings or {}
    env_path = Path(nomad_settings.get("env_file", ".env")).expanduser()
    if not env_path.is_absolute():
        env_path = project_root / env_path

    if env_path.is_file():
        load_dotenv(dotenv_path=env_path, override=False)
        print(f"Environment file loaded: {env_path}")
    else:
        print(f"WARNING: .env file not found: {env_path}")

    setup_logging(config)

    logger = logging.getLogger(__name__)

    logger.info("=" * 65)
    logger.info("NOMAD EXPERIMENT WATCHER")
    logger.info("=" * 65)

    logger.info(
        "Experimental directory: %s",
        config.experimental_data_directory,
    )

    # ----------------------------------------------------------
    # 2. Initialize application resources
    # ----------------------------------------------------------

    database = None
    nomad_client = None
    nomad_uploader = None
    monitor = None
    experiment_manager = None

    try:

        # ------------------------------------------------------
        # 3. Initialize database
        # ------------------------------------------------------

        logger.info("Initializing database...")

        database = WatcherDatabase(
            config.database_path
        )

        logger.info(
            "Database initialized successfully: %s",
            config.database_path,
        )

        # ------------------------------------------------------
        # 4. Initialize NOMAD
        # ------------------------------------------------------

        # NOMAD failure must not prevent local monitoring.
        nomad_client, nomad_uploader = initialize_nomad(
            config=config,
            logger=logger,
        )

        if nomad_uploader is not None:
            logger.info(
                "Automatic NOMAD uploading is enabled."
            )
        else:
            logger.warning(
                "Automatic NOMAD uploading is disabled."
            )

        # ------------------------------------------------------
        # 5. Configure automatic Coauthor group sharing
        # ------------------------------------------------------

        coauthor_group_id = get_coauthor_group_id(
            config=config,
            logger=logger,
        )

        if coauthor_group_id and not nomad_uploader:
            logger.warning(
                "A Coauthor group is configured, but the NOMAD "
                "uploader is unavailable. Group access cannot "
                "be assigned during this session."
            )

        # ------------------------------------------------------
        # 6. Initialize experiment manager
        # ------------------------------------------------------

        logger.info("Initializing experiment manager...")

        experiment_manager = ExperimentManager(
            database=database,

            experiment_settings=config.experiment_settings,

            # Required for creating and managing NOMAD uploads.
            nomad_uploader=nomad_uploader,

            # Assign Coauthor access immediately after an upload
            # is created, and retry for existing uploads when
            # an earlier assignment attempt failed.
            coauthor_group_id=coauthor_group_id,
            upload_retry_interval_seconds=float(
                nomad_settings.get("upload_retry_interval_seconds", 300)
            ),
            nomad_factory=lambda: initialize_nomad(config, logger),
            nomad_client=nomad_client,
        )

        logger.info(
            "Experiment manager initialized."
        )

        # ------------------------------------------------------
        # 7. Initialize archive manager
        # ------------------------------------------------------

        logger.info("Initializing archive manager...")

        archive_settings = config.archive_settings

        measurement_types = archive_settings.get(
            "measurement_types",
            {
                "RTP": ".rtpzip",
                "XRD": ".xrdzip",
                "Sulfurization": ".sulfurzip",
                "Hyperspectral": ".hyperzip",
            },
        )

        archive_manager = ArchiveManager(
            database=database,

            measurement_types=measurement_types,

            measurement_folder_suffixes=archive_settings.get(
                "measurement_folder_suffixes",
                {},
            ),

            quiet_period_seconds=archive_settings.get(
                "quiet_period_seconds",
                300,
            ),

            stability_period_seconds=archive_settings.get(
                "stability_period_seconds",
                60,
            ),

            compression_level=archive_settings.get(
                "compression_level",
                6,
            ),

            # NOMAD uploader handles measurement archives and the raw
            # orchestration progress YAML file.
            uploader=nomad_uploader,
            upload_retry_interval_seconds=float(
                nomad_settings.get("upload_retry_interval_seconds", 300)
            ),
        )

        logger.info(
            "Archive manager initialized."
        )

        logger.info(
            "Configured measurement types: %s",
            ", ".join(measurement_types.keys()),
        )

        # ------------------------------------------------------
        # 8. Initialize folder monitor
        # ------------------------------------------------------

        logger.info("Initializing folder monitor...")

        monitor = FolderMonitor(
            root_directory=config.experimental_data_directory,

            experiment_manager=experiment_manager,

            archive_manager=archive_manager,

            scan_interval_seconds=config.scan_interval_seconds,

            use_filesystem_events=config.use_filesystem_events,
        )

        logger.info(
            "Folder monitor initialized."
        )

        # ------------------------------------------------------
        # 9. Shutdown handling
        # ------------------------------------------------------

        def shutdown_handler(signum, frame):
            logger.info(
                "Shutdown signal received: %s",
                signum,
            )

            if monitor is not None:
                monitor.stop()

        signal.signal(
            signal.SIGINT,
            shutdown_handler,
        )

        signal.signal(
            signal.SIGTERM,
            shutdown_handler,
        )

        # ------------------------------------------------------
        # 10. Start watcher
        # ------------------------------------------------------

        logger.info("=" * 65)
        logger.info("STARTING EXPERIMENT WATCHER")
        logger.info("=" * 65)

        logger.info(
            "Local archive generation: ENABLED"
        )

        logger.info(
            "Automatic NOMAD upload: %s",
            "ENABLED" if nomad_uploader else "DISABLED",
        )

        logger.info(
            "Automatic NOMAD Coauthor sharing: %s",
            "ENABLED"
            if coauthor_group_id and nomad_uploader
            else "DISABLED",
        )

        logger.info(
            "Automatic publishing: DISABLED"
        )

        monitor.start()

    except KeyboardInterrupt:
        logger.info(
            "Keyboard interruption received."
        )

    except Exception:
        logger.exception(
            "Experiment watcher encountered a fatal error."
        )
        raise

    finally:

        # ------------------------------------------------------
        # 11. Stop folder monitor
        # ------------------------------------------------------

        if monitor is not None:
            try:
                monitor.stop()
            except Exception:
                logger.exception(
                    "Error while stopping folder monitor."
                )

        # ------------------------------------------------------
        # 12. Close NOMAD session
        # ------------------------------------------------------

        active_nomad_client = (
            experiment_manager.nomad_client
            if experiment_manager is not None and experiment_manager.nomad_client is not None
            else nomad_client
        )
        if active_nomad_client is not None:
            try:
                active_nomad_client.close()

                logger.info(
                    "NOMAD client connection closed."
                )

            except Exception:
                logger.exception(
                    "Error while closing NOMAD client."
                )

        logger.info("=" * 65)
        logger.info("WATCHER STOPPED")
        logger.info("=" * 65)


# ==============================================================
# ENTRY POINT
# ==============================================================

if __name__ == "__main__":
    main()
