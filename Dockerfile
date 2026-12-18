# The whole app in one container, for a public demo on a host such as Render.
#
# It runs local/server.py, which calls the same handler functions that Lambda
# runs, next to DynamoDB Local. Data is kept in memory, so every start is a fresh
# sample night. Lambda, API Gateway and SAM are not part of this container: for
# those, see "Run it through AWS SAM" in the README.

# The same DynamoDB Local as docker-compose.yml.
FROM amazon/dynamodb-local@sha256:6ada631ec7aa5fc83446855eb17233e3dad184fec47477e8140c6c569cfe0c86 AS dynamodb

FROM python:3.13-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends default-jre-headless \
    && rm -rf /var/lib/apt/lists/*
COPY --from=dynamodb /home/dynamodblocal/DynamoDBLocal.jar /home/dynamodblocal/LICENSE.txt /home/dynamodblocal/THIRD-PARTY-LICENSES.txt /dynamodb/
COPY --from=dynamodb /home/dynamodblocal/DynamoDBLocal_lib /dynamodb/DynamoDBLocal_lib

WORKDIR /app
COPY requirements-dev.txt .
# Only what the app itself needs. The rest of that file is for tests.
RUN pip install --no-cache-dir $(grep -E "^(boto3|PyYAML)==" requirements-dev.txt)
COPY template.yaml .
COPY backend backend
COPY frontend frontend
COPY local local

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER nobody
CMD ["python", "local/container.py"]
