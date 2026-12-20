FROM python:3.12-slim

WORKDIR /app

COPY chat/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY chat/app.py chat/rag.py ./
# The rss cron job runs in this image too (thin API client, see
# docker-compose.yml service `rss`)
COPY scripts/generate_rss.py ./generate_rss.py
COPY chat/static/ /app/static/
COPY mcp/server.py /app/mcp_server.py

EXPOSE 8000

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
