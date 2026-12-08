FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    QL_DB=/data/demo.db \
    RELOAD=0

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py db.py plans.py advisor.py schemadiff.py seed.py run.py ./
COPY static ./static

RUN mkdir -p /data && chown 1000:1000 /data
VOLUME ["/data"]
USER 1000:1000
EXPOSE 8790

HEALTHCHECK --interval=30s --timeout=3s --start-period=30s \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8790/api/health', timeout=2)"]

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8790"]
