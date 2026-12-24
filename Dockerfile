FROM python:3.14-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends openssh-client \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 10001 --create-home --shell /usr/sbin/nologin app \
 && install -d -o app -g app -m 700 /data

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --disable-pip-version-check -r requirements.txt
COPY sitewatchboard sitewatchboard
COPY connectors connectors
RUN python -m compileall -q sitewatchboard

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 SWB_DATA=/data
USER app
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=10s --start-period=20s CMD ["python", "-m", "sitewatchboard", "healthcheck"]
ENTRYPOINT ["python", "-m", "sitewatchboard"]
