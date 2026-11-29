"""clause: resolution-rules tooling for prediction markets.

    from clause import Clause
    c = Clause()
    c.check("kalshi:TICKER", "polyus:slug")["verdict"]   # "SAFE" or "NOT_SAFE"
"""

__version__ = "0.2.0"
SCHEMA_VERSION = 1  # bumped only on breaking changes to the --json shapes described in schema.json

from .models import ClauseError  # noqa: E402
from .api import Clause  # noqa: E402

__all__ = ["Clause", "ClauseError", "SCHEMA_VERSION", "__version__"]
