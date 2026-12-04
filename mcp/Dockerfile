FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py test_client.py .

# stdio transport: spawned by the MCP client
CMD ["python", "server.py"]
