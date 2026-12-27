FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
COPY schema/schema.sha256 ./schema/schema.sha256

RUN pip install --no-cache-dir .

ENV SORARE_MODE=paper
ENV SORARE_DB_PATH=/app/data/sorare_agent.db
ENV SORARE_AUDIT_LOG_PATH=/app/logs/audit.jsonl
ENV SORARE_REPORTS_DIR=/app/reports
ENV SORARE_KILL_SWITCH_FILE=/app/STOP

VOLUME ["/app/data", "/app/logs", "/app/reports"]
CMD ["sorare-agent", "watch"]
