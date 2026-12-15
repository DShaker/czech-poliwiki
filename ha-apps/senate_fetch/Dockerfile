FROM ghcr.io/home-assistant/base:3.23

ARG BUILD_VERSION
ARG BUILD_ARCH
LABEL \
  io.hass.version="${BUILD_VERSION}" \
  io.hass.type="app" \
  io.hass.arch="${BUILD_ARCH}"

# The Senate ingest needs only the standard library (no numpy), so no pip.
RUN apk add --no-cache python3 git

COPY run.sh /
RUN chmod a+x /run.sh
CMD [ "/run.sh" ]
