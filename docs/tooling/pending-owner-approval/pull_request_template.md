## What this change does

<!-- One paragraph, in Persian or English. What problem does it solve? -->

## Checklist (definition of done)

- [ ] The cause is fixed, not the symptom — sibling places checked
- [ ] A test covers the failure (reproduced first, then fixed)
- [ ] `pre-commit run --all-files` is clean
- [ ] `./scripts/check_tooling.sh` is green
- [ ] The full pytest suite is green (local loop or CI)
- [ ] The e2e smoke tests pass, if the change touches the UI
- [ ] `CHANGELOG.md` has an entry under `[Unreleased]`
- [ ] No protected file was changed (the guard step is green)

## Needs review from Claude / the owner

<!-- Protected-file changes, missing Tailwind classes, doubts about
accounting rules — or "nothing" if there are none. -->
