FROM scratch AS context-audit
COPY . /

FROM python:3.12-slim-bookworm AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY stock_collector/requirements.txt /tmp/stock-requirements.txt
RUN pip install --no-cache-dir --only-binary=:all: -r /tmp/stock-requirements.txt \
    && rm /tmp/stock-requirements.txt
COPY stock_collector/*.py ./stock_collector/
USER 65532:65532
ENTRYPOINT ["python", "-m", "stock_collector"]
CMD ["run"]
