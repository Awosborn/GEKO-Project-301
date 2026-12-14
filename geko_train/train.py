"""Train the v2 bidding and card-play models and export them in the runtime's folder format.

Bidding (``train_bid``):
  stage A  imitate the 2/1 engine (teacher) on every call
  stage B  blend in the outcome signal: on rollout rows the target becomes
           (1 - lam) * teacher + lam * softmax(IMPs / tau) over the candidate calls
Card play (``train_card``):
  soft target over legal cards: softmax(beta * (dd_tricks - best_tricks)), so nearly all weight
  sits on double-dummy optimal cards

Both use the runtime's MLP layout (Linear-ReLU-Dropout-Linear-ReLU-Linear), so exported
checkpoints load unchanged in MVP/GEKO_PLAYABLE_MODEL.
"""

from __future__ import annotations

import json
import os
import time
import zlib
from dataclasses import asdict, dataclass, field
from multiprocessing import get_context
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

from .bridge import vul_dict
from .datagen import iter_jsonl_gz, shard_paths
from .runtime import (
    BID_INPUT_DIM,
    BID_LABELS,
    BID_SCHEMA_VERSION,
    CARD_INPUT_DIM,
    CARD_LABELS,
    bid_runtime,
    card_runtime,
    strategy_answers,
)

BID_INDEX = {label: i for i, label in enumerate(BID_LABELS)}
CARD_INDEX = {label: i for i, label in enumerate(CARD_LABELS)}


def is_validation(deal_id: str, val_percent: int = 5) -> bool:
    return zlib.crc32(deal_id.encode("utf-8")) % 100 < val_percent


# --------------------------------------------------------------------------- featurization
@dataclass
class BidArrays:
    x: np.ndarray            # [N, input_dim] float16
    teacher: np.ndarray      # [N] int64
    legal: np.ndarray        # [N, 38] bool
    outcome: np.ndarray      # [N, 38] float32 (zeros where no rollout)
    has_outcome: np.ndarray  # [N] bool
    val: np.ndarray          # [N] bool


def _featurize_bid_shard(args: Tuple[str, int, float, float]) -> Dict[str, np.ndarray]:
    path, profile, tau, min_gain = args
    answers = strategy_answers(profile)
    xs, teacher, legal, outcome, has, val = [], [], [], [], [], []
    for row in iter_jsonl_gz([Path(path)]):
        runtime_row = bid_runtime.make_bid_row(
            seat_to_act=row["seat"], hand_cards=row["hand"], bid_prefix=row["prefix"],
            dealer=row["dealer"], vulnerability=vul_dict(row["vul"]), strategy_answers=answers)
        xs.append(bid_runtime.bid_feature_vector_v2(runtime_row))
        teacher.append(BID_INDEX[row["label"]])
        mask = np.zeros(len(BID_LABELS), dtype=bool)
        for call in bid_runtime.legal_bids(seat_to_act=row["seat"], bid_prefix=row["prefix"]):
            mask[BID_INDEX[call]] = True
        legal.append(mask)
        dist = np.zeros(len(BID_LABELS), dtype=np.float32)
        rollout = row.get("rollout")
        if rollout:
            calls, gains = rollout["calls"], np.asarray(rollout["imps"], dtype=np.float32)
            # Ignore tiny gains (double-dummy noise); keep the teacher's call as the reference at 0.
            gains = np.where(np.abs(gains) < min_gain, 0.0, gains)
            weights = np.exp((gains - gains.max()) / tau)
            weights /= weights.sum()
            for call, w in zip(calls, weights):
                dist[BID_INDEX[call]] += w
        outcome.append(dist)
        has.append(bool(rollout))
        val.append(is_validation(row["deal"]))
    if not xs:
        return {}
    return {
        "x": np.asarray(xs, dtype=np.float16),
        "teacher": np.asarray(teacher, dtype=np.int64),
        "legal": np.asarray(legal, dtype=bool),
        "outcome": np.asarray(outcome, dtype=np.float32),
        "has_outcome": np.asarray(has, dtype=bool),
        "val": np.asarray(val, dtype=bool),
    }


