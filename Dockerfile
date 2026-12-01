FROM python:3.13-slim AS build
WORKDIR /src
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir --prefix=/install .

FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 WATTSON_CONFIG=/config/config.yaml WATTSON_STATE_DIR=/data
COPY --from=build /install /usr/local
RUN useradd --system --uid 10001 wattson && mkdir -p /data /config && chown wattson /data
USER wattson
VOLUME ["/data"]
ENTRYPOINT ["wattson"]
