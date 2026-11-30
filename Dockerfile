FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    QL_DB=/data/demo.db \
    RELOAD=0

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py db.py plans.py advisor.py seed.py run.py ./
COPY static ./static

VOLUME ["/data"]
EXPOSE 8790

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8790"]
