"""Intelligence & workflow layer: variance math, frozen snapshots, live summaries.

May call ``store/`` and ``config`` for persistence/settings — never the
interface layer, and never raw SQL (that belongs to ``store/``).
"""
