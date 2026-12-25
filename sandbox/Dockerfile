FROM node:26-trixie-slim AS node-runtime

RUN npm install --prefix /opt/nivritcore-node --omit=dev --include=optional --no-audit --no-fund \
        docx@9.19.0 pdf-lib@1.17.1 pdfjs-dist@6.5.438 pptxgenjs@4.0.1 \
        jszip@3.10.2 react-icons@5.7.0 react@19.3.1 react-dom@19.3.1 \
        sharp@0.35.6

FROM python:3.14-slim-trixie

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash ffmpeg fontconfig fonts-dejavu-core fonts-noto-core fonts-noto-color-emoji \
        fonts-noto-cjk fonts-liberation graphviz imagemagick libatomic1 librsvg2-bin \
        libreoffice-calc libreoffice-impress libreoffice-writer pango1.0-tools poppler-utils \
        qpdf tesseract-ocr pandoc zip \
    && rm -rf /var/lib/apt/lists/*
COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node
COPY --from=node-runtime /usr/local/LICENSE /usr/share/doc/nodejs/LICENSE
COPY --from=node-runtime /opt/nivritcore-node/node_modules /node_modules
COPY sandbox/requirements.txt /opt/nivritcore/requirements.txt
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN python -m pip install --no-cache-dir -r /opt/nivritcore/requirements.txt \
    && python -m pip check \
    && python -m playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*
COPY sandbox/supervisor.py /opt/nivritcore/supervisor.py
COPY LICENSE /usr/share/doc/nivritcore/LICENSE
RUN mkdir -p /workspace /nivrit-input /nivrit-output \
    && chmod 700 /nivrit-input /nivrit-output
ENV HOME=/tmp LANG=C.UTF-8 PYTHONDONTWRITEBYTECODE=1
ENTRYPOINT ["/usr/local/bin/python", "/opt/nivritcore/supervisor.py"]
