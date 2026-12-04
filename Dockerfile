FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Script and output live in the mounted project directory (/app)
ENTRYPOINT ["python3"]
