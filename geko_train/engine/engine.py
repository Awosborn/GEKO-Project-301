"""Rule-based core 2/1 Game Forcing bidding engine (the "teacher").

``TwoOverOneEngine.choose(hand, auction, vul)`` returns a legal call plus a short reason.
Handlers are tried in order; each returns ``None`` when its situation does not apply.
The final ``_placement`` handler always produces a legal call, so the engine never gets
stuck on auctions outside the system (needed for counterfactual rollouts in training).

Core card (see ``EngineConfig``): 5-card majors, better minor, 1NT 15-17, 2NT 20-21,
strong 2C, weak twos, 2/1 game forcing, forcing 1NT, Jacoby 2NT, limit raises, Stayman,
Jacoby transfers, new minor forcing, fourth suit forcing, RKCB 1430, simple overcalls,
1NT overcall 15-18, takeout and negative doubles.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

from ..bridge import (
    MAJORS,
    MINORS,
    STRAIN_INDEX,
    SUITS,
    Auction,
    Hand,
    bid_rank,
    cheapest_level,
    is_contract,
    lho_of,
    partner_of,
    rho_of,
    seat_vulnerable,
    side_of,
)
from .config import EngineConfig
from .context import GAME_LEVEL, AuctionView, CallInfo


@dataclass(frozen=True)
class Decision:
    call: str
    reason: str


class _Ctx:
    """Everything a handler needs about the current decision."""

    def __init__(self, hand: Hand, auction: Auction, vul: str, config: EngineConfig) -> None:
        self.hand = hand
        self.auction = auction
        self.vul = vul
        self.cfg = config
        self.seat = auction.next_seat
        self.partner = partner_of(self.seat)
        self.side = side_of(self.seat)
        self.view = AuctionView(auction, config)
        self.opening = self.view.opening()
        self.my_calls = self.view.non_pass_by(self.seat)
        self.partner_calls = self.view.non_pass_by(self.partner)
        self.partner_last = self.view.last_by(self.partner)
        self.partner_last_np = self.view.last_non_pass_by(self.partner)
        self.rho_last = self.view.last_by(rho_of(self.seat))
        self.lho_last = self.view.last_by(lho_of(self.seat))
        last = auction.last_contract()
        self.last_bid = last[0] if last else None
        self.last_bid_seat = last[2] if last else None
        self.our_contract = last is not None and side_of(last[2]) == self.side
        self.uncontested = not self.view.opponents_bid(self.side)
        self.passed_hand = any(i.call == "P" for i in self.view.calls_by(self.seat)) and not self.my_calls
        self.vulnerable = seat_vulnerable(vul, self.seat)

    # ---- call helpers ------------------------------------------------------
    def legal(self, call: Optional[str]) -> Optional[str]:
        if call is None:
            return None
        return call if self.auction.is_legal(call, self.seat) else None

    def bid(self, level: int, strain: str) -> Optional[str]:
        if level > 7:
            return None
        return self.legal(f"{level}{strain}")

    def cheapest(self, strain: str) -> Optional[str]:
        return self.bid(cheapest_level(strain, self.last_bid), strain)

    def cheapest_level(self, strain: str) -> int:
        return cheapest_level(strain, self.last_bid)

    def jump(self, strain: str, extra: int = 1) -> Optional[str]:
        return self.bid(cheapest_level(strain, self.last_bid) + extra, strain)

    @property
    def rho_passed(self) -> bool:
        return self.rho_last is None or self.rho_last.call == "P"

    @property
    def partner_forcing(self) -> bool:
        """Partner's most recent call was forcing and RHO did not take us off the hook."""
        return (self.partner_last is not None and self.partner_last is self.partner_last_np
                and self.partner_last.forcing and self.rho_passed)

    @property
    def game_forcing(self) -> bool:
        return self.view.game_forcing[self.side]


def _d(call: Optional[str], reason: str) -> Optional[Decision]:
    return Decision(call, reason) if call else None


def _best_of(hand: Hand, suits: List[str], prefer_high: bool = True) -> Optional[str]:
    if not suits:
        return None
    return max(suits, key=lambda s: (hand.length(s), STRAIN_INDEX[s] if prefer_high else -STRAIN_INDEX[s]))


