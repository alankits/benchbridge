# Public simulator demo of BenchBridge: one container, no instruments.
#   docker build -t benchbridge-demo .
#   docker run -p 8000:8000 -e LLM_BASE_URL=... -e LLM_API_KEY=... -e LLM_MODEL=... \
#     -e BENCH_STUDENT_PASSWORD=... -e BENCH_ADMIN_PASSWORD=... benchbridge-demo
# Secrets are given at run time only; nothing from .env is copied in.

FROM node:22-slim AS portal
WORKDIR /app/web/frontend
COPY web/frontend/package.json web/frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/frontend/ ./
RUN npx vite build

FROM python:3.14-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    BENCH_PUBLIC_DEMO=1 BENCH_BACKEND=sim BENCH_SIM_DUT=mystery \
    BENCH_SESSION_MINUTES=30 MPLBACKEND=Agg PORT=8000
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY agent/ agent/
COPY data/__init__.py data/store.py data/
COPY docs/inventory.yaml docs/
COPY drivers/ drivers/
COPY redteam/ redteam/
COPY safety/ safety/
COPY server/ server/
COPY sim/ sim/
COPY skills/ skills/
COPY web/__init__.py* web/api.py web/auth.py web/
COPY --from=portal /app/web/frontend/dist web/frontend/dist
RUN useradd --create-home --uid 10001 bench && mkdir -p data/screenshots data/plots && chown -R bench /app/data
USER bench
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,os; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8000\")}/api/health', timeout=4)"
CMD ["sh", "-c", "exec python -m uvicorn web.api:app --host 0.0.0.0 --port ${PORT:-8000}"]
