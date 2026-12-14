FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
COPY eval ./eval
COPY db ./db
# Editable install keeps the repository layout, so the evaluation finds eval/ and results/.
RUN pip install --no-cache-dir -e . && useradd --system --uid 10001 app
USER app

EXPOSE 8000
# The ECS task definitions override the command: uvicorn for the api service, the worker module for the worker.
CMD ["uvicorn", "copilot.web.app:app", "--host", "0.0.0.0", "--port", "8000"]
