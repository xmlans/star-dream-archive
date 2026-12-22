FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY pyproject.toml ./
COPY sd_agent ./sd_agent

RUN pip install --no-cache-dir . \
    && mkdir -p /data/tasks \
    && chmod 0700 /data /data/tasks

VOLUME ["/data"]

EXPOSE 9000 6380

CMD ["python", "-m", "sd_agent.main"]
