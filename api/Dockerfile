FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# The api package (app.py + config/schemas + the search, stats and http
# subpackages), imported as `api.app` just like in local development
COPY *.py /app/api/
COPY search/ /app/api/search/
COPY stats/ /app/api/stats/
COPY http/ /app/api/http/
COPY static/ /app/api/static/

EXPOSE 8000

CMD ["uvicorn", "api.app:app", "--host", "0.0.0.0", "--port", "8000"]
