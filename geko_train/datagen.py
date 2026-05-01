"""Training-data generation: random deals -> 2/1 engine auctions -> double-dummy labels.

Output (``<out>/shards``), one set of gzip JSONL files per shard of deals:
  deals_XXXXX.jsonl.gz  deal, DD tricks table, par, engine auction and its DD score
  bid_XXXXX.jsonl.gz    one row per call: inputs, engine (teacher) label, optional rollouts
  card_XXXXX.jsonl.gz   one row per card-play decision: inputs and DD trick value of every legal card
  done_XXXXX.json       written last; a shard with this marker is skipped on restart

Rollouts give the outcome signal for bidding: at a few decision points per deal, each
candidate call is followed by engine bidding to the end of the auction and scored double
dummy; the stored value is IMPs relative to the engine's own call.

Run:  python -m geko_train.datagen --out artifacts/data --deals 20000 --workers 8
"""

from __future__ import annotations

import argparse
import gzip
import json
import math
import os
import random
import sys
import time
from multiprocessing import get_context
from pathlib import Path
from typing import Dict, Iterator, List, Mapping, Optional, Sequence

from .bridge import (
    GAME_LEVEL_BY_STRAIN,
    STRAINS,
    Auction,
    Contract,
    Hand,
    bid_rank,
    cheapest_level,
    contract_score_ns,
    deal_random,
    dealer_for_board,
    imps,
    lho_of,
    seat_after,
    side_of,
    vul_dict,
    vulnerability_for_board,
)
from .dds import analyze_deals, card_values
from .engine import EngineConfig, TwoOverOneEngine

DATA_FORMAT_VERSION = 1


# --------------------------------------------------------------------------- io helpers
def write_jsonl_gz(path: Path, rows: Sequence[Mapping]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, separators=(",", ":")))
            fh.write("\n")
    os.replace(tmp, path)


def iter_jsonl_gz(paths: Sequence[Path]) -> Iterator[dict]:
    for path in paths:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    yield json.loads(line)


def shard_paths(data_dir: Path, kind: str, shards: Optional[Sequence[int]] = None) -> List[Path]:
    shard_dir = data_dir / "shards"
    done = sorted(int(p.stem.split("_")[1]) for p in shard_dir.glob("done_*.json"))
    if shards is not None:
        done = [s for s in done if s in set(shards)]
    return [shard_dir / f"{kind}_{s:05d}.jsonl.gz" for s in done]


def completed_shards(data_dir: Path) -> List[int]:
    return sorted(int(p.stem.split("_")[1]) for p in (data_dir / "shards").glob("done_*.json"))


# --------------------------------------------------------------------------- bidding rollouts
_GAME_AND_SLAM_CALLS = ("3NT", "4H", "4S", "5C", "5D", "6NT")


def candidate_calls(auction: Auction, engine_call: str, rng: random.Random, max_candidates: int) -> List[str]:
    """Engine call plus a sample of plausible alternatives (pass, doubles, cheap and jump bids, games)."""
    legal = set(auction.legal_calls())
    last = auction.last_contract()
    plausible = {"P"} | ({"X"} & legal) | ({"XX"} & legal)
    for strain in STRAINS:
        level = cheapest_level(strain, last[0] if last else None)
        for extra in (0, 1):
            call = f"{level + extra}{strain}"
            if level + extra <= 7 and call in legal:
                plausible.add(call)
    for call in _GAME_AND_SLAM_CALLS:
        if call in legal and (last is None or bid_rank(call) - bid_rank(last[0]) <= 12):
            plausible.add(call)
    plausible.discard(engine_call)
    others = sorted(plausible)
    rng.shuffle(others)
    return [engine_call] + others[: max(0, max_candidates - 1)]


def rollout_score(engine: TwoOverOneEngine, hands: Mapping[int, Hand], dealer: int, vul: str,
                  prefix: Sequence[str], call: str, tricks, side: int) -> int:
    auction = Auction(dealer, list(prefix))
    auction.append(call)
    while not auction.is_complete() and len(auction.calls) < 60:
        auction.append(engine.choose(hands[auction.next_seat], auction, vul).call)
    while not auction.is_complete():
        auction.append("P")
    score_ns = contract_score_ns(auction.final_contract(), tricks, vul)
    return score_ns if side == 0 else -score_ns


