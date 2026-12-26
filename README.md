# NOMAD Experiment Watcher

A Python service that monitors AUTOMATE-SDL experiment folders, creates measurement archives, and uploads those archives plus the orchestration-owned progress YAML to NOMAD Oasis.

## Responsibilities

- Discover experiment folders in the AUTOMATE-SDL campaign → experiment → technique hierarchy.
- Read `experiment_progress.yaml` as the authoritative experiment metadata.
- Generate and upload measurement archives, preserving the original experimental data.
- Upload `experiment_progress.yaml` directly as a raw YAML file (not zipped or otherwise compressed).
- Track experiment identity, NOMAD upload IDs, checksums, and retry state in local SQLite.
- Reconnect to NOMAD after temporary server outages.
- Keep NOMAD publishing manual.

The watcher does **not** create or modify `experiment_progress.yaml`, `experiment_manifest.json`, or `experiment_details.json`. Legacy JSON files are read only during migration/recovery.

## Expected data layout

The configured monitoring root should point to the AUTOMATE-SDL `data/` directory:

```text
data/
├── standalone/
│   └── <STANDALONE_EXPERIMENT>/
│       ├── experiment_progress.yaml
│       └── <TECHNIQUE>/
├── <CAMPAIGN_NAME>/
│   ├── <EXPERIMENT_001>/
│   │   ├── experiment_progress.yaml
│   │   └── <TECHNIQUE>/
│   └── <EXPERIMENT_002>/
│       ├── experiment_progress.yaml
│       └── <TECHNIQUE>/
└── <CAMPAIGN_NAME>__RUN2/
    └── ...
```

Campaign folders are containers, not experiments. The watcher discovers an experiment by finding its root-level `experiment_progress.yaml` (or a legacy metadata marker during migration).

Each experiment gets one NOMAD upload. Measurement archives are placed in technique-named remote directories. The uncompressed `experiment_progress.yaml` is uploaded at the root of that same NOMAD upload. The watcher checks the file checksum and uploads a new version only when the orchestrator changes the YAML.

## Configuration

Edit `config/config.yaml` on the machine running the watcher:

- `monitoring.experimental_data_directory`: path to the shared AUTOMATE-SDL `data/` directory.
- `database.path`: local SQLite database path (default: `watcher.db`).
- `nomad.base_url`: NOMAD API base URL.
- `nomad.env_file`: path to the local environment file.
- `nomad.token_env_var`: environment variable containing the NOMAD PAT.
- `nomad.request_timeout_seconds`: HTTP request timeout.
- `nomad.verify_ssl`: TLS certificate verification.
- `nomad.upload_retry_interval_seconds`: base retry delay; failed uploads use capped exponential backoff.

Create the local configuration from the tracked example:

```powershell
Copy-Item config/config.example.yaml config/config.yaml
```

Edit `config/config.yaml` with the actual shared storage path and NOMAD settings. This machine-specific file is excluded from Git. Do not commit the PAT or network storage paths.

## Installation

1. Clone the repository and open PowerShell in its root.
2. Create and activate a Python virtual environment.
3. Install the package:

   ```powershell
   pip install -e .
   ```

4. Create a local `.env` file containing the configured PAT variable, for example:

   ```dotenv
   NOMAD_PAT=your_nomad_personal_access_token
   ```

5. Set the actual shared data path and NOMAD settings in `config/config.yaml`.

## Run

```powershell
python -m nomad_experiment_watcher.main
```

The watcher continues local monitoring if NOMAD is unavailable and periodically retries the connection. SQLite is operational state: back it up and do not delete it during upgrades or routine troubleshooting.

## Windows background execution

Use Windows Task Scheduler to start the watcher at logon/startup. See [the background execution guide](docs/windows-background-service.md).

## Tests

Run the isolated unit tests with:

```powershell
pytest
```

Manual NOMAD integration scripts are separate from pytest collection. Only run them deliberately against a dedicated test upload.

## Important operational notes

- Keep `watcher.db`; it contains NOMAD upload IDs and upload state.
- The orchestrator owns `experiment_progress.yaml`. The watcher reads and uploads it but never edits it.
- The watcher no longer creates new manifest/details JSON files. Existing legacy files may be read for migration.
- Progress YAML is uploaded as a normal file with NOMAD auto-decompression disabled; it is not packaged into a ZIP.
- Archive staging files are deleted only after remote verification and successful SQLite state updates.
- NOMAD publication remains a separate manual operation.
