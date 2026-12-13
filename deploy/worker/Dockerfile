# reeldex pipeline image: full dependencies (yt-dlp, RapidOCR, trafilatura, matrix-nio) + ffmpeg.
# One image for `reeldex worker` and `reeldex bot` (see deploy/dev/compose.app.yaml).
# Build from the repo root: docker compose -f deploy/dev/compose.yaml -f deploy/dev/compose.app.yaml build
#
# Plain Alpine with Alpine's own Python, multi-stage. The python:* images are not used: their Debian
# base and vendored pip packages carry HIGH/CRITICAL findings that block the registry gate.
#   * onnxruntime and opencv have no musl wheels on PyPI and would compile for hours, so they come
#     from Alpine packages (py3-onnxruntime, py3-opencv, py3-numpy; py3-pyclipper has no wheel either). The venv sees them
#     (--system-site-packages) and pip does not reinstall them: the onnxruntime pin of pyproject.toml
#     is dropped and rapidocr is installed with --no-deps; Alpine's version is used instead.
#   * SQLite is Alpine's sqlite-libs (3.53, current), no own build.
#   * ffmpeg/ffprobe are built from the pinned upstream source tarball in a builder stage: native
#     codecs only (plus dav1d for AV1, linked statically), no network or TLS, no external libraries
#     besides libc and zlib (PNG needs it). Only what src/reeldex/stages (media, nonvideo, fetch)
#     and yt-dlp's merge step need is enabled; the media comes from the internet, so everything
#     else stays out of the binary.
#   * The final image has no pip, setuptools or apk-tools and no compiler. `apk upgrade` pulls
#     fixes newer than the base digest. Nothing installs packages at runtime.
# Nothing is hidden from the scanner (no ignore file, no --ignore-unfixed).
# Bump FFMPEG/DAV1D together with their sha256 (updatecli.d/docker-images.yaml tracks them).
# Base image. CI and production builds pass ALPINE_PYTHON_IMAGE as <registry>/dockerhub/library/alpine:...@sha256:...
# (registry proxy, same digest); the default builds straight from Docker Hub for local development.
ARG ALPINE_PYTHON_IMAGE=alpine:3.24@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf

FROM ${ALPINE_PYTHON_IMAGE} AS ffmpeg
ARG FFMPEG_VERSION=9.0.2
ARG FFMPEG_SHA256=8c3850283eb25fa026482078a04051e0be17347b09ef81a0849bec15a96e002e
ARG DAV1D_VERSION=1.5.4
ARG DAV1D_SHA256=686616b7c69eb88d44459391ab25cac13b6647a3b288835c5784e71c1514a5c5
RUN apk add --no-cache --upgrade build-base nasm zlib-dev meson samurai pkgconf curl xz
WORKDIR /build
RUN curl -fsSL -o dav1d.tar.xz "https://download.videolan.org/pub/videolan/dav1d/${DAV1D_VERSION}/dav1d-${DAV1D_VERSION}.tar.xz" \
 && echo "${DAV1D_SHA256}  dav1d.tar.xz" | sha256sum -c - \
 && tar -xf dav1d.tar.xz && cd "dav1d-${DAV1D_VERSION}" \
 && meson setup out --prefix=/opt/dav1d --libdir=lib --buildtype=release --default-library=static \
      -Denable_tools=false -Denable_tests=false -Denable_examples=false \
 && ninja -C out install
