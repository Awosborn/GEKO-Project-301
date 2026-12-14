"""SageMaker training entry point: runs the same pipeline as ``python -m geko_train pipeline``.

SageMaker starts a custom training image with ``docker run <image> train``; the image's ``train``
command calls :func:`main`. Folders it uses (all set up by SageMaker):

    /opt/ml/input/config/hyperparameters.json   pipeline flags, e.g. {"deals": "200000", "epochs-a": "6"}
    /opt/ml/input/data/data/                    optional "data" channel with shards made earlier
    /opt/ml/checkpoints/                        synced to S3; holds generated data + training resume state,
                                                so a spot interruption picks up where it stopped
    /opt/ml/model/                              bid/ and card/ models + report; uploaded as model.tar.gz
    /opt/ml/output/failure                      error text when the job fails

Hyperparameter keys are pipeline flag names with or without the leading dashes ("deals" or "--deals");
"true"/"false" values turn on/off the boolean flags (skip-datagen, no-v1-compare).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import traceback
from pathlib import Path
from typing import Dict, List, Mapping, Optional

from .pipeline import add_pipeline_args, run_pipeline

PREFIX = Path(os.environ.get("SM_PREFIX", "/opt/ml"))
BOOL_FLAGS = {"skip-datagen", "no-v1-compare", "install", "force-install"}


def hyperparameter_argv(params: Mapping[str, object]) -> List[str]:
    argv: List[str] = []
    for key, value in params.items():
        flag = str(key).lstrip("-").replace("_", "-")
        text = str(value).strip().strip('"')
        if flag in BOOL_FLAGS:
            if text.lower() in ("1", "true", "yes"):
                argv.append(f"--{flag}")
            continue
        argv += [f"--{flag}", text]
    return argv


def build_argv(prefix: Path = PREFIX, extra: Optional[List[str]] = None) -> List[str]:
    hp_file = prefix / "input" / "config" / "hyperparameters.json"
    params: Dict[str, object] = json.loads(hp_file.read_text()) if hp_file.exists() else {}
    checkpoints = prefix / "checkpoints"
    channel = Path(os.environ.get("SM_CHANNEL_DATA", prefix / "input" / "data" / "data"))
    data_dir = channel if channel.exists() and any(channel.iterdir()) else checkpoints / "data"
    argv = ["--out", str(checkpoints / "run"), "--data-dir", str(data_dir),
            "--eval-dir", str(checkpoints / "eval_data"), "--checkpoint-dir", str(checkpoints / "train_state"),
            "--device", "auto"]
    return argv + hyperparameter_argv(params) + list(extra or [])


def export_model(run_dir: Path, model_out: Path) -> None:
    model_out.mkdir(parents=True, exist_ok=True)
    for sub in ("bid", "card"):
        target = model_out / sub
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(run_dir / "model" / sub, target)
    for name in ("report.json", "report.md"):
        if (run_dir / name).exists():
            shutil.copy2(run_dir / name, model_out / name)


def main(argv: Optional[List[str]] = None) -> int:
    prefix = PREFIX
    try:
        parser = argparse.ArgumentParser(prog="geko_train sagemaker")
        add_pipeline_args(parser)
        args = parser.parse_args(build_argv(prefix, argv))
        print("geko_train sagemaker args:", vars(args), flush=True)
        run_pipeline(args, log=lambda msg: print(msg, flush=True))
        export_model(Path(args.out), Path(os.environ.get("SM_MODEL_DIR", prefix / "model")))
        return 0
    except (Exception, SystemExit):  # noqa: BLE001 - bad flags exit via argparse; SageMaker shows /opt/ml/output/failure as the job's failure reason
        text = traceback.format_exc()
        print(text, file=sys.stderr, flush=True)
        failure = prefix / "output" / "failure"
        try:
            failure.parent.mkdir(parents=True, exist_ok=True)
            failure.write_text(text[-1024:])
        except OSError:
            pass
        return 1


if __name__ == "__main__":
    sys.exit(main())
