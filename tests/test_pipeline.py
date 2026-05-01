"""Data generation, training, export and runtime loading (small and CPU-only)."""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from geko_train.bridge import Auction, Hand, deal_random
from geko_train.datagen import iter_jsonl_gz, run_datagen, shard_paths
from geko_train.engine import TwoOverOneEngine
from geko_train.runtime import BID_INPUT_DIM, BID_LABELS, CARD_LABELS, bid_runtime, card_runtime


# --------------------------------------------------------------------------- runtime fixes
def test_runtime_legal_bids_match_engine_for_every_dealer():
    engine = TwoOverOneEngine()
    rng = random.Random(11)
    checked = 0
    for dealer in (1, 2, 3, 4):
        for _ in range(25):
            hands = {s: Hand.of(c) for s, c in deal_random(rng).items()}
            calls = [d.call for d in engine.bid_deal(hands, dealer, "None")]
            for i in range(len(calls)):
                auction = Auction(dealer, calls[:i])
                runtime = bid_runtime.legal_bids(seat_to_act=auction.next_seat, bid_prefix=calls[:i])
                assert set(runtime) == set(auction.legal_calls()), (dealer, calls[:i])
                checked += 1
    assert checked > 500


def test_runtime_double_legality_with_east_dealing():
    # East deals and opens 1S; South (an opponent) may double, West (partner) may not.
    assert bid_runtime.is_legal_bid("X", seat_to_act=3, bid_prefix=["1S"])
    assert not bid_runtime.is_legal_bid("X", seat_to_act=4, bid_prefix=["1S", "P"])
    assert bid_runtime.is_legal_bid("XX", seat_to_act=4, bid_prefix=["1S", "X"])


def test_one_nt_guardrail_only_applies_to_openings():
    answers = bid_runtime.strategy_answers_for_profile(31)
    eight_count = ["AS", "5S", "4S", "KH", "8H", "3H", "QD", "7D", "6D", "2D", "9C", "4C", "3C"]
    ok, _ = bid_runtime.bid_follows_strategy("1NT", eight_count, answers, seat=3, is_opening_bid=False)
    assert ok  # forcing-1NT response with 8 HCP is fine
    ok, _ = bid_runtime.bid_follows_strategy("1NT", eight_count, answers, seat=3, is_opening_bid=True)
    assert not ok


def test_profile_31_is_core_two_over_one():
    names = [p["name"] for p in bid_runtime.load_strategy_profiles()]
    assert names[30] == "GEKO Core 2/1"
    assert len(bid_runtime.strategy_answers_for_profile(31)) == bid_runtime.STRATEGY_ANSWER_COUNT


def test_bid_feature_v2_encodes_history_relative_to_actor():
    base = {"dealer": 1, "hand_cards": [], "strategy_answers": []}
    row = dict(base, seat_to_act=3, bid_prefix=["1S", "P"])  # partner opened 1S, RHO passed
    vec = bid_runtime.bid_feature_vector_v2(row)
    assert len(vec) == BID_INPUT_DIM
    hist = vec[len(bid_runtime.bid_feature_vector(row)):]
    n = len(BID_LABELS)
    one_spade = BID_LABELS.index("1S")
    assert hist[2 * n + one_spade] == 1.0      # partner (relative 2) bid 1S
    assert hist[3 * n + BID_LABELS.index("P")] == 1.0  # RHO passed
    assert sum(hist[:4 * n]) == 2.0
    opener = hist[4 * n + 4 * (n + 1): 4 * n + 4 * (n + 1) + 5]
    assert opener == [0.0, 0.0, 0.0, 1.0, 0.0]  # opener = partner


