FROM python:3.12-slim
WORKDIR /app
COPY recipes/customer-rest-api-client/*.py ./
RUN useradd --uid 10001 --create-home client && mkdir /data && chown client /data
USER client
EXPOSE 8080
CMD ["python", "bootstrap.py", "worker"]
