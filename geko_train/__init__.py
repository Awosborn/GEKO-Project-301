"""GEKO v2 training package: 2/1 rules engine, double-dummy data generation, training and evaluation.

The playable runtime (``MVP/GEKO_PLAYABLE_MODEL``) stays the single source of truth for
model input features; training imports them through :mod:`geko_train.runtime` so a trained
model always sees exactly the same inputs at play time.
"""

__version__ = "2.0.0.dev0"
