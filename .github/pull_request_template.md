## Summary

<!-- Describe what this pull request changes and why. -->

## Related Issue

<!-- Link the related issue or task (e.g., Closes #123). -->

## Test Plan

- [ ] `python -m pytest tests/ -v` passes
- [ ] `ruff check .` passes
- [ ] `CHANGELOG.md` updated under `[Unreleased]` (for user-visible changes)

## Security & Appliance Checklist

- [ ] No raw NFC card or device-tag UIDs are logged or exposed in responses
- [ ] No `.env`, `smart_locker.db`, or secret keys are committed
- [ ] `deploy/` scripts and systemd unit files retain LF (`\n`) line endings
- [ ] `SMART_LOCKER_FAKE_READER` is not enabled in production configuration
