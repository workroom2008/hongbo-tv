FROM python:3.12-slim
WORKDIR /app
COPY app.py player.html ./
COPY static ./static
RUN useradd -m app && mkdir -p /data && chown app /data
USER app
ENV PORT=8080 DATA_DIR=/data
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s CMD python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/healthz')"
CMD ["python3", "app.py"]