# --------------------------------------------------------------------------- card play
def play_rows(hands: Mapping[int, Sequence[str]], contract: Contract, calls: Sequence[str], vul: str,
              rng: random.Random, explore: float, deal_id: str) -> List[dict]:
    from .runtime import card_runtime

    declarer, dummy = contract.declarer, contract.dummy
    trump = None if contract.strain == "NT" else contract.strain
    remaining = {seat: list(cards) for seat, cards in hands.items()}
    leader = lho_of(declarer)
    play_prefix: List[dict] = []
    rows: List[dict] = []
    runtime_contract = contract.as_runtime()
    vul_map = vul_dict(vul)
    for _trick in range(13):
        trick: List[tuple] = []
        for k in range(4):
            seat = seat_after(leader, k)
            legal = card_runtime.legal_cards(hand_cards=remaining[seat], trick_cards=[c for _, c in trick])
            if len(legal) == 1:
                card = legal[0]
            else:
                values = card_values(remaining, trump=contract.strain, leader=leader, trick_so_far=trick)
                visible = list(remaining[dummy]) if play_prefix else []
                rows.append({
                    "deal": deal_id,
                    "seat_to_act": seat,
                    "hand_cards": list(remaining[seat]),
                    "play_prefix": list(play_prefix),
                    "derived_contract": runtime_contract,
                    "visible_dummy_hand": visible,
                    "vulnerability": vul_map,
                    "auction_bids": list(calls),
                    "card_values": values,
                })
                best = max(values.values())
                optimal = [c for c in legal if values.get(c) == best] or legal
                card = rng.choice(legal) if rng.random() < explore else rng.choice(optimal)
            remaining[seat].remove(card)
            trick.append((seat, card))
            play_prefix.append({"player": seat, "card": card})
        leader = card_runtime.trick_winner(trick, trump=trump)
    return rows


# --------------------------------------------------------------------------- shard worker
def generate_shard(task: dict) -> dict:
    shard = int(task["shard"])
    out_dir = Path(task["out_dir"]) / "shards"
    shard_size = int(task["shard_size"])
    first_board = shard * shard_size + 1
    n = min(shard_size, int(task["deals"]) - shard * shard_size)
    rng = random.Random(int(task["seed"]) * 1_000_003 + shard)
    engine = TwoOverOneEngine(EngineConfig.from_dict(task["engine"]))
    started = time.time()

    boards = list(range(first_board, first_board + n))
    deals = [deal_random(rng) for _ in boards]
    vuls = [vulnerability_for_board(b) for b in boards]
    dealers = [dealer_for_board(b) for b in boards]
    analyses = analyze_deals(deals, vuls, dealers)

    deal_rows, bid_rows, card_rows = [], [], []
    for board, hands, vul, dealer, analysis in zip(boards, deals, vuls, dealers, analyses):
        deal_id = f"{task['seed']}-{board}"
        hand_objs = {seat: Hand.of(cards) for seat, cards in hands.items()}
        decisions = engine.bid_deal(hand_objs, dealer, vul)
        calls = [d.call for d in decisions]
        auction = Auction(dealer, calls)
        contract = auction.final_contract()
        score_ns = contract_score_ns(contract, analysis.tricks, vul)
        deal_rows.append({
            "deal": deal_id, "board": board, "dealer": dealer, "vul": vul,
            "hands": {str(s): c for s, c in hands.items()},
            "tricks": {f"{strain}{seat}": t for (strain, seat), t in analysis.tricks.items()},
            "par_ns": analysis.par_ns, "engine_calls": calls,
            "engine_contract": str(contract) if contract else "passout", "engine_score_ns": score_ns,
        })
        points = set(rng.sample(range(len(calls)), min(int(task["rollout_points"]), len(calls))))
        for i, decision in enumerate(calls):
            seat = seat_after(dealer, i)
            row = {"deal": deal_id, "dealer": dealer, "vul": vul, "seat": seat, "hand": hands[seat],
                   "prefix": calls[:i], "label": decision, "reason": decisions[i].reason}
            if i in points:
                prefix_auction = Auction(dealer, calls[:i])
                cands = candidate_calls(prefix_auction, decision, rng, int(task["max_candidates"]))
                side = side_of(seat)
                values = [rollout_score(engine, hand_objs, dealer, vul, calls[:i], c, analysis.tricks, side)
                          for c in cands]
                row["rollout"] = {"calls": cands, "imps": [imps(v - values[0]) for v in values]}
            bid_rows.append(row)
        if contract is not None and rng.random() < float(task["card_fraction"]):
            card_rows.extend(play_rows(hands, contract, calls, vul, rng, float(task["card_explore"]), deal_id))

    write_jsonl_gz(out_dir / f"deals_{shard:05d}.jsonl.gz", deal_rows)
    write_jsonl_gz(out_dir / f"bid_{shard:05d}.jsonl.gz", bid_rows)
    write_jsonl_gz(out_dir / f"card_{shard:05d}.jsonl.gz", card_rows)
    stats = {"shard": shard, "deals": n, "bid_rows": len(bid_rows), "card_rows": len(card_rows),
             "seconds": round(time.time() - started, 2)}
    (out_dir / f"done_{shard:05d}.json").write_text(json.dumps(stats), encoding="utf-8")
    return stats


