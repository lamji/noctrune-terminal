# Security

Load when the PR touches input handling, authentication, authorization, queries, files, shell, network,
crypto, secrets, CORS, deserialization, templates, or infrastructure permissions.

Trace **source → sink**: where untrusted data enters (request params, headers, cookies, bodies, files, queue
messages, webhooks, third-party responses, environment in multi-tenant setups, LLM output) and where it reaches
something dangerous. A finding needs the full path and the absence of an effective control.

## Injection

- **SQL / NoSQL**: string-built queries, `raw()`, `text()`, `$where`, `extra()`, template literals into
  `query()`. Parameterized ORM calls are safe; identifiers (column, table, ORDER BY) can't be parameterized and
  need allow-lists.
- **Command**: `exec`, `spawn` with `shell: true`, `os.system`, `subprocess(..., shell=True)`, backticks,
  arguments starting with `-` (option injection).
- **Path traversal**: user input in file paths without normalization and a root check; archive extraction
  (zip slip); symlinks.
- **Template / XSS**: unescaped output (`dangerouslySetInnerHTML`, `v-html`, `|safe`, `mark_safe`, `raw`,
  `innerHTML`), URLs with `javascript:`, server-side template injection.
- **SSRF**: user-controlled URLs fetched by the server without an allow-list; redirects; internal metadata IPs.
- **Deserialization**: `pickle`, `yaml.load` without SafeLoader, Java/PHP native deserialization, `eval`.
- **Prompt injection**: untrusted content concatenated into LLM instructions with tool access.

## Authentication and authorization

- New routes, handlers, resolvers or RPCs without the guard their siblings have; guards applied to the router
  but not to the new method.
- Object-level authorization (IDOR): loading by id without checking ownership or tenant.
- Role checks moved client-side, or trusting client-sent role/user ids.
- Session and token handling: expiry, signature verification (`alg: none`, unverified decode), CSRF on
  cookie-authenticated state changes, open redirects after login.

## Secrets and data exposure

Hard-coded keys or tokens, secrets in logs or errors, verbose error responses, personal data in analytics or
logs, overly broad API responses (whole model serialized), missing field filtering.

## Crypto and randomness

Non-crypto RNG for tokens, weak hashes for passwords (anything but bcrypt/scrypt/argon2/PBKDF2 with sane cost),
ECB, static IVs, timing-unsafe comparison of secrets.

## Infrastructure and config

IAM wildcards, public buckets, open security groups, disabled TLS verification, permissive CORS with
credentials, debug mode in production config, containers as root with new capabilities.

## Verify by

Naming the attacker, their input, the path to the sink (file:line at each hop) and why each control on the way
doesn't stop it. Check the framework version actually behaves as claimed.
