#!/usr/bin/env bash
# GEKO v2 on AWS. Run from the repository root. See deploy/README.md for the full walkthrough.
#
#   deploy/aws/deploy.sh stack                     create/update the CloudFormation stack (S3, SageMaker role)
#   deploy/aws/deploy.sh train-image               build + push the training image to ECR, print its URI
#   deploy/aws/deploy.sh train [args...]           train-image, then start a SageMaker job (args -> train_sagemaker.py)
#   deploy/aws/deploy.sh server --job JOB [--coach]
#                                                  bake JOB's trained models into the server image, push it,
#                                                  and roll it out on ECS Fargate behind the load balancer
#   deploy/aws/deploy.sh server --local [--coach]  same, with the models already in MVP/GEKO_PLAYABLE_MODEL
#   deploy/aws/deploy.sh url                       print the service URL
#
# Settings (environment): AWS_REGION (default: aws configure's region), STACK (default geko),
# VPC_ID / SUBNET_IDS (default: the account's default VPC and its subnets), CERTIFICATE_ARN (optional HTTPS),
# TORCH_INDEX_URL (forwarded to docker build).
set -euo pipefail

STACK="${STACK:-geko}"
REGION="${AWS_REGION:-$(aws configure get region || true)}"
[ -n "$REGION" ] || { echo "Set AWS_REGION or run 'aws configure'." >&2; exit 1; }
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION"
ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
REGISTRY="$ACCOUNT.dkr.ecr.$REGION.amazonaws.com"
TEMPLATE="$(dirname "$0")/geko-stack.yaml"
BUILD_ARGS=()
[ -n "${TORCH_INDEX_URL:-}" ] && BUILD_ARGS+=(--build-arg "TORCH_INDEX_URL=$TORCH_INDEX_URL")

log() { printf '\n==> %s\n' "$*"; }

stack_output() {
  aws cloudformation describe-stacks --stack-name "$STACK" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}

network_params() {
  local vpc="${VPC_ID:-}" subnets="${SUBNET_IDS:-}"
  if [ -z "$vpc" ]; then
    vpc="$(aws ec2 describe-vpcs --filters Name=isDefault,Values=true --query 'Vpcs[0].VpcId' --output text)"
    [ "$vpc" != "None" ] || { echo "No default VPC: set VPC_ID and SUBNET_IDS (comma-separated public subnets)." >&2; exit 1; }
  fi
  if [ -z "$subnets" ]; then
    subnets="$(aws ec2 describe-subnets --filters Name=vpc-id,Values="$vpc" Name=default-for-az,Values=true \
      --query 'Subnets[].SubnetId' --output text | tr '\t' ',')"
  fi
  echo "VpcId=$vpc SubnetIds=$subnets"
}

deploy_stack() {  # extra "Key=Value" overrides as arguments; unspecified parameters keep their previous values
  log "deploying CloudFormation stack $STACK in $REGION"
  # shellcheck disable=SC2046
  aws cloudformation deploy --stack-name "$STACK" --template-file "$TEMPLATE" \
    --capabilities CAPABILITY_IAM --no-fail-on-empty-changeset \
    --parameter-overrides $(network_params) ${CERTIFICATE_ARN:+CertificateArn=$CERTIFICATE_ARN} "$@"
}

ensure_repo() {
  aws ecr describe-repositories --repository-names "$1" >/dev/null 2>&1 \
    || aws ecr create-repository --repository-name "$1" --image-scanning-configuration scanOnPush=true >/dev/null
}

ecr_login() {
  aws ecr get-login-password | docker login --username AWS --password-stdin "$REGISTRY" >/dev/null
}

build_push() {  # build_push <target> <repo> <tag> [extra docker args...]
  local target="$1" repo="$2" tag="$3"; shift 3
  ensure_repo "$repo"
  ecr_login
  log "building $repo:$tag (target $target)"
  docker build --platform linux/amd64 --target "$target" ${BUILD_ARGS[@]+"${BUILD_ARGS[@]}"} "$@" \
    -t "$REGISTRY/$repo:$tag" .
  docker push "$REGISTRY/$repo:$tag" >/dev/null
  echo "$REGISTRY/$repo:$tag"
}

git_tag() { git rev-parse --short HEAD 2>/dev/null || date +%Y%m%d%H%M%S; }

install_job_models() {  # download a finished SageMaker job's model.tar.gz into the runtime package
  local job="$1" tmp
  local uri; uri="$(aws sagemaker describe-training-job --training-job-name "$job" \
    --query ModelArtifacts.S3ModelArtifacts --output text)"
  tmp="$(mktemp -d)"
  log "downloading $uri"
  aws s3 cp "$uri" "$tmp/model.tar.gz" >/dev/null
  tar -xzf "$tmp/model.tar.gz" -C "$tmp"
  [ -f "$tmp/report.md" ] && { echo; cat "$tmp/report.md"; }
  if grep -q '\*\*FAIL\*\*' "$tmp/report.md" 2>/dev/null && [ -z "${FORCE:-}" ]; then
    echo "The job's models failed quality checks (see above). Set FORCE=1 to deploy them anyway." >&2
    exit 1
  fi
  for pair in "bid:BEST_BIDDING_V2" "card:BEST_CARD_PLAY_V2"; do
    local src="${pair%%:*}" dst="MVP/GEKO_PLAYABLE_MODEL/${pair##*:}/model"
    rm -rf "$dst"; mkdir -p "$(dirname "$dst")"; cp -r "$tmp/$src" "$dst"
  done
  rm -rf "$tmp"
}

cmd="${1:-}"; shift || true
case "$cmd" in
  stack)
    deploy_stack
    echo "bucket: $(stack_output BucketName)"; echo "sagemaker role: $(stack_output SageMakerRoleArn)"
    ;;
  train-image)
    build_push train geko-train "$(git_tag)"
    ;;
  train)
    image="$(build_push train geko-train "$(git_tag)" | tail -1)"
    python "$(dirname "$0")/train_sagemaker.py" --stack "$STACK" --region "$REGION" --image "$image" "$@"
    ;;
  server)
    job=""; coach=0; local_models=0
    while [ $# -gt 0 ]; do
      case "$1" in
        --job) job="$2"; shift 2 ;;
        --coach) coach=1; shift ;;
        --local) local_models=1; shift ;;
        *) echo "unknown option $1" >&2; exit 2 ;;
      esac
    done
    if [ -n "$job" ]; then install_job_models "$job"
    elif [ "$local_models" != 1 ]; then echo "server needs --job JOB or --local" >&2; exit 2; fi
    tag="${job:-local-$(git_tag)}"
    image="$(build_push server geko-server "$tag" --build-arg "WITH_COACH=$coach" | tail -1)"
    sizing=(Cpu=1024 Memory=2048)
    [ "$coach" = 1 ] && sizing=(Cpu=2048 Memory=8192)
    deploy_stack "ServerImage=$image" "${sizing[@]}"
    echo "service: $(stack_output Url)  (first start takes a minute or two; health check: /healthz)"
    ;;
  url)
    stack_output Url
    ;;
  *)
    sed -n '2,17p' "$0"; exit 2
    ;;
esac
