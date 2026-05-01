"""Textbook core 2/1 sequences and robustness checks for the rules engine."""

import random

import pytest

from geko_train.bridge import Auction, Hand, deal_random, dealer_for_board, vulnerability_for_board
from geko_train.engine import AuctionView, EngineConfig, TwoOverOneEngine

ENGINE = TwoOverOneEngine()


def call_for(hand: str, calls, dealer: int = 1, vul: str = "none", engine=ENGINE) -> str:
    return engine.choose(Hand.parse(hand), Auction(dealer, list(calls)), vul).call


# --------------------------------------------------------------------------- openings
@pytest.mark.parametrize(
    "hand,expected",
    [
        ("S AK3 H KJ4 D Q1073 C A52", "1NT"),          # 17 balanced
        ("S AKQ4 H AKJ D AQ5 C KQ2", "2C"),            # 28: strong 2C
        ("S AK4 H KQ3 D AQ52 C Q63", "2NT"),           # 20 balanced
        ("S KQ874 H AJ5 D K62 C 64", "1S"),            # 5-card major
        ("S KJ73 H AQ84 D K62 C 64", "1D"),            # 4-4-3-2: 1D
        ("S KJ7 H AQ8 D 62 C K6432", "1C"),            # longer minor
        ("S 84 H KQJ873 D 862 C 64", "2H"),            # weak two
        ("S 84 H 7 D KQJ8732 C 643", "3D"),            # 7-card preempt
        ("S 843 H 72 D Q862 C J643", "P"),
    ],
)
def test_openings(hand, expected):
    assert call_for(hand, []) == expected


# --------------------------------------------------------------------------- responses
@pytest.mark.parametrize(
    "calls,hand,expected",
    [
        (["1S", "P"], "S 5 H K74 D AQ5 C KJ8632", "2C"),       # 2/1 game force
        (["1S", "P"], "S 4 H KJ5 D Q8742 C J963", "1NT"),      # forcing 1NT
        (["1H", "P"], "S A4 H KQ73 D K852 C Q64", "2NT"),      # Jacoby 2NT
        (["1H", "P"], "S 84 H KJ73 D A862 C Q64", "3H"),       # limit raise
        (["1S", "P"], "S Q84 H 73 D K862 C J643", "2S"),       # simple raise
        (["1C", "P"], "S KJ73 H AQ84 D 862 C 64", "1H"),       # 4-4 majors: hearts first
        (["1NT", "P"], "S KJ73 H 84 D A862 C Q64", "2C"),      # Stayman
        (["1NT", "P"], "S 84 H KJ873 D 862 C Q64", "2D"),      # transfer to hearts
        (["1NT", "P"], "S Q8 H K73 D 862 C Q9643", "P"),       # 7 HCP: pass
        (["2C", "P"], "S 843 H 72 D Q862 C J643", "2D"),       # waiting
    ],
)
def test_responses(calls, hand, expected):
    assert call_for(hand, calls) == expected


# --------------------------------------------------------------------------- opener continuations
@pytest.mark.parametrize(
    "calls,hand,expected",
    [
        (["1NT", "P", "2D", "P"], "S AK3 H KJ4 D Q1073 C A52", "2H"),    # complete transfer
        (["1NT", "P", "2C", "P"], "S AK3 H KJ42 D Q107 C A52", "2H"),    # Stayman reply
        (["1NT", "P", "2C", "P"], "S AK3 H KJ4 D Q1072 C A52", "2D"),    # no major
        (["1D", "P", "1H", "P"], "S KJ73 H 84 D AQ62 C K64", "1S"),      # up the line
        (["1S", "P", "2C", "P"], "S AQJ543 H 7 D T64 C AQ", "2S"),       # 2/1: six-card suit
        (["1S", "P", "1NT", "P"], "S AQJ54 H K7 D T64 C A92", "2C"),     # forcing 1NT: 3-card minor
        (["1H", "P", "2NT", "P"], "S A4 H KQJ73 D K82 C Q64", "3NT"),    # Jacoby: 15-17
        (["1H", "P", "2NT", "P"], "S 4 H KQJ73 D K982 C A64", "3S"),     # Jacoby: shortness
    ],
)
def test_opener_continuations(calls, hand, expected):
    assert call_for(hand, calls) == expected


# --------------------------------------------------------------------------- competition
@pytest.mark.parametrize(
    "calls,dealer,hand,expected",
    [
        (["1C", "1S"], 1, "S 84 H KJ73 D A862 C 964", "X"),            # negative double
        (["1H"], 1, "S KQ73 H 4 D AJ62 C K863", "X"),                  # takeout double
        (["1D"], 1, "S KQJ74 H 84 D 62 C A963", "1S"),                 # overcall
        (["1D"], 1, "S KQ4 H A84 D KJ2 C Q963", "1NT"),                # 1NT overcall
    ],
)
def test_competition(calls, dealer, hand, expected):
    assert call_for(hand, calls, dealer=dealer) == expected


# --------------------------------------------------------------------------- slam and conventions
def test_rkcb_reply_after_jacoby():
    calls = ["1H", "P", "2NT", "P", "3NT", "P", "4NT", "P"]
    view = AuctionView(Auction(1, calls))
    assert view.infos[6].tag == "rkcb" and view.infos[6].agrees == "H"
    # Opener holds SA + HK and the queen: 2 keycards with the queen -> 5S.
    assert call_for("S A4 H KQJ73 D K82 C Q64", calls) == "5S"


def test_interpretation_tags():
    view = AuctionView(Auction(1, ["1S", "P", "2C", "P", "2S", "P"]))
    tags = [i.tag for i in view.infos]
    assert tags[0] == "open1" and tags[2] == "2over1"
    assert view.game_forcing[0] is True
    view = AuctionView(Auction(1, ["1NT", "P", "2D", "P", "2H"]))
    assert view.infos[2].tag == "transfer" and view.infos[4].tag == "transfer_accept"


def test_conventions_can_be_switched_off():
    natural = TwoOverOneEngine(EngineConfig(stayman=False, jacoby_transfers=False))
    assert call_for("S 84 H KJ873 D 862 C Q64", ["1NT", "P"], engine=natural) != "2D"


def test_never_illegal_and_always_finishes():
    rng = random.Random(123)
    for board in range(1, 501):
        hands = {s: Hand.of(c) for s, c in deal_random(rng).items()}
        decisions = ENGINE.bid_deal(hands, dealer_for_board(board), vulnerability_for_board(board))
        auction = Auction(dealer_for_board(board))
        for d in decisions:
            auction.append(d.call)  # raises on an illegal call
        assert auction.is_complete()
        assert all(d.reason != "auction length cap" for d in decisions)