RUN curl -fsSL -o ffmpeg.tar.xz "https://ffmpeg.org/releases/ffmpeg-${FFMPEG_VERSION}.tar.xz" \
 && echo "${FFMPEG_SHA256}  ffmpeg.tar.xz" | sha256sum -c - \
 && tar -xf ffmpeg.tar.xz && cd "ffmpeg-${FFMPEG_VERSION}" \
 && PKG_CONFIG_PATH=/opt/dav1d/lib/pkgconfig ./configure \
      --prefix=/opt/ffmpeg --disable-everything --disable-autodetect --disable-network \
      --disable-doc --disable-debug --disable-ffplay --enable-ffmpeg --enable-ffprobe \
      --enable-pic --pkg-config-flags=--static --enable-libdav1d --enable-zlib \
      --enable-protocol=file,pipe \
      --enable-demuxer=mov,matroska,mp3,ogg,wav,aac,flac,flv,mpegts,avi,gif,image2,image_jpeg_pipe,image_png_pipe,image_webp_pipe,image_bmp_pipe,image_gif_pipe,ac3,eac3 \
      --enable-decoder=h264,hevc,vp8,vp9,libdav1d,mpeg4,mpeg2video,mjpeg,png,webp,gif,bmp,aac,aac_latm,mp3,mp3float,opus,vorbis,flac,alac,ac3,eac3,pcm_s16le,pcm_s16be,pcm_s24le,pcm_s32le,pcm_f32le,pcm_u8 \
      --enable-parser=h264,hevc,vp8,vp9,av1,aac,aac_latm,opus,mpegaudio,mpeg4video,mpegvideo,mjpeg,png,webp,flac,vorbis,ac3,gif,bmp \
      --enable-bsf=aac_adtstoasc,h264_mp4toannexb,hevc_mp4toannexb,vp9_superframe,vp9_superframe_split,av1_frame_merge,av1_frame_split,extract_extradata,null \
      --enable-muxer=mp4,mov,ipod,matroska,webm,image2,rawvideo,wav,null \
      --enable-encoder=pcm_s16le,mjpeg,rawvideo \
      --enable-filter=buffer,buffersink,abuffer,abuffersink,scale,select,showinfo,format,null,aresample,aformat,anull,fps,setpts,asetpts,trim,atrim,crop,transpose,hflip,vflip,rotate \
 && make -j"$(nproc)" && make install \
 && strip /opt/ffmpeg/bin/ffmpeg /opt/ffmpeg/bin/ffprobe \
 && /opt/ffmpeg/bin/ffmpeg -hide_banner -decoders | grep -q libdav1d

FROM ${ALPINE_PYTHON_IMAGE} AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONDONTWRITEBYTECODE=1
RUN apk add --no-cache --upgrade python3 py3-pip py3-onnxruntime py3-opencv py3-numpy py3-pyclipper
RUN python3 -m venv --without-pip --system-site-packages /opt/venv
WORKDIR /src
# Dependencies first (only pyproject.toml): a code change reuses this layer and the OCR models.
# onnxruntime, opencv and pyclipper come from Alpine (see top), so rapidocr is installed with --no-deps
# and its other dependencies are listed by hand (keep in step with rapidocr's metadata when bumping it).
# The version pins of rapidocr and everything else still come from pyproject.toml.
COPY pyproject.toml ./
RUN python3 -c "import tomllib; print('\n'.join(d for d in tomllib.load(open('pyproject.toml','rb'))['project']['dependencies'] if not d.startswith(('onnxruntime', 'rapidocr'))))" > /tmp/deps.txt \
 && python3 -c "import tomllib; print('\n'.join(d for d in tomllib.load(open('pyproject.toml','rb'))['project']['dependencies'] if d.startswith('rapidocr')))" > /tmp/rapidocr.txt \
 && pip --python /opt/venv/bin/python install -r /tmp/deps.txt six Shapely PyYAML Pillow tqdm omegaconf requests colorlog \
 && pip --python /opt/venv/bin/python install --no-deps -r /tmp/rapidocr.txt \
 && rm /tmp/deps.txt /tmp/rapidocr.txt
# RapidOCR fetches its ONNX models into site-packages on first use; do it at build time so the
# read-only runtime filesystem works.
RUN /opt/venv/bin/python -c "from rapidocr import RapidOCR; RapidOCR(params={'Global.log_level': 'error'})" \
 && chmod -R a+rX /opt/venv/lib/python3.14/site-packages/rapidocr
COPY README.md ./
COPY src ./src
RUN pip --python /opt/venv/bin/python install --no-deps .

FROM ${ALPINE_PYTHON_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH=/opt/venv/bin:$PATH
# Same Alpine packages as the build stage (py3-onnxruntime pulls its Python dependencies). apk-tools
# is removed last: nothing installs packages at runtime.
# ca-certificates-bundle: the public trust store, explicit (it came only as a dependency before).
RUN apk add --no-cache --upgrade python3 sqlite-libs py3-onnxruntime py3-opencv py3-numpy py3-pyclipper \
      ca-certificates-bundle \
 && apk upgrade --no-cache \
 && test -s /etc/ssl/cert.pem \
 && rm -rf /usr/lib/python3.14/ensurepip \
 && apk del --no-cache apk-tools
COPY --from=ffmpeg /opt/ffmpeg/bin/ffmpeg /opt/ffmpeg/bin/ffprobe /usr/local/bin/
COPY --from=build /opt/venv /opt/venv
WORKDIR /
USER 1000:1000
ENV HOME=/tmp
ENTRYPOINT ["reeldex"]
CMD ["--help"]
