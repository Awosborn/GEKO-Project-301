"""Core bridge primitives shared by the 2/1 engine, data generation and evaluation.

Conventions match the playable runtime (MVP/GEKO_PLAYABLE_MODEL):
  * seats are 1..4 = North, East, South, West; partnerships are {1,3} (NS) and {2,4} (EW)
  * cards are rank+suit strings such as "AS", "10H", "2C"
  * calls are "P", "X", "XX" and contract bids "1C".."7NT"
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from functools import cached_property
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

SEATS = (1, 2, 3, 4)
SEAT_NAMES = {1: "N", 2: "E", 3: "S", 4: "W"}
SUITS = ("C", "D", "H", "S")  # ascending rank order
STRAINS = ("C", "D", "H", "S", "NT")
MAJORS = ("H", "S")
MINORS = ("C", "D")
RANKS = ("2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K", "A")
RANK_INDEX = {rank: i for i, rank in enumerate(RANKS)}
HCP = {"A": 4, "K": 3, "Q": 2, "J": 1}
ALL_CARDS = [f"{rank}{suit}" for suit in SUITS for rank in RANKS]
CONTRACT_BIDS = [f"{level}{strain}" for level in range(1, 8) for strain in STRAINS]
ALL_CALLS = ["P", "X", "XX", *CONTRACT_BIDS]
STRAIN_INDEX = {strain: i for i, strain in enumerate(STRAINS)}
GAME_LEVEL_BY_STRAIN = {"C": 5, "D": 5, "H": 4, "S": 4, "NT": 3}


# --------------------------------------------------------------------------- seats


def partner_of(seat: int) -> int:
    return ((seat + 1) % 4) + 1


def lho_of(seat: int) -> int:
    return (seat % 4) + 1


def rho_of(seat: int) -> int:
    return ((seat + 2) % 4) + 1


def side_of(seat: int) -> int:
    """0 = NS, 1 = EW."""
    return 0 if seat in (1, 3) else 1


def seat_after(dealer: int, n_calls: int) -> int:
    return ((dealer - 1 + n_calls) % 4) + 1


def dealer_for_board(board: int) -> int:
    return ((board - 1) % 4) + 1


_VUL_CYCLE = ["none", "NS", "EW", "both", "NS", "EW", "both", "none",
              "EW", "both", "none", "NS", "both", "none", "NS", "EW"]


def vulnerability_for_board(board: int) -> str:
    """Standard duplicate vulnerability rotation: 'none', 'NS', 'EW' or 'both'."""
    return _VUL_CYCLE[(board - 1) % 16]


def seat_vulnerable(vul: str, seat: int) -> bool:
    if vul == "both":
        return True
    if vul == "NS":
        return side_of(seat) == 0
    if vul == "EW":
        return side_of(seat) == 1
    return False


def vul_dict(vul: str) -> Dict[str, bool]:
    """Runtime-style vulnerability mapping {"1": bool, ...}."""
    return {str(seat): seat_vulnerable(vul, seat) for seat in SEATS}


# --------------------------------------------------------------------------- cards


def normalize_card(raw: object) -> str:
    token = str(raw).strip().upper() if raw is not None else ""
    if len(token) == 2 and token[0] == "T":
        return f"10{token[1]}"
    return token


def card_suit(card: str) -> str:
    return card[-1]


def card_rank(card: str) -> str:
    return card[:-1]


def sort_cards(cards: Iterable[str]) -> List[str]:
    order = {card: i for i, card in enumerate(ALL_CARDS)}
    return sorted((normalize_card(c) for c in cards), key=lambda c: order[c])


def deal_random(rng: random.Random) -> Dict[int, List[str]]:
    deck = list(ALL_CARDS)
    rng.shuffle(deck)
    return {seat: sort_cards(deck[(seat - 1) * 13: seat * 13]) for seat in SEATS}


def hands_to_pbn(hands: Mapping[int, Sequence[str]]) -> str:
    """PBN deal string starting from North: 'N:AKQ.xxx... ...'."""
    parts = []
    for seat in SEATS:
        by_suit = {s: [] for s in SUITS}
        for card in hands[seat]:
            by_suit[card_suit(card)].append(card_rank(card))
        holding = []
        for suit in ("S", "H", "D", "C"):
            ranks = sorted(by_suit[suit], key=lambda r: -RANK_INDEX[r])
            holding.append("".join("T" if r == "10" else r for r in ranks))
        parts.append(".".join(holding))
    return "N:" + " ".join(parts)


@dataclass(frozen=True)
class Hand:
    cards: Tuple[str, ...]

    @staticmethod
    def of(cards: Iterable[str]) -> "Hand":
        return Hand(tuple(sort_cards(cards)))

    @staticmethod
    def parse(text: str) -> "Hand":
        """Parse either 'AS KS 10H ...' or the compact 'S AKQ H J94 D T862 C K73' form."""
        tokens = text.replace(",", " ").split()
        if tokens and tokens[0].upper() in SUITS:
            # Suit letters are never ranks, so a one-letter suit token always starts a new suit.
            cards: List[str] = []
            suit: Optional[str] = None
            for token in tokens:
                up = token.upper()
                if up in SUITS:
                    suit = up
                    continue
                if suit is None:
                    raise ValueError(f"Cannot parse hand: {text!r}")
                for ch in up.replace("10", "T"):
                    if ch == "-":
                        continue
                    cards.append(f"{'10' if ch == 'T' else ch}{suit}")
            return Hand.of(cards)
        return Hand.of(normalize_card(t) for t in tokens)

    # ---- basic shape -----------------------------------------------------
    @cached_property
    def by_suit(self) -> Dict[str, List[str]]:
        out: Dict[str, List[str]] = {s: [] for s in SUITS}
        for card in self.cards:
            out[card_suit(card)].append(card_rank(card))
        for s in SUITS:
            out[s].sort(key=lambda r: -RANK_INDEX[r])
        return out

    def length(self, suit: str) -> int:
        return len(self.by_suit[suit])

    @cached_property
    def lengths(self) -> Dict[str, int]:
        return {s: len(self.by_suit[s]) for s in SUITS}

    @cached_property
    def shape(self) -> Tuple[int, ...]:
        return tuple(sorted(self.lengths.values(), reverse=True))

    @cached_property
    def hcp(self) -> int:
        return sum(HCP.get(card_rank(c), 0) for c in self.cards)

    def suit_hcp(self, suit: str) -> int:
        return sum(HCP.get(r, 0) for r in self.by_suit[suit])

    @cached_property
    def balanced(self) -> bool:
        return self.shape in {(4, 3, 3, 3), (4, 4, 3, 2), (5, 3, 3, 2)}

    @cached_property
    def semi_balanced(self) -> bool:
        return self.balanced or self.shape in {(5, 4, 2, 2), (6, 3, 2, 2)}

    def longest_suits(self) -> List[str]:
        best = max(self.lengths.values())
        return [s for s in SUITS if self.lengths[s] == best]

    def top_honors(self, suit: str, top: int = 3) -> int:
        """Count of honors among the top ``top`` ranks (A K Q J 10) held in ``suit``."""
        honors = ("A", "K", "Q", "J", "10")[:top]
        return sum(1 for r in self.by_suit[suit] if r in honors)

    def good_suit(self, suit: str) -> bool:
        """Two of the top three honors, or three of the top five."""
        return self.top_honors(suit, 3) >= 2 or self.top_honors(suit, 5) >= 3

    def decent_suit(self, suit: str) -> bool:
        """At least two of the top five honors (minimum for preempts / overcalls)."""
        return self.top_honors(suit, 5) >= 2

    def stopper(self, suit: str) -> bool:
        ranks = self.by_suit[suit]
        n = len(ranks)
        if "A" in ranks:
            return True
        if "K" in ranks and n >= 2:
            return True
        if "Q" in ranks and n >= 3:
            return True
        if "J" in ranks and n >= 4:
            return True
        return False

    # ---- point counts ----------------------------------------------------
    @cached_property
    def length_points(self) -> int:
        return sum(max(0, n - 4) for n in self.lengths.values())

    @cached_property
    def total_points(self) -> int:
        """HCP plus length points (opener-style evaluation)."""
        return self.hcp + self.length_points

    def dummy_points(self, trump: str) -> int:
        """HCP plus shortness points when raising partner's ``trump`` suit."""
        support = self.length(trump)
        if support < 3:
            return self.hcp
        bonus = 0
        for s in SUITS:
            if s == trump:
                continue
            n = self.length(s)
            if n == 0:
                bonus += 5 if support >= 4 else 3
            elif n == 1:
                bonus += 3 if support >= 4 else 2
            elif n == 2:
                bonus += 1
        return self.hcp + bonus

    @cached_property
    def rule_of_20(self) -> bool:
        lens = sorted(self.lengths.values(), reverse=True)
        return self.hcp + lens[0] + lens[1] >= 20

    @cached_property
    def quick_tricks(self) -> float:
        qt = 0.0
        for s in SUITS:
            r = self.by_suit[s][:2]
            if r[:2] == ["A", "K"]:
                qt += 2
            elif r[:2] == ["A", "Q"]:
                qt += 1.5
            elif r and r[0] == "A":
                qt += 1
            elif r[:2] == ["K", "Q"]:
                qt += 1
            elif r and r[0] == "K" and len(self.by_suit[s]) >= 2:
                qt += 0.5
        return qt

    def keycards(self, trump: str) -> int:
        """Roman Key Card count: four aces plus the trump king."""
        aces = sum(1 for s in SUITS if "A" in self.by_suit[s])
        return aces + (1 if "K" in self.by_suit[trump] else 0)

    def has_trump_queen(self, trump: str) -> bool:
        return "Q" in self.by_suit[trump]

    def __str__(self) -> str:  # compact "S AKQ H J94 D T862 C K73"
        parts = []
        for s in ("S", "H", "D", "C"):
            ranks = "".join("T" if r == "10" else r for r in self.by_suit[s]) or "-"
            parts.append(f"{s} {ranks}")
        return " ".join(parts)


