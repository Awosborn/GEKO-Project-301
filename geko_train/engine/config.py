"""Switchable conventions for the 2/1 engine.

Every convention in the core card is a flag so later work can add or remove modules
(inverted minors, splinters, Michaels, ...) without rewriting the engine. Turning a flag
off makes the engine fall back to natural bidding for that situation.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from typing import Dict


@dataclass(frozen=True)
class EngineConfig:
    # Openings
    strong_2c: bool = True
    weak_twos: bool = True
    # Responses / constructive bidding
    two_over_one_gf: bool = True
    forcing_1nt: bool = True
    jacoby_2nt: bool = True
    stayman: bool = True
    jacoby_transfers: bool = True
    new_minor_forcing: bool = True
    fourth_suit_forcing: bool = True
    # Slam
    rkcb: bool = True  # Roman Key Card Blackwood 1430
    # Competition
    negative_doubles: bool = True
    takeout_doubles: bool = True

    def as_dict(self) -> Dict[str, bool]:
        return asdict(self)

    @staticmethod
    def from_dict(data: Dict[str, bool]) -> "EngineConfig":
        names = {f.name for f in fields(EngineConfig)}
        return EngineConfig(**{k: bool(v) for k, v in data.items() if k in names})


CORE_2OVER1 = EngineConfig()
