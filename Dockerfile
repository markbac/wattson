FROM python:3.15-slim AS build
WORKDIR /src
COPY pyproject.toml README.md ./
COPY src ./src
# pyproject.toml is here so that a copy without a .git folder still builds.
COPY pyproject.toml .gi[t] /git/
RUN PYTHONPATH=src python -m wattson.version /git src/wattson/_build.json
RUN pip install --no-cache-dir --prefix=/install .

FROM python:3.15-slim
ENV PYTHONUNBUFFERED=1 WATTSON_CONFIG=/config/config.yaml WATTSON_STATE_DIR=/data
COPY --from=build /install /usr/local
RUN useradd --system --uid 10001 wattson && mkdir -p /data /config && chown wattson /data
USER wattson
VOLUME ["/data"]
ENTRYPOINT ["wattson"]
