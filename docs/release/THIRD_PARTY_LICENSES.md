# Third-party license inventory (P5-D, D01/D02)

Status: **audit evidence, not legal advice and not a final NOTICE file.** Audited 2026-12-01 on CPython 3.11.15, linux x86_64. The project license is **PENDING owner decision**; see RELEASE_CHECKLIST.md (internal record, not published).

## Method

For each pinned `name==version` in [`requirements-mcp.lock`](../../requirements-mcp.lock) (30 runtime distributions) and the five dev-only pins in [`requirements.lock`](../../requirements.lock):

1. Downloaded the exact wheel with `pip download --no-deps --only-binary=:all:` and the exact sdist named by the PyPI JSON API. The sdist sha256 was compared with the digest PyPI publishes.
2. Read `METADATA`/`PKG-INFO` (`License-Expression`, `License`, classifiers, project URLs).
3. Opened every `LICENSE*`, `COPYING*`, `NOTICE*`, `AUTHORS*` and `PATENTS*` file shipped in the wheel and in the sdist (top two directory levels), classified the actual text, and stored its sha256 and first lines.

Script: `docs/implementation/P5_CD_EVIDENCE/scripts/license_audit.py` (internal record, not published). Raw result with every file hash: `license_audit.json` (kept on the PR #9 branch `docs/p5-cd-readiness` at `8273872`, path `docs/implementation/P5_CD_EVIDENCE/logs/license_audit.json`; the logs were not carried into this branch). The fresh `[mcp]` install freeze equals the lock file exactly (30 packages) on Python 3.11, 3.12 and 3.13.

## Inventory

"Text checked" means the license file text inside both the wheel and the sdist matches the declared identifier.

| Package | Version | Scope | Declared | License files read | Text checked | Source |
|---|---|---|---|---|---|---|
| duckdb | 2.0.1 | core | MIT | `LICENSE` (MIT); `duckdb/experimental/spark/LICENSE` (Apache-2.0) | yes, see note 1 | https://github.com/duckdb/duckdb-python |
| sqlglot | 30.35.0 | core | MIT | `LICENSE` | yes | https://github.com/tobymao/sqlglot |
| mcp | 2.3.0 | mcp extra | MIT | `LICENSE` (MIT, © 2024 Anthropic, PBC) | yes; GitHub tag `v2.3.0` (commit `2118f14f`) root `LICENSE` is MIT | https://github.com/modelcontextprotocol/python-sdk |
| mcp-types | 2.3.0 | mcp extra | MIT | `LICENSE` | yes | https://github.com/modelcontextprotocol/python-sdk |
| annotated-types | 0.8.0 | mcp extra | MIT | `LICENSE` | yes | https://github.com/annotated-types/annotated-types |
| anyio | 4.16.0 | mcp extra | MIT | `LICENSE` | yes | https://github.com/agronholm/anyio |
| attrs | 26.1.0 | mcp extra | MIT | `LICENSE` | yes | https://github.com/python-attrs/attrs |
| cffi | 2.1.1 | mcp extra | MIT-0 | `LICENSE` (MIT No Attribution) | yes | https://github.com/python-cffi/cffi |
| click | 8.5.1 | mcp extra | BSD-3-Clause | `LICENSE.txt` | yes | https://github.com/pallets/click |
| cryptography | 50.0.2 | mcp extra | Apache-2.0 OR BSD-3-Clause | `LICENSE`, `LICENSE.APACHE`, `LICENSE.BSD` | yes, see note 2 | https://github.com/pyca/cryptography |
| h11 | 0.16.0 | mcp extra | MIT | `LICENSE.txt` | yes | https://github.com/python-hyper/h11 |
| httpcore2 | 2.17.0 | mcp extra | BSD-3-Clause | `LICENSE.md` | yes | https://github.com/pydantic/httpx2 |
| httpx2 | 2.17.0 | mcp extra | BSD-3-Clause | `LICENSE.md` | yes | https://github.com/pydantic/httpx2 |
| idna | 3.20 | mcp extra | BSD-3-Clause | `LICENSE.md` | yes | https://github.com/kjd/idna |
| jsonschema | 4.26.0 | mcp extra | MIT | `COPYING`; `json/LICENSE` (test suite, MIT) | yes | https://github.com/python-jsonschema/jsonschema |
| jsonschema-specifications | 2025.9.1 | mcp extra | MIT | `COPYING` | yes | https://github.com/python-jsonschema/jsonschema-specifications |
| opentelemetry-api | 1.45.2 | mcp extra | Apache-2.0 | `LICENSE` (Apache-2.0); no `NOTICE` | yes | https://github.com/open-telemetry/opentelemetry-python |
| pycparser | 3.12 | mcp extra | BSD-3-Clause | `LICENSE` | yes | https://github.com/eliben/pycparser |
| pydantic | 2.14.4 | mcp extra | MIT | `LICENSE` | yes | https://github.com/pydantic/pydantic |
| pydantic-core | 2.50.5 | mcp extra | MIT | `LICENSE` | yes, see note 3 | https://github.com/pydantic/pydantic |
| pyjwt | 2.15.1 | mcp extra | MIT | `LICENSE`, `AUTHORS.rst` | yes | https://github.com/jpadilla/pyjwt |
| python-multipart | 0.0.34 | mcp extra | Apache-2.0 | `LICENSE.txt` (Apache-2.0); no `NOTICE` | yes | https://github.com/Kludex/python-multipart |
| referencing | 0.37.0 | mcp extra | MIT | `COPYING`; `suite/LICENSE` (MIT) | yes | https://github.com/python-jsonschema/referencing |
| rpds-py | 2026.9.1 | mcp extra | MIT | `LICENSE` | yes, see note 3 | https://github.com/crate-py/rpds |
| sse-starlette | 3.7.1 | mcp extra | BSD-3-Clause | `LICENSE`, `AUTHORS` | yes | https://github.com/sysid/sse-starlette |
| starlette | 1.10.0 | mcp extra | BSD-3-Clause | `LICENSE.md` | yes | https://github.com/Kludex/starlette |
| truststore | 0.10.5 | mcp extra | MIT | `LICENSE` | yes | https://github.com/sethmlarson/truststore |
| typing-extensions | 4.16.0 | mcp extra | PSF-2.0 | `LICENSE` (PSF License Agreement) | yes | https://github.com/python/typing_extensions |
| typing-inspection | 0.4.5 | mcp extra | MIT | `LICENSE` | yes | https://github.com/pydantic/typing-inspection |
| uvicorn | 0.55.0 | mcp extra | BSD-3-Clause | `LICENSE.md` | yes | https://github.com/Kludex/uvicorn |
| pytest | 9.2.0 | dev only | MIT | `LICENSE` | yes | https://github.com/pytest-dev/pytest |
| iniconfig | 2.3.1 | dev only | MIT | `LICENSE` | yes | https://github.com/pytest-dev/iniconfig |
| packaging | 26.4 | dev only | Apache-2.0 OR BSD-2-Clause | `LICENSE`, `LICENSE.APACHE`, `LICENSE.BSD` | yes | https://github.com/pypa/packaging |
| pluggy | 1.7.0 | dev only | MIT | `LICENSE` | yes | https://github.com/pytest-dev/pluggy |
| Pygments | 2.21.0 | dev only | BSD-2-Clause | `LICENSE`, `AUTHORS` | yes | https://github.com/pygments/pygments |

Other tools used only to run the audit or the demo, and not declared as dependencies: MCP Inspector CLI `@modelcontextprotocol/inspector@2.17.0` (npm, run through `npx`), pip-audit 2.10.1, gitleaks 8.30.1, trufflehog 3.100.1, uv 0.13.5, setuptools (build backend, `>=68`).

## Findings

* **No copyleft license** (GPL, LGPL, AGPL, MPL, EPL, SSPL) is declared or shipped by the 35 distributions. A text search over all 168 license/metadata files found three mentions, all non-binding: the PSF-2.0 text of typing-extensions explains GPL *compatibility*, and the Apache Spark `LICENSE` copied into `duckdb/experimental/spark/` lists a Spark source path containing `lgpl` that is not part of the duckdb wheel.
* **No `NOTICE` file** ships in any wheel or sdist. The one file named `notices.md` in the `mcp` sdist (`i18n/notices.md`) is a documentation translation banner, not a legal notice. The three Apache-2.0 packages (opentelemetry-api, python-multipart, and the Apache side of cryptography/packaging) therefore impose no NOTICE-propagation duty at these versions.
* Every declared identifier agrees with the license text actually shipped. The METADATA classifier for duckdb says "MIT License" without an SPDX expression; its `LICENSE` text is MIT.
* **This project does not vendor or redistribute any third-party code.** The sdist and wheel contain only project files (see the packaging log). Dependencies are declared and installed from PyPI by the user. Attribution duties apply to whoever redistributes a bundle of the dependencies (for example a container image or an offline wheelhouse), not to the project's own sdist/wheel.

Notes:

1. duckdb's compiled extension statically includes third-party C/C++ components. The wheel ships only the top-level MIT `LICENSE` and the Apache-2.0 license for the `duckdb.experimental.spark` API module. The per-component list lives in the upstream DuckDB source tree (`third_party/`), which this audit did not walk. This matters only to someone who redistributes the duckdb binary.
2. The cryptography wheel statically links OpenSSL (Apache-2.0) and Rust crates. As in note 1, the per-component list is upstream and was not walked.
3. pydantic-core and rpds-py are Rust extensions that include crates under permissive licenses. As in note 1.

Content of this page was assembled from package archives and the linked repositories; license texts were classified, not reproduced.


## MDA-01 addendum: optional `[ui]` extra (2026-12-06)

The observed closure of `pip install ".[ui]"` on CPython 3.11.15, linux x86_64 (36 distributions) is recorded in [`requirements-ui.lock`](../../requirements-ui.lock). Only `streamlit==1.67.0` is pinned in `pyproject.toml`. Method: the P5-D script (`license_audit.py`) downloaded each exact wheel (wheels only, no sdist), read `METADATA`, and hashed and classified every `LICENSE*/COPYING*/NOTICE*/AUTHORS*` file it ships. Raw result with file hashes and first lines: `logs/license_audit_ui.json` (internal record, not published). "Classified as" is the script's automatic text classification; it is a screen, not a legal reading. I read the text myself for altair, itsdangerous, Jinja2, pillow, protobuf, certifi, pydeck and the upstream streamlit tag. Packages already inventoried above (duckdb, sqlglot, anyio, attrs, click, h11, idna, jsonschema, jsonschema-specifications, referencing, rpds-py, starlette, typing_extensions, uvicorn, python-multipart, packaging) appear in the new lock at the same or newer versions and were re-run through the script with the same declared licenses.

New packages in the UI closure:

| Package | Version | Declared | Legal files | Classified as |
|---|---|---|---|---|
| altair | 6.3.0 | BSD-3-Clause | 1 | BSD-3-Clause-style text |
| certifi | 2026.11.20 | MPL-2.0 | 1 | other/pointer |
| charset-normalizer | 3.5.3 | MIT | 1 | MIT-style text |
| itsdangerous | 2.2.0 | BSD-3-Clause | 1 | BSD-3-Clause-style text |
| Jinja2 | 3.1.6 | BSD-3-Clause | 1 | BSD-3-Clause-style text |
| MarkupSafe | 3.0.4 | BSD-3-Clause | 1 | BSD-3-Clause-style text |
| narwhals | 2.30.0 | MIT | 1 | MIT-style text |
| numpy | 2.4.6 | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 | 19 | Apache-2.0 text; BSD-3-Clause-style text; MIT-style text; other/pointer |
| pandas | 3.1.2 | BSD-3-Clause | 4 | Apache-2.0 text; BSD-3-Clause-style text; MIT-style text |
| pillow | 13.0.0 | MIT-CMU | 1 | Apache-2.0 text |
| protobuf | 7.36.2 | BSD-3-Clause | 1 | BSD-3-Clause-style text |
| pyarrow | 26.0.1 | Apache-2.0 | 2 | Apache-2.0 text; other/pointer |
| pydeck | 0.9.3 | Apache-2.0 | 1 | Apache-2.0 text |
| python-dateutil | 4.0.0 | BSD-3-Clause | 2 | Apache-2.0 text; other/pointer |
| requests | 2.34.2 | Apache-2.0 | 2 | Apache-2.0 text; other/pointer |
| streamlit | 1.67.0 | Apache-2.0 | 0 | **none in the wheel** (note 5) |
| tzdata | 2026.6 | Apache-2.0 | 2 | Apache-2.0 text |
| urllib3 | 2.8.0 | MIT | 1 | MIT-style text |
| watchdog | 7.1.1 | Apache-2.0 | 3 | Apache-2.0 text; other/pointer |
| websockets | 17.4 | BSD-3-Clause | 1 | BSD-3-Clause-style text |

Notes:

5. `streamlit` 1.67.0 declares `License-Expression: Apache-2.0` but its wheel contains no license text file, and PyPI offers no sdist for it. The upstream tag `1.67.0` has a root `LICENSE` that is the standard Apache-2.0 text (compared with the official text: only leading and trailing blank lines differ). A redistributor who bundles the wheel must supply the text.
6. `certifi` (MPL-2.0) is a file-level weak copyleft license. It is an unmodified transitive dependency of the optional UI closure and is not vendored. It matters only to someone who redistributes the closure.
7. `numpy` ships 19 legal files for bundled components; `pandas` and `pyarrow` carry their own third-party notices. As with the native wheels above, embedded component texts are listed upstream and matter to redistributors only.
8. No GPL, LGPL or AGPL license appears in the core, `[mcp]` or `[ui]` closures. `pip-audit` 2.10.1 on 2026-12-06 (PyPI and OSV sources, `--no-deps`) reports **no known vulnerabilities** for `requirements.lock`, `requirements-mcp.lock` and `requirements-ui.lock` (log (internal record, not published)). Advisory data is a point-in-time result. `gitleaks` and `trufflehog` were not available in this run; the project scanner and an exact-value scan were used instead (delivery report).

## 0.4.0a1 addendum: optional `[professional]` extra (2026-12-08)

Method: `license_audit.py --lock requirements-professional.lock` downloaded every pinned wheel and recorded its legal files (46 packages, each with at least one license file). The license column below comes from the installed metadata (`License-Expression`, then the license classifiers). The core closure (`duckdb`, `sqlglot`) and the `[mcp]` and `[ui]` closures are listed in the sections above and are unchanged.

| Package | Version | License |
|---|---|---|
| altair | 6.3.0 | BSD-3-Clause |
| annotated-types | 0.8.0 | MIT |
| attrs | 26.1.0 | MIT |
| certifi | 2026.11.20 | MPL-2.0 (weak copyleft, unmodified) |
| cffi | 2.1.1 | MIT-0 |
| charset-normalizer | 3.5.3 | MIT |
| cryptography | 51.0.1 | Apache-2.0 OR BSD-3-Clause |
| duckdb | 2.0.1 | MIT |
| great_expectations | 1.25.0 | Apache-2.0 |
| idna | 3.21 | BSD-3-Clause |
| importlib_metadata | 10.2.0 | Apache-2.0 |
| Jinja2 | 3.1.6 | BSD-3-Clause |
| jsonschema | 4.26.0 | MIT |
| jsonschema-specifications | 2025.9.1 | MIT |
| lazy-importer | 0.1.0 | Apache-2.0 |
| MarkupSafe | 3.0.4 | BSD-3-Clause |
| marshmallow | 4.4.0 | MIT |
| metricflow | 0.214.0 | Apache-2.0 |
| mistune | 3.4.0 | BSD-3-Clause |
| more-itertools | 10.8.0 | MIT |
| narwhals | 2.30.0 | MIT |
| numpy | 2.4.6 | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 |
| packaging | 26.4 | Apache-2.0 OR BSD-2-Clause |
| pandas | 3.1.2 | BSD-3-Clause |
| pycparser | 3.12 | BSD-3-Clause |
| pydantic | 2.14.4 | MIT |
| pydantic_core | 2.50.5 | MIT |
| pyparsing | 3.3.3 | MIT |
| python-dateutil | 2.9.0.post0 | Apache-2.0 / BSD-3-Clause (dual) |
| PyYAML | 6.0.4 | MIT |
| RapidFuzz | 3.14.7 | MIT |
| referencing | 0.37.0 | MIT |
| requests | 2.34.2 | Apache-2.0 |
| rpds-py | 2026.9.1 | MIT |
| ruamel.yaml | 0.19.1 | MIT |
| ruptures | 1.1.10 | BSD-2-Clause |
| scipy | 1.17.1 | BSD-3-Clause (wheel bundles BLAS/runtime libraries, see upstream) |
| six | 1.17.0 | MIT |
| sqlglot | 30.35.0 | MIT |
| tabulate | 0.10.0 | MIT |
| tqdm | 4.70.1 | MPL-2.0 AND MIT (weak copyleft, unmodified) |
| typing-inspection | 0.4.5 | MIT |
| typing_extensions | 4.16.0 | PSF-2.0 |
| tzlocal | 5.4.5 | MIT |
| urllib3 | 2.8.0 | MIT |
| zipp | 4.1.2 | MIT |

Findings:

- No GPL, AGPL, SSPL, BUSL or unknown license is in the closure.
- `certifi` and `tqdm` are MPL-2.0, a weak, file-level copyleft. They are used unmodified, only through an optional extra, and nothing is vendored. A redistributor that bundles them must keep their license texts.
- This project redistributes no third-party code. The wheel and sdist contain only this project's files plus `LICENSE` and `NOTICE`.
