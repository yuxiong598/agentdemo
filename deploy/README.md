# 在 Linux 上部署运维 Agent

默认代码目录为 `/opt/opsagent`，服务监听服务器的 `127.0.0.1:8010`。SQLite 保存在 `/var/lib/opsagent/alerts.sqlite3`。服务器安装命令可以在 Workbench 终端执行，最后的 SSH 隧道命令在自己的电脑上执行。

## 1. 准备代码和 Python

如果使用阿里云 Workbench 文件管理，可以先在本机构建控制台，再从项目根目录打包并上传到服务器登录账号的主目录。构建需要本机有 Node.js 20.19+ 或 22.12+，生成的控制台文件会随 `src` 一起部署。服务器凭据在下一节单独填写。[Workbench 文件上传说明](https://help.aliyun.com/zh/ecs/user-guide/use-workbench-to-upload-a-file-to-a-linux-instance)

```powershell
Push-Location frontend
try {
    npm ci
    if ($LASTEXITCODE -ne 0) { throw '控制台依赖安装失败' }
    npm run build
    if ($LASTEXITCODE -ne 0) { throw '控制台构建失败' }
} finally {
    Pop-Location
}
$archive = Join-Path ([System.IO.Path]::GetTempPath()) 'opsagent-release.tar.gz'
tar.exe -czf $archive --exclude=.env --exclude=__pycache__ --exclude='*.pyc' -- src deploy pyproject.toml uv.lock .env.example
$archive
```

在服务器的 Workbench 终端，用有 sudo 权限的账号创建发布目录和独立的 `opsagent` 服务账号，再解压代码。

```bash
sudo install -d -m 0755 -o "$(id -un)" -g "$(id -gn)" /opt/opsagent
if ! id -u opsagent >/dev/null 2>&1; then
  sudo useradd --system --user-group --home-dir /var/lib/opsagent --no-create-home --shell /usr/sbin/nologin opsagent
fi
tar -xzf "$HOME/opsagent-release.tar.gz" -C /opt/opsagent
```

服务器需要已安装 `uv`。代码放好后，在发布目录安装 Python 3.12 和生产依赖。解释器放在服务账号可读的发布目录中。

```bash
cd /opt/opsagent
umask 022
export UV_PYTHON_INSTALL_DIR=/opt/opsagent/.python
uv python install 3.12
uv sync --locked --no-dev --python 3.12 --managed-python
sudo -u opsagent .venv/bin/python -c 'from pythonproject9.main import app; print(app.title)'
```

## 2. 配置告警和凭据

```bash
sudo install -d -m 0750 /etc/opsagent
if ! sudo test -e /etc/opsagent/opsagent.env; then
  sudo install -m 0600 -o root -g root .env.example /etc/opsagent/opsagent.env
fi
sudoedit /etc/opsagent/opsagent.env
```

按 `.env.example` 填写 `LLM_API_KEY` 和 SMTP 设置，然后将 `OPSAGENT_ALERT_ENABLED` 设为 `true`。服务默认监控 `/` 所在分区，监控其他分区时，在环境文件中设置 `OPSAGENT_DISK_PATH` 为对应挂载路径。默认 SQLite 路径由服务文件提供，文件目录由 `systemd` 创建并交给 `opsagent` 账号管理。

如需监控 Docker 应用的 HTTP 健康状态，在同一个环境文件添加 `OPSAGENT_DIAGNOSIS_HEALTH_URLS={"web":"http://127.0.0.1:8080/health"}`，把示例替换成 Agent 能访问的实际端点。默认每 60 秒探测一次，连续 3 次 5xx、无法连接或超时后告警，连续 2 次 2xx 后通知恢复。

如需在告警时采集 Docker 证据，为同一别名配置容器名 `OPSAGENT_DIAGNOSIS_DOCKER_TARGETS={"web":"my-web-container"}`，或 Compose 项目和服务 `OPSAGENT_DIAGNOSIS_DOCKER_TARGETS={"web":{"project":"my-app","service":"web"}}`。确认 Agent 的实际运行账户有权通过 Docker CLI 读取对应容器的状态和日志。

知识库默认读取内置 Markdown 排查手册，FTS5 保存在告警数据库旁的 `knowledge.sqlite3`。可按 `.env.example` 指定 Agent 运行账户可读的手册目录。

## 3. 安装和启动服务

先用 `ss -ltn 'sport = :8010'` 确认端口空闲。如果端口已被占用，调整服务文件的端口以及下文 SSH 转发的目标端口。服务使用单 worker 运行采样和告警任务。

服务文件默认设置 `CPUQuota=50%`、`MemoryHigh=384M` 和 `MemoryMax=512M`。这些值作用于 OpsAgent 服务及其子进程。部署后可用 `systemctl show opsagent.service -p CPUQuotaPerSecUSec -p MemoryHigh -p MemoryMax` 检查生效值。

```bash
cd /opt/opsagent
sudo install -m 0644 deploy/opsagent.service /etc/systemd/system/opsagent.service
sudo systemd-analyze verify /etc/systemd/system/opsagent.service
sudo systemctl daemon-reload
sudo systemctl enable --now opsagent.service
sudo systemctl status opsagent.service --no-pager
curl --fail --silent --show-error http://127.0.0.1:8010/api/monitoring/memory
```

启用本地 BGE + Chroma 检索前，用服务账号准备 BGE 权重。默认 `/var/lib/opsagent` 由 systemd 在首次启动服务时创建。

```bash
sudo -u opsagent /opt/opsagent/.venv/bin/python -m pythonproject9.knowledge.prepare_bge --cache-dir /var/lib/opsagent/bge-cache
```

权重就绪后，下一次诊断会增量构建本地 Chroma 向量。首次准备权重需要联网，诊断时从本地读取权重。迁移环境时也可准备好模型缓存，再把整个缓存目录复制到服务器。

更新代码或环境文件后，运行 `sudo systemctl restart opsagent.service`。用 `sudo journalctl -u opsagent.service -n 60 --no-pager` 看启动情况，并检查告警启用后数据库是否产生在 `/var/lib/opsagent/alerts.sqlite3`。

## 4. 从本机用 SSH 隧道访问

在自己的电脑上，把下方的用户名和地址替换为服务器的 SSH 登录信息。使用自定义 SSH 端口时加上 `-p` 和实际端口。

```text
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8010:127.0.0.1:8010 SSH_USER@SERVER_HOST
```

保持该终端打开，在本机浏览器访问 `http://127.0.0.1:8010/console/` 使用诊断控制台，或打开 `http://127.0.0.1:8010/docs` 查看 API。也可以把 [SSH 配置模板](ssh_config.example) 的对应段落加到本机 SSH 配置，填好主机和用户名后执行 `ssh -N opsagent-tunnel`。本机端口已占用时，可以改转发的第一个 `8010`，然后用新端口访问。

通过 Workbench 可在服务器终端运行第 3 节的 `curl` 命令。让本机浏览器通过隧道访问需要本机能连接服务器的 SSH 入口，并且服务器允许本地端口转发。[OpenSSH 转发说明](https://man.openbsd.org/ssh_config#LocalForward) · [systemd 状态目录说明](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html#RuntimeDirectory=)
