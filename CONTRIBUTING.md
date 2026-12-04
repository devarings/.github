# Contributing to Devarings

Thank you for contributing to Devarings repositories. Please follow these organization-wide engineering and security conventions.

## Pull Request Titles & Merge Policy

- **Conventional Commits PR titles**: Every PR title must match:
  `^(feat|fix|chore|ci|docs|refactor|perf|test|build|revert|security)(\([a-z0-9._/-]+\))?!?: .+$`
  - Allowed types: `feat`, `fix`, `chore`, `ci`, `docs`, `refactor`, `perf`, `test`, `build`, `revert`, `security`.
  - Use `!` before `:` for breaking changes (for example, `feat(schema)!: require v2 envelope`).
  - Examples: `feat(api): add rate limit header`, `fix(cli): handle empty config`, `security(ci): pin workflow actions to SHAs`.
- **Squash-only merges**: Repositories enforce squash merges onto `main` so each PR title becomes a clean, auditable commit message in history.

## GitHub Actions & Supply-Chain Security

- **SHA-pinned Actions**: Every non-local `uses:` reference in `.github/workflows/*.yml` must pin to a full 40-character commit SHA with a version comment (for example, `actions/checkout@de0fac2e4500dabe0009e67214ff5f5447ce83dd # v6.0.2`).
- **Minimal token privileges**: Set `persist-credentials: false` on `actions/checkout` and declare explicit least-privilege `permissions` on every workflow or job.
- **No secrets in code or logs**: Never commit tokens, credentials, or `.env` files. Reusable secret scanning is enforced via `.github/workflows/secret-scan.yml`.

## Offline Verification Gate

Before opening or updating a PR, run the repository's offline/local verification gate and record the exact commands and results in the pull request template:

- Task-runner repositories: `just check` (or repository-specific test/lint targets).
- OpenTofu repositories: `tofu fmt -check`, `tofu init -backend=false`, `tofu validate`, `tofu test`.
- CI script repositories (`devarings/.github`): `python3 -I -B scripts/check_schema_breaking.py --self-test` and `python3 -I -B scripts/build_schemas_site.py --self-test`.

## Security & Conduct

- **Security vulnerabilities**: Never open a public issue or pull request for a vulnerability. Report privately following [SECURITY.md](https://github.com/devarings/.github/blob/main/SECURITY.md) (`hello@devarings.com`).
- **Code of Conduct**: All participation is governed by [CODE_OF_CONDUCT.md](https://github.com/devarings/.github/blob/main/CODE_OF_CONDUCT.md).
