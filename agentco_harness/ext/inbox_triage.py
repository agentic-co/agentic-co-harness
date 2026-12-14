"""Extension module: importing it registers the ``inbox_triage`` cycle handler.

Add ``agentco_harness.ext.inbox_triage`` to ``extensions:`` in the node config.
"""

from ..inbox.handler import register

register()
