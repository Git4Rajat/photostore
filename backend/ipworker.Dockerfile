# Dockerfile for the 'vision' role (Azure Container Apps): server-side mirror
# of the browser's OCR/face/vision/geo pipeline (see backend/ipwork_*.py).
#
# Separate image from core/cluster (which reuse coreImage, differing
# only by APP_ROLE) on purpose: this needs torch/open_clip/onnxruntime/
# opencv/mediapipe/tesseract-ocr -- multiple GB of extra weight that would
# slow every core/cluster cold start (both scale to zero and back up) if
# bundled into their shared image. See the vision plan for the full
# rationale.
#
# Build context is the REPO ROOT, not backend/ -- unlike backend/Dockerfile --
# because this also bundles the frontend's browser-ai model files so ipworker
# never depends on the frontend container being reachable at runtime:
#   docker build -f backend/ipworker.Dockerfile .
FROM mirror.gcr.io/library/python:3.13-slim

ENV PIP_ROOT_USER_ACTION=ignore \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DEBIAN_FRONTEND=noninteractive

# Limit NumPy/SciPy/OpenCV BLAS pools before Python imports them. The matched
# two-CPU benchmark reduced stage wall time by 29.5% with identical outputs.
# See docs/benchmarks/vision-stages-azure-20261027.md.
ENV OPENBLAS_NUM_THREADS=1

# tesseract-ocr: OCR runtime + trained data. libtesseract-dev/
# libleptonica-dev/pkg-config/build-essential: tesserocr (ipwork_ocr.py)
# links against libtesseract/leptonica and compiles a Cython extension at
# `pip install` time -- unlike the pytesseract package it replaced, which
# was pure Python shelling out to the tesseract-ocr binary and needed no
# headers or compiler. libgl1/libglib2.0-0: opencv-python-headless and
# mediapipe both dlopen a handful of X11/GL shared libs at import time even
# in "headless" builds. Perl/libraw-bin: shared with
# backend's own EXIF/RAW extraction (exif_utils.py). ffmpeg: video thumbnail
# frame extraction (ipwork_thumbnail.py, same image_utils.py path backend's
# Dockerfile already needs it for). curl: fetches the MediaPipe Face
# Landmarker task bundle below (no PyPI package ships it).
RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    libtesseract-dev \
    libleptonica-dev \
    pkg-config \
    build-essential \
    libgl1 \
    libglib2.0-0 \
    perl \
    libraw-bin \
    ffmpeg \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY backend/scripts/install_exiftool.py /tmp/install_exiftool.py
RUN python /tmp/install_exiftool.py && rm /tmp/install_exiftool.py

WORKDIR /app

COPY backend/requirements-ipworker.txt ./
# Full hash-locked closure (backend + ipworker deps); see backend/scripts/lock-requirements.sh.
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --require-hashes --no-deps --extra-index-url https://download.pytorch.org/whl/cpu -r requirements-ipworker.txt

# CLIP weights (open_clip, ~600 MB cache) baked into the image. Without this the
# worker fetched them from huggingface.co on every scale-from-zero and did not
# start polling ipwork until that finished: 393-2,280 s on forenklad2 on
# 2026-12-04, during which the replica was billed as active. The second command
# re-loads them with the hub offline, so a build that did not cache the exact
# checkpoint fails here instead of at runtime (vision_utils._load_model swallows
# load errors and silently falls back to hash embeddings). Keep the defaults in
# step with OPENCLIP_MODEL / OPENCLIP_PRETRAINED in vision_utils.py.
RUN python -c "import open_clip; open_clip.create_model_and_transforms('ViT-B-32-quickgelu', pretrained='openai'); open_clip.get_tokenizer('ViT-B-32-quickgelu')" && \
    HF_HUB_OFFLINE=1 python -c "import open_clip; open_clip.create_model_and_transforms('ViT-B-32-quickgelu', pretrained='openai'); open_clip.get_tokenizer('ViT-B-32-quickgelu')"
ENV HF_HUB_OFFLINE=1

# CLIP checkpoint (vision_utils._load_model defaults: ViT-B-32-quickgelu /
# openai). Without this, every new container pulled ~350 MB from Hugging Face
# on first load, and a failed pull silently fell back to hash embeddings.
# HF_HUB_OFFLINE=1 afterwards makes a missing/mismatched file fail instead of
# downloading; changing OPENCLIP_MODEL/OPENCLIP_PRETRAINED requires updating
# the build step below to match.
ENV HF_HOME=/app/hf-cache
RUN python -c "import open_clip; open_clip.create_model_and_transforms('ViT-B-32-quickgelu', pretrained='openai'); open_clip.get_tokenizer('ViT-B-32-quickgelu')" \
    && test -n "$(find /app/hf-cache -type f -size +100M)"
ENV HF_HUB_OFFLINE=1

# Weight downloads sit above the source COPYs below so a code-only change
# reuses these cached layers instead of re-fetching ~270 MB per build.
# Same .onnx weights the frontend ships (frontend/public/models/browser-ai),
# bundled at build time rather than fetched at runtime.
# TEMPORARY (2026-08-12): normally these are COPYed straight from the
# Git-LFS-tracked files in the checkout, but the repo's Git LFS budget is
# exceeded, so CI checks this build context out with lfs:false and the real
# bytes never materialize (only the ~130 B pointer stub does). Fetch the
# real binaries from a GitHub Release mirror instead. Revert once the LFS
# budget resets: restore the two COPY lines below and flip lfs:true back on
# in publish-images.yml.
RUN mkdir -p /app/models/yolo-face /app/models/adaface && \
    curl -fsSL -o /app/models/adaface/model.onnx \
        https://github.com/Git4Rajat/photostore/releases/download/model-weights-lfs-workaround/adaface-model.onnx && \
    curl -fsSL -o /app/models/yolo-face/model.onnx \
        https://github.com/Git4Rajat/photostore/releases/download/model-weights-lfs-workaround/yolo-face-model.onnx

# MediaPipe's Tasks API (mediapipe>=1.0 removed the old solutions.face_mesh,
# which bundled its own weights) needs this asset explicitly -- Google's
# official hosted bundle, not a project asset. See ipwork_face.py's
# FACE_LANDMARKER_MODEL_PATH comment for why this replaces face-api.js's
# 68-point model (no ONNX/Python equivalent of that one exists).
RUN curl -sL -o /app/models/face_landmarker.task \
    https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task \
    && test -s /app/models/face_landmarker.task

# Runtime Python modules -- shared backend/*.py (app.py, storage_utils.py,
# exif_utils.py, maps_utils.py, vision_utils.py, ...) plus the ipworker-only
# ipwork_*.py step processors, all in the same directory/import namespace.
COPY backend/*.py ./
COPY backend/routes/ ./routes/
COPY backend/data/ ./data/
COPY backend/entrypoint.sh ./
RUN chmod +x /app/entrypoint.sh

ENV FLASK_APP=app.py
ENV APP_ROLE=vision

CMD ["/app/entrypoint.sh"]
