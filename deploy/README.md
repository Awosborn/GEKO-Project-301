# GEKO v2 on AWS

Train the 2/1 bidding and card-play models on **SageMaker** and serve the web UI and API
(`/api/bid`, `/api/card`, `/api/coach`, health check `/healthz`) on **ECS Fargate** behind a load balancer.

```
            deploy.sh train                                deploy.sh server --job <job>
 repo ──► geko-train image (ECR) ──► SageMaker job ──► s3://<bucket>/training/<job>/output/model.tar.gz
                                       │ spot + S3 checkpoints               │
                                       ▼                                     ▼
                              generated data, resume state     geko-server image (models baked in)
                                                                             │
                                                     ECS Fargate service ◄───┘  ◄── Application Load Balancer (:80 / :443)
```

Everything is in this folder:

| file | what it is |
|---|---|
| `../Dockerfile` | two images: `--target train` (SageMaker) and `--target server` (Fargate) |
| `aws/geko-stack.yaml` | CloudFormation: S3 bucket, SageMaker role, and (once a server image exists) ECS cluster, service, load balancer, logs |
| `aws/deploy.sh` | one command per step (below) |
| `aws/train_sagemaker.py` | starts/follows a SageMaker training job (called by `deploy.sh train`) |

## Before you start (one time)

1. **An AWS account** with permission to use CloudFormation, IAM, S3, ECR, SageMaker, ECS, EC2 and Elastic Load Balancing.
2. **AWS CLI v2**, signed in: `aws configure` (or `aws sso login`), with a default region, e.g. `us-east-1`.
3. **Docker** (Docker Desktop on Windows/Mac). On Apple Silicon the script already builds `linux/amd64`.
4. **Python 3.11+** with boto3: `pip install boto3`.
5. **SageMaker quota** for the training instance. New accounts often have 0 for `ml.c5.9xlarge` spot/on-demand
   training: Service Quotas → Amazon SageMaker → "ml.c5.9xlarge for spot training job usage" → request 1.
6. On Windows, run the commands in **Git Bash** or WSL (deploy.sh is a bash script).

## 1. Create the stack (S3 bucket + SageMaker role)

```bash
deploy/aws/deploy.sh stack
```

Uses your default VPC. Without one, set `VPC_ID=vpc-...` and `SUBNET_IDS=subnet-a,subnet-b` (public subnets in two AZs).

## 2. Train

```bash
deploy/aws/deploy.sh train --deals 200000 --wait
```

This builds and pushes the training image, then runs the whole pipeline on SageMaker: generate deals with the
2/1 rules engine and double-dummy results → train bidding → train card play → evaluate both against par and
against v1 → write `report.md`. Useful options (all go to `train_sagemaker.py`):

| option | default | |
|---|---|---|
| `--deals N` | 200000 | training deals; more = better models, longer data generation |
| `--instance-type` | `ml.c5.9xlarge` | CPU (36 vCPU). Data generation scales with cores; no GPU needed |
| `--on-demand` | spot | spot is usually far cheaper; checkpoints let an interrupted job resume |
| `--hp key=value` | | any pipeline flag, e.g. `--hp epochs-a=6 --hp hidden-dim=768` |
| `--data-s3 s3://…/checkpoints/<old job>/data/` | | reuse data from an earlier job, add `--hp skip-datagen=true` |
| `--max-hours` | 24 | hard stop |

Rough sizing, measured locally (3 cores ≈ 13 deals/s): 36 cores should generate 200k deals in roughly half an hour;
training and evaluation add more. **This has not yet been run at full scale on AWS**, so treat times as estimates
and check the first job's CloudWatch log (`/aws/sagemaker/TrainingJobs`).

When the job finishes it prints the job name. The report is inside `model.tar.gz`, and `deploy.sh server` shows it.

**Quality checks.** The report ends with checks that fail if the bidding model collapsed to passing, or if either
model is worse than v1. `deploy.sh server` refuses to deploy failing models unless you set `FORCE=1`.

## 3. Serve

```bash
deploy/aws/deploy.sh server --job geko-v2-20261214-120000          # bidding + card play (1 vCPU / 2 GB)
deploy/aws/deploy.sh server --job geko-v2-20261214-120000 --coach  # also the coach (2 vCPU / 8 GB)
deploy/aws/deploy.sh url
```

This downloads the job's models, bakes them into the server image (`MVP/GEKO_PLAYABLE_MODEL/*_V2`, which the
player prefers over v1), pushes it, and rolls it out. ECS replaces tasks only after the new ones pass
`/healthz`; a failed rollout is rolled back automatically. `--local` deploys whatever models are already in
`MVP/GEKO_PLAYABLE_MODEL` instead (v1, or v2 installed with `python -m geko_train install <run>`).

**The coach** (`/api/coach`) is a LoRA adapter (`MVP/StreamLine/model`) on `HuggingFaceTB/SmolLM2-360M-Instruct`.
With `--coach` the base model is downloaded while the image is built, and the container runs offline. Without
`--coach`, `/api/coach` returns an error and bidding and card play work as normal.

**HTTPS:** request a certificate in ACM for your domain, then
`CERTIFICATE_ARN=arn:aws:acm:... deploy/aws/deploy.sh server --job ...` and point the domain (CNAME) at the load
balancer. Port 80 then redirects to 443.

## Costs (approximate, us-east-1; check current AWS pricing)

- **Serving, always on:** one Fargate task (1 vCPU / 2 GB) plus a load balancer, roughly $50–60/month.
  With `--coach` (2 vCPU / 8 GB), roughly $90–110/month.
- **Training:** billed per second while a job runs; spot is usually much cheaper than on-demand.
- **S3/ECR storage:** small (data shards and images, a few GB).

To stop serving costs: `aws cloudformation delete-stack --stack-name geko`. Empty the bucket first
(`aws s3 rm s3://<bucket> --recursive`), or CloudFormation cannot delete it. ECR repositories `geko-train` and
`geko-server` are separate: `aws ecr delete-repository --repository-name geko-server --force`.

## Test locally first

```bash
python -m geko_train pipeline --out artifacts/smoke --deals 1000 --eval-deals 150 \
    --epochs-a 20 --epochs-b 3 --card-epochs 4 --batch-size 128 --hidden-dim 256
docker build --target server -t geko-server .
docker run --rm -p 8000:8000 geko-server        # http://localhost:8000, http://localhost:8000/healthz
docker build --target train -t geko-train .
docker run --rm geko-train                       # runs a SageMaker-style job with default settings
```

Mount `-v $PWD/artifacts/smoke/model/bid:/models/bid -e GEKO_BID_MODEL_DIR=/models/bid` (and the same for card,
`GEKO_CARD_MODEL_DIR`) to try trained models in the server image without rebuilding it.
