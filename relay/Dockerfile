FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /srv

COPY requirements.txt ./relay/requirements.txt
RUN pip install --no-cache-dir -r relay/requirements.txt

COPY . ./relay/

RUN useradd --system --uid 10001 --no-create-home relay
USER relay

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3)"

CMD ["uvicorn", "relay.app:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers"]
