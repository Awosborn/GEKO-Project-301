import random

import pytest

from geko_train.bridge import (
    Auction,
    Hand,
    deal_random,
    duplicate_score,
    hands_to_pbn,
    imps,
    vulnerability_for_board,
)


@pytest.mark.parametrize(
    "level,strain,doubled,vul,tricks,expected",
    [
        (4, "S", 0, False, 10, 420),
        (4, "S", 0, True, 10, 620),
        (3, "NT", 0, False, 9, 400),
        (3, "NT", 0, True, 10, 630),
        (1, "NT", 0, False, 8, 120),
        (2, "C", 0, False, 8, 90),
        (4, "S", 1, True, 8, -500),
        (4, "S", 1, False, 8, -300),
        (3, "NT", 1, False, 5, -800),
        (7, "NT", 0, True, 13, 2220),
        (6, "S", 0, False, 12, 980),
        (2, "H", 1, False, 8, 470),
        (1, "S", 2, False, 7, 520),
        (4, "H", 0, False, 7, -150),
    ],
)
def test_duplicate_score(level, strain, doubled, vul, tricks, expected):
    assert duplicate_score(level, strain, doubled, vul, tricks) == expected


@pytest.mark.parametrize("diff,expected", [(0, 0), (10, 0), (20, 1), (470, 10), (-1440, -16), (-1500, -17), (4000, 24)])
def test_imps(diff, expected):
    assert imps(diff) == expected


def test_hand_parse_and_eval():
    h = Hand.parse("S AK3 H KJ4 D Q1073 C A52")
    assert h.hcp == 17 and h.balanced and h.length("D") == 4
    assert Hand.parse("S AKQ H J94 D T862 C K73").hcp == 13
    assert h.stopper("S") and h.stopper("C")


def test_auction_legality_and_contract():
    a = Auction(1)
    for call in ["1S", "P", "2C", "X", "XX", "P", "2S", "P", "4S", "P", "P", "P"]:
        a.append(call)
    assert a.is_complete()
    c = a.final_contract()
    assert (c.level, c.strain, c.declarer, c.doubled) == (4, "S", 1, 0)
    b = Auction(1)
    b.append("1H")
    assert not b.is_legal("XX")
    assert not b.is_legal("1C")
    assert b.is_legal("X")


def test_passout_and_vulnerability():
    a = Auction(2, ["P", "P", "P", "P"])
    assert a.is_complete() and a.final_contract() is None
    assert [vulnerability_for_board(b) for b in (1, 2, 3, 4, 5)] == ["none", "NS", "EW", "both", "NS"]


def test_random_deal_and_pbn():
    hands = deal_random(random.Random(1))
    assert sum(len(c) for c in hands.values()) == 52
    assert len({c for cards in hands.values() for c in cards}) == 52
    pbn = hands_to_pbn(hands)
    assert pbn.startswith("N:") and pbn.count(".") == 12
