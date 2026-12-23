FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /srv/tomato
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && groupadd --system --gid 10001 tomato \
    && useradd --system --uid 10001 --gid tomato --home-dir /srv/tomato tomato \
    && mkdir -p /var/lib/tomato \
    && chown -R tomato:tomato /srv/tomato /var/lib/tomato

COPY --chown=tomato:tomato app ./app
USER tomato
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
