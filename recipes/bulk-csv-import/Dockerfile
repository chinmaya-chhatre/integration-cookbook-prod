FROM python:3.12-slim
WORKDIR /app
COPY recipes/bulk-csv-import/*.py ./
COPY recipes/bulk-csv-import/sample.csv ./
RUN useradd --uid 10001 --create-home importer && mkdir /data /uploads && chown importer /data /uploads
USER importer
EXPOSE 8080
CMD ["python", "bootstrap.py", "importer"]