def _featurize_card_shard(args: Tuple[str, float]) -> Dict[str, np.ndarray]:
    path, beta = args
    xs, targets, legal, values, val = [], [], [], [], []
    for row in iter_jsonl_gz([Path(path)]):
        runtime_row = card_runtime.make_card_row(
            seat_to_act=row["seat_to_act"], hand_cards=row["hand_cards"], play_prefix=row["play_prefix"],
            auction_bids=row.get("auction_bids"), derived_contract=row["derived_contract"],
            visible_dummy_hand=row["visible_dummy_hand"], vulnerability=row["vulnerability"])
        xs.append(card_runtime.card_feature_vector(runtime_row))
        card_values = row["card_values"]
        v = np.full(len(CARD_LABELS), np.nan, dtype=np.float32)
        for card, tricks in card_values.items():
            v[CARD_INDEX[card]] = tricks
        mask = ~np.isnan(v)
        best = np.nanmax(v)
        t = np.zeros(len(CARD_LABELS), dtype=np.float32)
        t[mask] = np.exp(beta * (v[mask] - best))
        t /= t.sum()
        xs_values = np.where(mask, v, -1.0)
        targets.append(t)
        legal.append(mask)
        values.append(xs_values)
        val.append(is_validation(row["deal"]))
    if not xs:
        return {}
    return {
        "x": np.asarray(xs, dtype=np.float16),
        "target": np.asarray(targets, dtype=np.float32),
        "legal": np.asarray(legal, dtype=bool),
        "values": np.asarray(values, dtype=np.float32),
        "val": np.asarray(val, dtype=bool),
    }


def _concat(parts: List[Dict[str, np.ndarray]]) -> Dict[str, np.ndarray]:
    parts = [p for p in parts if p]
    if not parts:
        raise RuntimeError("No training rows found. Run datagen first.")
    return {key: np.concatenate([p[key] for p in parts]) for key in parts[0]}


def _map(fn, tasks, workers: int):
    if workers <= 1 or len(tasks) <= 1:
        return [fn(t) for t in tasks]
    with get_context("spawn").Pool(min(workers, len(tasks))) as pool:
        return pool.map(fn, tasks)


def load_bid_arrays(data_dir: Path, profile: int, tau: float, min_gain: float, workers: int) -> Dict[str, np.ndarray]:
    tasks = [(str(p), profile, tau, min_gain) for p in shard_paths(Path(data_dir), "bid")]
    return _concat(_map(_featurize_bid_shard, tasks, workers))


def load_card_arrays(data_dir: Path, beta: float, workers: int) -> Dict[str, np.ndarray]:
    tasks = [(str(p), beta) for p in shard_paths(Path(data_dir), "card")]
    return _concat(_map(_featurize_card_shard, tasks, workers))


