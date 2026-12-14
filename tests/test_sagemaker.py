"""SageMaker entry point and pipeline quality checks."""

from __future__ import annotations

import json
from pathlib import Path

from geko_train import sagemaker
from geko_train.pipeline import quality_problems


def test_hyperparameters_become_pipeline_flags():
    argv = sagemaker.hyperparameter_argv({"deals": 2000, "epochs_a": "6", "--lr": "0.001",
                                          "no-v1-compare": "true", "skip-datagen": "false"})
    assert argv == ["--deals", "2000", "--epochs-a", "6", "--lr", "0.001", "--no-v1-compare"]


def test_build_argv_uses_checkpoints_and_data_channel(tmp_path, monkeypatch):
    monkeypatch.delenv("SM_CHANNEL_DATA", raising=False)
    (tmp_path / "input" / "config").mkdir(parents=True)
    (tmp_path / "input" / "config" / "hyperparameters.json").write_text(json.dumps({"deals": "10"}))
    argv = sagemaker.build_argv(tmp_path)
    assert argv[argv.index("--data-dir") + 1] == str(tmp_path / "checkpoints" / "data")
    assert argv[-2:] == ["--deals", "10"]

    channel = tmp_path / "input" / "data" / "data"
    channel.mkdir(parents=True)
    (channel / "deals-00000.jsonl.gz").write_bytes(b"")
    argv = sagemaker.build_argv(tmp_path)
    assert argv[argv.index("--data-dir") + 1] == str(channel)


def test_sagemaker_main_trains_and_exports(tmp_path, monkeypatch):
    monkeypatch.setattr(sagemaker, "PREFIX", tmp_path)
    monkeypatch.delenv("SM_CHANNEL_DATA", raising=False)
    monkeypatch.setenv("SM_MODEL_DIR", str(tmp_path / "model"))
    (tmp_path / "input" / "config").mkdir(parents=True)
    hp = {"deals": "6", "shard-size": "3", "workers": "1", "eval-deals": "3", "epochs-a": "1",
          "epochs-b": "1", "card-epochs": "1", "hidden-dim": "16", "batch-size": "32",
          "card-eval-rows": "20", "rollout-points": "1", "max-candidates": "3", "no-v1-compare": "true"}
    (tmp_path / "input" / "config" / "hyperparameters.json").write_text(json.dumps(hp))
    assert sagemaker.main() == 0, (tmp_path / "output" / "failure").read_text() if (tmp_path / "output" / "failure").exists() else ""
    model = tmp_path / "model"
    for path in ("bid/bid_feature_checkpoint_best.pt", "bid/bid_feature_config.json", "card/label_map.json",
                 "report.json", "report.md"):
        assert (model / path).exists(), path
    assert "Quality checks" in (model / "report.md").read_text()


def test_sagemaker_main_writes_failure_file(tmp_path, monkeypatch):
    monkeypatch.setattr(sagemaker, "PREFIX", tmp_path)
    (tmp_path / "input" / "config").mkdir(parents=True)
    (tmp_path / "input" / "config" / "hyperparameters.json").write_text(json.dumps({"no-such-flag": "1"}))
    assert sagemaker.main() == 1
    assert (tmp_path / "output" / "failure").exists()


def _eval(passout: float, imps: float) -> dict:
    return {"passout_rate": passout, "mean_abs_imps": imps}


def test_quality_checks_flag_collapsed_bidder():
    report = {"bidding_eval": {"engine_teacher": _eval(0.01, 5.6), "v2_model": _eval(1.0, 8.2),
                               "v1_model": _eval(0.24, 7.0)},
              "card_eval": {"v2_model": {"optimal_rate": 0.81}, "v1_model": {"optimal_rate": 0.80}}}
    problems = quality_problems(report)
    assert len(problems) == 2 and "collapsed to Pass" in problems[0]


def test_quality_checks_pass_for_good_models():
    report = {"bidding_eval": {"engine_teacher": _eval(0.01, 5.6), "v2_model": _eval(0.0, 6.0),
                               "v1_model": _eval(0.24, 7.0)},
              "card_eval": {"v2_model": {"optimal_rate": 0.85}, "v1_model": {"optimal_rate": 0.80}}}
    assert quality_problems(report) == []
