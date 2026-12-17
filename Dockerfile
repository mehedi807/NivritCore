FROM python:3.14-slim AS build
WORKDIR /build
COPY requirements.txt .
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt

FROM docker:29-cli AS docker-cli

FROM python:3.14-slim AS api-base
ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
RUN groupadd --system nivritcore \
    && useradd --system --gid nivritcore --no-create-home nivritcore
WORKDIR /srv/nivritcore
COPY --from=build /opt/venv /opt/venv
COPY app ./app
COPY migrations ./migrations
COPY alembic.ini .
COPY LICENSE /usr/share/doc/nivritcore/LICENSE
USER nivritcore
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]

FROM api-base AS worker
USER root
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker
CMD ["python", "-m", "app.worker"]

FROM api-base AS runtime
