FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml README.md LICENSE MANIFEST.in ./
COPY agentbus ./agentbus
COPY syndra ./syndra
RUN python -m pip install --no-cache-dir --upgrade 'pip>=26.2,<27' && \
    python -m pip install --no-cache-dir '.[enterprise]' && groupadd --gid 10001 syndra && useradd --uid 10001 --gid 10001 --no-create-home syndra
USER 10001:10001
ENTRYPOINT ["python", "-m"]
CMD ["uvicorn", "agentbus.enterprise.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080", "--no-proxy-headers", "--no-access-log"]
