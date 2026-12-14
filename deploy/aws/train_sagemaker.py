#!/usr/bin/env python3
"""Start (and optionally follow) a GEKO v2 SageMaker training job.

    python deploy/aws/train_sagemaker.py --stack geko --image <account>.dkr.ecr.<region>.amazonaws.com/geko-train:<tag> \
        --deals 200000 --wait

Bucket and role come from the CloudFormation stack's outputs (deploy/aws/deploy.sh creates it). Any
pipeline flag can be passed through with --hp key=value (e.g. --hp epochs-a=6 --hp hidden-dim=768).
The trained models land in s3://<bucket>/training/<job>/output/model.tar.gz; deploy.sh server --job <job>
bakes them into the server image. Spot capacity is used by default (often ~70% cheaper); generated
data and training state are checkpointed to S3, so an interrupted job resumes instead of starting over.

Needs: pip install boto3, and AWS credentials (aws configure / AWS_PROFILE).
"""

from __future__ import annotations

import argparse
import sys
import time
from typing import Dict


def stack_outputs(cfn, stack: str) -> Dict[str, str]:
    outputs = cfn.describe_stacks(StackName=stack)["Stacks"][0].get("Outputs", [])
    return {o["OutputKey"]: o["OutputValue"] for o in outputs}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stack", default="geko", help="CloudFormation stack name (default geko)")
    parser.add_argument("--image", required=True, help="training image URI in ECR")
    parser.add_argument("--region", default=None)
    parser.add_argument("--job-name", default=None)
    parser.add_argument("--instance-type", default="ml.c5.9xlarge",
                        help="CPU instance; datagen (double-dummy solving) uses every core (default ml.c5.9xlarge, 36 vCPU)")
    parser.add_argument("--volume-gb", type=int, default=100)
    parser.add_argument("--max-hours", type=float, default=24)
    parser.add_argument("--on-demand", action="store_true", help="do not use spot capacity")
    parser.add_argument("--deals", type=int, default=200000)
    parser.add_argument("--eval-deals", type=int, default=1000)
    parser.add_argument("--hp", action="append", default=[], metavar="KEY=VALUE", help="extra pipeline flag")
    parser.add_argument("--data-s3", default=None, help="reuse shards from an earlier job: s3://.../checkpoints/data/")
    parser.add_argument("--wait", action="store_true", help="follow the job until it finishes")
    args = parser.parse_args()

    import boto3  # imported here so --help works without boto3

    session = boto3.Session(region_name=args.region)
    outputs = stack_outputs(session.client("cloudformation"), args.stack)
    bucket, role = outputs["BucketName"], outputs["SageMakerRoleArn"]
    job = args.job_name or f"geko-v2-{time.strftime('%Y%m%d-%H%M%S')}"

    hyperparameters = {"deals": str(args.deals), "eval-deals": str(args.eval_deals)}
    for item in args.hp:
        key, _, value = item.partition("=")
        hyperparameters[key.strip().lstrip("-")] = value.strip()

    max_seconds = int(args.max_hours * 3600)
    request = {
        "TrainingJobName": job,
        "AlgorithmSpecification": {"TrainingImage": args.image, "TrainingInputMode": "File"},
        "RoleArn": role,
        "HyperParameters": hyperparameters,
        "OutputDataConfig": {"S3OutputPath": f"s3://{bucket}/training/"},
        "ResourceConfig": {"InstanceType": args.instance_type, "InstanceCount": 1, "VolumeSizeInGB": args.volume_gb},
        "StoppingCondition": {"MaxRuntimeInSeconds": max_seconds},
        "CheckpointConfig": {"S3Uri": f"s3://{bucket}/checkpoints/{job}/", "LocalPath": "/opt/ml/checkpoints"},
        "EnableManagedSpotTraining": not args.on_demand,
    }
    if not args.on_demand:
        request["StoppingCondition"]["MaxWaitTimeInSeconds"] = max_seconds * 2
    if args.data_s3:
        request["InputDataConfig"] = [{
            "ChannelName": "data",
            "DataSource": {"S3DataSource": {"S3DataType": "S3Prefix", "S3Uri": args.data_s3,
                                            "S3DataDistributionType": "FullyReplicated"}},
        }]

    sm = session.client("sagemaker")
    sm.create_training_job(**request)
    print(f"started {job} on {args.instance_type} ({'on-demand' if args.on_demand else 'spot'})")
    print(f"  hyperparameters: {hyperparameters}")
    print(f"  logs: CloudWatch /aws/sagemaker/TrainingJobs, stream {job}/...")
    if not args.wait:
        print(f"follow with: aws sagemaker describe-training-job --training-job-name {job}")
        return 0

    last = None
    while True:
        desc = sm.describe_training_job(TrainingJobName=job)
        state = (desc["TrainingJobStatus"], desc.get("SecondaryStatus"))
        if state != last:
            print(time.strftime("%H:%M:%S"), *state, flush=True)
            last = state
        if desc["TrainingJobStatus"] in ("Completed", "Failed", "Stopped"):
            break
        time.sleep(60)
    if desc["TrainingJobStatus"] != "Completed":
        print("FAILED:", desc.get("FailureReason", "(no reason given)"))
        return 1
    print("model:", desc["ModelArtifacts"]["S3ModelArtifacts"])
    print(f"deploy it with: deploy/aws/deploy.sh server --job {job}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
