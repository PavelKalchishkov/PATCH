FROM python:3.12-slim-trixie
RUN apt-get update && apt-get install -y --no-install-recommends libgdal36 libgeos-c1t64 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN python manage.py collectstatic --noinput
ENV PYTHONUNBUFFERED=1
