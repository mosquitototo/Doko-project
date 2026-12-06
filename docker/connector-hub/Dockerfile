FROM python:3.14.10-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604

ENV PIP_DISABLE_PIP_VERSION_CHECK=1
ENV PIP_ONLY_BINARY=:all:

WORKDIR /app

RUN pip install --no-cache-dir pip==26.3

COPY ./requirements-lock.txt /tmp/requirements-lock.txt
RUN pip install --no-cache-dir -r /tmp/requirements-lock.txt

COPY ./app /app/app

RUN addgroup --system doko && adduser --system --ingroup doko doko

USER doko

EXPOSE 8080
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
