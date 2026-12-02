FROM python:3.12-slim
WORKDIR /app
COPY recipes/slack-slash-command-bot/*.py ./
COPY common /app/common
RUN useradd --uid 10001 --create-home slack && mkdir /data && chown slack /data
USER slack
EXPOSE 8080
CMD ["python", "runtime.py", "ingress"]