# --------------------------------------------------------------------------- calls


def normalize_call(raw: object) -> str:
    token = str(raw).strip() if raw is not None else ""
    low = token.lower()
    if low in {"p", "pass"}:
        return "P"
    if low in {"x", "d", "dbl", "double"}:
        return "X"
    if low in {"xx", "r", "rdbl", "redouble"}:
        return "XX"
    up = token.upper()
    if len(up) == 2 and up[0] in "1234567" and up[1] == "N":
        return f"{up[0]}NT"
    return up


def is_contract(call: str) -> bool:
    return len(call) >= 2 and call[0] in "1234567" and call[1:] in STRAIN_INDEX


def bid_rank(call: str) -> int:
    return (int(call[0]) - 1) * 5 + STRAIN_INDEX[call[1:]]


def bid_of(level: int, strain: str) -> str:
    return f"{level}{strain}"


def cheapest_level(strain: str, over: Optional[str]) -> int:
    """Lowest level at which ``strain`` can be bid over contract ``over`` (None = unopened)."""
    if over is None:
        return 1
    level = int(over[0])
    return level if STRAIN_INDEX[strain] > STRAIN_INDEX[over[1:]] else level + 1


@dataclass
class Auction:
    dealer: int
    calls: List[str] = field(default_factory=list)

    def copy(self) -> "Auction":
        return Auction(self.dealer, list(self.calls))

    def seat_of(self, index: int) -> int:
        return seat_after(self.dealer, index)

    @property
    def next_seat(self) -> int:
        return seat_after(self.dealer, len(self.calls))

    def last_contract(self) -> Optional[Tuple[str, int, int]]:
        """(bid, index, seat) of the last contract bid, or None."""
        for i in range(len(self.calls) - 1, -1, -1):
            if is_contract(self.calls[i]):
                return self.calls[i], i, self.seat_of(i)
        return None

    def last_non_pass(self) -> Optional[Tuple[str, int, int]]:
        for i in range(len(self.calls) - 1, -1, -1):
            if self.calls[i] != "P":
                return self.calls[i], i, self.seat_of(i)
        return None

    def is_legal(self, call: str, seat: Optional[int] = None) -> bool:
        seat = self.next_seat if seat is None else seat
        if call == "P":
            return True
        last = self.last_contract()
        last_np = self.last_non_pass()
        if call == "X":
            return bool(last) and side_of(last[2]) != side_of(seat) and bool(last_np) and last_np[0] not in ("X", "XX")
        if call == "XX":
            return bool(last) and bool(last_np) and last_np[0] == "X" and side_of(last[2]) == side_of(seat)
        if not is_contract(call):
            return False
        return last is None or bid_rank(call) > bid_rank(last[0])

    def legal_calls(self) -> List[str]:
        return [c for c in ALL_CALLS if self.is_legal(c)]

    def is_complete(self) -> bool:
        c = self.calls
        if len(c) >= 4 and all(x == "P" for x in c[:4]) and not any(is_contract(x) for x in c):
            return True
        return any(is_contract(x) for x in c) and len(c) >= 4 and c[-3:] == ["P", "P", "P"]

    def append(self, call: str) -> None:
        call = normalize_call(call)
        if not self.is_legal(call):
            raise ValueError(f"Illegal call {call} after {' '.join(self.calls) or '(start)'}")
        self.calls.append(call)

    def final_contract(self) -> Optional["Contract"]:
        last = self.last_contract()
        if last is None:
            return None
        bid, index, seat = last
        strain = bid[1:]
        declarer = seat
        for i, call in enumerate(self.calls):
            if is_contract(call) and call[1:] == strain and side_of(self.seat_of(i)) == side_of(seat):
                declarer = self.seat_of(i)
                break
        after = self.calls[index + 1:]
        doubled = 2 if "XX" in after else 1 if "X" in after else 0
        return Contract(level=int(bid[0]), strain=strain, declarer=declarer, doubled=doubled)


