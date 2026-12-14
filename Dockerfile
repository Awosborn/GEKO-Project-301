# GEKO v2 images. One file, two targets:
#
#   train   SageMaker training image: `docker run <image> train` runs geko_train.sagemaker
#             docker build --target train  -t geko-train .
#   server  Web UI + /api/bid, /api/card, /api/coach on port 8000 (ECS Fargate)
#             docker build --target server -t geko-server .
#
# Both are CPU-only: the models are small MLPs and data generation (double-dummy solving) is CPU-bound.
# Build args:
#   TORCH_INDEX_URL  where to get torch (default: PyTorch's CPU-only wheels, ~200 MB instead of ~3 GB)
#   WITH_COACH=1     also install transformers/peft for /api/coach (needs MVP/StreamLine/model, see deploy/README.md)

ARG PYTHON_VERSION=3.13

FROM python:${PYTHON_VERSION}-slim AS base
ARG TORCH_INDEX_URL=https://download.pytorch.org/whl/cpu
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
RUN pip install --index-url "${TORCH_INDEX_URL}" --extra-index-url https://pypi.org/simple torch numpy
WORKDIR /app
COPY MVP/GEKO_PLAYABLE_MODEL ./MVP/GEKO_PLAYABLE_MODEL

# ---------------------------------------------------------------------------- training (SageMaker)
FROM base AS train
RUN pip install endplay
COPY geko_train ./geko_train
RUN printf '#!/bin/sh\ncd /app\nexec python -m geko_train sagemaker "$@"\n' > /usr/local/bin/train \
    && chmod +x /usr/local/bin/train
# SageMaker replaces CMD with "train"; running the image with no command does the same.
CMD ["train"]

# ---------------------------------------------------------------------------- serving (ECS Fargate)
FROM base AS server
ARG WITH_COACH=0
# The coach is a LoRA adapter (MVP/StreamLine/model) on SmolLM2-360M-Instruct. With WITH_COACH=1 the base
# model is downloaded at build time and the container runs offline, so tasks never fetch it at startup.
ENV HF_HOME=/app/hf
RUN pip install "pydantic>=2" \
    && if [ "${WITH_COACH}" = "1" ]; then \
         pip install transformers peft accelerate huggingface_hub \
         && python -c "from huggingface_hub import snapshot_download; snapshot_download('HuggingFaceTB/SmolLM2-360M-Instruct')"; \
       fi
COPY MVP/StreamLine/src ./MVP/StreamLine/src
COPY MVP/StreamLine/model ./MVP/StreamLine/model
COPY MVP/bridge_ui ./MVP/bridge_ui
RUN useradd --create-home --uid 1000 geko && mkdir -p /app/hf && chown -R geko /app
USER geko
ENV PORT=8000 GEKO_STRATEGY_PROFILE=31 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status == 200 else 1)"
CMD ["python", "MVP/bridge_ui/server.py"]
