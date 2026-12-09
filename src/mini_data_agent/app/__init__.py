"""Application layer over the accepted kernel (MDA-01 B).

One shared API serves the CLI and the Streamlit pages of the two reference
applications, Data Explorer and Trusted BI:

* ``workspace``: permission-gated open, summaries, operator semantic install;
* ``session``: the six read-only observation/metric calls, reusing the MCP
  tool service in-process (same gateway path, same evidence checks, no MCP SDK);
* ``analysis``: deterministic catalog, profile and relationship report;
* ``runner``: hybrid runs through the public CLI with explicit real/scripted
  labels, an egress opt-in and an attempt ledger;
* ``demo``: two synthetic sample domains shipped with the package.

Nothing here widens the gateway, the SQL allowlist or the data scope, and no
model can reach the import or semantic-install operations.
"""

from __future__ import annotations


class AppError(Exception):
    """Operator-facing refusal with a stable code and a safe message."""

    def __init__(self, code: str, safe_message: str) -> None:
        super().__init__(safe_message)
        self.code = code
        self.safe_message = safe_message


def package_version() -> str:
    import mini_data_agent

    return str(getattr(mini_data_agent, "__version__", "unknown"))
