"""
File: __init__.py
Description: Package marker and canonical release version for the smart_locker
             application.
Project: smart_locker
Notes: __version__ tracks the latest shipped release tag (vX.Y.Z without the
       leading 'v') and is verified against docs/openapi.json, CHANGELOG.md,
       README.md, and git tags by scripts/lint_repo.py.
"""

__version__ = "0.2.0"

__all__ = ["__version__"]