# --------------------------------------------------------------------------- model
def build_mlp(input_dim: int, hidden_dim: int, num_classes: int):
    import torch.nn as nn

    class PolicyMLP(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            # Same layer order as the runtime loaders (net.0 / net.3 / net.5 weights).
            self.net = nn.Sequential(
                nn.Linear(input_dim, hidden_dim),
                nn.ReLU(),
                nn.Dropout(0.05),
                nn.Linear(hidden_dim, hidden_dim),
                nn.ReLU(),
                nn.Linear(hidden_dim, num_classes),
            )

        def forward(self, x):  # type: ignore[no-untyped-def]
            return self.net(x)

    return PolicyMLP()


def _device(requested: str = "auto"):
    import torch

    if requested != "auto":
        return torch.device(requested)
    return torch.device("cuda" if torch.cuda.is_available() else "cpu")


def _soft_ce(logits, target, legal):
    import torch

    logits = logits.masked_fill(~legal, -1e9)
    logp = torch.log_softmax(logits, dim=-1)
    return -(target * logp).sum(dim=-1).mean()


@dataclass
class TrainConfig:
    hidden_dim: int = 512
    batch_size: int = 1024
    lr: float = 1e-3
    weight_decay: float = 1e-4
    epochs_a: int = 4          # bidding: teacher imitation epochs (card: total epochs)
    epochs_b: int = 3          # bidding: outcome-blend epochs
    outcome_lambda: float = 0.5
    outcome_tau: float = 3.0
    outcome_min_gain: float = 2.0
    card_beta: float = 4.0
    profile: int = 31
    device: str = "auto"
    workers: int = 0
    seed: int = 7
    checkpoint_dir: Optional[str] = None  # resume support (SageMaker spot)
    log_every: int = 0
    extra: Dict[str, object] = field(default_factory=dict)


def _iterate(n: int, batch: int, rng: np.random.Generator, shuffle: bool = True):
    order = rng.permutation(n) if shuffle else np.arange(n)
    for start in range(0, n, batch):
        yield order[start:start + batch]


# --------------------------------------------------------------------------- bidding
def train_bid(data_dir: Path, out_dir: Path, cfg: TrainConfig, log=print) -> Dict[str, object]:
    import torch

    torch.manual_seed(cfg.seed)
    rng = np.random.default_rng(cfg.seed)
    workers = cfg.workers or max(1, (os.cpu_count() or 2) - 1)
    t0 = time.time()
    arrays = load_bid_arrays(data_dir, cfg.profile, cfg.outcome_tau, cfg.outcome_min_gain, workers)
    n = len(arrays["teacher"])
    val_idx = np.flatnonzero(arrays["val"])
    train_idx = np.flatnonzero(~arrays["val"])
    log(f"bid: {n} rows ({len(train_idx)} train / {len(val_idx)} val, "
        f"{int(arrays['has_outcome'].sum())} with rollouts) featurized in {time.time() - t0:.0f}s")

    device = _device(cfg.device)
    model = build_mlp(BID_INPUT_DIM, cfg.hidden_dim, len(BID_LABELS)).to(device)
    opt = torch.optim.AdamW(model.parameters(), lr=cfg.lr, weight_decay=cfg.weight_decay)
    total_epochs = cfg.epochs_a + cfg.epochs_b
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=max(1, total_epochs))
    start_epoch, best, history = _maybe_resume(cfg, "bid", model, opt, sched)

    def batch_tensors(idx: np.ndarray, lam: float):
        x = torch.from_numpy(arrays["x"][idx].astype(np.float32)).to(device)
        legal = torch.from_numpy(arrays["legal"][idx]).to(device)
        teacher = torch.from_numpy(arrays["teacher"][idx]).to(device)
        target = torch.nn.functional.one_hot(teacher, len(BID_LABELS)).float()
        if lam > 0:
            has = torch.from_numpy(arrays["has_outcome"][idx]).to(device).unsqueeze(1).float()
            outcome = torch.from_numpy(arrays["outcome"][idx]).to(device)
            target = target * (1 - lam * has) + outcome * (lam * has)
        return x, legal, teacher, target

    def evaluate(lam: float) -> Dict[str, float]:
        model.eval()
        losses, correct, count = [], 0, 0
        with torch.no_grad():
            for idx in _iterate(len(val_idx), cfg.batch_size * 4, rng, shuffle=False):
                x, legal, teacher, target = batch_tensors(val_idx[idx], lam)
                logits = model(x)
                losses.append(float(_soft_ce(logits, target, legal)) * len(idx))
                pred = logits.masked_fill(~legal, -1e9).argmax(-1)
                correct += int((pred == teacher).sum())
                count += len(idx)
        model.train()
        return {"val_loss": sum(losses) / max(1, count), "val_teacher_acc": correct / max(1, count)}

    for epoch in range(start_epoch, total_epochs):
        lam = 0.0 if epoch < cfg.epochs_a else cfg.outcome_lambda
        model.train()
        running = 0.0
        for idx in _iterate(len(train_idx), cfg.batch_size, rng):
            x, legal, _teacher, target = batch_tensors(train_idx[idx], lam)
            loss = _soft_ce(model(x), target, legal)
            opt.zero_grad()
            loss.backward()
            opt.step()
            running += loss.item() * len(idx)
        sched.step()
        metrics = evaluate(lam)
        metrics.update({"epoch": epoch + 1, "stage": "A" if lam == 0 else "B", "lambda": lam,
                        "train_loss": running / max(1, len(train_idx))})
        history.append(metrics)
        log(f"bid epoch {epoch + 1}/{total_epochs} [{metrics['stage']}] train {metrics['train_loss']:.4f} "
            f"val {metrics['val_loss']:.4f} teacher-acc {metrics['val_teacher_acc']:.3f}")
        # Within a stage, keep the best validation loss; stage B always replaces stage A's best.
        key = (metrics["stage"], -metrics["val_loss"])
        if best is None or key > best["key"]:
            best = {"key": key, "epoch": epoch + 1, "state": {k: v.detach().cpu().clone() for k, v in model.state_dict().items()},
                    "metrics": metrics}
        _save_resume(cfg, "bid", model, opt, sched, epoch + 1, best, history)

    export_bid_model(out_dir, best["state"], cfg, best["epoch"], history,
                     rows={"train": int(len(train_idx)), "val": int(len(val_idx))})
    return {"best_epoch": best["epoch"], "history": history, **best["metrics"]}


