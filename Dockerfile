FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY sql ./sql
COPY mcp_server ./mcp_server
COPY ui ./ui
COPY data ./data
COPY scripts ./scripts

ENV DEMO_MODE=true
EXPOSE 8011

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8011"]
