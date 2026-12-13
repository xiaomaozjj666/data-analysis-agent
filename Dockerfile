# ── Build frontend ──────────────────────────────────────────────
FROM node:22-alpine AS frontend
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

# ── Production image ────────────────────────────────────────────
FROM python:3.12-slim
LABEL app="data-analysis-agent"

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python deps（必须先有 src/ 与 README，否则 pip install . 装不到包）
COPY pyproject.toml README.md ./
COPY src/ ./src/
# reportlab 是服务端 PDF 导出（report.pdf）的运行时依赖；当前 pyproject 只把它
# 放在 dev extras，部署时显式安装，避免导出接口开箱 503。
RUN pip install --no-cache-dir . "reportlab>=5.1.3,<6"

# Copy built frontend from builder stage
COPY --from=frontend /build/frontend/dist/ ./frontend/dist/
# 预置 ECharts / ECharts-GL bundle 到共享缓存目录，避免容器启动或新会话从 CDN 下载
COPY --from=frontend /build/frontend/node_modules/echarts/dist/echarts.min.js /app/bundles/echarts.min.js
COPY --from=frontend /build/frontend/node_modules/echarts-gl/dist/echarts-gl.min.js /app/bundles/echarts-gl.min.js

# 非 root 运行：降低容器逃逸时的权限面，符合生产镜像安全基线
RUN useradd --create-home --uid 1000 --shell /sbin/nologin appuser \
    && mkdir -p /app/data \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000
ENV DATA_AGENT_STATIC_DIR=/app/frontend/dist
ENV DATA_AGENT_RUNS_DIR=/app/data/runs
ENV DATA_AGENT_BUNDLE_CACHE_DIR=/app/bundles

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/api/health || exit 1

CMD ["uvicorn", "data_agent.api:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
