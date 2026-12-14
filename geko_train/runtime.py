"""Access to the playable runtime (MVP/GEKO_PLAYABLE_MODEL) from the training code.

Training must featurize rows exactly like play time does, so it imports the runtime's own
row builders and feature functions instead of re-implementing them.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RUNTIME_ROOT = Path(os.environ.get("GEKO_RUNTIME_ROOT", REPO_ROOT / "MVP" / "GEKO_PLAYABLE_MODEL"))

if str(RUNTIME_ROOT) not in sys.path:
    sys.path.insert(0, str(RUNTIME_ROOT))

import playable_bridge_ai as bid_runtime  # noqa: E402
from BEST_CARD_PLAY import best_card_play as card_runtime  # noqa: E402

BID_LABELS = list(bid_runtime.ALL_BIDS)        # 38 calls: P, X, XX, 1C .. 7NT
CARD_LABELS = list(card_runtime.ALL_CARDS)      # 52 cards, clubs..spades, 2..A
BID_SCHEMA_VERSION = 2
BID_INPUT_DIM = len(bid_runtime.bid_feature_vector_v2({"seat_to_act": 1, "dealer": 1, "bid_prefix": [],
                                                        "hand_cards": [], "strategy_answers": []}))
CARD_INPUT_DIM = len(card_runtime.card_feature_vector({"seat_to_act": 1, "hand_cards": [], "play_prefix": []}))


def strategy_answers(profile: int):
    return bid_runtime.strategy_answers_for_profile(profile)


__all__ = [
    "BID_INPUT_DIM",
    "BID_LABELS",
    "BID_SCHEMA_VERSION",
    "CARD_INPUT_DIM",
    "CARD_LABELS",
    "RUNTIME_ROOT",
    "bid_runtime",
    "card_runtime",
    "strategy_answers",
]