class TwoOverOneEngine:
    def __init__(self, config: Optional[EngineConfig] = None) -> None:
        self.config = config or EngineConfig()

    # ------------------------------------------------------------------ public API
    def choose(self, hand: Hand, auction: Auction, vul: str = "none") -> Decision:
        ctx = _Ctx(hand, auction, vul, self.config)
        handlers = (
            self._rkcb_flow,
            self._opening,
            self._nt_system,
            self._strong_2c_flow,
            self._preempt_flow,
            self._response_one_suit,
            self._opener_rebid,
            self._nmf_fsf_flow,
            self._responder_rebid,
            self._overcall,
            self._advance,
            self._placement,
        )
        for handler in handlers:
            decision = handler(ctx)
            if decision is not None and auction.is_legal(decision.call, ctx.seat):
                return self._respect_forcing(ctx, decision)
        return self._respect_forcing(ctx, Decision("P", "no applicable rule"))

    def bid_deal(self, hands, dealer: int, vul: str, max_calls: int = 60) -> List[Decision]:
        """Bid a full deal with this engine at all four seats."""
        auction = Auction(dealer)
        decisions: List[Decision] = []
        while not auction.is_complete() and len(auction.calls) < max_calls:
            seat = auction.next_seat
            hand = hands[seat] if isinstance(hands[seat], Hand) else Hand.of(hands[seat])
            decision = self.choose(hand, auction, vul)
            auction.append(decision.call)
            decisions.append(decision)
        while not auction.is_complete():
            auction.append("P")
            decisions.append(Decision("P", "auction length cap"))
        return decisions

    # ------------------------------------------------------------------ guards
    def _respect_forcing(self, ctx: _Ctx, decision: Decision) -> Decision:
        """Never pass a forcing call or below game in a game-forcing auction."""
        if decision.call != "P":
            return decision
        if ctx.partner_forcing and ctx.partner_last is not None and ctx.partner_last.tag != "rkcb_resp":
            alt = self._cheapest_sensible(ctx)
            if alt:
                return Decision(alt, f"forced by partner's {ctx.partner_last.call}")
        if ctx.game_forcing and ctx.our_contract and ctx.last_bid and ctx.rho_passed:
            if int(ctx.last_bid[0]) < GAME_LEVEL[ctx.last_bid[1:]]:
                alt = self._game_bid(ctx)
                if alt:
                    return Decision(alt, "game forcing: reach game")
        return decision

    def _cheapest_sensible(self, ctx: _Ctx) -> Optional[str]:
        h = ctx.hand
        partner_suits = ctx.view.seats[ctx.partner].natural_suits
        for s in reversed(partner_suits):  # support partner's last natural suit with 3+
            if h.length(s) >= 3 and ctx.cheapest(s):
                return ctx.cheapest(s)
        own = _best_of(h, [s for s in SUITS if h.length(s) >= 5])
        if own and ctx.cheapest(own) and int(ctx.cheapest(own)[0]) <= 3:
            return ctx.cheapest(own)
        nt = ctx.cheapest("NT")
        if nt and int(nt[0]) <= 3:
            return nt
        for s in reversed(partner_suits):
            if ctx.cheapest(s):
                return ctx.cheapest(s)
        return ctx.cheapest(_best_of(h, list(SUITS)) or "C")

    def _game_bid(self, ctx: _Ctx) -> Optional[str]:
        h = ctx.hand
        summary = ctx.view.seats[ctx.partner]
        fits = {s: h.length(s) + summary.lengths[s] for s in SUITS}
        agreed = ctx.view.agreed[ctx.side]
        for major in ("S", "H"):
            if agreed == major or fits[major] >= 8:
                if ctx.bid(4, major):
                    return ctx.bid(4, major)
        if ctx.bid(3, "NT") and self._nt_ok(ctx):
            return ctx.bid(3, "NT")
        for minor in ("D", "C"):
            if (agreed == minor or fits[minor] >= 8) and ctx.bid(5, minor):
                return ctx.bid(5, minor)
        return ctx.bid(3, "NT") or ctx.cheapest(_best_of(h, list(SUITS)) or "C")

    def _nt_ok(self, ctx: _Ctx) -> bool:
        opp = ctx.view.opponent_suits(ctx.side)
        partner_stops = ctx.view.seats[ctx.partner].bid_nt
        return all(ctx.hand.stopper(s) for s in opp) or (partner_stops and not opp)

    # ------------------------------------------------------------------ slam: RKCB 1430
    def _rkcb_flow(self, ctx: _Ctx) -> Optional[Decision]:
        if not ctx.cfg.rkcb:
            return None
        h = ctx.hand
        p = ctx.partner_last_np
        if p is not None and p is ctx.partner_last and p.tag == "rkcb" and ctx.rho_passed:
            trump = p.agrees
            kc = h.keycards(trump)
            if kc in (1, 4, 5):
                call = "5C"
            elif kc in (0, 3):
                call = "5D"
            else:
                call = "5S" if h.has_trump_queen(trump) else "5H"
            return _d(ctx.legal(call), f"RKCB reply: {kc} keycards")
        mine = ctx.my_calls[-1] if ctx.my_calls else None
        if mine is not None and mine.tag == "rkcb" and p is not None and p.tag == "rkcb_resp" and p is ctx.partner_last:
            trump = mine.agrees
            options = p.extra["keycards"]
            my_kc = h.keycards(trump)
            partner_kc = options[0]
            if len(options) == 2 and my_kc + options[1] <= 5 and my_kc == 0:
                partner_kc = options[1]
            total = my_kc + partner_kc
            if total <= 3:
                five = ctx.bid(5, trump)
                return _d(five or ctx.bid(6, trump), f"RKCB: {total} keycards, sign off")
            combined = h.hcp + ctx.view.seats[ctx.partner].estimate_hcp()
            queen = p.extra.get("queen") or h.has_trump_queen(trump)
            if total == 5 and queen and combined >= 37:
                return _d(ctx.bid(7, trump), "RKCB: all keycards, grand slam")
            return _d(ctx.bid(6, trump), f"RKCB: {total} keycards, small slam")
        return None

    def _maybe_rkcb(self, ctx: _Ctx, trump: str, combined: int) -> Optional[Decision]:
        if ctx.cfg.rkcb and combined >= 33 and trump in SUITS and not ctx.view.rkcb_asked[ctx.side]:
            if ctx.bid(4, "NT") and ctx.view.agreed[ctx.side] == trump:
                return _d(ctx.bid(4, "NT"), f"RKCB for {trump}")
        return None

    # ------------------------------------------------------------------ openings
    def _opening(self, ctx: _Ctx) -> Optional[Decision]:
        if ctx.opening is not None:
            return None
        h = ctx.hand
        hcp = h.hcp
        position = len(ctx.auction.calls) + 1  # 1st..4th seat
        cfg = ctx.cfg
        if cfg.strong_2c and hcp >= 22:
            return _d("2C", "strong 2C opening (22+)")
        if h.balanced and 20 <= hcp <= 21:
            return _d("2NT", "2NT opening (20-21 balanced)")
        if h.balanced and 15 <= hcp <= 17:
            return _d("1NT", "1NT opening (15-17 balanced)")
        if position == 4:
            if hcp >= 10 and hcp + h.length("S") >= 15:
                return _d(self._one_level_opening(h), "4th seat opening (rule of 15)")
            return Decision("P", "4th seat: pass out")
        opens = hcp >= 12 or (hcp >= 11 and h.rule_of_20 and position <= 2) or (position == 3 and hcp >= 10)
        if opens:
            return _d(self._one_level_opening(h), "one-level opening")
        if 5 <= hcp <= 10:
            for suit in sorted(SUITS, key=lambda s: -h.length(s)):
                n = h.length(suit)
                if n == 6 and suit != "C" and cfg.weak_twos and h.decent_suit(suit):
                    other_major_4 = any(h.length(m) >= 4 for m in MAJORS if m != suit)
                    if not other_major_4:
                        return _d(f"2{suit}", "weak two")
                if n == 7 and h.decent_suit(suit):
                    return _d(f"3{suit}", "three-level preempt")
                if n >= 8 and suit in MAJORS and h.decent_suit(suit):
                    return _d(f"4{suit}", "four-level preempt")
                if n >= 8 and suit in MINORS and h.decent_suit(suit):
                    return _d(f"4{suit}" if hcp <= 9 else f"3{suit}", "minor preempt")
                break
        return Decision("P", "not enough to open")

    @staticmethod
    def _one_level_opening(h: Hand) -> str:
        s, hh = h.length("S"), h.length("H")
        if s >= 5 or hh >= 5:
            return "1S" if s >= hh else "1H"
        c, d = h.length("C"), h.length("D")
        if d > c:
            return "1D"
        if c > d:
            return "1C"
        return "1C" if c == 3 else "1D"

    # ------------------------------------------------------------------ 1NT / 2NT systems
    def _nt_system(self, ctx: _Ctx) -> Optional[Decision]:
        op = ctx.opening
        if op is None or op.tag not in ("open1nt", "open2nt") or side_of(op.seat) != ctx.side:
            return None
        if not ctx.uncontested:
            return None
        h = ctx.hand
        cfg = ctx.cfg
        base = 2 if op.tag == "open1nt" else 3  # level of Stayman / transfers
        opener_min, opener_max = (15, 17) if op.tag == "open1nt" else (20, 21)
        # Responder's first call.
        if op.seat == ctx.partner and not ctx.my_calls:
            hcp = h.hcp
            majors5 = [m for m in ("S", "H") if h.length(m) >= 5]
            if majors5 and cfg.jacoby_transfers:
                m = "S" if h.length("S") >= h.length("H") else "H"
                return _d(f"{base}{'D' if m == 'H' else 'H'}", f"Jacoby transfer to {m}")
            stayman_min = 8 if base == 2 else 4
            if cfg.stayman and hcp >= stayman_min and (h.length("H") == 4 or h.length("S") == 4):
                return _d(f"{base}C", "Stayman")
            combined = hcp + opener_min
            if combined < 23:
                return Decision("P", "no game: pass partner's NT")
            if base == 2:
                if combined <= 24:
                    return _d("2NT", "invite (8-9)")
                if combined <= 30:
                    return _d("3NT", "game in NT")
                if combined <= 32:
                    return _d("4NT", "quantitative slam invite")
                return _d("6NT" if combined <= 36 else "7NT", "slam in NT")
            if combined <= 30:
                return _d("3NT", "game opposite 2NT")
            if combined <= 32:
                return _d("4NT", "quantitative slam invite")
            return _d("6NT" if combined <= 36 else "7NT", "slam in NT")

        mine = ctx.my_calls
        theirs = ctx.partner_calls
        # Opener's replies.
        if op.seat == ctx.seat and len(mine) == 1 and len(theirs) == 1 and ctx.partner_last is theirs[0]:
            resp = theirs[0]
            if resp.tag == "stayman":
                if h.length("H") >= 4:
                    return _d(f"{base}H", "Stayman reply: 4 hearts")
                if h.length("S") >= 4:
                    return _d(f"{base}S", "Stayman reply: 4 spades")
                return _d(f"{base}D", "Stayman reply: no major")
            if resp.tag == "transfer":
                return _d(ctx.cheapest(resp.extra["target"]), "complete the transfer")
            if resp.tag == "quant" or resp.call == "4NT":
                return _d("6NT" if h.hcp >= opener_min + 1 else "P", "quantitative: accept with max")
            if resp.call == "2NT":
                return _d("3NT" if h.hcp >= 16 else "P", "accept invite with max")
            return None
        # Responder's second call.
        if op.seat == ctx.partner and len(mine) == 1 and len(theirs) == 2 and ctx.partner_last is theirs[1]:
            first = mine[0]
            reply = theirs[1]
            combined = h.hcp + opener_min
            if first.tag == "stayman":
                shown = reply.suit if reply.suit in MAJORS else None
                if shown and h.length(shown) >= 4:
                    if combined >= 33:
                        return _d(ctx.bid(6, shown), "Stayman fit: slam")
                    if combined >= 25:
                        return _d(ctx.bid(4, shown), "Stayman fit: game")
                    return _d(ctx.bid(3, shown), "Stayman fit: invite")
                if combined >= 33:
                    return _d(ctx.bid(6, "NT"), "no fit: slam in NT")
                if combined >= 25:
                    return _d(ctx.bid(3, "NT"), "no fit: game in NT")
                return _d(ctx.cheapest("NT"), "no fit: invite in NT")
            if first.tag == "transfer":
                m = first.extra["target"]
                n = h.length(m)
                if combined < 23:
                    return Decision("P", "transfer: weak, pass")
                if combined <= 24:
                    return _d(ctx.bid(3, m) if n >= 6 else ctx.cheapest("NT"), "transfer: invite")
                if combined >= 33:
                    return _d(ctx.bid(6, m) if n >= 6 else ctx.bid(6, "NT"), "transfer: slam")
                return _d(ctx.bid(4, m) if n >= 6 else ctx.bid(3, "NT"), "transfer: game")
            return None
        # Opener's second decision after transfer / Stayman continuations.
        if op.seat == ctx.seat and len(mine) == 2 and len(theirs) == 2 and ctx.partner_last is theirs[1]:
            first, second = theirs
            max_hand = h.hcp >= opener_max - 1 if base == 2 else h.hcp >= 21
            if first.tag == "transfer":
                m = first.extra["target"]
                fit = h.length(m) >= 3
                if second.call == "3NT" or second.call == f"{base + 1}NT":
                    return _d(ctx.bid(4, m) if fit else "P", "transfer then 3NT: choose game")
                if second.suit == "NT":  # invitational 2NT
                    if fit:
                        return _d(ctx.bid(4, m) if max_hand else ctx.bid(3, m), "transfer invite with fit")
                    return _d(ctx.bid(3, "NT") if max_hand else "P", "transfer invite, no fit")
                if second.suit == m and int(second.call[0]) == 3:
                    return _d(ctx.bid(4, m) if max_hand else "P", "accept six-card invite with max")
                return Decision("P", "responder placed the contract")
            if first.tag == "stayman":
                my_reply = mine[1]
                other = "S" if my_reply.suit == "H" else None
                if second.suit == "NT":
                    if other and h.length(other) >= 4:
                        level = 4 if (second.call == "3NT" or max_hand) else 3
                        return _d(ctx.bid(level, other), "Stayman: show the other 4-card major")
                    if second.call == "3NT":
                        return Decision("P", "responder chose 3NT")
                    return _d(ctx.bid(3, "NT") if max_hand else "P", "Stayman invite in NT")
                if second.suit in MAJORS and int(second.call[0]) == 3:
                    return _d(ctx.bid(4, second.suit) if max_hand else "P", "Stayman fit invite")
                return Decision("P", "responder placed the contract")
        return None

    # ------------------------------------------------------------------ strong 2C
    def _strong_2c_flow(self, ctx: _Ctx) -> Optional[Decision]:
        op = ctx.opening
        if op is None or op.tag != "open2c" or side_of(op.seat) != ctx.side or not ctx.uncontested:
            return None
        h = ctx.hand
        mine, theirs = ctx.my_calls, ctx.partner_calls
        if op.seat == ctx.partner and not mine:
            positive = [s for s in SUITS if h.length(s) >= 5 and h.good_suit(s)]
            if h.hcp >= 8 and positive:
                suit = _best_of(h, positive)
                return _d(ctx.cheapest(suit), "positive response to 2C")
            if h.hcp >= 8 and h.balanced:
                return _d("2NT", "positive balanced response to 2C")
            return _d("2D", "2D waiting")
        if op.seat == ctx.seat and len(mine) == 1 and len(theirs) == 1:
            if h.balanced and h.hcp <= 24:
                return _d("2NT", "2C then 2NT: 22-24 balanced")
            if h.balanced and h.hcp <= 27:
                return _d("3NT", "2C then 3NT: 25-27 balanced")
            resp = theirs[0]
            if resp.tag == "positive" and h.length(resp.suit) >= 3:
                return _d(ctx.cheapest(resp.suit), "support partner's positive suit")
            suit = _best_of(h, [s for s in SUITS if h.length(s) == max(h.lengths.values())])
            return _d(ctx.cheapest(suit), "2C opener shows long suit")
        if op.seat == ctx.partner and len(mine) == 1 and mine[0].tag == "waiting" and len(theirs) == 2:
            rebid = theirs[1]
            if rebid.call == "2NT":
                hcp = h.hcp
                if h.length("S") >= 5 or h.length("H") >= 5:
                    m = "S" if h.length("S") >= h.length("H") else "H"
                    if ctx.cfg.jacoby_transfers:
                        return _d("3D" if m == "H" else "3H", "transfer after 2C-2D-2NT")
                if hcp <= 2:
                    return Decision("P", "2C-2D-2NT: nothing more")
                if ctx.cfg.stayman and (h.length("H") == 4 or h.length("S") == 4):
                    return _d("3C", "Stayman after 2C-2D-2NT")
                return _d("3NT" if hcp <= 9 else ("4NT" if hcp <= 10 else "6NT"), "NT placement after 2C")
            if rebid.suit in SUITS:
                s = rebid.suit
                if h.length(s) >= 3:
                    combined = h.hcp + 23
                    if combined >= 33:
                        return _d(ctx.bid(4, "NT") if ctx.cfg.rkcb else ctx.bid(6, s), "2C: slam try with support")
                    return _d(ctx.bid(4, s) if s in MAJORS else ctx.bid(5, s), "2C: support to game")
                own = [x for x in SUITS if h.length(x) >= 5 and x != s]
                if own:
                    return _d(ctx.cheapest(_best_of(h, own)), "2C: show own suit")
                return _d(ctx.cheapest("NT"), "2C: no fit, NT")
        return None

    # ------------------------------------------------------------------ weak twos / preempts
    def _preempt_flow(self, ctx: _Ctx) -> Optional[Decision]:
        op = ctx.opening
        if op is None or op.tag not in ("weak2", "preempt") or side_of(op.seat) != ctx.side:
            return None
        h = ctx.hand
        s = op.suit
        if op.seat == ctx.partner and not ctx.my_calls:
            sup = h.length(s)
            hcp = h.hcp
            if s in MAJORS:
                if sup >= 3 and hcp >= (14 if op.tag == "weak2" else 13):
                    return _d(ctx.bid(4, s), "raise preempt to game")
                if sup >= 3 and op.tag == "weak2" and int(op.call[0]) == 2:
                    return _d(ctx.cheapest(s), "preemptive raise (law of total tricks)")
            else:
                if hcp >= 15 and self._nt_ok_vs_all(h, exclude=s) and h.length(s) >= 2:
                    return _d(ctx.bid(3, "NT"), "3NT opposite minor preempt")
                if sup >= 3 and op.tag == "weak2":
                    return _d(ctx.cheapest(s), "preemptive raise")
            if hcp >= 16 and h.balanced and self._nt_ok_vs_all(h, exclude=s):
                return _d(ctx.bid(3, "NT"), "3NT with stoppers")
            own = [x for x in SUITS if x != s and h.length(x) >= 6 and h.good_suit(x)]
            if hcp >= 16 and own:
                return _d(ctx.cheapest(_best_of(h, own)), "new suit, forcing")
            return Decision("P", "pass partner's preempt")
        if op.seat == ctx.seat and len(ctx.my_calls) == 1 and ctx.partner_last_np is ctx.partner_last:
            resp = ctx.partner_last_np
            if resp is not None and resp.forcing and resp.suit in SUITS:
                if h.length(resp.suit) >= 3:
                    return _d(ctx.cheapest(resp.suit), "support partner's forcing suit")
                return _d(ctx.cheapest(s), "rebid preempt suit")
            return Decision("P", "preempt said it all")
        return None

    def _nt_ok_vs_all(self, h: Hand, exclude: str) -> bool:
        return all(h.stopper(x) for x in SUITS if x != exclude)

    # ------------------------------------------------------------------ responses to 1-suit openings
    def _response_one_suit(self, ctx: _Ctx) -> Optional[Decision]:
        op = ctx.opening
        if op is None or op.tag != "open1" or op.seat != ctx.partner or ctx.my_calls:
            return None
        if ctx.rho_last is not None and ctx.rho_last.call != "P":
            return self._contested_response(ctx, op)
        h = ctx.hand
        cfg = ctx.cfg
        P = op.suit
        hcp = h.hcp
        passed = ctx.passed_hand
        if P in MAJORS:
            sup = h.length(P)
            dp = h.dummy_points(P)
            if hcp < 6 and dp < 6:
                if sup >= 5 and min(h.lengths.values()) <= 1:
                    return _d(ctx.bid(4, P), "preemptive raise to game")
                return Decision("P", "too weak to respond")
            if sup >= 4 and hcp >= 13 and cfg.jacoby_2nt and not passed:
                return _d("2NT", "Jacoby 2NT: game-forcing raise")
            if sup >= 5 and hcp <= 9 and dp <= 10:
                return _d(ctx.bid(4, P), "preemptive raise to game")
            if sup >= 3 and 10 <= dp <= 12 and hcp <= 12:
                return _d(ctx.bid(3, P), "limit raise")
            if sup >= 3 and dp <= 9:
                return _d(ctx.bid(2, P), "simple raise")
            if P == "H" and h.length("S") >= 4 and not (sup >= 3 and hcp >= 13):
                return _d("1S", "new suit at the one level")
            if hcp >= 13 and not passed:
                lower = [s for s in SUITS if STRAIN_INDEX[s] < STRAIN_INDEX[P]]
                candidates = [s for s in lower if (h.length(s) >= 5 if s == "H" else h.length(s) >= 4)]
                if candidates:
                    best = max(candidates, key=lambda s: (h.length(s), STRAIN_INDEX[s] if h.length(s) >= 5 else -STRAIN_INDEX[s]))
                    return _d(ctx.bid(2, best), "2/1 game force")
                if h.length("C") >= 3:
                    return _d("2C", "2/1 game force (3-card clubs)")
                return _d("2D", "2/1 game force")
            if sup >= 3:
                return _d(ctx.bid(3, P) if dp >= 10 else ctx.bid(2, P), "raise")
            if cfg.forcing_1nt:
                return _d("1NT", "forcing 1NT")
            return _d("1NT" if hcp <= 10 else "2NT", "natural NT response")
        # Minor opening.
        if hcp < 6:
            return Decision("P", "too weak to respond")
        if h.length("H") >= 4 or h.length("S") >= 4:
            s_len, h_len = h.length("S"), h.length("H")
            if P == "C" and h.length("D") >= 6 and hcp >= 13 and max(s_len, h_len) == 4:
                return _d("1D", "long diamonds first")
            if s_len >= 5 and s_len >= h_len:
                return _d("1S", "major at the one level")
            if h_len >= 4 and h_len >= s_len:
                return _d("1H", "major at the one level")
            return _d("1S", "major at the one level")
        if P == "C" and h.length("D") >= 4:
            return _d("1D", "diamonds at the one level")
        need = 4 if P == "D" else 5
        if hcp >= 13 and not passed:
            if P == "D" and h.length("C") >= 4:
                return _d("2C", "2/1 game force")
            return _d("3NT", "13-15 balanced, no major")
        if h.length(P) >= need and 6 <= hcp <= 10 and not h.balanced:
            return _d(ctx.bid(2, P), "simple minor raise")
        if h.length(P) >= need and 11 <= hcp <= 12:
            return _d(ctx.bid(3, P), "limit minor raise")
        if hcp <= 10:
            return _d("1NT", "1NT response (6-10)")
        return _d("2NT", "2NT response (11-12)")

    def _contested_response(self, ctx: _Ctx, op: CallInfo) -> Optional[Decision]:
        h = ctx.hand
        cfg = ctx.cfg
        P = op.suit
        rho = ctx.rho_last
        hcp = h.hcp
        sup = h.length(P)
        need = 3 if P in MAJORS else 4
        dp = h.dummy_points(P) if sup >= need else hcp
        if rho.call == "X":
            if hcp >= 10:
                return _d("XX", "redouble: 10+ after their double")
            if sup >= need and dp >= 6:
                return _d(ctx.cheapest(P), "raise over the double")
            ones = [s for s in SUITS if h.length(s) >= 4 and ctx.bid(1, s)]
            if ones and hcp >= 6:
                return _d(ctx.bid(1, _best_of(h, ones)), "new suit over the double")
            return Decision("P", "weak: pass over the double")
        t = rho.suit
        if rho.call == "1NT":
            if hcp >= 9:
                return _d("X", "penalty double of 1NT overcall")
            if sup >= need and dp >= 6:
                return _d(ctx.cheapest(P), "raise over 1NT")
            return Decision("P", "pass over 1NT overcall")
        if sup >= need and dp >= 6:
            if dp >= 13 and P in MAJORS:
                return _d(ctx.bid(4, P), "game raise in competition")
            if dp >= 11:
                jump = ctx.jump(P)
                if jump and int(jump[0]) <= 3:
                    return _d(jump, "limit raise in competition")
                return _d(ctx.bid(4, P) if P in MAJORS else ctx.cheapest(P), "raise in competition")
            cheap = ctx.cheapest(P)
            if cheap and int(cheap[0]) <= 3:
                return _d(cheap, "raise in competition")
        rho_level = int(rho.call[0]) if is_contract(rho.call) else 0
        if cfg.negative_doubles and t in SUITS and rho_level <= 2:
            need_hcp = 6 if rho_level == 1 else 8
            unbid_majors = [m for m in MAJORS if m not in (P, t)]
            five_at_one = [m for m in unbid_majors if h.length(m) >= 5 and ctx.bid(1, m)]
            if hcp >= need_hcp and not five_at_one:
                if unbid_majors and all(h.length(m) >= 4 for m in unbid_majors):
                    return _d("X", "negative double")
                if not unbid_majors and h.length("C") >= 4 and h.length("D") >= 4:
                    return _d("X", "negative double (minors)")
        ones = [s for s in SUITS if s not in (P, t) and h.length(s) >= 4 and ctx.bid(1, s)]
        if ones and hcp >= 6:
            return _d(ctx.bid(1, _best_of(h, ones)), "new suit at the one level")
        if t in SUITS and h.stopper(t):
            nt = ctx.cheapest("NT")
            if nt:
                level = int(nt[0])
                if 6 <= hcp <= 10 and level == 1:
                    return _d(nt, "1NT with a stopper")
                if 11 <= hcp <= 12 and level <= 2:
                    return _d(ctx.bid(2, "NT"), "2NT invite with a stopper")
                if hcp >= 13:
                    return _d(ctx.bid(3, "NT"), "3NT with a stopper")
        twos = [s for s in SUITS if s not in (P, t) and h.length(s) >= 5 and ctx.cheapest(s) and int(ctx.cheapest(s)[0]) == 2]
        if twos and hcp >= 10:
            return _d(ctx.cheapest(_best_of(h, twos)), "new suit at the two level (forcing)")
        if hcp >= 13:
            return _d(self._game_bid(ctx), "game values in competition")
        return Decision("P", "nothing to say in competition")

    # ------------------------------------------------------------------ opener's rebid
    def _opener_rebid(self, ctx: _Ctx) -> Optional[Decision]:
        op = ctx.opening
        if op is None or op.tag != "open1" or op.seat != ctx.seat or len(ctx.my_calls) != 1:
            return None
        resp = ctx.partner_last_np
        if resp is None or len(ctx.partner_calls) != 1:
            return None
        h = ctx.hand
        M = op.suit
        hcp = h.hcp
        tp = h.total_points
        if not ctx.uncontested:
            return self._opener_rebid_contested(ctx, op, resp)
        if resp.tag == "jacoby2nt":
            short = [s for s in SUITS if s != M and h.length(s) <= 1]
            if short:
                s = min(short, key=lambda x: (h.length(x), STRAIN_INDEX[x]))
                return _d(ctx.bid(3, s), "Jacoby 2NT: shortness")
            if hcp >= 18:
                return _d(ctx.bid(3, M), "Jacoby 2NT: 18+ no shortness")
            if hcp >= 15:
                return _d("3NT", "Jacoby 2NT: 15-17 no shortness")
            return _d(ctx.bid(4, M), "Jacoby 2NT: minimum")
        if resp.tag == "raise":
            if M in MAJORS:
                if tp >= 19:
                    return _d(ctx.bid(4, M), "raise: game with 19+")
                if tp >= 16:
                    return _d(ctx.bid(3, M), "raise: invite with 16-18")
                return Decision("P", "raise: minimum, pass")
            if hcp >= 18 and self._nt_ok_vs_all(h, exclude=M):
                return _d("3NT", "minor raise: 3NT with stoppers")
            return Decision("P", "minor raise: pass")
        if resp.tag == "limit_raise":
            if M in MAJORS:
                if tp + 11 >= 33 and ctx.cfg.rkcb:
                    return _d(ctx.bid(4, "NT"), "limit raise: slam try with RKCB")
                return _d(ctx.bid(4, M) if tp >= 14 else "P", "limit raise: accept or decline")
            if hcp >= 14 and self._nt_ok_vs_all(h, exclude=M):
                return _d("3NT", "limit minor raise: 3NT")
            return _d(ctx.bid(5, M) if tp >= 17 else "P", "limit minor raise")
        if resp.tag == "preempt_raise":
            return Decision("P", "partner preempted to game")
        if resp.tag == "forcing1nt":
            if h.balanced and 18 <= hcp <= 19:
                return _d("2NT", "forcing 1NT: 18-19 balanced")
            if h.length(M) >= 6:
                if tp >= 19:
                    return _d(ctx.bid(4, M), "forcing 1NT: game")
                return _d(ctx.bid(3, M) if tp >= 16 else ctx.bid(2, M), "forcing 1NT: rebid six-card suit")
            others = [s for s in SUITS if s != M and h.length(s) >= 4]
            lower = [s for s in others if STRAIN_INDEX[s] < STRAIN_INDEX[M]]
            if lower:
                return _d(ctx.bid(2, _best_of(h, lower)), "forcing 1NT: second suit")
            higher = [s for s in others if STRAIN_INDEX[s] > STRAIN_INDEX[M]]
            if higher and hcp >= 17:
                return _d(ctx.bid(2, higher[0]), "forcing 1NT: reverse")
            minor = "C" if h.length("C") >= h.length("D") else "D"
            return _d(ctx.bid(2, minor), "forcing 1NT: three-card minor")
        if resp.tag == "2over1":
            R = resp.suit
            if h.length(M) >= 6:
                return _d(ctx.cheapest(M), "2/1: rebid six-card suit")
            if R and h.length(R) >= (3 if R == "H" else 4):
                return _d(ctx.cheapest(R), "2/1: raise partner")
            second = [s for s in SUITS if s not in (M, R) and h.length(s) >= 4]
            if second:
                s = _best_of(h, second)
                call = ctx.cheapest(s)
                if call and int(call[0]) <= 3:
                    return _d(call, "2/1: second suit")
            if h.balanced:
                return _d(ctx.cheapest("NT"), "2/1: balanced")
            return _d(ctx.cheapest(M), "2/1: rebid suit")
        if resp.tag in ("new_suit",):
            R = resp.suit
            if R in MAJORS and h.length(R) >= 4:
                if tp >= 19:
                    return _d(ctx.bid(4, R), "raise to game")
                if tp >= 16:
                    return _d(ctx.jump(R), "jump raise")
                return _d(ctx.cheapest(R), "simple raise")
            one_level = [s for s in ("H", "S") if s not in (M, R) and h.length(s) >= 4 and ctx.bid(1, s)]
            if one_level:
                return _d(ctx.bid(1, one_level[0]), "new suit at the one level")
            if h.balanced and 12 <= hcp <= 14:
                return _d(ctx.cheapest("NT"), "1NT rebid: 12-14 balanced")
            if h.balanced and 18 <= hcp <= 19:
                return _d(ctx.jump("NT"), "jump to 2NT: 18-19 balanced")
            if h.length(M) >= 6:
                if tp >= 16:
                    return _d(ctx.jump(M), "jump rebid: 16-18 six-card suit")
                return _d(ctx.cheapest(M), "rebid six-card suit")
            others = [s for s in SUITS if s not in (M, R) and h.length(s) >= 4]
            for s in sorted(others, key=lambda x: -h.length(x)):
                call = ctx.cheapest(s)
                if call is None:
                    continue
                reverse = int(call[0]) == 2 and STRAIN_INDEX[s] > STRAIN_INDEX[M]
                if reverse and hcp < 17:
                    continue
                return _d(call, "reverse" if reverse else "second suit")
            if R in MINORS and h.length(R) >= 4:
                return _d(ctx.cheapest(R), "raise partner's minor")
            if h.length(M) >= 5:
                return _d(ctx.cheapest(M), "rebid five-card suit")
            return _d(ctx.cheapest("NT"), "NT rebid")
        if resp.suit == "NT" and resp.tag == "natural":
            level = int(resp.call[0])
            if level == 1:
                if h.balanced and hcp <= 14:
                    return Decision("P", "1NT response: pass")
                if h.balanced and hcp >= 18:
                    return _d("3NT", "1NT response: game with 18-19")
                if h.length(M) >= 6:
                    return _d(ctx.cheapest(M), "rebid six-card minor")
                second = [s for s in SUITS if s != M and h.length(s) >= 4 and STRAIN_INDEX[s] < STRAIN_INDEX[M]]
                if second:
                    return _d(ctx.cheapest(second[0]), "show second suit")
                return _d("2NT" if hcp >= 16 else "P", "1NT response")
            if level == 2:
                return _d("3NT" if hcp >= 14 else "P", "2NT response: accept or decline")
            return Decision("P", "partner placed the contract")
        return None

    def _opener_rebid_contested(self, ctx: _Ctx, op: CallInfo, resp: CallInfo) -> Optional[Decision]:
        h = ctx.hand
        M = op.suit
        hcp = h.hcp
        if resp.tag == "negative_x":
            shown = resp.extra.get("shows", [])
            for m in shown:
                if h.length(m) >= 4:
                    return _d(ctx.jump(m) if hcp >= 16 else ctx.cheapest(m), "answer negative double")
            if h.length(M) >= 6:
                return _d(ctx.cheapest(M), "rebid six-card suit")
            their = [s for s in ctx.view.opponent_suits(ctx.side)]
            if all(h.stopper(t) for t in their):
                nt = ctx.cheapest("NT")
                if nt and int(nt[0]) <= 2:
                    return _d(nt, "NT with their suit stopped")
            for s in sorted(SUITS, key=lambda x: -h.length(x)):
                if s not in their and s != M and h.length(s) >= 3 and ctx.cheapest(s) and int(ctx.cheapest(s)[0]) <= 2:
                    return _d(ctx.cheapest(s), "answer negative double")
            return _d(ctx.cheapest(M), "rebid suit")
        if resp.tag == "redouble":
            return Decision("P", "partner redoubled: wait")
        if resp.tag in ("raise", "limit_raise", "preempt_raise") and resp.agrees == M:
            tp = h.total_points
            if resp.tag == "limit_raise" and tp >= 14 and M in MAJORS:
                return _d(ctx.bid(4, M), "accept limit raise")
            if resp.tag == "raise" and tp >= 19 and M in MAJORS:
                return _d(ctx.bid(4, M), "game after raise")
            if resp.tag == "raise" and (tp >= 16 or h.length(M) >= 6):
                call = ctx.cheapest(M)
                if call and int(call[0]) <= 3:
                    return _d(call, "compete / invite after raise")
            return Decision("P", "raised: nothing more")
        return None

    # ------------------------------------------------------------------ responder's rebid
    def _responder_rebid(self, ctx: _Ctx) -> Optional[Decision]:
        op = ctx.opening
        if op is None or op.tag != "open1" or op.seat != ctx.partner or len(ctx.my_calls) != 1:
            return None
        if len(ctx.partner_calls) != 2 or ctx.partner_last is not ctx.partner_calls[1]:
            return None
        if not ctx.uncontested:
            return None
        h = ctx.hand
        cfg = ctx.cfg
        first = ctx.my_calls[0]
        rebid = ctx.partner_calls[1]
        M = op.suit
        hcp = h.hcp
        if first.tag == "jacoby2nt":
            combined = hcp + {"shortness": 15, "natural": 13}.get(rebid.tag, 13) + (4 if rebid.min_hcp >= 18 else 0)
            if rebid.min_hcp >= 15 and rebid.call == "3NT":
                combined = hcp + 16
            if cfg.rkcb and combined >= 32:
                return _d(ctx.bid(4, "NT"), "Jacoby: RKCB")
            return _d(ctx.bid(4, M), "Jacoby: sign off in game")
        if first.tag == "forcing1nt":
            R = rebid.suit
            if rebid.call == "2NT":
                if h.length(M) >= 3:
                    return _d(ctx.bid(4, M) if hcp >= 8 else ctx.bid(3, M), "fit opposite 18-19")
                return _d(ctx.bid(3, "NT") if hcp >= 7 else "P", "accept 18-19 NT")
            if rebid.suit == M:
                jumped = int(rebid.call[0]) == 3
                if jumped:
                    return _d(ctx.bid(4, M) if hcp >= 8 or h.length(M) >= 2 else "P", "six-card jump rebid")
                if 10 <= hcp <= 12:
                    return _d(ctx.bid(3, M) if h.length(M) >= 2 else ctx.bid(2, "NT"), "invite")
                return Decision("P", "minimum: pass the rebid")
            if h.length(M) >= 3 and hcp >= 10:
                return _d(ctx.bid(3, M), "limit raise via forcing 1NT")
            if R in SUITS and R != M:
                if hcp >= 10:
                    if h.length(R) >= 5:
                        return _d(ctx.bid(3, R), "invitational raise of second suit")
                    if self._nt_ok_vs_all(h, exclude=M):
                        return _d("2NT", "invitational 2NT")
                if h.length(M) >= 2 and h.length(R) <= h.length(M) + 1:
                    return _d(ctx.cheapest(M), "preference to opener's major")
                own = [s for s in SUITS if s not in (M, R) and h.length(s) >= 6]
                if own and ctx.cheapest(own[0]) and int(ctx.cheapest(own[0])[0]) == 2:
                    return _d(ctx.cheapest(own[0]), "own six-card suit")
                return Decision("P", "pass opener's second suit")
            return None
        if op.suit in MINORS and first.tag == "new_suit" and first.suit in MAJORS and rebid.call == "1NT":
            my_major = first.suit
            other_major = "S" if my_major == "H" else "H"
            if hcp <= 10:
                if h.length(my_major) >= 6:
                    return _d(ctx.bid(2, my_major), "sign off in six-card major")
                if my_major == "S" and h.length("H") >= 4 and h.length("S") >= 5:
                    return _d("2H", "weak two-suiter")
                return Decision("P", "1NT is fine")
            if cfg.new_minor_forcing and h.length(my_major) >= 5:
                other_minor = "C" if op.suit == "D" else "D"
                return _d(ctx.bid(2, other_minor), "new minor forcing")
            if hcp >= 13:
                return _d(ctx.bid(4, my_major) if h.length(my_major) >= 6 else "3NT", "game")
            return _d("2NT", "invite in NT")
        # Generic: FSF / own long suit / preference / NT.
        if first.tag in ("new_suit", "2over1") and rebid.suit in SUITS:
            suits_ours = ctx.view.natural_suits_of_side(ctx.side)
            fourth = [s for s in SUITS if s not in suits_ours]
            fits = [s for s in (M, rebid.suit) if h.length(s) >= (3 if s in MAJORS else 4)]
            if hcp >= 12 and not fits and cfg.fourth_suit_forcing and len(suits_ours) == 3 and len(fourth) == 1:
                t = fourth[0]
                if not h.stopper(t) or not h.balanced:
                    call = ctx.cheapest(t)
                    if call and int(call[0]) <= 3:
                        return _d(call, "fourth suit forcing")
        if first.tag == "new_suit" and first.suit in SUITS:
            mine_suit = first.suit
            raised = rebid.suit == mine_suit and rebid.tag == "raise"
            opener_est = ctx.view.seats[ctx.partner].estimate_hcp()
            if raised:
                return None  # placement handles game/invite decisions in our fit
            if h.length(mine_suit) >= 6 and mine_suit in MAJORS:
                if hcp + opener_est >= 25:
                    return _d(ctx.bid(4, mine_suit), "six-card major: game")
                if hcp >= 10:
                    return _d(ctx.jump(mine_suit), "six-card major: invite")
                return _d(ctx.cheapest(mine_suit), "rebid six-card major")
            if M in MAJORS and h.length(M) >= 3 and rebid.suit != M:
                if hcp + opener_est >= 25:
                    return _d(ctx.bid(4, M), "support opener's major: game")
                if hcp >= 10:
                    return _d(ctx.jump(M), "support opener's major: invite")
                return _d(ctx.cheapest(M), "preference to opener's major")
        return None

    # ------------------------------------------------------------------ NMF / FSF continuations
    def _nmf_fsf_flow(self, ctx: _Ctx) -> Optional[Decision]:
        op = ctx.opening
        if op is None or op.tag != "open1" or side_of(op.seat) != ctx.side or not ctx.uncontested:
            return None
        h = ctx.hand
        hcp = h.hcp
        p = ctx.partner_last_np
        if p is None or p is not ctx.partner_last:
            return None
        # Opener answers new minor forcing.
        if p.tag == "nmf" and op.seat == ctx.seat:
            M = p.extra["major"]
            other = "S" if M == "H" else "H"
            if h.length(M) >= 3:
                return _d(ctx.bid(3, M) if hcp >= 14 else ctx.bid(2, M), "NMF: three-card support")
            if h.length(other) >= 4 and ctx.bid(2, other):
                return _d(ctx.bid(2, other), "NMF: four cards in the other major")
            return _d(ctx.bid(3, "NT") if hcp >= 14 else ctx.bid(2, "NT"), "NMF: no fit")
        # Responder continues after opener's NMF answer.
        mine = ctx.my_calls
        if op.seat == ctx.partner and len(mine) == 2 and mine[1].tag == "nmf":
            M = mine[1].extra["major"]
            # Opener showed 3-card support for my 5-card major, or four of the other major.
            if p.suit == M or (p.suit in MAJORS and h.length(p.suit) >= 4):
                fit_suit = p.suit
                max_shown = int(p.call[0]) == 3
                if hcp >= 13 or (max_shown and hcp >= 11):
                    return _d(ctx.bid(4, fit_suit), "NMF: fit found, game")
                return _d(ctx.bid(3, fit_suit) if not max_shown else "P", "NMF: fit found, invite")
            if p.call == "2NT":
                return _d(ctx.bid(3, "NT") if hcp >= 13 else "P", "NMF: no fit opposite minimum")
            return Decision("P", "NMF: opener placed the contract")
        # Opener answers fourth suit forcing.
        if p.tag == "fsf" and op.seat == ctx.seat:
            t = p.call[1:]
            partner_first = next((i.suit for i in ctx.partner_calls if i.suit in SUITS and not i.artificial), None)
            if h.stopper(t):
                return _d(ctx.cheapest("NT"), "FSF: stopper in the fourth suit")
            if partner_first and h.length(partner_first) >= 3:
                return _d(ctx.cheapest(partner_first), "FSF: three-card support")
            own = op.suit
            return _d(ctx.cheapest(own), "FSF: rebid own suit")
        return None

    # ------------------------------------------------------------------ competition
    def _overcall(self, ctx: _Ctx) -> Optional[Decision]:
        op = ctx.opening
        if op is None or side_of(op.seat) == ctx.side or ctx.my_calls or ctx.partner_calls:
            return None
        h = ctx.hand
        hcp = h.hcp
        their_suits = ctx.view.opponent_suits(ctx.side)
        last = ctx.last_bid
        t = last[1:]
        level = int(last[0])
        balancing = len(ctx.auction.calls) >= 2 and ctx.auction.calls[-2:] == ["P", "P"] and ctx.last_bid_seat == lho_of(ctx.seat)
        adj = 3 if balancing else 0
        unbid = [s for s in SUITS if s not in their_suits]
        if t == "NT":
            if hcp >= 15 and level <= 2:
                return _d("X", "penalty double of their NT")
            long = [s for s in SUITS if h.length(s) >= 6 and h.decent_suit(s)]
            if long and 8 - adj <= hcp <= 15:
                return _d(ctx.cheapest(_best_of(h, long)), "natural overcall of NT")
            return Decision("P", "pass over their NT")
        if level >= 3:
            short_ok = h.length(t) <= 2 and all(h.length(s) >= 3 for s in unbid)
            if ctx.cfg.takeout_doubles and hcp >= 13 - adj and short_ok:
                return _d("X", "takeout double of preempt")
            if h.balanced and 16 <= hcp <= 19 and h.stopper(t) and ctx.bid(3, "NT"):
                return _d(ctx.bid(3, "NT"), "3NT over preempt")
            five = [s for s in unbid if h.length(s) >= 5 and h.good_suit(s)]
            if five and hcp >= 13:
                call = ctx.cheapest(_best_of(h, five))
                if call and int(call[0]) <= 4:
                    return _d(call, "overcall of preempt")
            return Decision("P", "pass over preempt")
        if h.balanced and 15 - adj <= hcp <= 18 and h.stopper(t) and level == 1:
            return _d(ctx.bid(1, "NT"), "1NT overcall (15-18)")
        short_ok = h.length(t) <= 2 and all(h.length(s) >= 3 for s in unbid)
        if ctx.cfg.takeout_doubles and ((hcp >= 12 - adj and short_ok) or hcp >= 18):
            return _d("X", "takeout double")
        five = [s for s in unbid if h.length(s) >= 5 and h.decent_suit(s)]
        if five:
            s = _best_of(h, five)
            call = ctx.cheapest(s)
            if call:
                lvl = int(call[0])
                if lvl == 1 and 8 - adj <= hcp <= 17:
                    return _d(call, "one-level overcall")
                if lvl == 2 and 11 - adj <= hcp <= 17 and (h.length(s) >= 6 or h.good_suit(s)):
                    return _d(call, "two-level overcall")
        return Decision("P", "no overcall")

    def _advance(self, ctx: _Ctx) -> Optional[Decision]:
        op = ctx.opening
        if op is None or side_of(op.seat) == ctx.side or ctx.my_calls or not ctx.partner_calls:
            return None
        h = ctx.hand
        hcp = h.hcp
        p = ctx.partner_calls[0]
        # Only my first turn after partner's overcall/double; later turns go to placement.
        if any(i.index > p.index for i in ctx.view.calls_by(ctx.seat)):
            return None
        their_suits = ctx.view.opponent_suits(ctx.side)
        t = their_suits[-1] if their_suits else None
        if p.tag == "takeout_x":
            redoubled = ctx.rho_last is not None and ctx.rho_last.call == "XX"
            if not ctx.rho_passed and not redoubled and hcp <= 5:
                return Decision("P", "free to pass after their bid")
            unbid = [s for s in SUITS if s not in their_suits]
            majors = [m for m in MAJORS if m in unbid and h.length(m) >= 4]
            if hcp >= 12:
                if majors:
                    return _d(ctx.bid(4, _best_of(h, majors)), "game opposite takeout double")
                return _d(ctx.bid(3, "NT") if t and h.stopper(t) else ctx.cheapest(_best_of(h, unbid) or "C"), "game values")
            if t and h.stopper(t) and h.balanced and not majors:
                if 6 <= hcp <= 10 and ctx.bid(1, "NT"):
                    return _d(ctx.bid(1, "NT"), "1NT advance")
                if 11 <= hcp <= 12:
                    return _d(ctx.cheapest("NT"), "NT invite")
            suit = _best_of(h, majors) or _best_of(h, unbid)
            if suit is None:
                return Decision("P", "penalty pass")
            if 9 <= hcp <= 11:
                return _d(ctx.jump(suit) or ctx.cheapest(suit), "jump advance (9-11)")
            return _d(ctx.cheapest(suit), "advance the takeout double")
        if p.tag in ("overcall", "weak_jump") and p.suit in SUITS:
            s = p.suit
            sup = h.length(s)
            if sup >= 3:
                dp = h.dummy_points(s)
                if dp >= 13 and s in MAJORS:
                    return _d(ctx.bid(4, s), "game raise of overcall")
                if dp >= 10:
                    return _d(ctx.jump(s) or ctx.cheapest(s), "jump raise of overcall")
                if dp >= 6:
                    call = ctx.cheapest(s)
                    if call and int(call[0]) <= 3:
                        return _d(call, "raise partner's overcall")
            if t and h.stopper(t):
                if 8 <= hcp <= 11:
                    nt = ctx.cheapest("NT")
                    if nt and int(nt[0]) <= 2:
                        return _d(nt, "NT advance with stopper")
                if hcp >= 12:
                    return _d(ctx.bid(3, "NT"), "3NT advance")
            own = [x for x in SUITS if x not in their_suits and x != s and h.length(x) >= 5 and h.good_suit(x)]
            if own and hcp >= 8:
                call = ctx.cheapest(_best_of(h, own))
                if call and int(call[0]) <= 2:
                    return _d(call, "own suit")
            return Decision("P", "pass partner's overcall")
        if p.tag == "nt_overcall":
            hcp_partner = 16
            majors5 = [m for m in MAJORS if h.length(m) >= 5]
            combined = hcp + hcp_partner
            if majors5 and combined >= 25:
                return _d(ctx.bid(4, _best_of(h, majors5)), "game in major opposite 1NT overcall")
            if combined >= 25:
                return _d(ctx.bid(3, "NT"), "game opposite 1NT overcall")
            if combined >= 23:
                return _d(ctx.cheapest("NT"), "invite opposite 1NT overcall")
            if majors5 and h.length(majors5[0]) >= 6:
                return _d(ctx.cheapest(majors5[0]), "run to long major")
            return Decision("P", "pass 1NT overcall")
        return None

    # ------------------------------------------------------------------ general placement fallback
    def _placement(self, ctx: _Ctx) -> Optional[Decision]:
        h = ctx.hand
        view = ctx.view
        partner = view.seats[ctx.partner]
        partner_hcp = partner.estimate_hcp() if ctx.partner_calls else 0
        # Partner who has passed throughout is weak.
        if not ctx.partner_calls and any(i.call == "P" for i in view.calls_by(ctx.partner)):
            partner_hcp = 4
        fits = {s: h.length(s) + partner.lengths[s] for s in SUITS}
        agreed = view.agreed[ctx.side]
        trump = None
        if agreed in SUITS and fits.get(agreed, 0) >= 7:
            trump = agreed
        else:
            majors = [m for m in MAJORS if fits[m] >= 8]
            minors = [m for m in MINORS if fits[m] >= 8]
            if majors:
                trump = max(majors, key=lambda m: (fits[m], STRAIN_INDEX[m]))
            elif minors:
                trump = max(minors, key=lambda m: (fits[m], STRAIN_INDEX[m]))
        my_points = h.hcp
        if trump is not None and partner.lengths[trump] >= h.length(trump):
            my_points = h.dummy_points(trump)
        elif trump is not None:
            my_points = h.total_points
        combined = my_points + partner_hcp
        last = ctx.last_bid
        nt_ok = self._nt_ok(ctx) or (h.semi_balanced and not view.opponent_suits(ctx.side))

        # Opponents redoubled our low-level double: run to our longest suit rather than sit.
        last_np = ctx.auction.last_non_pass()
        if (last is not None and not ctx.our_contract and last_np is not None and last_np[0] == "XX"
                and int(last[0]) <= 2):
            their = last[1:]
            options = [s for s in SUITS if s != their]
            suit = max(options, key=lambda s: (fits[s], h.length(s), STRAIN_INDEX[s]))
            return _d(ctx.cheapest(suit), "run from their redouble")

        # Opponents own the contract: compete with a fit, or penalize, else pass.
        if last is not None and not ctx.our_contract:
            if trump is not None and ctx.partner_calls:
                total_trumps = fits[trump]
                call = ctx.cheapest(trump)
                if call and int(call[0]) <= total_trumps - 6 and combined >= 18:
                    if int(call[0]) >= GAME_LEVEL[trump] or combined < 25:
                        return _d(call, "compete: law of total tricks")
                if combined >= 25 and ctx.bid(GAME_LEVEL[trump], trump):
                    return _d(ctx.bid(GAME_LEVEL[trump], trump), "bid our game over their interference")
            their = last[1:]
            if (their in SUITS and int(last[0]) >= 2 and h.length(their) >= 4 and h.top_honors(their, 5) >= 2
                    and combined >= 22 and ctx.legal("X")):
                return _d("X", "penalty double: trumps and values")
            if their == "NT" and combined >= 24 and ctx.legal("X"):
                return _d("X", "penalty double of NT")
            return Decision("P", "pass: no fit to compete")

        if last is None:
            return Decision("P", "pass")

        last_level, last_strain = int(last[0]), last[1:]
        partner_np = ctx.partner_last_np
        # Partner just signed off in game or higher (not a forcing ask): respect it unless slam.
        if (partner_np is not None and partner_np is ctx.partner_last and is_contract(partner_np.call)
                and int(partner_np.call[0]) >= GAME_LEVEL[partner_np.call[1:]] and combined < 33):
            return Decision("P", "partner placed the contract")

        # Choose a target contract.
        if trump is not None and (trump in MAJORS or not nt_ok or combined >= 29):
            rkcb = self._maybe_rkcb(ctx, trump, combined)
            if rkcb is not None:
                return rkcb
            if combined >= 33:
                target = (7 if combined >= 37 else 6, trump)
            elif combined >= 25 or ctx.game_forcing:
                target = (GAME_LEVEL[trump], trump)
            elif combined >= 23:
                target = (GAME_LEVEL[trump] - 1, trump)
            elif ctx.our_contract and last_strain == trump:
                return Decision("P", "partscore in our fit: pass")
            else:
                target = (cheapest_level(trump, last), trump)
        elif nt_ok:
            if combined >= 33:
                target = (7 if combined >= 37 else 6, "NT")
            elif combined >= 25 or ctx.game_forcing:
                target = (3, "NT")
            elif combined >= 23:
                target = (2, "NT")
            else:
                return Decision("P", "partscore: pass")
        else:
            own = [s for s in SUITS if h.length(s) >= 6]
            if (combined >= 25 or ctx.game_forcing) and own:
                s = _best_of(h, own)
                lvl = GAME_LEVEL[s] if s in MAJORS or not ctx.bid(3, "NT") else 3
                target = (lvl, s if lvl != 3 or s in MAJORS else "NT")
            elif combined >= 25 or ctx.game_forcing:
                unstopped = [s for s in view.opponent_suits(ctx.side) if not h.stopper(s)]
                target = (3, "NT") if not unstopped else (GAME_LEVEL[_best_of(h, list(SUITS))], _best_of(h, list(SUITS)))
            else:
                return Decision("P", "no fit, no values: pass")

        level, strain = target
        level = min(level, 7)
        target_call = f"{level}{strain}"
        if bid_rank(target_call) <= bid_rank(last):
            # Already at or past the target. Fix the strain only if it is clearly wrong.
            if ctx.our_contract and trump and last_strain not in (trump, "NT") and fits.get(last_strain, 0) < 7:
                call = ctx.cheapest(trump)
                if call and int(call[0]) <= max(level, GAME_LEVEL[trump]):
                    return _d(call, "correct to our fit")
            return Decision("P", "contract is high enough")
        if ctx.our_contract and last_strain == strain:
            # Raising our own strain: go straight to the target level.
            return _d(ctx.legal(target_call), "raise to target")
        if ctx.our_contract and fits.get(last_strain, 0) >= 8 and last_strain in SUITS and strain == "NT":
            call = ctx.bid(max(level, last_level), last_strain) if level >= 3 else None
            return _d(ctx.legal(target_call) or call, "place the contract")
        return _d(ctx.legal(target_call), "place the contract")
