FROM python:3.12-slim
WORKDIR /app
RUN useradd --uid 10001 --create-home app && mkdir /data && chown app:app /data
COPY --chown=app:app *.py index.html ./
USER app
EXPOSE 8765
CMD ["python", "server.py", "--host", "0.0.0.0", "--data-dir", "/data"]
