# Jira Agent 统一镜像
# 通过启动命令区分服务模式:
#   docker run jira-agent                                       → webhook (默认)
#   docker run jira-agent python src/services/feishu_ws_producer.py  → WS 生产者
#   docker run jira-agent python src/services/feishu_worker.py       → 飞书消费者
#   docker run jira-agent python src/services/jira_worker.py         → Jira 消费者
#   docker run jira-agent gunicorn ... src.services.api_main:get_app() → 管理 API

FROM reg.sailyond.com/base/python:3.11-slim

WORKDIR /app

# 复制依赖文件并安装
COPY requirements.txt .
RUN pip install --no-cache-dir -i https://repo.sailyond.com/repository/pypi-tsinghua/simple -r requirements.txt

# 复制所有 Python 源码
COPY src/ ./src/
# 复制模板文件（管理后台 Web UI）
COPY templates/ ./templates/

# 健康检查端口
EXPOSE 8080

# 默认启动 webhook（Gunicorn 多 worker 生产模式）
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "4", \
     "--timeout", "120", "--access-logfile", "-", "--error-logfile", "-", \
     "src.services.webhook_main:get_app()"]
