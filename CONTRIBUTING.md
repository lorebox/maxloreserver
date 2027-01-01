# Contributing

When reporting a bug, include your OS, CPU architecture, version, minimal reproduction steps, expected outcome and actual behavior. Report vulnerabilities through our [security channel](SECURITY.md).

Follow the [README](README.md) to set up your environment. Write a failing test for the behavior before changing the implementation. Run `cargo test --locked`. For changes affecting builds, packaging or service management, run these scripts in order with Python 3.11 or later:

- `tests/test_build.py`
- `tests/test_package.py`
- `tests/test_lifecycle.py`

Real push tests also require the Lore CLI on PATH. Use temporary data directories and separate ports to protect existing instances.

In your pull request, explain the purpose of the change, the commands you ran, the platforms you tested and any gaps in coverage. Update examples when user-facing steps change. Feel free to communicate in your preferred language.

Maintainers use squash merge for all pull requests. You can keep your individual development commits.

Pull requests and pushes to main run the full verification suite on Linux AMD64. Documentation-only and release-report changes skip these checks. To verify another platform, open Community packages in Actions, select Run workflow, and choose one platform or all four. Routine and manual results stay in Actions. Only release tag pushes trigger publication and report commits, both of which require all four platforms to pass.
