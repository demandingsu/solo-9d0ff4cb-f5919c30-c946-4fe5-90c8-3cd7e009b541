# 录音档案试听拆分/还原服务 —— 零第三方依赖（仅 Python 标准库）
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOST=0.0.0.0 \
    PORT=8080 \
    APP_VAR_DIR=/data

WORKDIR /app

# 先拷贝代码与样例（本项目无 pip 依赖，无需安装层）。
COPY app /app/app
COPY samples /app/samples
COPY README.md /app/README.md

RUN mkdir -p /data/jobs /data/tmp \
    && useradd --create-home --uid 10001 appuser \
    && chown -R appuser:appuser /data /app

USER appuser

EXPOSE 8080

# 容器级健康检查（标准库 urllib，无需 curl）。
HEALTHCHECK --interval=10s --timeout=5s --start-period=3s --retries=5 \
    CMD python3 -I -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4).status==200 else 1)"

# -I 隔离模式：忽略用户 site / PYTHONPATH；脚本目录仍在 sys.path[0]。
CMD ["python3", "-I", "/app/app/server.py"]
