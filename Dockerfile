FROM python:3.12-bookworm

ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt 'playwright==1.65.3' \
    && python -m playwright install --with-deps chromium \
    && chmod -R a+rX /opt/playwright \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 1000 --user-group --create-home monitor \
    && install -d -o monitor -g monitor data results screenshots settings

COPY config.py monitor.py monitor_config.py server.py ./
COPY modules/ ./modules/
COPY utils/ ./utils/
COPY templates/ ./templates/

USER monitor
CMD ["python", "server.py"]
