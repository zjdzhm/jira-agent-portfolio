FROM public.ecr.aws/docker/library/python:3.11-slim-bookworm

ARG PIP_INDEX_URL=https://repo.sailyond.com/repository/pypi-tsinghua/simple
ARG PYTORCH_INDEX_URL=https://download.pytorch.org/whl/cpu

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUTF8=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    JIRA_REVISED_API_HOST=0.0.0.0 \
    JIRA_REVISED_API_PORT=8765 \
    JIRA_REVISED_RUNTIME_DIR=/app/runtime \
    RUNTIME_DIR=/app/runtime \
    JIRA_JSON_PATH=/app/data/jira_issues_cleaned.json \
    EMBEDDING_MODEL_PATH=/app/models/qwen-encoder \
    EMBEDDING_DEVICE=cpu
ENV EMBEDDING_MAX_CHARS=2400

WORKDIR /app

COPY src/requirements.txt /app/requirements.txt
RUN python -m pip install --no-cache-dir --prefer-binary \
    --index-url "${PYTORCH_INDEX_URL}" \
    torch==2.9.1
RUN python -m pip install --no-cache-dir --prefer-binary -r /app/requirements.txt

COPY pyproject.toml /app/pyproject.toml
COPY src/ /app/src/
RUN python -m pip install --no-cache-dir --no-deps /app

COPY jira_issues_cleaned.json /app/data/jira_issues_cleaned.json
COPY models/qwen-encoder/ /app/models/qwen-encoder/

RUN mkdir -p /app/runtime

EXPOSE 8765

CMD ["python", "-m", "jira_agent_revised.integration_api_main"]
