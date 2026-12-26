"""``ballast bench`` and ``ballast tune``: what ballastd costs on this machine, and which settings
follow from that. Why: ``docs/decisions/0014-bench-and-tune.md``.

``measure`` takes figures, ``result`` keeps them, ``tune`` turns them into a proposal (pure),
``private`` is the daemon that is measured, and ``worker`` runs a benchmark for a daemon.
"""

GRACE_S = 30.0
"""How much longer than its time limit a benchmark may take that a daemon started, for the start
and the end of its process."""
