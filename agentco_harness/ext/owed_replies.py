"""Extension module: importing it registers the ``owed-replies`` executor backend.

Add ``agentco_harness.ext.owed_replies`` to ``extensions:`` in the node config
(`docs/owed-replies.md`). The backend works the step beads of the two owed-reply ASOPs.
"""

from ..backends import register_executor_backend
from ..owed import BACKEND, execute

# No route check at dispatch: most steps are local. The one model call checks egress itself.
register_executor_backend(BACKEND, execute, route="NATIVE", egress_checked=False)