def export_bid_model(out_dir: Path, state: Dict, cfg: TrainConfig, epoch: int, history: List[dict],
                     rows: Dict[str, int]) -> Path:
    import torch

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    torch.save({"model_state_dict": state, "input_dim": BID_INPUT_DIM, "hidden_dim": cfg.hidden_dim,
                "num_classes": len(BID_LABELS), "model_type": "bid_feature_mlp", "epoch": epoch},
               out_dir / "bid_feature_checkpoint_best.pt")
    config = {
        "schema_version": BID_SCHEMA_VERSION,
        "model_type": "bid_feature_mlp",
        "input_dim": BID_INPUT_DIM,
        "hidden_dim": cfg.hidden_dim,
        "feature_groups": ["v1_hand_and_context_features", "strategy_declaration", "auction_history_relative_seats"],
        "uses_hard_bidding_guardrails": False,
        "uses_strategy_declaration": True,
        "strategy_profile": cfg.profile,
        "teacher": "geko_train.engine core 2/1",
        "training": {"epochs_teacher": cfg.epochs_a, "epochs_outcome": cfg.epochs_b,
                     "outcome_lambda": cfg.outcome_lambda, "outcome_tau": cfg.outcome_tau,
                     "rows": rows, "best_epoch": epoch, "history": history},
    }
    (out_dir / "bid_feature_config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    _write_label_map(out_dir, BID_LABELS)
    return out_dir


# --------------------------------------------------------------------------- card play
def train_card(data_dir: Path, out_dir: Path, cfg: TrainConfig, log=print) -> Dict[str, object]:
    import torch

    torch.manual_seed(cfg.seed + 1)
    rng = np.random.default_rng(cfg.seed + 1)
    workers = cfg.workers or max(1, (os.cpu_count() or 2) - 1)
    t0 = time.time()
    arrays = load_card_arrays(data_dir, cfg.card_beta, workers)
    val_idx = np.flatnonzero(arrays["val"])
    train_idx = np.flatnonzero(~arrays["val"])
    log(f"card: {len(arrays['x'])} rows ({len(train_idx)} train / {len(val_idx)} val) featurized in {time.time() - t0:.0f}s")

    device = _device(cfg.device)
    model = build_mlp(CARD_INPUT_DIM, cfg.hidden_dim, len(CARD_LABELS)).to(device)
    opt = torch.optim.AdamW(model.parameters(), lr=cfg.lr, weight_decay=cfg.weight_decay)
    epochs = cfg.epochs_a + cfg.epochs_b
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=max(1, epochs))
    start_epoch, best, history = _maybe_resume(cfg, "card", model, opt, sched)

    def tensors(idx):
        x = torch.from_numpy(arrays["x"][idx].astype(np.float32)).to(device)
        return x, torch.from_numpy(arrays["legal"][idx]).to(device), torch.from_numpy(arrays["target"][idx]).to(device)

    def evaluate() -> Dict[str, float]:
        model.eval()
        loss_sum, optimal, trick_loss, count = 0.0, 0, 0.0, 0
        with torch.no_grad():
            for idx in _iterate(len(val_idx), cfg.batch_size * 4, rng, shuffle=False):
                rows = val_idx[idx]
                x, legal, target = tensors(rows)
                logits = model(x)
                loss_sum += float(_soft_ce(logits, target, legal)) * len(rows)
                pred = logits.masked_fill(~legal, -1e9).argmax(-1).cpu().numpy()
                values = arrays["values"][rows]
                chosen = values[np.arange(len(rows)), pred]
                best_v = values.max(axis=1)
                optimal += int((chosen == best_v).sum())
                trick_loss += float((best_v - chosen).sum())
                count += len(rows)
        model.train()
        return {"val_loss": loss_sum / max(1, count), "val_optimal_rate": optimal / max(1, count),
                "val_mean_trick_loss": trick_loss / max(1, count)}

    for epoch in range(start_epoch, epochs):
        running = 0.0
        model.train()
        for idx in _iterate(len(train_idx), cfg.batch_size, rng):
            x, legal, target = tensors(train_idx[idx])
            loss = _soft_ce(model(x), target, legal)
            opt.zero_grad()
            loss.backward()
            opt.step()
            running += loss.item() * len(idx)
        sched.step()
        metrics = evaluate()
        metrics.update({"epoch": epoch + 1, "train_loss": running / max(1, len(train_idx))})
        history.append(metrics)
        log(f"card epoch {epoch + 1}/{epochs} train {metrics['train_loss']:.4f} val {metrics['val_loss']:.4f} "
            f"optimal {metrics['val_optimal_rate']:.3f} trick-loss {metrics['val_mean_trick_loss']:.3f}")
        key = ("card", -metrics["val_mean_trick_loss"])
        if best is None or key > best["key"]:
            best = {"key": key, "epoch": epoch + 1, "state": {k: v.detach().cpu().clone() for k, v in model.state_dict().items()},
                    "metrics": metrics}
        _save_resume(cfg, "card", model, opt, sched, epoch + 1, best, history)

    export_card_model(out_dir, best["state"], cfg, best["epoch"], history,
                      rows={"train": int(len(train_idx)), "val": int(len(val_idx))})
    return {"best_epoch": best["epoch"], "history": history, **best["metrics"]}


