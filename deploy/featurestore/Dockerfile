# Shared fact store API. Built from the repository root (docker-compose.yml sets the context), so the code comes from
# src/api_service/featurestore - the only part of the project in this image (see Dockerfile.dockerignore).
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY deploy/featurestore/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --create-home --uid 10001 app
COPY src/api_service/__init__.py src/api_service/__main__.py ./api_service/
COPY src/api_service/featurestore ./api_service/featurestore
USER app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/v1/health', timeout=4)"
CMD ["python", "-m", "api_service.featurestore", "serve", "--host", "0.0.0.0", "--port", "8000"]
