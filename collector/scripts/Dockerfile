FROM scratch AS context-audit
COPY . /

FROM python:3.12-slim-bookworm AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY collector/scripts/universe.py ./collector/scripts/
COPY data_provider/market_calendar.py ./data_provider/
COPY data_provider/calendars/*.json ./data_provider/calendars/
USER 65532:65532
ENTRYPOINT ["python", "collector/scripts/universe.py"]
CMD ["--data-dir", "/data", "--watch"]
