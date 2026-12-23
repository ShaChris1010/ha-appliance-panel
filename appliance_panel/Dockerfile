# python:3.11.18-slim-trixie（glibc），釘在 2026-12-19 發布的多架構索引
FROM python:3.11.18-slim-trixie@sha256:d53230baf257e695b3d3096b8bfe47bb24ebde171eb74b9d3c5164cf017849cf AS base

FROM base AS tailscale
ADD --checksum=sha256:76acc25127c51ea02241030e996e986144d8b9e1097140bba84bd37853ed0c28 \
    https://pkgs.tailscale.com/stable/tailscale_1.106.6_arm64.tgz /tmp/tailscale.tgz
RUN mkdir /out \
 && tar -xzf /tmp/tailscale.tgz -C /out --strip-components=1 --no-same-owner \
      tailscale_1.106.6_arm64/tailscale tailscale_1.106.6_arm64/tailscaled \
 && chmod 0755 /out/tailscale /out/tailscaled

FROM base
# 編號固定：/data 裡的檔案跨版本要認得同一個擁有者
RUN groupadd --gid 20001 hub \
 && useradd --uid 20001 --gid 20001 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin hub \
 && groupadd --gid 20002 tailscale \
 && useradd --uid 20002 --gid 20002 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin tailscale

COPY --from=tailscale /out/tailscale /out/tailscaled /usr/local/bin/

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --disable-pip-version-check --root-user-action=ignore \
      --require-hashes --only-binary=:all: -r /tmp/requirements.txt \
 && rm /tmp/requirements.txt

COPY app/ /opt/hub/app/
RUN chmod -R u=rwX,go=rX /opt/hub

ENV PYTHONDONTWRITEBYTECODE=1
WORKDIR /opt/hub
# 以 root 開始：入口做完交接才把兩個程式降權
CMD ["python", "-m", "app.addon_entry"]
