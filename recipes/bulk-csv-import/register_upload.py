"""Provision an immutable CSV in the trusted upload registry."""

import sys
from pathlib import Path

from csv_runtime import register_upload
from settings import load_settings


def main():
    if len(sys.argv) != 3:
        raise SystemExit("Usage: python register_upload.py UPLOAD_ID SOURCE_FILE")
    settings = load_settings()
    register_upload(settings.upload_dir, sys.argv[1], Path(sys.argv[2]), settings.max_file_bytes)


if __name__ == "__main__":
    main()
