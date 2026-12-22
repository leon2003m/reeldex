# syntax=docker/dockerfile:1
# reeldex-asr on plain Alpine 3.24 (musl), AMD/Mesa Vulkan + CPU diarization.
#   docker build -t reeldex-asr:vulkan .
# NVIDIA CUDA lives in Dockerfile.cuda (Ubuntu-based, NVIDIA publishes no Alpine images).
#
# sherpa-onnx ships only glibc (manylinux) wheels, so it is built from its PyPI sdist (sha256-checked)
# against Alpine's own onnxruntime package; nothing is downloaded as a prebuilt binary.

ARG ALPINE=alpine:3.24@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf

# ---------------------------------------------------------------- whisper.cpp
FROM ${ALPINE} AS whisper-build
ARG WHISPER_TAG=v1.9.6
ARG WHISPER_COMMIT=96ec4d9823e9d0211944172da35f9f29134af990
RUN apk add --no-cache build-base cmake git ca-certificates linux-headers \
      vulkan-loader-dev vulkan-headers shaderc spirv-headers
RUN git clone --depth 1 --branch ${WHISPER_TAG} https://github.com/ggml-org/whisper.cpp /src \
    && test "$(git -C /src rev-parse HEAD)" = "${WHISPER_COMMIT}"
WORKDIR /src
RUN cmake -B build -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF -DGGML_NATIVE=OFF -DGGML_VULKAN=ON \
      -DWHISPER_BUILD_EXAMPLES=ON -DWHISPER_BUILD_SERVER=ON -DWHISPER_BUILD_TESTS=OFF \
    && cmake --build build -j"$(nproc)" --target whisper-server \
    && strip build/bin/whisper-server

# ---------------------------------------------------- diarization models (CPU)
FROM ${ALPINE} AS diar-models
RUN apk add --no-cache curl ca-certificates bzip2
WORKDIR /m
# pyannote segmentation 3.0 (MIT) and WeSpeaker ResNet34-LM (Apache-2.0) from k2-fsa/sherpa-onnx releases
# Upstream replaced the ResNet34-LM file on 2026-12-07: same graph and weights, one new metadata key
# (feature_normalize_type=global-mean), which makes sherpa-onnx subtract the feature mean.
RUN curl -fsSL -o seg.tar.bz2 https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-segmentation-models/sherpa-onnx-pyannote-segmentation-3-0.tar.bz2 \
    && curl -fsSL -o embedding.onnx https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/wespeaker_en_voxceleb_resnet34_LM.onnx \
    && printf '%s  %s\n' \
       24615ee884c897d9d2ba09bb4d30da6bb1b15e685065962db5b02e76e4996488 seg.tar.bz2 \
       ce2c5db3fb2c438f1d58de35577c951bc27ea0d41ef74968de4a480a1a59e39b embedding.onnx \
       | sha256sum -c - \
    && tar xjf seg.tar.bz2 \
    && mv sherpa-onnx-pyannote-segmentation-3-0/model.onnx segmentation.onnx \
    && echo "220ad67ca923bef2fa91f2390c786097bf305bceb5e261d4af67b38e938e1079  segmentation.onnx" | sha256sum -c -

# ------------------------------------------ sherpa-onnx wheel (musl, system onnxruntime)
FROM ${ALPINE} AS sherpa-build
# keep in step with requirements.txt (updatecli bumps both)
# LTO is switched off below: sherpa-onnx 2.x turns it on, and gcc LTO cannot link Alpine's fortify headers.
ARG SHERPA_VERSION=2.0.4
ARG SHERPA_SHA256=87e02983232e28a948dd5adb75f9bc042645573c73ecb9d8342b259545fd1d00
RUN apk add --no-cache build-base cmake git curl ca-certificates linux-headers \
      python3 python3-dev py3-pip py3-setuptools py3-wheel onnxruntime-dev
WORKDIR /w
RUN curl -fsSL -o sherpa.tar.gz https://files.pythonhosted.org/packages/source/s/sherpa-onnx/sherpa_onnx-${SHERPA_VERSION}.tar.gz \
    && echo "${SHERPA_SHA256}  sherpa.tar.gz" | sha256sum -c - \
    && mkdir src && tar xzf sherpa.tar.gz -C src --strip-components=1 \
    && sed -i 's/set(CMAKE_INTERPROCEDURAL_OPTIMIZATION ON)/set(CMAKE_INTERPROCEDURAL_OPTIMIZATION OFF)/' src/CMakeLists.txt \
    && grep -q 'set(CMAKE_INTERPROCEDURAL_OPTIMIZATION OFF)' src/CMakeLists.txt
WORKDIR /w/src
# SHERPA_ONNXRUNTIME_* make its cmake use Alpine's onnxruntime instead of downloading a glibc build.
ENV SHERPA_ONNXRUNTIME_INCLUDE_DIR=/usr/include/onnxruntime \
    SHERPA_ONNXRUNTIME_LIB_DIR=/usr/lib \
    SHERPA_ONNX_CMAKE_ARGS="-DSHERPA_ONNX_ENABLE_PORTAUDIO=OFF -DSHERPA_ONNX_ENABLE_WEBSOCKET=OFF -DSHERPA_ONNX_ENABLE_BINARY=OFF -DSHERPA_ONNX_ENABLE_C_API=OFF -DSHERPA_ONNX_ENABLE_TESTS=OFF" \
    SHERPA_ONNX_MAKE_ARGS="-j8" \
    CXXFLAGS="-include cstdint"
RUN pip wheel --no-deps --no-build-isolation --wheel-dir /wheels .

# ---------------------------------------------------------------- python venv
FROM ${ALPINE} AS pyvenv
RUN apk add --no-cache python3
COPY requirements.txt /tmp/requirements.txt
COPY --from=sherpa-build /wheels /wheels
RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --no-index /wheels/*.whl \
    && /opt/venv/bin/pip install --no-cache-dir -r /tmp/requirements.txt

# -------------------------------------------------------------------- runtime
FROM ${ALPINE} AS runtime
RUN apk add --no-cache python3 ffmpeg libgomp libstdc++ onnxruntime ca-certificates \
      vulkan-loader mesa-vulkan-ati \
    && adduser -S -D -H -u 10001 -s /sbin/nologin asr \
    && install -d -o asr /tmp/reeldex-asr
COPY --from=whisper-build /src/build/bin/whisper-server /usr/local/bin/whisper-server
COPY --from=diar-models /m/segmentation.onnx /m/embedding.onnx /opt/diarization/
COPY --from=pyvenv /opt/venv /opt/venv
COPY src /app/src
ENV PATH=/opt/venv/bin:$PATH PYTHONPATH=/app/src PYTHONUNBUFFERED=1 \
    ASR_WHISPER_MODEL=/models/ggml-large-v3-turbo-q5_0.bin \
    ASR_VAD_MODEL=/models/ggml-silero-v5.1.2.bin
USER asr
EXPOSE 9000
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 \
  CMD ["python3", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:9000/health', timeout=4).status==200 else 1)"]
CMD ["python3", "-m", "reeldex_asr"]
