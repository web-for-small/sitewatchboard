# Working on SiteWatchBoard

Bugs and ideas are welcome as an issue. Please open an issue before a bigger change, so nobody works for nothing. Report security problems as described in [SECURITY.md](SECURITY.md).

## From an idea to a release

1. `main` always holds what is released, or is about to be. Nobody pushes to it directly.
2. Every change has its own branch: `feature/...` for something new, `fix/...` for a correction.
3. A pull request runs the tests on the oldest and the newest supported Python. They have to pass before it can be merged.
4. For branches of this repository, GitHub also builds an image to try: `ghcr.io/web-for-small/sitewatchboard:pr-<number>`. Use it with a new, empty data folder, never with your real one: a newer version can change the database.
5. Pull requests are squashed: one change is one commit, and the title of the pull request becomes its message.

## Tests

```
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
.venv/bin/pytest -q
```

They need no internet and no key. New behaviour needs a test.

## A release

1. In the pull request: a new number in `sitewatchboard/__init__.py`, and an entry in `CHANGELOG.md`.
2. After the merge: a tag `vX.Y.Z` on `main`, and a release with the same name straight away.
3. GitHub builds the image and adds the files to the release.

## Commits

The authors are the people who are responsible for the change. Please leave out co-author lines and the names of tools, also in the pull request. A check looks for them.
