# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-06-05
### Added
- Initial project structure with `README.md`, configurations parsing (`config.py`), database setup (`database.py`), core repository scanning logic (`process.py`), CLI command runner (`cli.py`), and automated build pipeline (`build.py`).
- Real-time directory watcher daemon (`watcher.py`) powered by `watchfiles` to automatically index repository updates.
- Unit testing suite under `tests/test_kb_repo.py` covering file indexing, trigger histories, configuration, and repository scan detection.
