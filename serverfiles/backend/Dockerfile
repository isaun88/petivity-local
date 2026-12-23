# Build context for petivity-local.
# Requires Docker to pull python:3.12-slim and pip to fetch requirements.txt during build.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY petivity_proto.py petivity_state.py petivity_ha.py petivity_live.py petivity_record.py petivity_notify.py petivity_auth.py petivity_backend.py petivity_cli.py schedule.sample.json ./
COPY web ./web

EXPOSE 8099

CMD ["python", "-u", "petivity_backend.py"]
