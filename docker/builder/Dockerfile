# syntax=docker/dockerfile:1
ARG BASE_IMAGE=ubuntu:noble-20261120.1
# Noble 用户态用于生成可在 Ubuntu 24.04 使用的工具和包。
FROM ${BASE_IMAGE} AS noble
COPY docker/builder/install.sh /tmp/install.sh
RUN bash /tmp/install.sh && rm /tmp/install.sh

# 最终可复用编译镜像与用户态阶段采用同一配置。
FROM ${BASE_IMAGE}
COPY --from=noble / /opt/noble/
RUN mkdir -p /opt/noble/opt/bbrv3/scripts /opt/noble/opt/bbrv3/target \
    /opt/noble/out /opt/noble/work /opt/noble/dev
WORKDIR /opt/noble
