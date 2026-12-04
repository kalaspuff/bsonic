# Security policy

## Supported versions

While bsonic is 0.x, only the latest minor release receives security fixes.

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub's "Report a vulnerability" (Security
advisories) on the repository, or by email to hello@carloscar.com.

## Security-relevant behaviour

- **No payload logging.** Events, logs and metrics are to carry operation names, database and
  collection names, counts, durations and error codes, never document contents or key values.
- **Dependencies**: the Python package has no required dependencies. The locked Rust and Python
  dependencies are checked for known vulnerabilities (cargo-deny with RustSec's advisories, and
  pip-audit) when they change and every week, and the Rust ones for licenses compatible with MIT
  (`deny.toml`). Wheels are built in GitHub Actions with build provenance attestations, and
  published to PyPI only through trusted publishing.
