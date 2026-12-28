# Quick start

Fork the repository, and start a new codespace via the github UI.

![image](https://github.com/user-attachments/assets/aee1e022-b607-4cf9-8bb2-d5ba5ec56232)

Read the [manual](https://xzetsubou.github.io/hass-localtuya/).

## Manual setup

As above.

Python 3.12 or higher.

`pip install -r requirements_test.txt`

Validate your installation with:

`pytest`

## Contributing

- Run `black` and `codespell` to ensure your code passes CI.
- Bonus points for adding test coverage.
- If you utilise an AI agent, please disclose in your pull request. (They can be very useful, but also get things very wrong some times)
- If your PR is a work in progress, has failing tests, or something you aren't sure about, mark as draft.

## Releases

A release is a Git tag and GitHub release named exactly like `version` in
`custom_components/localtuya/manifest.json`, for example `2026.12.1+woow.4`.

The part before the `+` must be raised on **every** release, even for a fork-only fix.
HACS and Home Assistant ignore everything from `+` on when they compare versions, so
`2026.12.1+woow.5` after `2026.12.1+woow.4` is never offered as an update; use
`2026.12.2+woow.5`. Raise the `woow.N` suffix too, so releases stay easy to tell apart.

Add the release to `CHANGELOG_WOOW.md` before publishing; that entry is the release notes.