# --------------------------------------------------------------------------- data generation
@pytest.fixture(scope="module")
def tiny_data(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("data")
    run_datagen(out, 6, seed=3, shard_size=3, workers=1, card_fraction=1.0, rollout_points=2,
                max_candidates=4, log=lambda *_: None)
    return out


def test_datagen_rows_are_consistent(tiny_data):
    manifest = json.loads((tiny_data / "manifest.json").read_text())
    assert manifest["totals"]["deals"] == 6
    deals = list(iter_jsonl_gz(shard_paths(tiny_data, "deals")))
    bids = list(iter_jsonl_gz(shard_paths(tiny_data, "bid")))
    cards = list(iter_jsonl_gz(shard_paths(tiny_data, "card")))
    assert len(deals) == 6 and bids and cards
    for row in bids:
        assert row["label"] in Auction(row["dealer"], row["prefix"]).legal_calls()
        if "rollout" in row:
            assert row["rollout"]["calls"][0] == row["label"] and row["rollout"]["imps"][0] == 0
    assert any("rollout" in row for row in bids)
    for row in cards:
        legal = card_runtime.legal_cards(hand_cards=row["hand_cards"],
                                         trick_cards=card_runtime.current_trick_cards_from_play_prefix(row["play_prefix"]))
        assert set(row["card_values"]) == set(legal)
        assert all(0 <= v <= 13 for v in row["card_values"].values())


def test_datagen_resumes_without_redoing_shards(tiny_data):
    before = {p.name: p.stat().st_mtime for p in (tiny_data / "shards").glob("*.gz")}
    run_datagen(tiny_data, 6, seed=3, shard_size=3, workers=1, card_fraction=1.0, rollout_points=2,
                max_candidates=4, log=lambda *_: None)
    after = {p.name: p.stat().st_mtime for p in (tiny_data / "shards").glob("*.gz")}
    assert before == after


# --------------------------------------------------------------------------- training and export
def test_train_export_and_load_in_runtime(tiny_data, tmp_path):
    from geko_train.train import TrainConfig, train_bid, train_card

    cfg = TrainConfig(hidden_dim=32, batch_size=64, epochs_a=1, epochs_b=1, workers=1, device="cpu")
    bid_result = train_bid(tiny_data, tmp_path / "bid", cfg, log=lambda *_: None)
    card_result = train_card(tiny_data, tmp_path / "card", TrainConfig(hidden_dim=32, batch_size=64, epochs_a=1,
                                                                       epochs_b=0, workers=1, device="cpu"),
                             log=lambda *_: None)
    assert bid_result["best_epoch"] in (1, 2) and card_result["best_epoch"] == 1

    config = json.loads((tmp_path / "bid" / "bid_feature_config.json").read_text())
    assert config["schema_version"] == 2 and config["uses_hard_bidding_guardrails"] is False

    model = bid_runtime.BiddingModel(tmp_path / "bid")
    assert model.schema_version == 2 and model.label_vocab == BID_LABELS
    result = model.predict(seat_to_act=2, hand_cards=card_runtime.ALL_CARDS[:13], bid_prefix=["1S"], dealer=1,
                           vulnerability={}, strategy_answers=bid_runtime.strategy_answers_for_profile(31), top_k=3)
    assert result["recommended_bid"] in bid_runtime.legal_bids(seat_to_act=2, bid_prefix=["1S"])

    card_model = card_runtime.BestCardPlayModel(tmp_path / "card")
    assert card_model.label_vocab == CARD_LABELS
    hand = ["AS", "KS", "2H", "3H", "4H", "5D", "6D", "7D", "8C", "9C", "10C", "JC", "QC"]
    pick = card_model.predict(seat_to_act=2, hand_cards=hand, play_prefix=[{"player": 1, "card": "4S"}],
                              derived_contract={"level": 3, "strain": "NT", "declarer": 4, "dummy": 2},
                              visible_dummy_hand=hand, vulnerability={}, top_k=1)
    assert pick["recommended_card"] in ("AS", "KS")  # must follow suit


def test_v1_models_still_load():
    model = bid_runtime.BiddingModel(bid_runtime.V1_BID_MODEL_DIR)
    assert model.schema_version == 1 and model.use_guardrails
