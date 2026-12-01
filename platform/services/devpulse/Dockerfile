FROM python:3.11-slim
WORKDIR /app
COPY services/devpulse/requirements.txt ./
COPY pyproject.toml /build/platform/
COPY orchestrator /build/platform/orchestrator
COPY tools/shipgate /build/shipgate
RUN pip install --no-cache-dir -r requirements.txt /build/platform /build/shipgate
COPY services/devpulse/schema.sql ./
COPY services/devpulse/app ./app
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--no-proxy-headers"]
