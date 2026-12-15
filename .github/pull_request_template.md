## What

<!-- One paragraph: what changed and why. -->

Fixes #

## How verified

<!-- Commands you ran and their result. For device behaviour, say which device or emulator and Android version. -->
<!-- e.g. `python -m pytest -q` -> 429 passed -->

## Version

<!-- Behaviour changes bump `__version__` in android_automation/__init__.py and add a CHANGELOG.md entry.
     Breaking -> major, feature -> minor, fix or chore -> patch. Docs-only changes need neither. -->

- [ ] `__version__` bumped (from -> to) and `CHANGELOG.md` updated, or this change is docs-only

## Checklist

- [ ] Tests added or updated for the behaviour change (or explained why not)
- [ ] Tools, arguments, flow steps or settings changed: docs updated (`docs/`, `README.md`)
- [ ] No secrets, private serials or machine-specific paths committed
- [ ] Output size considered (tool results become context for the agent)
