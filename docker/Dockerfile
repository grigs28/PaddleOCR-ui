FROM python:3.12-slim

WORKDIR /app

# 安装系统依赖 + LibreOffice（headless 模式）
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libreoffice-writer-nogui \
    libreoffice-calc-nogui \
    fonts-wqy-microhei \
    && rm -rf /var/lib/apt/lists/*

# 安装中文字体（工程标准：宋体/黑体/楷体/仿宋/微软雅黑）
COPY .fonts/ /usr/share/fonts/truetype/custom/
RUN fc-cache -fv

# 安装 Python 依赖
# 本机网络经过 TLS 代理，构建时用 BuildKit secret 注入代理根 CA：
#   docker build --secret id=tproxy_ca,src=/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem ...
COPY requirements.txt .
RUN --mount=type=secret,id=tproxy_ca,target=/tmp/tproxy-ca.pem \
    if [ -s /tmp/tproxy-ca.pem ]; then export PIP_CERT=/tmp/tproxy-ca.pem; fi; \
    pip install --no-cache-dir -r requirements.txt

# 复制后端代码
COPY backend/ backend/

# 更新日志（版本号来源）
COPY CHANGELOG.md .

# 配置模板：容器内测试与首次启动需要 .env.example；
# 真实 .env 含密码，由运行时挂载，绝不 COPY 进镜像，且由 .dockerignore
# 排除出构建上下文（双重防护）。
COPY .env.example .env.example

# 复制前端构建产物
COPY frontend/dist/ static/

# 创建数据目录
RUN mkdir -p data/uploads data/results data/temp

# 暴露端口
EXPOSE 5553

CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "5553"]
