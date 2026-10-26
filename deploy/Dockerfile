# agent_go 运行镜像
# 构建：docker build -t agent_go:latest .
# 可选装测试依赖：docker build --build-arg INSTALL_DEV=true -t agent_go:dev .
#
# 说明：agent_go 运行时零外部依赖（纯 stdlib），但**运行期必须能调用 git**
# （worktree 隔离 / merge 产物传递 / commit 完成边界），故基础镜像上补装 git。
# claude CLI 与 AGENT_GO_API_KEY 是运行时前置条件（见 deploy/README.md），
# 不打进镜像：worker 二进制版本应与宿主/代理侧策略统一管理。

FROM python:3.9-slim

# git：运行时必需（worktree/tag/delivery 全链路）；ca-certificates：LLM API 走 HTTPS
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# 非 root 用户：agent_go 会创建 worktree、写 ~/.agent_go（挂卷时需与宿主 uid 对齐，
# 见 deploy/README.md「数据与备份」）；固定 uid=1000 便于卷属主管理
RUN useradd --create-home --uid 1000 agentgo

WORKDIR /app

# 先复制 pyproject.toml 再安装，利用层缓存；-e 可编辑安装即项目标准构建方式
COPY pyproject.toml README.md ./
COPY agent_go/ ./agent_go/
COPY agent_go.py ./
RUN pip install --no-cache-dir -e .

# 可选：构建期装 pytest/pytest-mock（仅 dev 镜像用，默认不装——运行时零测试依赖）
ARG INSTALL_DEV=false
RUN if [ "$INSTALL_DEV" = "true" ]; then pip install --no-cache-dir pytest pytest-mock; fi

USER agentgo

# ~/.agent_go 是用户私有数据（task/metering/config，见 AGENTS.md 安全节）——
# 生产用 -v 挂卷持久化，容器内已落在 /home/agentgo/.agent_go
ENV HOME=/home/agentgo

# web 操作台默认监听 127.0.0.1:8091（web_server.py serve_web / cli.py --port 默认 8091）。
# 容器内需暴露端口供代理访问：运行时须 --host 0.0.0.0 并置于反向代理之后（ADR-016 企业路径）
EXPOSE 8091

# 默认动作显示帮助；ENTRYPOINT 与 CMD 分离使 `docker run agent_go run <repo> '<task>'`
# 可直接传子命令（等价于"ENTRYPOINT agent_go --help"的默认观感，同时保留可用性）
ENTRYPOINT ["agent_go"]
CMD ["--help"]
