"""CLI: python -m geko_train {pipeline,datagen,install} ...

  pipeline  generate data, train both models, evaluate against par, export (see pipeline.py)
  datagen   only generate training data shards
  sagemaker run the pipeline inside a SageMaker training job (see sagemaker.py)
  install   copy a trained run's models into the playable runtime (MVP/GEKO_PLAYABLE_MODEL/*_V2)
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    command, rest = argv[0], argv[1:]
    if command == "pipeline":
        from .pipeline import main as pipeline_main

        return pipeline_main(rest)
    if command == "datagen":
        from .datagen import main as datagen_main

        return datagen_main(rest)
    if command in ("sagemaker", "train"):  # "train" is what SageMaker runs in a custom image
        from .sagemaker import main as sagemaker_main

        return sagemaker_main(rest)
    if command == "install":
        from .pipeline import install_models

        parser = argparse.ArgumentParser(prog="geko_train install")
        parser.add_argument("run_dir", type=Path, help="pipeline --out folder (contains model/bid and model/card)")
        args = parser.parse_args(rest)
        install_models(args.run_dir / "model")
        return 0
    print(f"Unknown command {command!r}.\n{__doc__}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
