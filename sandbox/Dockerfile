FROM node:26-trixie-slim AS node-runtime

FROM python:3.14-slim-trixie

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash ffmpeg fontconfig fonts-dejavu-core fonts-noto-core libatomic1 \
        libreoffice-calc libreoffice-impress libreoffice-writer pango1.0-tools poppler-utils \
    && rm -rf /var/lib/apt/lists/*
COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node
COPY --from=node-runtime /usr/local/LICENSE /usr/share/doc/nodejs/LICENSE
COPY sandbox/requirements.txt /opt/nivritcore/requirements.txt
RUN python -m pip install --no-cache-dir -r /opt/nivritcore/requirements.txt \
    && python -m pip check
COPY sandbox/supervisor.py /opt/nivritcore/supervisor.py
COPY LICENSE /usr/share/doc/nivritcore/LICENSE
RUN mkdir -p /workspace /nivrit-input /nivrit-output \
    && chmod 700 /nivrit-input /nivrit-output
ENV HOME=/tmp LANG=C.UTF-8 PYTHONDONTWRITEBYTECODE=1
ENTRYPOINT ["/usr/local/bin/python", "/opt/nivritcore/supervisor.py"]
