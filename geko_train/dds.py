"""Double-dummy solver wrappers (endplay / Bo Haglund's DDS).

* ``analyze_deals``: for a batch of deals, tricks for every (strain, declarer) pair plus the
  par score (NS perspective) for each deal's vulnerability and dealer.
* ``card_values``: for a play position, tricks the side to play can still take after each legal card.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Mapping, Sequence, Tuple

from .bridge import SEATS, STRAINS, hands_to_pbn, normalize_card

# endplay enums: Denom spades=0, hearts=1, diamonds=2, clubs=3, nt=4 ; Player north=0 .. west=3
_DENOM_ROW = {"S": 0, "H": 1, "D": 2, "C": 3, "NT": 4}
_MAX_TABLES_PER_CALL = 32  # DDS limit is 40 full tables per call

TricksTable = Dict[Tuple[str, int], int]


@dataclass(frozen=True)
class DealAnalysis:
    tricks: TricksTable  # (strain, declarer seat 1..4) -> tricks
    par_ns: int          # par score from NS perspective


def _endplay():
    try:
        from endplay import dds, types
    except ImportError as exc:  # pragma: no cover - environment specific
        raise RuntimeError("endplay is required for double-dummy work: pip install endplay") from exc
    return dds, types


def _vul_enum(types, vul: str):
    return {"none": types.Vul.none, "NS": types.Vul.ns, "EW": types.Vul.ew, "both": types.Vul.both}[vul]


def analyze_deals(deals: Sequence[Mapping[int, Sequence[str]]], vuls: Sequence[str],
                  dealers: Sequence[int]) -> List[DealAnalysis]:
    """Double-dummy tricks table and par score for each deal (batched for speed)."""
    dds, types = _endplay()
    out: List[DealAnalysis] = []
    for start in range(0, len(deals), _MAX_TABLES_PER_CALL):
        stop = start + _MAX_TABLES_PER_CALL
        boards = [types.Deal(hands_to_pbn(hands)) for hands in deals[start:stop]]
        tables = dds.calc_all_tables(boards)
        for table, vul, dealer in zip(tables, vuls[start:stop], dealers[start:stop]):
            rows = table.to_list()  # [denom][player]
            tricks = {(strain, seat): int(rows[_DENOM_ROW[strain]][seat - 1])
                      for strain in STRAINS for seat in SEATS}
            par = dds.par(table, _vul_enum(types, vul), types.Player(dealer - 1))
            out.append(DealAnalysis(tricks=tricks, par_ns=int(par.score)))
    return out


def _to_endplay_card(card: str) -> str:
    card = normalize_card(card)
    rank, suit = card[:-1], card[-1]
    return f"{suit}{'T' if rank == '10' else rank}"


_SUIT_SYMBOLS = {"♠": "S", "♥": "H", "♦": "D", "♣": "C"}


def _from_endplay_card(card) -> str:
    text = str(card)
    suit = _SUIT_SYMBOLS.get(text[0], text[0])
    rank = text[1:]
    return f"{'10' if rank == 'T' else rank}{suit}"


def card_values(remaining: Mapping[int, Sequence[str]], *, trump: str, leader: int,
                trick_so_far: Sequence[Tuple[int, str]]) -> Dict[str, int]:
    """Tricks the side to play can still take (including the current trick) after each legal card.

    ``remaining``: cards each seat holds right now (cards already played to the current
    trick removed). ``trick_so_far``: (seat, card) pairs of the current trick in play
    order, starting with ``leader``.
    """
    dds, types = _endplay()
    hands = {seat: list(remaining[seat]) for seat in SEATS}
    for seat, card in trick_so_far:  # endplay replays the current trick from the leader
        hands[seat].append(card)
    deal = types.Deal(hands_to_pbn(hands))
    deal.first = types.Player(leader - 1)
    deal.trump = {"S": types.Denom.spades, "H": types.Denom.hearts, "D": types.Denom.diamonds,
                  "C": types.Denom.clubs, "NT": types.Denom.nt}[trump]
    for _seat, card in trick_so_far:
        deal.play(types.Card(_to_endplay_card(card)))
    return {_from_endplay_card(card): int(tricks) for card, tricks in dds.solve_board(deal)}
