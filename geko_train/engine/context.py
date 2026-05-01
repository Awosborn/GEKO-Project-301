"""Auction interpretation for the core 2/1 system.

``AuctionView`` walks an auction call by call and records what each call *showed*
(tag, natural suit, minimum length, HCP range, forcing status). The bidding engine
uses the view to read partner's hand and to know which conventional situation it is in.

The interpretation deliberately mirrors the decisions in ``engine.py``: the engine bids
what this file says the call means, so partner reads it correctly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from ..bridge import (
    MAJORS,
    MINORS,
    SEATS,
    STRAIN_INDEX,
    SUITS,
    Auction,
    bid_rank,
    cheapest_level,
    is_contract,
    partner_of,
    side_of,
)
from .config import EngineConfig

GAME_LEVEL = {"C": 5, "D": 5, "H": 4, "S": 4, "NT": 3}

# Tags for artificial calls: they do not promise length in the named strain.
ARTIFICIAL_TAGS = {
    "open2c", "waiting", "stayman", "stayman_resp", "transfer", "transfer_accept",
    "jacoby2nt", "shortness", "rkcb", "rkcb_resp", "nmf", "fsf", "takeout_x",
    "negative_x", "redouble", "cue", "quant", "penalty_x", "x_generic",
}


@dataclass
class CallInfo:
    index: int
    seat: int
    call: str
    tag: str = "natural"
    suit: Optional[str] = None  # strain shown naturally ("NT" for notrump)
    length: int = 0             # minimum length promised in ``suit``
    min_hcp: int = 0
    max_hcp: int = 37
    forcing: bool = False
    game_forcing: bool = False
    agrees: Optional[str] = None  # trump suit agreed by this call
    extra: Dict[str, object] = field(default_factory=dict)

    @property
    def artificial(self) -> bool:
        return self.tag in ARTIFICIAL_TAGS


@dataclass
class SeatSummary:
    min_hcp: int = 0
    max_hcp: int = 37
    lengths: Dict[str, int] = field(default_factory=lambda: {s: 0 for s in SUITS})
    natural_suits: List[str] = field(default_factory=list)  # in bidding order
    bid_nt: bool = False

    def estimate_hcp(self) -> int:
        """Conservative point estimate: wide ranges are usually near their bottom."""
        if self.max_hcp - self.min_hcp > 6:
            return self.min_hcp + 3
        return (self.min_hcp + self.max_hcp) // 2


class AuctionView:
    def __init__(self, auction: Auction, config: Optional[EngineConfig] = None) -> None:
        self.auction = auction
        self.config = config or EngineConfig()
        self.infos: List[CallInfo] = []
        self.seats: Dict[int, SeatSummary] = {s: SeatSummary() for s in SEATS}
        self.game_forcing = {0: False, 1: False}
        self.agreed: Dict[int, Optional[str]] = {0: None, 1: None}
        self.rkcb_asked = {0: False, 1: False}
        for index, call in enumerate(auction.calls):
            info = self._classify(index, auction.seat_of(index), call)
            self._record(info)

    # ------------------------------------------------------------------ helpers
    def calls_by(self, seat: int) -> List[CallInfo]:
        return [i for i in self.infos if i.seat == seat]

    def non_pass_by(self, seat: int) -> List[CallInfo]:
        return [i for i in self.infos if i.seat == seat and i.call != "P"]

    def last_by(self, seat: int) -> Optional[CallInfo]:
        calls = self.calls_by(seat)
        return calls[-1] if calls else None

    def last_non_pass_by(self, seat: int) -> Optional[CallInfo]:
        calls = self.non_pass_by(seat)
        return calls[-1] if calls else None

    def opening(self) -> Optional[CallInfo]:
        for info in self.infos:
            if is_contract(info.call):
                return info
        return None

    def side_contracts(self, side: int) -> List[CallInfo]:
        return [i for i in self.infos if is_contract(i.call) and side_of(i.seat) == side]

    def opponents_bid(self, side: int) -> bool:
        return any(i.call != "P" for i in self.infos if side_of(i.seat) != side)

    def opponent_suits(self, side: int) -> List[str]:
        out: List[str] = []
        for i in self.infos:
            if side_of(i.seat) != side and i.suit in SUITS and not i.artificial and i.suit not in out:
                out.append(i.suit)
        return out

    def natural_suits_of_side(self, side: int) -> List[str]:
        out: List[str] = []
        for i in self.infos:
            if side_of(i.seat) == side and i.suit in SUITS and not i.artificial and i.suit not in out:
                out.append(i.suit)
        return out

    # ------------------------------------------------------------------ recording
    def _record(self, info: CallInfo) -> None:
        self.infos.append(info)
        summary = self.seats[info.seat]
        lo, hi = max(summary.min_hcp, info.min_hcp), min(summary.max_hcp, info.max_hcp)
        if lo <= hi:
            summary.min_hcp, summary.max_hcp = lo, hi
        else:  # contradictory information: trust the newest call
            summary.min_hcp, summary.max_hcp = info.min_hcp, info.max_hcp
        if info.suit in SUITS and not info.artificial and info.length:
            previous = summary.lengths[info.suit]
            # Rebidding a suit shows extra length.
            summary.lengths[info.suit] = max(info.length, previous + 1 if previous else info.length)
            if info.suit not in summary.natural_suits:
                summary.natural_suits.append(info.suit)
        if info.suit == "NT" and not info.artificial:
            summary.bid_nt = True
        side = side_of(info.seat)
        if info.game_forcing:
            self.game_forcing[side] = True
        if info.agrees:
            self.agreed[side] = info.agrees
        if info.tag == "rkcb":
            self.rkcb_asked[side] = True

    # ------------------------------------------------------------------ classification
    def _classify(self, index: int, seat: int, call: str) -> CallInfo:
        info = CallInfo(index=index, seat=seat, call=call)
        cfg = self.config
        side = side_of(seat)
        partner = partner_of(seat)
        opening = self.opening()
        prior = self.infos
        last_contract = next((i for i in reversed(prior) if is_contract(i.call)), None)
        partner_last = next((i for i in reversed(prior) if i.seat == partner), None)
        partner_last_np = next((i for i in reversed(prior) if i.seat == partner and i.call != "P"), None)
        my_prior_np = [i for i in prior if i.seat == seat and i.call != "P"]
        rho_last = prior[-1] if prior else None
        uncontested = not self.opponents_bid(side)

        if call == "P":
            info.tag = "pass"
            if opening is None:
                info.max_hcp = 12
            elif (opening.seat == partner and not my_prior_np and uncontested
                  and opening.tag in ("open1",) and partner_last is opening):
                info.max_hcp = 5
            return info

        # ---------------------------------------------------------------- openings
        if opening is None:
            return self._classify_opening(info, cfg)

        level = int(call[0]) if is_contract(call) else 0
        strain = call[1:] if is_contract(call) else None

        # ---------------------------------------------------------------- slam conventions
        agreed = self.agreed[side] or self._implicit_agreement(side)
        if call == "4NT" and cfg.rkcb and agreed in SUITS and not self.rkcb_asked[side]:
            info.tag, info.agrees, info.forcing = "rkcb", agreed, True
            return info
        if (partner_last_np is not None and partner_last_np.tag == "rkcb" and partner_last is partner_last_np
                and call in ("5C", "5D", "5H", "5S")):
            info.tag, info.forcing = "rkcb_resp", False
            info.extra["keycards"] = {"5C": (1, 4), "5D": (0, 3), "5H": (2,), "5S": (2,)}[call]
            info.extra["queen"] = call == "5S"
            return info
        if call == "4NT" and partner_last_np is not None and partner_last_np.suit == "NT" and agreed is None:
            info.tag = "quant"
            info.suit = "NT"
            return info

        # ---------------------------------------------------------------- our side opened
        if side_of(opening.seat) == side:
            if opening.seat == partner and not my_prior_np:
                return self._classify_response(info, opening, rho_last, cfg)
            if opening.seat == seat and len(my_prior_np) == 1 and partner_last_np is not None:
                result = self._classify_opener_rebid(info, opening, partner_last_np, cfg)
                if result is not None:
                    return result
            result = self._classify_later_conventions(info, side, opening, partner_last_np, cfg)
            if result is not None:
                return result
            return self._classify_natural(info, side, last_contract)

        # ---------------------------------------------------------------- opponents opened
        if not my_prior_np and (partner_last_np is None):
            return self._classify_overcall(info, opening, last_contract)
        if not my_prior_np and partner_last_np is not None:
            return self._classify_advance(info, partner_last_np, last_contract)
        return self._classify_natural(info, side, last_contract)

    def _implicit_agreement(self, side: int) -> Optional[str]:
        """A suit bid naturally by both partners is agreed."""
        seats = [s for s in SEATS if side_of(s) == side]
        a, b = (self.seats[s] for s in seats)
        common = [s for s in a.natural_suits if s in b.natural_suits]
        if not common:
            return None
        majors = [s for s in common if s in MAJORS]
        return (majors or common)[-1]

    def _classify_opening(self, info: CallInfo, cfg: EngineConfig) -> CallInfo:
        call = info.call
        if call == "X" or call == "XX" or not is_contract(call):
            info.tag = "natural"
            return info
        level, strain = int(call[0]), call[1:]
        if call == "1NT":
            info.tag, info.suit, info.min_hcp, info.max_hcp = "open1nt", "NT", 15, 17
        elif call == "2NT":
            info.tag, info.suit, info.min_hcp, info.max_hcp = "open2nt", "NT", 20, 21
        elif call == "2C" and cfg.strong_2c:
            info.tag, info.min_hcp, info.forcing, info.game_forcing = "open2c", 22, True, True
        elif level == 2 and strain in ("D", "H", "S") and cfg.weak_twos:
            info.tag, info.suit, info.length, info.min_hcp, info.max_hcp = "weak2", strain, 6, 5, 10
        elif level == 1 and strain in SUITS:
            info.tag, info.suit, info.min_hcp, info.max_hcp = "open1", strain, 10, 21
            info.length = 5 if strain in MAJORS else 3
        elif level >= 3 and strain in SUITS:
            info.tag, info.suit, info.min_hcp, info.max_hcp = "preempt", strain, 5, 10
            info.length = 7 if level == 3 else 8
        else:
            info.tag, info.suit, info.min_hcp = "natural", strain, 20
        return info

    def _classify_response(self, info: CallInfo, opening: CallInfo, rho_last: Optional[CallInfo],
                           cfg: EngineConfig) -> CallInfo:
        call = info.call
        open_suit = opening.suit
        contested = rho_last is not None and rho_last.call != "P"
        level = int(call[0]) if is_contract(call) else 0
        strain = call[1:] if is_contract(call) else None

        if opening.tag == "open1nt" and not contested:
            if call == "2C" and cfg.stayman:
                info.tag, info.min_hcp, info.forcing = "stayman", 8, True
            elif call in ("2D", "2H") and cfg.jacoby_transfers:
                target = "H" if call == "2D" else "S"
                info.tag, info.forcing = "transfer", True
                info.extra["target"] = target
                self._note_length_later(info, target, 5)
            elif call == "2NT":
                info.tag, info.suit, info.min_hcp, info.max_hcp = "natural", "NT", 8, 9
            elif call == "3NT":
                info.tag, info.suit, info.min_hcp, info.max_hcp = "natural", "NT", 10, 15
            elif call == "4NT":
                info.tag, info.suit, info.min_hcp, info.max_hcp = "quant", "NT", 16, 17
            elif strain in SUITS:
                info.tag, info.suit, info.length = "natural", strain, 6
                info.min_hcp = 0 if level == 2 else 10
            return info
        if opening.tag == "open2nt" and not contested:
            if call == "3C" and cfg.stayman:
                info.tag, info.min_hcp, info.forcing = "stayman", 4, True
            elif call in ("3D", "3H") and cfg.jacoby_transfers:
                target = "H" if call == "3D" else "S"
                info.tag, info.forcing = "transfer", True
                info.extra["target"] = target
                self._note_length_later(info, target, 5)
            elif call == "3NT":
                info.tag, info.suit, info.min_hcp, info.max_hcp = "natural", "NT", 4, 10
            elif strain in SUITS:
                info.tag, info.suit, info.length, info.min_hcp = "natural", strain, 6, 4
            return info
        if opening.tag == "open2c" and not contested:
            if call == "2D":
                info.tag, info.forcing = "waiting", True
            elif call == "2NT":
                info.tag, info.suit, info.min_hcp = "natural", "NT", 8
            elif strain in SUITS:
                info.tag, info.suit, info.length, info.min_hcp = "positive", strain, 5, 8
            return info
        if opening.tag in ("weak2", "preempt"):
            if strain == open_suit:
                info.tag, info.suit, info.agrees, info.length = "raise", strain, strain, 3
            elif strain == "NT":
                info.tag, info.suit, info.min_hcp = "natural", "NT", 15
            elif strain in SUITS:
                info.tag, info.suit, info.length, info.min_hcp, info.forcing = "natural", strain, 5, 14, True
            return info

        # Partner opened one of a suit.
        if contested:
            return self._classify_contested_response(info, opening, rho_last, cfg)
        if strain == open_suit:
            if level == 2:
                info.tag, info.min_hcp, info.max_hcp = "raise", 6, 10
            elif level == 3:
                info.tag, info.min_hcp, info.max_hcp = "limit_raise", 10, 12
            else:
                info.tag, info.min_hcp, info.max_hcp = "preempt_raise", 0, 9
            info.suit, info.agrees = strain, strain
            info.length = 3 if open_suit in MAJORS else (4 if open_suit == "D" else 5)
            return info
        if open_suit in MAJORS:
            if call == "2NT" and cfg.jacoby_2nt:
                info.tag, info.agrees, info.min_hcp = "jacoby2nt", open_suit, 13
                info.forcing = info.game_forcing = True
                info.length = 4
                info.suit = None
                info.extra["support"] = open_suit
                return info
            if call == "1NT" and cfg.forcing_1nt:
                info.tag, info.suit, info.min_hcp, info.max_hcp, info.forcing = "forcing1nt", "NT", 6, 12, True
                return info
            if call == "1S" and open_suit == "H":
                info.tag, info.suit, info.length, info.min_hcp, info.forcing = "new_suit", "S", 4, 6, True
                return info
            if level == 2 and strain in SUITS and STRAIN_INDEX[strain] < STRAIN_INDEX[open_suit]:
                info.tag, info.suit = "2over1", strain
                info.length = 5 if strain == "H" else (3 if strain == "C" else 4)
                info.min_hcp = 13 if cfg.two_over_one_gf else 10
                info.forcing = True
                info.game_forcing = cfg.two_over_one_gf
                return info
        else:  # minor opening
            if level == 1 and strain in SUITS:
                info.tag, info.suit, info.length, info.min_hcp, info.forcing = "new_suit", strain, 4, 6, True
                return info
            if call == "1NT":
                info.tag, info.suit, info.min_hcp, info.max_hcp = "natural", "NT", 6, 10
                return info
            if call == "2NT":
                info.tag, info.suit, info.min_hcp, info.max_hcp = "natural", "NT", 11, 12
                return info
            if call == "3NT":
                info.tag, info.suit, info.min_hcp, info.max_hcp = "natural", "NT", 13, 15
                return info
            if call == "2C" and open_suit == "D":
                info.tag, info.suit, info.length = "2over1", "C", 4
                info.min_hcp = 13 if cfg.two_over_one_gf else 10
                info.forcing, info.game_forcing = True, cfg.two_over_one_gf
                return info
        if strain in SUITS:
            info.tag, info.suit, info.length, info.min_hcp, info.forcing = "jump_shift", strain, 5, 17, True
            info.game_forcing = True
            return info
        if strain == "NT":
            info.tag, info.suit = "natural", "NT"
            info.min_hcp = {1: 6, 2: 11, 3: 13}.get(level, 13)
            return info
        return info

    def _classify_contested_response(self, info: CallInfo, opening: CallInfo, rho_last: CallInfo,
                                     cfg: EngineConfig) -> CallInfo:
        call = info.call
        open_suit = opening.suit
        level = int(call[0]) if is_contract(call) else 0
        strain = call[1:] if is_contract(call) else None
        if call == "X":
            if rho_last.call == "X":
                info.tag = "x_generic"
                return info
            if cfg.negative_doubles and rho_last.suit in SUITS and int(rho_last.call[0]) <= 3:
                info.tag, info.min_hcp = "negative_x", 6 if rho_last.call[0] == "1" else 8
                for major in MAJORS:
                    if major not in (open_suit, rho_last.suit):
                        info.extra.setdefault("shows", []).append(major)
                return info
            info.tag, info.min_hcp = "penalty_x", 10
            return info
        if call == "XX":
            info.tag, info.min_hcp = "redouble", 10
            return info
        if strain == open_suit:
            jump = level >= cheapest_level(strain, rho_last.call if is_contract(rho_last.call) else opening.call) + 1
            if jump and level <= 3:
                info.tag, info.min_hcp, info.max_hcp = "limit_raise", 10, 12
            elif level >= 4:
                info.tag, info.min_hcp, info.max_hcp = "preempt_raise", 0, 12
            else:
                info.tag, info.min_hcp, info.max_hcp = "raise", 6, 10
            info.suit, info.agrees, info.length = strain, strain, 3 if open_suit in MAJORS else 4
            return info
        if strain == "NT":
            info.tag, info.suit = "natural", "NT"
            info.min_hcp, info.max_hcp = {1: (6, 10), 2: (11, 12)}.get(level, (13, 16))
            return info
        if strain in SUITS and strain == rho_last.suit:
            info.tag, info.agrees, info.min_hcp, info.forcing = "cue", open_suit, 10, True
            return info
        if strain in SUITS:
            info.tag, info.suit = "new_suit", strain
            info.length = 4 if level == 1 else 5
            info.min_hcp = 6 if level == 1 else 10
            info.forcing = True
            return info
        return info

    def _note_length_later(self, info: CallInfo, suit: str, length: int) -> None:
        info.extra["shows_length"] = (suit, length)

    def _classify_opener_rebid(self, info: CallInfo, opening: CallInfo, response: CallInfo,
                               cfg: EngineConfig) -> Optional[CallInfo]:
        call = info.call
        level = int(call[0]) if is_contract(call) else 0
        strain = call[1:] if is_contract(call) else None
        if response.tag == "stayman":
            base = 2 if opening.tag == "open1nt" else 3
            if call == f"{base}D":
                info.tag = "stayman_resp"
                info.extra["majors"] = []
            elif call in (f"{base}H", f"{base}S"):
                info.tag, info.suit, info.length = "stayman_resp", call[1:], 4
                info.extra["majors"] = [call[1:]]
                # Mark as natural length so partner sees the 4-card major.
                info.tag = "natural"
            return info
        if response.tag == "transfer":
            target = response.extra.get("target")
            if strain == target:
                info.tag, info.forcing = "transfer_accept", False
                return info
            return None
        if response.tag == "jacoby2nt":
            m = response.extra.get("support")
            if level == 3 and strain in SUITS and strain != m:
                info.tag, info.agrees = "shortness", m
                info.extra["short"] = strain
            elif call == f"3{m}":
                info.tag, info.suit, info.agrees, info.min_hcp = "natural", m, m, 18
            elif call == "3NT":
                info.tag, info.agrees, info.min_hcp, info.max_hcp = "natural", m, 15, 17
            elif call == f"4{m}":
                info.tag, info.suit, info.agrees, info.min_hcp, info.max_hcp = "natural", m, m, 11, 14
            return info
        if response.tag == "waiting" and opening.tag == "open2c":
            if call == "2NT":
                info.tag, info.suit, info.min_hcp, info.max_hcp = "natural", "NT", 22, 24
            elif call == "3NT":
                info.tag, info.suit, info.min_hcp, info.max_hcp = "natural", "NT", 25, 27
            elif strain in SUITS:
                info.tag, info.suit, info.length, info.min_hcp, info.forcing = "natural", strain, 5, 22, True
            return info
        if opening.tag != "open1":
            return None
        open_suit = opening.suit
        resp_suit = response.suit if response.suit in SUITS and not response.artificial else None
        if strain == "NT":
            info.tag, info.suit = "natural", "NT"
            if response.tag == "forcing1nt":
                info.min_hcp, info.max_hcp = (18, 19)
            elif level == 1:
                info.min_hcp, info.max_hcp = 12, 14
            elif level == 2:
                jump = response.call[0] == "1"
                info.min_hcp, info.max_hcp = (18, 19) if jump else (12, 21)
            else:
                info.min_hcp, info.max_hcp = 18, 21
            return info
        if strain == open_suit:
            if response.tag == "raise":  # 1M-2M-3M (invite) or 4M
                info.tag, info.suit, info.agrees = "natural", strain, strain
                info.min_hcp, info.max_hcp = (16, 18) if level == 3 else (19, 21)
                return info
            if response.tag == "limit_raise":  # 1M-3M-4M accepts
                info.tag, info.suit, info.agrees, info.min_hcp = "natural", strain, strain, 14
                return info
            info.tag, info.suit, info.length = "natural", strain, 6
            min_level = cheapest_level(strain, response.call if is_contract(response.call) else opening.call)
            if level > min_level:
                info.min_hcp, info.max_hcp = 16, 18
            else:
                info.min_hcp, info.max_hcp = 11, 15
            return info
        if resp_suit and strain == resp_suit:
            info.tag, info.suit, info.agrees = "raise", strain, strain
            info.length = 4
            min_level = cheapest_level(strain, response.call)
            jumps = level - min_level
            info.min_hcp, info.max_hcp = [(11, 15), (16, 18), (19, 21)][min(jumps, 2)]
            return info
        if strain in SUITS:
            info.tag, info.suit, info.length = "natural", strain, 4
            min_level = cheapest_level(strain, response.call if is_contract(response.call) else opening.call)
            reverse = (level == 2 and STRAIN_INDEX[strain] > STRAIN_INDEX[open_suit]
                       and response.call[0] == "1" and strain in SUITS)
            if level > min_level:
                info.min_hcp, info.forcing, info.game_forcing = 19, True, True
            elif reverse:
                info.min_hcp, info.forcing = 17, True
            else:
                info.min_hcp, info.max_hcp = 11, 18
            if response.tag == "forcing1nt" and strain in MINORS:
                info.length = 3
            return info
        return info

    def _classify_later_conventions(self, info: CallInfo, side: int, opening: CallInfo,
                                    partner_last_np: Optional[CallInfo], cfg: EngineConfig) -> Optional[CallInfo]:
        call = info.call
        seat = info.seat
        partner = partner_of(seat)
        mine = self.non_pass_by(seat)
        theirs = self.non_pass_by(partner)
        # New minor forcing: 1m - 1M - 1NT - 2(other minor) by responder.
        if (cfg.new_minor_forcing and opening.seat == partner and opening.tag == "open1"
                and opening.suit in MINORS and len(mine) == 1 and len(theirs) == 2
                and mine[0].suit in MAJORS and theirs[1].call == "1NT" and uncontested_side(self, side)):
            other_minor = "C" if opening.suit == "D" else "D"
            if call == f"2{other_minor}":
                info.tag, info.min_hcp, info.forcing = "nmf", 11, True
                info.extra["major"] = mine[0].suit
                return info
        # Fourth suit forcing: three suits bid naturally by our side, responder bids the fourth.
        if cfg.fourth_suit_forcing and is_contract(call) and call[1:] in SUITS and uncontested_side(self, side):
            ours = self.natural_suits_of_side(side)
            if (len(ours) == 3 and call[1:] not in ours and opening.seat == partner
                    and len(mine) == 1 and int(call[0]) <= 3):
                info.tag, info.min_hcp, info.forcing, info.game_forcing = "fsf", 12, True, True
                return info
        return None

    def _classify_overcall(self, info: CallInfo, opening: CallInfo, last_contract: Optional[CallInfo]) -> CallInfo:
        call = info.call
        their = last_contract.call if last_contract else None
        if call == "X":
            if their and their[1:] == "NT":
                info.tag, info.min_hcp = "penalty_x", 15
            else:
                info.tag, info.min_hcp = "takeout_x", 12
                info.extra["short"] = their[1:] if their else None
            return info
        if call == "XX" or not is_contract(call):
            return info
        level, strain = int(call[0]), call[1:]
        min_level = cheapest_level(strain, their)
        if strain == "NT" and level == min_level and level <= 2:
            info.tag, info.suit, info.min_hcp, info.max_hcp = "nt_overcall", "NT", 15, 18
            return info
        if strain in SUITS and level == min_level:
            info.tag, info.suit, info.length = "overcall", strain, 5
            info.min_hcp, info.max_hcp = (8, 16) if level == 1 else (11, 17)
            return info
        if strain in SUITS and level == min_level + 1 and level <= 3:
            info.tag, info.suit, info.length, info.min_hcp, info.max_hcp = "weak_jump", strain, 6, 5, 10
            return info
        info.tag, info.suit = "natural", strain
        info.length = 6 if strain in SUITS else 0
        info.min_hcp = 10
        return info

    def _classify_advance(self, info: CallInfo, partner_call: CallInfo, last_contract: Optional[CallInfo]) -> CallInfo:
        call = info.call
        if call in ("X", "XX") or not is_contract(call):
            info.tag = "x_generic" if call == "X" else info.tag
            return info
        level, strain = int(call[0]), call[1:]
        their = last_contract.call if last_contract else None
        min_level = cheapest_level(strain, their)
        if partner_call.tag == "takeout_x":
            if strain == "NT":
                info.tag, info.suit = "natural", "NT"
                info.min_hcp, info.max_hcp = {1: (6, 10), 2: (11, 12)}.get(level, (13, 17))
            elif strain in SUITS:
                info.tag, info.suit, info.length = "advance", strain, 4
                info.min_hcp, info.max_hcp = (0, 8) if level == min_level else (9, 11)
                if level >= GAME_LEVEL[strain]:
                    info.min_hcp, info.max_hcp = 12, 20
            return info
        if strain == partner_call.suit and strain in SUITS:
            info.tag, info.suit, info.agrees, info.length = "raise", strain, strain, 3
            info.min_hcp, info.max_hcp = (6, 10) if level == min_level else (10, 13)
            return info
        if strain == "NT":
            info.tag, info.suit = "natural", "NT"
            info.min_hcp, info.max_hcp = {1: (8, 11), 2: (12, 14)}.get(level, (13, 17))
            return info
        if strain in SUITS:
            info.tag, info.suit, info.length, info.min_hcp = "natural", strain, 5, 8
        return info

    def _classify_natural(self, info: CallInfo, side: int, last_contract: Optional[CallInfo]) -> CallInfo:
        call = info.call
        if call == "X":
            info.tag = "x_generic"
            return info
        if call == "XX":
            info.tag = "redouble"
            return info
        if not is_contract(call):
            return info
        strain = call[1:]
        info.suit = strain
        partner = partner_of(info.seat)
        partner_summary = self.seats[partner]
        if strain in SUITS:
            if partner_summary.lengths.get(strain, 0) >= 3 or strain in partner_summary.natural_suits:
                info.tag, info.agrees, info.length = "raise", strain, 3
            else:
                info.tag, info.length = "natural", 4
        else:
            info.tag = "natural"
        return info


def uncontested_side(view: AuctionView, side: int) -> bool:
    return not view.opponents_bid(side)


def game_level(strain: str) -> int:
    return GAME_LEVEL[strain]


def is_game_or_higher(call: str) -> bool:
    return is_contract(call) and int(call[0]) >= GAME_LEVEL[call[1:]]


def rank_of(call: str) -> int:
    return bid_rank(call)
