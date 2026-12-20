"""Maintenance commands: model files, a check of a new drive, moving films to the external drive, backup and
clearing of the library, starting the service, a readiness check.

  uv run python -m tools.models [--so400m]   download the model files and build the search files (check: verify only)
  uv run python -m tools.disktest run DRIVE  test a new drive for fakes and defects (overnight)
  uv run python -m tools.films copy FOLDER    copy the films to the drive and check them (originals stay as they are)
  uv run python -m tools.films check [FOLDER] check that the folder matches the films.csv catalog
  uv run python -m tools.library backup FOLDER  back up the library's working data with a manifest and checksums
  uv run python -m tools.library restore FOLDER restore from such a backup and check it
  uv run python -m tools.library clear         delete generated data from the Mac (has a dry run)
  uv run python -m tools.launcher start|stop  start and stop the service (the Shot Library program runs these)
  uv run python -m tools.doctor              check that Shot Library is ready to work
  uv run python -m tools.hosts install        optional: the After Effects and Premiere Pro panels
  uv run python -m tools.vimeo_cookie set     optional: your Vimeo cookie, for Vimeo videos that need a sign-in

Instructions for the user: docs/disk-and-start.md.
"""
