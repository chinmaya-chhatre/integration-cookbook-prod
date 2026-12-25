FROM python:3.12-slim
WORKDIR /app
COPY recipes/trace-an-integration/*.py ./
COPY common /app/common
RUN useradd --uid 10001 --create-home tracer && mkdir /data && chown tracer /data
USER tracer
EXPOSE 8080
CMD ["python", "bootstrap.py"]
