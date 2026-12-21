# Dockerfile —— Python 3.11 运行镜像（api / worker / beat 共用）
FROM python:3.11-slim

WORKDIR /app

# 依赖先行安装（层缓存）
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 业务代码
COPY src/ src/
COPY db/ db/
COPY workflow/ workflow/
COPY tasks/ tasks/
COPY server/ server/
COPY mcp/ mcp/
COPY frontend/ frontend/
COPY config.yaml config.yaml
COPY config/ config/

# LLM 密钥一律运行时注入（环境变量，不进镜像）
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/app TZ=Asia/Shanghai

EXPOSE 8000
CMD ["uvicorn", "server.api:app", "--host", "0.0.0.0", "--port", "8000"]
