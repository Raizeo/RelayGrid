FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /srv/relaygrid
COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --system --uid 10001 --create-home relaygrid

COPY app ./app
COPY migrations ./migrations
RUN mkdir -p /var/lib/relaygrid/exports && chown -R relaygrid:relaygrid /var/lib/relaygrid
USER 10001:10001

EXPOSE 8000
CMD ["sh", "-c", "exec uvicorn app.receiver.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers"]
