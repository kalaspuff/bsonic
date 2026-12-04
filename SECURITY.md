# Security policy

## Supported versions

While bsonic is 0.x, only the latest minor release receives security fixes.

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub's "Report a vulnerability" (Security
advisories) on the repository, or by email to hello@carloscar.com.

## Security-relevant behaviour

- **Values never become operators.** Typed conditions and updates compare with `$eq` and write
  values as values; `Model.from_document()`, dict fields and the extra values of models refuse
  keys that start with `$` or hold a `.`. The raw API (`Collection`, raw filters and pipelines)
  sends what it is given: wrap values from user input in `{"$eq": value}` in filters and in
  `{"$literal": value}` in expressions and `let` ([Values from user
  input](docs/guides/reading-and-writing.md#values-from-user-input)).
- **No payload logging.** Events, logs and metrics carry operation names, database and
  collection names, counts, durations and error classes and codes, never document contents, key
  values or the server's error messages. The reprs of queries, conditions, updates and change
  descriptions show `<secret>` in place of the values of secret fields (`field(secret=True)`,
  pydantic's `SecretStr`). Exceptions keep the server's message, which can quote a value (an
  `_id`): treat them as you would the documents they are about.
- **Credentials.** The connection string's password never appears in reprs, events or errors;
  its user name does. TLS follows the connection string: `mongodb+srv://` turns it on, and
  `tlsInsecure` or `tlsAllowInvalidCertificates` belong to test deployments only.
- **In-memory MongoDB.** The in-memory store is used only when it is passed as `store=`; a
  connection string never selects it.
- **Dependencies**: the Python package has no required dependencies. The locked Rust and Python
  dependencies are checked for known vulnerabilities (cargo-deny with RustSec's advisories, and
  pip-audit) when they change and every week, and the Rust ones for licenses compatible with MIT
  (`deny.toml`). Wheels are built in GitHub Actions with build provenance attestations, and
  published to PyPI only through trusted publishing.
