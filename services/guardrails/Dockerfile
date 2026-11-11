FROM python:3.12-slim AS builder

ARG INSTALL_NEMO=false
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1

WORKDIR /app
RUN pip install --no-cache-dir uv

COPY pyproject.toml README.md uv.lock ./
COPY services ./services
RUN uv venv /opt/venv && \
    . /opt/venv/bin/activate && \
    if [ "$INSTALL_NEMO" = "true" ]; then \
      uv pip install --no-cache ".[guardrails]"; \
    else \
      uv pip install --no-cache "."; \
    fi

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

HEALTHCHECK --interval=15s --timeout=3s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8081/healthz', timeout=2)"]

CMD ["uvicorn", "services.guardrails.app:app", "--host", "0.0.0.0", "--port", "8081"]
