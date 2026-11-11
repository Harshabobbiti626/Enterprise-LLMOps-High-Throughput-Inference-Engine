FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1

WORKDIR /app
RUN pip install --no-cache-dir uv

COPY pyproject.toml ./
COPY services ./services
RUN uv venv /opt/venv && \
    . /opt/venv/bin/activate && \
    uv pip install --no-cache "."

FROM python:3.12-slim AS runtime

RUN groupadd --system appuser && useradd --system --gid appuser appuser
WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY services ./services

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    GUARDRAILS_BACKEND=hybrid \
    GUARDRAILS_CONFIG_DIR=/app/services/guardrails/config

USER appuser
EXPOSE 8081

CMD ["uvicorn", "services.guardrails.app:app", "--host", "0.0.0.0", "--port", "8081"]