def export_card_model(out_dir: Path, state: Dict, cfg: TrainConfig, epoch: int, history: List[dict],
                      rows: Dict[str, int]) -> Path:
    import torch

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    torch.save({"model_state_dict": state, "input_dim": CARD_INPUT_DIM, "hidden_dim": cfg.hidden_dim,
                "epoch": epoch}, out_dir / "card_feature_checkpoint_best.pt")
    config = {
        "model_type": "card_dd_policy_mlp",
        "input_dim": CARD_INPUT_DIM,
        "hidden_dim": cfg.hidden_dim,
        "training_objective": "double_dummy_soft_optimal",
        "beta": cfg.card_beta,
        "training": {"epochs": cfg.epochs_a + cfg.epochs_b, "rows": rows, "best_epoch": epoch, "history": history},
    }
    (out_dir / "card_feature_config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    _write_label_map(out_dir, CARD_LABELS)
    return out_dir


# --------------------------------------------------------------------------- shared helpers
def _write_label_map(out_dir: Path, labels: Sequence[str]) -> None:
    payload = {"id_to_label": {str(i): l for i, l in enumerate(labels)},
               "label_to_id": {l: i for i, l in enumerate(labels)}}
    (out_dir / "label_map.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _resume_path(cfg: TrainConfig, kind: str) -> Optional[Path]:
    if not cfg.checkpoint_dir:
        return None
    path = Path(cfg.checkpoint_dir)
    path.mkdir(parents=True, exist_ok=True)
    return path / f"{kind}_resume.pt"


def _maybe_resume(cfg: TrainConfig, kind: str, model, opt, sched):
    import torch

    path = _resume_path(cfg, kind)
    if path is None or not path.exists():
        return 0, None, []
    state = torch.load(path, map_location="cpu", weights_only=False)
    model.load_state_dict(state["model"])
    opt.load_state_dict(state["opt"])
    sched.load_state_dict(state["sched"])
    return int(state["epoch"]), state["best"], list(state["history"])


def _save_resume(cfg: TrainConfig, kind: str, model, opt, sched, epoch: int, best, history) -> None:
    import torch

    path = _resume_path(cfg, kind)
    if path is None:
        return
    tmp = path.with_suffix(".tmp")
    torch.save({"model": model.state_dict(), "opt": opt.state_dict(), "sched": sched.state_dict(),
                "epoch": epoch, "best": best, "history": history}, tmp)
    os.replace(tmp, path)


def config_dict(cfg: TrainConfig) -> Dict[str, object]:
    return asdict(cfg)


