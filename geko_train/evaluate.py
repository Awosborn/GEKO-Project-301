"""Evaluation against double-dummy par.

``auction_report`` bids each deal with a bidder function (the engine, a trained model, or
the v1 model) and compares the resulting contract with par:

* mean_abs_imps  : average |IMPs| between the contract's DD score and par (lower is better)
* made_rate      : share of contracts that make double dummy
* missed_game / missed_slam : par is a game/slam for a side that stopped lower
* failed_game    : game or slam bid that fails double dummy
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Mapping, Optional, Sequence

from .bridge import (
    GAME_LEVEL_BY_STRAIN,
    Auction,
    Contract,
    contract_score_ns,
    imps,
    side_of,
)
from .dds import DealAnalysis

Bidder = Callable[[Mapping[int, Sequence[str]], int, str], List[str]]


@dataclass
class BoardResult:
    calls: List[str]
    contract: Optional[Contract]
    score_ns: int
    par_ns: int
    imps_vs_par: int


@dataclass
class AuctionReport:
    boards: int
    mean_abs_imps: float
    made_rate: float
    missed_game_rate: float
    missed_slam_rate: float
    failed_game_rate: float
    passout_rate: float
    results: List[BoardResult] = field(default_factory=list, repr=False)

    def as_dict(self) -> Dict[str, float]:
        return {k: v for k, v in self.__dict__.items() if k != "results"}


def _par_level_class(analysis: DealAnalysis, vul: str) -> Dict[int, str]:
    """Best contract class ('slam', 'game', 'part') each side can make double dummy."""
    out = {}
    for side, seats in ((0, (1, 3)), (1, (2, 4))):
        best = "part"
        for (strain, seat), tricks in analysis.tricks.items():
            if seat not in seats:
                continue
            if tricks >= 12:
                best = "slam"
            elif tricks >= GAME_LEVEL_BY_STRAIN[strain] + 6 and best != "slam":
                best = "game"
        out[side] = best
    return out


def auction_report(bidder: Bidder, deals: Sequence[Mapping[int, Sequence[str]]], vuls: Sequence[str],
                   dealers: Sequence[int], analyses: Sequence[DealAnalysis], keep_results: bool = False) -> AuctionReport:
    results: List[BoardResult] = []
    made = missed_game = missed_slam = failed_game = passouts = 0
    for hands, vul, dealer, analysis in zip(deals, vuls, dealers, analyses):
        calls = bidder(hands, dealer, vul)
        auction = Auction(dealer, list(calls))
        contract = auction.final_contract()
        score = contract_score_ns(contract, analysis.tricks, vul)
        diff = imps(score - analysis.par_ns)
        results.append(BoardResult(list(calls), contract, score, analysis.par_ns, diff))
        if contract is None:
            passouts += 1
            continue
        tricks = analysis.tricks[(contract.strain, contract.declarer)]
        if tricks >= contract.target:
            made += 1
        elif contract.level >= GAME_LEVEL_BY_STRAIN[contract.strain]:
            failed_game += 1
        best = _par_level_class(analysis, vul)[side_of(contract.declarer)]
        is_game = contract.level >= GAME_LEVEL_BY_STRAIN[contract.strain]
        if best == "slam" and contract.level < 6 and analysis.par_ns * (1 if side_of(contract.declarer) == 0 else -1) > 0:
            missed_slam += 1
        elif best in ("game", "slam") and not is_game and analysis.par_ns * (1 if side_of(contract.declarer) == 0 else -1) > 0:
            missed_game += 1
    n = max(1, len(results))
    return AuctionReport(
        boards=len(results),
        mean_abs_imps=statistics.mean(abs(r.imps_vs_par) for r in results) if results else 0.0,
        made_rate=made / n,
        missed_game_rate=missed_game / n,
        missed_slam_rate=missed_slam / n,
        failed_game_rate=failed_game / n,
        passout_rate=passouts / n,
        results=results if keep_results else [],
    )
