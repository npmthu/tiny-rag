FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir --disable-pip-version-check -r requirements.txt \
    && python -m pip check

RUN groupadd --gid 10001 syncapp \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /data --shell /usr/sbin/nologin syncapp \
    && install -d -o 10001 -g 10001 -m 0700 /data /data/articles /data/logs
COPY main.py scraper.py normalization.py chunker.py metadata.py sync.py gemini_store.py executor.py diagnostics.py ./

USER 10001:10001
WORKDIR /data
ENTRYPOINT ["python", "/app/main.py"]
