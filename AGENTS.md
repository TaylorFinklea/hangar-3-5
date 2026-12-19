# Working on Hangar 3-5

- Use the pinned Python and uv versions documented in the README. Run
  `make setup`, `make check` and `make wheel`. Add a regression test for each fix.
- Keep the CLI free of third-party runtime dependencies. Use synthetic inputs.
  Never invoke live evaluations, sign or install apps, contact real gateways or
  publish a release without explicit approval.
- Never commit credentials, real telemetry, machine-specific configuration,
  personal paths, signing material, generated apps or local project notes.
- Branch from current main using `type/short-name`. Use Conventional Commits
  with imperative subjects up to 72 characters and explain why in the body.
  Agents working for the maintainer use Taylor Finklea <support@finklea.dev>
  as author and add their own Co-Authored-By trailer.
- Use a pull request for every change. Wait for both hosted checks before
  squash merging. Do not bypass protection or rewrite main.