@dataclass(frozen=True)
class Contract:
    level: int
    strain: str
    declarer: int
    doubled: int = 0  # 0, 1 (X) or 2 (XX)

    @property
    def dummy(self) -> int:
        return partner_of(self.declarer)

    @property
    def target(self) -> int:
        return self.level + 6

    def __str__(self) -> str:
        return f"{self.level}{self.strain}{'X' * self.doubled} by {SEAT_NAMES[self.declarer]}"

    def as_runtime(self) -> Dict[str, object]:
        return {"level": self.level, "strain": self.strain, "declarer": self.declarer,
                "dummy": self.dummy, "multiplier": "X" * self.doubled}


# --------------------------------------------------------------------------- scoring


def duplicate_score(level: int, strain: str, doubled: int, vulnerable: bool, tricks: int) -> int:
    """Duplicate score for the declaring side (negative when the contract fails)."""
    need = level + 6
    if tricks >= need:
        over = tricks - need
        per_trick = 30 if strain in ("H", "S", "NT") else 20
        trick_score = per_trick * level + (10 if strain == "NT" else 0)
        trick_score *= (1, 2, 4)[doubled]
        score = trick_score
        score += (500 if vulnerable else 300) if trick_score >= 100 else 50
        if level == 6:
            score += 750 if vulnerable else 500
        elif level == 7:
            score += 1500 if vulnerable else 1000
        if doubled == 1:
            score += 50
            score += over * (200 if vulnerable else 100)
        elif doubled == 2:
            score += 100
            score += over * (400 if vulnerable else 200)
        else:
            score += over * per_trick
        return score
    down = need - tricks
    if doubled == 0:
        return -down * (100 if vulnerable else 50)
    if vulnerable:
        penalty = 200 + (down - 1) * 300
    else:
        penalty = 100 + min(down - 1, 2) * 200 + max(0, down - 3) * 300
    return -penalty * (2 if doubled == 2 else 1)


_IMP_TABLE = [20, 50, 90, 130, 170, 220, 270, 320, 370, 430, 500, 600, 750, 900, 1100,
              1300, 1500, 1750, 2000, 2250, 2500, 3000, 3500, 4000]


def imps(diff: int) -> int:
    sign = 1 if diff >= 0 else -1
    a = abs(diff)
    n = 0
    for threshold in _IMP_TABLE:
        if a >= threshold:
            n += 1
        else:
            break
    return sign * n


def contract_score_ns(contract: Optional[Contract], tricks_table: Mapping[Tuple[str, int], int], vul: str) -> int:
    """NS-perspective score of ``contract`` using double-dummy tricks {(strain, declarer): tricks}."""
    if contract is None:
        return 0
    tricks = tricks_table[(contract.strain, contract.declarer)]
    score = duplicate_score(contract.level, contract.strain, contract.doubled,
                            seat_vulnerable(vul, contract.declarer), tricks)
    return score if side_of(contract.declarer) == 0 else -score
