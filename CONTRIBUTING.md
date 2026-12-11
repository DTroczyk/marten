# Contributing to Marten

Thank you for your interest! Marten is maintained by one person and is still before v1.0, so the process is deliberately simple.

## Before v1.0

- **Issues first.** Bug reports, ideas and questions are very welcome as [issues](https://github.com/DTroczyk/marten/issues/new/choose). Please search existing issues first.
- **The maintainer decides the scope.** Not every good idea fits; non-goals are listed in [docs/spec.md](docs/spec.md) (for example multiple users, distributed workers, job dependencies).
- **No external pull requests yet.** Until v1.0 the architecture is still moving, so pull requests from outside the project are closed with thanks. If you want to help, describe the change in an issue; it may be picked up or opened for contribution after v1.0.

## How changes are made

Every change follows [CLAUDE.md](CLAUDE.md):

1. An issue with acceptance criteria.
2. A branch `<type>/<issue-number>-<short-slug>`.
3. Commits in [Conventional Commits](https://www.conventionalcommits.org/) style with a **DCO sign-off** (`git commit -s`), certifying the [Developer Certificate of Origin](https://developercertificate.org/).
4. A pull request using the template, with the Definition of Done ticked and CI green.

## Security issues

Do not open public issues for vulnerabilities. See [SECURITY.md](SECURITY.md).
