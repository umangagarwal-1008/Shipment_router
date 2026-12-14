# Recipe for the staging image: Python + the libraries + the code + the embedding model.
FROM python:3.11-slim

ARG TORCH_VERSION=2.15.0
ARG APP_VERSION=dev

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HF_HOME=/opt/hf \
    ANONYMIZED_TELEMETRY=False \
    STREAMLIT_BROWSER_GATHER_USAGE_STATS=false \
    STATE_DIR=/app/state

WORKDIR /app

# 1. Libraries (CPU only torch keeps the image small)
RUN pip install torch==${TORCH_VERSION} --index-url https://download.pytorch.org/whl/cpu
COPY requirements.txt .
RUN pip install -r requirements.txt

# 2. Code, prompts and data (.dockerignore keeps out .env, tests and Git files)
COPY . .
RUN mkdir -p eval_results

# 3. Download the embedding model into the image and smoke test policy search,
#    so the container needs no internet access to Hugging Face at runtime
RUN python -c "from router.agent import get_settings, build_vectorstore; s = get_settings(); \
store = build_vectorstore(str(s.policy_file), s.embedding_model); \
print('Policy search OK:', [d.metadata['policy_id'] for d in store.similarity_search('SLA tolerance', k=2)])"
ENV HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1

ENV APP_VERSION=${APP_VERSION}
LABEL org.opencontainers.image.title="shipment-router" org.opencontainers.image.version="${APP_VERSION}"

# 4. Sandboxing: run as a normal user; only /app/state is writable
RUN useradd --create-home --uid 10001 appuser && mkdir -p /app/state && chown appuser:appuser /app/state
USER appuser

EXPOSE 8501
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8501/_stcore/health')" || exit 1

CMD ["streamlit", "run", "app.py", "--server.port=8501", "--server.address=0.0.0.0", "--server.headless=true"]