# --------------------------------------------------------------------------- driver
def run_datagen(out_dir: Path, deals: int, *, seed: int = 1, shard_size: int = 256, workers: int = 0,
                card_fraction: float = 0.2, rollout_points: int = 4, max_candidates: int = 8,
                card_explore: float = 0.1, engine: Optional[EngineConfig] = None, log=print) -> dict:
    out_dir = Path(out_dir)
    (out_dir / "shards").mkdir(parents=True, exist_ok=True)
    engine = engine or EngineConfig()
    total_shards = math.ceil(deals / shard_size)
    done = set(completed_shards(out_dir))
    base = {"out_dir": str(out_dir), "deals": deals, "seed": seed, "shard_size": shard_size,
            "card_fraction": card_fraction, "rollout_points": rollout_points,
            "max_candidates": max_candidates, "card_explore": card_explore, "engine": engine.as_dict()}
    todo = [dict(base, shard=s) for s in range(total_shards) if s not in done]
    workers = workers or max(1, (os.cpu_count() or 2) - 1)
    log(f"datagen: {deals} deals in {total_shards} shards ({len(done)} already done), {workers} workers")
    started = time.time()
    finished = 0
    if todo:
        if workers == 1:
            iterator = map(generate_shard, todo)
            pool = None
        else:
            pool = get_context("spawn").Pool(workers)
            iterator = pool.imap_unordered(generate_shard, todo)
        try:
            for stats in iterator:
                finished += 1
                elapsed = time.time() - started
                eta = elapsed / finished * (len(todo) - finished)
                log(f"  shard {stats['shard']:5d}: {stats['bid_rows']} bid rows, {stats['card_rows']} card rows "
                    f"({finished}/{len(todo)}, eta {eta / 60:.1f} min)")
        finally:
            if pool is not None:
                pool.close()
                pool.join()
    manifest = {
        "format_version": DATA_FORMAT_VERSION,
        "deals": deals, "seed": seed, "shard_size": shard_size, "shards": total_shards,
        "card_fraction": card_fraction, "rollout_points": rollout_points, "max_candidates": max_candidates,
        "card_explore": card_explore, "engine": engine.as_dict(),
        "totals": _totals(out_dir),
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    log(f"datagen done in {(time.time() - started) / 60:.1f} min: {manifest['totals']}")
    return manifest


def _totals(out_dir: Path) -> Dict[str, int]:
    totals = {"deals": 0, "bid_rows": 0, "card_rows": 0}
    for path in (out_dir / "shards").glob("done_*.json"):
        stats = json.loads(path.read_text(encoding="utf-8"))
        for key in totals:
            totals[key] += int(stats.get(key, 0))
    return totals


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--deals", type=int, default=2000)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--shard-size", type=int, default=256)
    parser.add_argument("--workers", type=int, default=0, help="0 = all cores but one")
    parser.add_argument("--card-fraction", type=float, default=0.2, help="share of deals played out for card data")
    parser.add_argument("--rollout-points", type=int, default=4, help="decision points per deal with outcome rollouts")
    parser.add_argument("--max-candidates", type=int, default=8)
    parser.add_argument("--card-explore", type=float, default=0.1)
    args = parser.parse_args(argv)
    run_datagen(args.out, args.deals, seed=args.seed, shard_size=args.shard_size, workers=args.workers,
                card_fraction=args.card_fraction, rollout_points=args.rollout_points,
                max_candidates=args.max_candidates, card_explore=args.card_explore)
    return 0


if __name__ == "__main__":
    sys.exit(main())
