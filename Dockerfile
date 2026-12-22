FROM ubuntu:24.04 AS dev

ENV DEBIAN_FRONTEND=noninteractive \
    RUSTUP_HOME=/usr/local/rustup \
    CARGO_HOME=/usr/local/cargo \
    PATH=/usr/local/cargo/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    CC=clang \
    CXX=clang++

RUN apt-get update && apt-get install -y --no-install-recommends \
    binutils \
    ca-certificates \
    clang \
    clang-18 \
    cmake \
    curl \
    g++ \
    gcc \
    git \
    jq \
    libclang-rt-18-dev \
    libegl-dev \
    libegl1 \
    libfuzzer-18-dev \
    libgl1-mesa-dri \
    libgles-dev \
    libgles2 \
    libssl-dev \
    libvulkan-dev \
    libvulkan1 \
    libwayland-dev \
    libwayland-egl1 \
    libx11-dev \
    libxkbcommon-dev \
    lld \
    llvm \
    mesa-utils \
    mesa-vulkan-drivers \
    ninja-build \
    patch \
    pkg-config \
    vulkan-tools \
    xauth \
    xkb-data \
    xvfb \
    zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y \
    --default-toolchain stable \
    --profile minimal \
    -c rustfmt,clippy \
    && chmod -R a+rX "$RUSTUP_HOME" "$CARGO_HOME"

WORKDIR /work

FROM dev AS ci
RUN rustup toolchain install nightly --profile minimal -c clippy \
    && cargo install cargo-fuzz --locked \
    && chmod -R a+rX "$RUSTUP_HOME" "$CARGO_HOME"

WORKDIR /work
