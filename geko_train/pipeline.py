"""End-to-end training pipeline: datagen -> train bidding -> train card play -> evaluate -> export.

Local smoke run (minutes on a laptop):
    python -m geko_train pipeline --out artifacts/smoke --deals 1000 --eval-deals 150 \
        --epochs-a 20 --epochs-b 3 --card-epochs 4 --batch-size 128 --hidden-dim 256
    (small data needs small batches: with the default --batch-size 1024 the bidding model sees too few
    gradient steps and collapses to always passing; the quality checks in report.md flag that.)

Output layout (``--out``):
    data/                 generated shards (reused on restart; pass --data-dir to share)
    model/bid/            v2 bidding model  (load with GEKO_BID_MODEL_DIR or --bid-model-dir)
    model/card/           v2 card-play model (GEKO_CARD_MODEL_DIR or --card-model-dir)
    report.json / .md     training metrics and before/after evaluation against double-dummy par
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from .bridge import Hand, vul_dict
from .datagen import iter_jsonl_gz, run_datagen, shard_paths
from .dds import DealAnalysis
from .engine import TwoOverOneEngine
from .evaluate import auction_report
from .runtime import RUNTIME_ROOT, bid_runtime, card_runtime, strategy_answers
from .train import TrainConfig, config_dict, is_validation, train_bid, train_card

V1_BID_DIR = RUNTIME_ROOT / "BEST_BIDDING" / "model"
V1_CARD_DIR = RUNTIME_ROOT / "BEST_CARD_PLAY" / "model"
INSTALL_BID_DIR = RUNTIME_ROOT / "BEST_BIDDING_V2" / "model"
INSTALL_CARD_DIR = RUNTIME_ROOT / "BEST_CARD_PLAY_V2" / "model"
EVAL_SEED_OFFSET = 7919


# --------------------------------------------------------------------------- bidders for evaluation
def engine_bidder():
    engine = TwoOverOneEngine()

    def bid(hands, dealer, vul):
        return [d.call for d in engine.bid_deal({s: Hand.of(c) for s, c in hands.items()}, dealer, vul)]

    return bid


def model_bidder(model_dir: Path, profile: int):
    """Bid all four seats with a runtime BiddingModel (the exact play-time code path)."""
    model = bid_runtime.BiddingModel(model_dir)
    answers = strategy_answers(profile)

    def bid(hands, dealer, vul):
        calls: List[str] = []
        vulnerability = vul_dict(vul)
        while not bid_runtime.auction_complete(calls) and len(calls) < 60:
            seat = bid_runtime.seat_after_calls(dealer, len(calls))
            result = model.predict(seat_to_act=seat, hand_cards=hands[seat], bid_prefix=calls, dealer=dealer,
                                   vulnerability=vulnerability, strategy_answers=answers, top_k=1)
            calls.append(str(result["recommended_bid"]))
        while not bid_runtime.auction_complete(calls):
            calls.append("P")
        return calls

    return bid


def load_eval_deals(data_dir: Path, limit: int, validation_only: bool = False):
    deals, vuls, dealers, analyses = [], [], [], []
    for row in iter_jsonl_gz(shard_paths(data_dir, "deals")):
        if validation_only and not is_validation(row["deal"]):
            continue
        deals.append({int(s): cards for s, cards in row["hands"].items()})
        vuls.append(row["vul"])
        dealers.append(int(row["dealer"]))
        tricks = {(key[:-1], int(key[-1])): int(v) for key, v in row["tricks"].items()}
        analyses.append(DealAnalysis(tricks=tricks, par_ns=int(row["par_ns"])))
        if len(deals) >= limit:
            break
    return deals, vuls, dealers, analyses


def card_report(model_dir: Path, data_dir: Path, limit: int, validation_only: bool = False) -> Dict[str, float]:
    """DD trick loss of a card model on held-out positions, through the runtime predict() path."""
    model = card_runtime.BestCardPlayModel(model_dir)
    optimal = count = 0
    loss = 0.0
    for row in iter_jsonl_gz(shard_paths(data_dir, "card")):
        if validation_only and not is_validation(row["deal"]):
            continue
        result = model.predict(seat_to_act=row["seat_to_act"], hand_cards=row["hand_cards"],
                               play_prefix=row["play_prefix"], auction_bids=row.get("auction_bids"),
                               derived_contract=row["derived_contract"], visible_dummy_hand=row["visible_dummy_hand"],
                               vulnerability=row["vulnerability"], top_k=1)
        values = row["card_values"]
        best = max(values.values())
        chosen = values.get(str(result["recommended_card"]), min(values.values()))
        optimal += int(chosen == best)
        loss += best - chosen
        count += 1
        if count >= limit:
            break
    return {"positions": count, "optimal_rate": optimal / max(1, count), "mean_trick_loss": loss / max(1, count)}


# --------------------------------------------------------------------------- pipeline
def run_pipeline(args: argparse.Namespace, log=print) -> Dict[str, object]:
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    data_dir = Path(args.data_dir) if args.data_dir else out / "data"
    model_dir = out / "model"
    started = time.time()
    report: Dict[str, object] = {"args": {k: str(v) for k, v in vars(args).items() if k != "func"}}

    if not args.skip_datagen:
        report["datagen"] = run_datagen(
            data_dir, args.deals, seed=args.seed, shard_size=args.shard_size, workers=args.workers,
            card_fraction=args.card_fraction, rollout_points=args.rollout_points,
            max_candidates=args.max_candidates, card_explore=args.card_explore, log=log)

    cfg = TrainConfig(hidden_dim=args.hidden_dim, batch_size=args.batch_size, lr=args.lr,
                      epochs_a=args.epochs_a, epochs_b=args.epochs_b, outcome_lambda=args.outcome_lambda,
                      outcome_tau=args.outcome_tau, profile=args.profile, device=args.device,
                      workers=args.workers, checkpoint_dir=args.checkpoint_dir)
    report["train_config"] = config_dict(cfg)
    report["bid_training"] = train_bid(data_dir, model_dir / "bid", cfg, log=log)
    card_cfg = TrainConfig(**{**config_dict(cfg), "epochs_a": args.card_epochs, "epochs_b": 0})
    report["card_training"] = train_card(data_dir, model_dir / "card", card_cfg, log=log)

    # Before / after evaluation on a separately generated deal set (different seed, never trained on).
    eval_dir = Path(args.eval_dir) if args.eval_dir else out / "eval_data"
    run_datagen(eval_dir, args.eval_deals, seed=args.seed + EVAL_SEED_OFFSET, shard_size=args.shard_size,
                workers=args.workers, card_fraction=0.5, rollout_points=0, card_explore=args.card_explore, log=log)
    deals, vuls, dealers, analyses = load_eval_deals(eval_dir, args.eval_deals)
    log(f"evaluating bidding on {len(deals)} held-out deals against double-dummy par")
    bidders = {"engine_teacher": engine_bidder(), "v2_model": model_bidder(model_dir / "bid", args.profile)}
    if V1_BID_DIR.exists() and not args.no_v1_compare:
        bidders["v1_model"] = model_bidder(V1_BID_DIR, args.profile)
    report["bidding_eval"] = {name: auction_report(b, deals, vuls, dealers, analyses).as_dict()
                              for name, b in bidders.items()}
    card_eval = {"v2_model": card_report(model_dir / "card", eval_dir, args.card_eval_rows)}
    if V1_CARD_DIR.exists() and not args.no_v1_compare:
        card_eval["v1_model"] = card_report(V1_CARD_DIR, eval_dir, args.card_eval_rows)
    report["card_eval"] = card_eval
    report["minutes"] = round((time.time() - started) / 60, 2)
    report["problems"] = quality_problems(report)

    for key in ("bid_training", "card_training"):
        report[key] = {k: v for k, v in report[key].items() if k != "history"} | {"epochs": len(report[key]["history"])}
    (out / "report.json").write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    (out / "report.md").write_text(render_markdown(report), encoding="utf-8")
    log(render_markdown(report))

    if args.install:
        if report["problems"] and not args.force_install:
            log("NOT installing: the trained models failed the quality checks above (use --force-install to override)")
        else:
            install_models(model_dir, log=log)
    return report


def quality_problems(report: Dict[str, object]) -> List[str]:
    """Sanity checks that catch a degenerate model before it reaches the player."""
    problems: List[str] = []
    bid_eval = report.get("bidding_eval", {})
    v2, teacher = bid_eval.get("v2_model"), bid_eval.get("engine_teacher")
    if v2 and teacher and v2["passout_rate"] > teacher["passout_rate"] + 0.2:
        problems.append(f"bidding model passes out {v2['passout_rate']:.0%} of boards "
                        f"(teacher {teacher['passout_rate']:.0%}): likely undertrained, collapsed to Pass")
    v1 = bid_eval.get("v1_model")
    if v2 and v1 and v2["mean_abs_imps"] > v1["mean_abs_imps"]:
        problems.append(f"bidding model is worse than v1 against par ({v2['mean_abs_imps']:.2f} vs "
                        f"{v1['mean_abs_imps']:.2f} mean abs IMPs)")
    card = report.get("card_eval", {})
    if card.get("v2_model") and card.get("v1_model") and card["v2_model"]["optimal_rate"] < card["v1_model"]["optimal_rate"]:
        problems.append(f"card model is worse than v1 ({card['v2_model']['optimal_rate']:.1%} vs "
                        f"{card['v1_model']['optimal_rate']:.1%} optimal cards)")
    return problems


def install_models(model_dir: Path, log=print) -> None:
    """Copy trained models into the runtime package; the player then prefers them over v1."""
    for src, dst in ((model_dir / "bid", INSTALL_BID_DIR), (model_dir / "card", INSTALL_CARD_DIR)):
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(src, dst)
        log(f"installed {src} -> {dst}")


def render_markdown(report: Dict[str, object]) -> str:
    lines = ["# GEKO v2 training report", ""]
    bid_eval = report.get("bidding_eval", {})
    if bid_eval:
        lines += ["## Bidding vs double-dummy par (held-out deals; lower |IMPs| is better)", "",
                  "| bidder | boards | mean abs IMPs | made | missed game | missed slam | failed game | passed out |",
                  "|---|---|---|---|---|---|---|---|"]
        for name, r in bid_eval.items():
            lines.append(f"| {name} | {r['boards']} | {r['mean_abs_imps']:.2f} | {r['made_rate']:.1%} | "
                         f"{r['missed_game_rate']:.1%} | {r['missed_slam_rate']:.1%} | {r['failed_game_rate']:.1%} | "
                         f"{r['passout_rate']:.1%} |")
        lines.append("")
    card_eval = report.get("card_eval", {})
    if card_eval:
        lines += ["## Card play on held-out positions (double dummy)", "",
                  "| model | positions | optimal card | mean trick loss |", "|---|---|---|---|"]
        for name, r in card_eval.items():
            lines.append(f"| {name} | {r['positions']} | {r['optimal_rate']:.1%} | {r['mean_trick_loss']:.3f} |")
        lines.append("")
    bt = report.get("bid_training", {})
    ct = report.get("card_training", {})
    if bt:
        lines.append(f"Bidding model: best epoch {bt.get('best_epoch')}, teacher agreement {bt.get('val_teacher_acc', 0):.1%}.")
    if ct:
        lines.append(f"Card model: best epoch {ct.get('best_epoch')}.")
    lines.append(f"Total time: {report.get('minutes')} min.")
    problems = report.get("problems") or []
    lines += ["", "## Quality checks", ""] + ([f"- **FAIL**: {p}" for p in problems] or ["- all passed"])
    return "\n".join(lines) + "\n"


def add_pipeline_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, default=None, help="reuse/generate data here (default <out>/data)")
    parser.add_argument("--skip-datagen", action="store_true")
    parser.add_argument("--deals", type=int, default=2000)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--shard-size", type=int, default=256)
    parser.add_argument("--workers", type=int, default=0)
    parser.add_argument("--card-fraction", type=float, default=0.2)
    parser.add_argument("--rollout-points", type=int, default=4)
    parser.add_argument("--max-candidates", type=int, default=8)
    parser.add_argument("--card-explore", type=float, default=0.1)
    parser.add_argument("--hidden-dim", type=int, default=512)
    parser.add_argument("--batch-size", type=int, default=1024)
    parser.add_argument("--lr", type=float, default=1e-3)
    parser.add_argument("--epochs-a", type=int, default=4, help="bidding: teacher-imitation epochs")
    parser.add_argument("--epochs-b", type=int, default=3, help="bidding: outcome-blend epochs")
    parser.add_argument("--card-epochs", type=int, default=6)
    parser.add_argument("--outcome-lambda", type=float, default=0.5)
    parser.add_argument("--outcome-tau", type=float, default=3.0)
    parser.add_argument("--profile", type=int, default=31)
    parser.add_argument("--device", default="auto")
    parser.add_argument("--checkpoint-dir", default=None, help="resume state for interrupted runs")
    parser.add_argument("--eval-deals", type=int, default=500)
    parser.add_argument("--eval-dir", type=Path, default=None, help="held-out eval deals (default <out>/eval_data)")
    parser.add_argument("--card-eval-rows", type=int, default=3000)
    parser.add_argument("--no-v1-compare", action="store_true")
    parser.add_argument("--install", action="store_true",
                        help="copy trained models into MVP/GEKO_PLAYABLE_MODEL/*_V2 so the player uses them")
    parser.add_argument("--force-install", action="store_true", help="install even if quality checks fail")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_pipeline_args(parser)
    run_pipeline(parser.parse_args(argv))
    return 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    sys.exit(main())
