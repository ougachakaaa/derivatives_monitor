FROM scratch AS context-audit
COPY . /context/

FROM ubuntu:24.04 AS collector-build

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential cmake libsqlite3-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
COPY collector/CMakeLists.txt collector/config.example.ini collector/
COPY collector/cmake/ collector/cmake/
COPY collector/include/ collector/include/
COPY collector/third_party/ collector/third_party/
COPY collector/src/ collector/src/
COPY collector/tests/ collector/tests/

RUN cmake -S collector -B /build -DCMAKE_BUILD_TYPE=Release \
        -DCTP_LINK_MODE=SHARED -DBUILD_TESTING=ON \
    && cmake --build /build --parallel 2 \
    && ctest --test-dir /build --output-on-failure

FROM ubuntu:24.04 AS collector-runtime
RUN apt-get update \
    && apt-get install -y --no-install-recommends libstdc++6 libsqlite3-0 sqlite3 util-linux python3-minimal \
    && rm -rf /var/lib/apt/lists/*

COPY --from=collector-build /build/bin/data_collector /build/bin/thostmduserapi_se.so /opt/collector/
COPY collector/scripts/verify.sh /opt/collector/verify.sh
COPY collector/scripts/healthcheck.sh collector/scripts/docker_watchdog.py /opt/collector/
RUN ldd /opt/collector/data_collector > /tmp/collector-ldd \
    && cat /tmp/collector-ldd \
    && ! grep -q 'not found' /tmp/collector-ldd

WORKDIR /app
USER 65532:65532
STOPSIGNAL SIGTERM
ENTRYPOINT ["/opt/collector/data_collector"]
CMD ["--config", "/app/config.ini"]

FROM python:3.12-slim-bookworm AS query-build
ENV POETRY_VIRTUALENVS_IN_PROJECT=true PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
RUN pip install --no-cache-dir --timeout 60 poetry==2.2.1
COPY query/pyproject.toml query/poetry.lock ./
RUN poetry sync --no-interaction
COPY query/__init__.py query/app.py query/errors.py ./query/
COPY data_provider/__init__.py data_provider/errors.py data_provider/storage.py data_provider/runtime_status.py data_provider/contract_coverage.py data_provider/market_calendar.py data_provider/market_frame.py ./data_provider/
COPY data_provider/calendars/ ./data_provider/calendars/
COPY data_provider/tests/ ./data_provider/tests/
COPY analytics/__init__.py analytics/errors.py analytics/skew.py analytics/skew_service.py analytics/skew_references.py analytics/indicator_service.py ./analytics/
COPY analytics/contracts/ ./analytics/contracts/
COPY analytics/tests/ ./analytics/tests/
COPY query/tests/ ./query/tests/
RUN poetry run python -m unittest discover -s data_provider/tests -t . -v \
 && poetry run python -m unittest discover -s analytics/tests -t . -v \
 && poetry run python -m unittest discover -s query/tests -t . -v \
 && poetry sync --only main --no-interaction

FROM python:3.12-slim-bookworm AS query-runtime
ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/data
WORKDIR /app
COPY --from=query-build /app/.venv /app/.venv
COPY query/__init__.py query/app.py query/errors.py ./query/
COPY data_provider/__init__.py data_provider/errors.py data_provider/storage.py data_provider/runtime_status.py data_provider/contract_coverage.py data_provider/market_calendar.py data_provider/market_frame.py ./data_provider/
COPY data_provider/calendars/ ./data_provider/calendars/
COPY analytics/__init__.py analytics/errors.py analytics/skew.py analytics/skew_service.py analytics/skew_references.py analytics/indicator_service.py ./analytics/
USER 65532:65532
EXPOSE 8000
STOPSIGNAL SIGTERM
CMD ["uvicorn", "query.app:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]

FROM node:22-bookworm-slim AS dashboard-build
WORKDIR /app
COPY dashboard/package.json dashboard/package-lock.json ./
RUN npm ci
COPY dashboard/index.html dashboard/vite.config.js ./
COPY dashboard/src/ ./src/
COPY dashboard/tests/ ./tests/
RUN npm test && npm run build

FROM nginx:stable-alpine AS dashboard-runtime
COPY dashboard/nginx.conf /etc/nginx/nginx.conf
COPY --from=dashboard-build /app/dist /usr/share/nginx/html
USER 65532:65532
EXPOSE 8080
STOPSIGNAL SIGQUIT
ENTRYPOINT []
CMD ["nginx", "-g", "daemon off;"]

FROM python:3.12-slim-bookworm AS stock-runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY stock_collector/requirements.txt /tmp/stock-requirements.txt
RUN pip install --no-cache-dir --only-binary=:all: -r /tmp/stock-requirements.txt \
    && rm /tmp/stock-requirements.txt
COPY stock_collector/*.py ./stock_collector/
USER 65532:65532
ENTRYPOINT ["python", "-m", "stock_collector"]
CMD ["run"]

FROM python:3.12-slim-bookworm AS universe-runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY collector/scripts/universe.py ./collector/scripts/
COPY data_provider/market_calendar.py ./data_provider/
COPY data_provider/calendars/*.json ./data_provider/calendars/
USER 65532:65532
ENTRYPOINT ["python", "collector/scripts/universe.py"]
CMD ["--data-dir", "/data", "--watch"]

FROM python:3.12-slim-bookworm AS runtime
RUN ln -s /usr/local/bin/python /usr/bin/python3
COPY --from=collector-runtime / /roles/collector/
COPY --from=query-runtime / /roles/query/
COPY --from=dashboard-runtime / /roles/dashboard/
COPY --from=stock-runtime / /roles/stock/
COPY --from=universe-runtime / /roles/universe/
COPY scripts/container_runtime.py collector/scripts/docker_watchdog.py /opt/deployment/
RUN set -eu; for role in collector query dashboard stock universe; do \
      prefix=/roles/$role; \
      mkdir -p "$prefix/run/dm" "$prefix/tmp"; \
      ln -sf /run/dm/hosts "$prefix/etc/hosts"; \
      ln -sf /run/dm/resolv.conf "$prefix/etc/resolv.conf"; \
    done; \
    mkdir -p /run/monitor /roles/dashboard/dev /roles/collector/dev; \
    touch /roles/dashboard/dev/null /roles/collector/dev/null /roles/collector/dev/random /roles/collector/dev/urandom; \
    sed -i -e 's@worker_processes auto;@worker_processes 1;@' \
      -e 's@error_log /dev/stderr warn;@error_log stderr warn;@' \
      -e 's@access_log /dev/stdout;@access_log syslog:server=unix:/run/dm/access.sock;@' \
      -e '/resolver 127.0.0.11/d' -e 's@http://query:8000@http://127.0.0.1:8000@' \
      /roles/dashboard/etc/nginx/nginx.conf
ARG REVISION=local
LABEL org.opencontainers.image.revision=$REVISION
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
STOPSIGNAL SIGTERM
ENTRYPOINT ["/usr/bin/python3", "/opt/deployment/container_runtime.py"]
