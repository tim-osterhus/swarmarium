# Third-party components

The Swarmarium 0.2.0 candidate uses the Python standard library for the base CLI and SQLite path. The [package metadata](pyproject.toml) lists the build system and optional dependencies. The source ZIP and project wheel exclude dependency packages, interpreters, browsers and database engines. Third-party components retain their own terms.

| Use | Installed separately |
| --- | --- |
| Packaging and tests | setuptools, pytest and cryptography |
| Protected credentials and MCP | cryptography, mcp including its Starlette and uvicorn transport dependencies |
| Optional activation and PostgreSQL | websockets, psycopg and its binary distribution |
| Separate human feedback components | Flask, argon2-cffi, cryptography, Werkzeug, PyJWT with crypto support and waitress |
| Experimental native module and client | SpacetimeDB CLI and SDK, TypeScript and Node types |
| Browser tests | Playwright and its platform dependencies |

See the exact [module](spacetime/module/package-lock.json), [client](spacetime/client/package-lock.json), [local dashboard](dashboard/personal-auth/package-lock.json) and [owner dashboard](dashboard/personal-owner/package-lock.json) locks. Their package entries include MIT, Apache-2.0 and MPL-2.0 terms. Generated bindings are excluded. See [regeneration](spacetime/README.md#regenerate-and-build).

Before bundling dependencies or generated code separately, inspect the actual versions, licenses, notices and applicable source requirements. Keep upstream notices with redistributed material. The project [license](LICENSE) covers Swarmarium's software. It grants no trademark rights.
