ARG PYTHON_IMAGE=ghcr.io/astral-sh/uv:python3.11-bookworm-slim
FROM ${PYTHON_IMAGE}
WORKDIR /app
COPY service.py /app/
RUN chmod 0755 /app && chmod 0644 /app/service.py
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "/app/service.py"]
