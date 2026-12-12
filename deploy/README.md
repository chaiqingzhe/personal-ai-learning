# 部署模板：占位符说明

`deploy/` 和部分历史文档里使用了占位符，**部署前必须替换为你自己的值**。这些占位符是脱敏后的结果——原始仓库曾包含一台个人树莓派的真实内网地址、SSH 用户与密钥名，公开版本已全部替换。

## 占位符映射表

| 占位符 | 含义 | 示例替换值 | 出现在 |
|---|---|---|---|
| `<PI_HOST>` | 部署主机地址（内网 IP 或域名） | `192.0.2.10`（文档示例地址）或 `pi.local` | `docs/`、`deploy/scripts/`、nginx 配置注释 |
| `<DEPLOY_USER>` | 服务器上运行服务的系统用户 | `personalai` | systemd unit、部署脚本注释、审计文档 |
| `<SSH_KEY_NAME>` | 用于登录部署主机的 SSH 私钥文件名 | `id_ed25519` | 历史审计文档里的 SSH 命令示例 |
| `<DEPLOY_DIR>` | 项目在服务器上的根目录 | `/srv/your-app` | systemd unit、nginx 配置、部署脚本 |

## 替换方法

systemd unit 与 nginx 配置里的 `<DEPLOY_DIR>` 可以用一条命令批量替换：

```bash
# 把 <DEPLOY_DIR> 换成你的实际部署目录
DEPLOY_DIR=/srv/your-app
sed -i "s|<DEPLOY_DIR>|$DEPLOY_DIR|g" deploy/systemd/*.service deploy/nginx/*.conf
```

`<PI_HOST>` / `<DEPLOY_USER>` / `<SSH_KEY_NAME>` 主要出现在**历史文档的叙述文字**里（不是可执行配置），按需全局替换即可：

```bash
sed -i "s|<PI_HOST>|192.0.2.10|g; s|<DEPLOY_USER>|personalai|g; s|<SSH_KEY_NAME>|id_ed25519|g" docs/*.md docs/**/*.md
```

> 提示：这些占位符不影响本地开发与测试，只有真正部署到服务器时才需要替换。

## 一个重要的诚实提醒

`docs/` 下的历史审计与"已上线/已验收"文档（`FINAL_STATUS.md`、`VERIFICATION.md`、`audits/` 等）记录的是**作者个人服务器在某个历史时间点的状态**，其中部分结论与当前代码并不一致（例如模块数、迁移版本、前端产物哈希）。它们应当作为**开发过程档案**阅读，不要当作当前部署的验收依据。真正的当前状态以 `docs/QUICKSTART.md` 和代码本身为准。

## 告警与失败通知（RELEASE_CHECKLIST 1.4）

新增文件：

| 文件 | 作用 |
|---|---|
| `deploy/scripts/alerts_check.sh` | 巡检三项：心跳新鲜度、磁盘水位 >85%、备份新鲜度 >36h；`--dry-run` 只打印不通知 |
| `deploy/scripts/notify_failure.sh` | systemd `OnFailure=` 钩子；发 webhook / 自定义命令 / logger；**永远退出 0** |
| `deploy/systemd/personal-ai-alerts.service` + `.timer` | 每 5 分钟跑一次巡检；巡检退出码 1 = 有告警 |
| `deploy/systemd/personal-ai-notify@.service` | 失败通知模板 unit，被各 `OnFailure=` 实例化 |
| `deploy/systemd/personal-ai-{backend,worker,backup}.service.d/onfailure.conf` | 给已有 unit 挂 `OnFailure=personal-ai-notify@%n.service` |

安装（在服务器上、仓库根目录）：

```bash
sudo install -m 0644 deploy/systemd/personal-ai-alerts.service \
    deploy/systemd/personal-ai-alerts.timer \
    deploy/systemd/personal-ai-notify@.service /etc/systemd/system/
sudo install -d /etc/systemd/system/personal-ai-backend.service.d \
    /etc/systemd/system/personal-ai-worker.service.d \
    /etc/systemd/system/personal-ai-backup.service.d
for unit in backend worker backup; do
  sudo install -m 0644 "deploy/systemd/personal-ai-${unit}.service.d/onfailure.conf" \
      "/etc/systemd/system/personal-ai-${unit}.service.d/onfailure.conf"
done
sudo systemctl daemon-reload
sudo systemctl enable --now personal-ai-alerts.timer
# 读 journal 需要 systemd-journal 组权限：
sudo usermod -aG systemd-journal personal-ai
```

在 `<DEPLOY_DIR>/.env` 里配置巡检与通知（都可选，但**至少配一个通知通道**，否则告警只进 journal）：

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `HEARTBEAT_URL` | 空 | 外部 dead-man 探针地址（healthchecks.io 等）；配置后优先于心跳文件 |
| `HEARTBEAT_FILE` | `<DEPLOY_DIR>/backups/.heartbeat` | 未配 URL 时检查该文件 mtime；由 cron/探针每 5 分钟 `touch` |
| `HEARTBEAT_MAX_AGE_SECONDS` | `300` | 心跳过期阈值（5 分钟） |
| `DISK_PATHS` | `<DEPLOY_DIR>` | 空格/逗号分隔的检查路径 |
| `DISK_MAX_PERCENT` | `85` | 磁盘水位告警阈值 |
| `BACKUP_STATE_FILE` | `<DEPLOY_DIR>/backups/.last_backup.json` | `scripts.backup` 写出的状态文件 |
| `BACKUP_MAX_AGE_HOURS` | `36` | 备份新鲜度阈值 |
| `APP_ALERTS_NOTIFY_COMMAND` | 空 | 巡检告警通知命令，参数为一行摘要（例如 `curl` 转发 / `mail -s`） |
| `NOTIFY_WEBHOOK_URL` | 空 | `notify_failure.sh` 的 JSON webhook |
| `NOTIFY_COMMAND` | 空 | `notify_failure.sh` 的自定义命令 |

手工验证（不改服务、不发外部请求）：

```bash
bash deploy/scripts/alerts_check.sh --dry-run
bash deploy/scripts/notify_failure.sh personal-ai-backend.service 1 --dry-run

# 真实触发一次（会走通知通道）：
sudo systemctl stop personal-ai-backend
systemctl --failed
systemctl status 'personal-ai-notify@personal-ai-backend.service'
sudo systemctl start personal-ai-backend
```

`alerts_check.sh` 的退出码约定：`0` = 全部通过（`--dry-run` 恒为 0）；`1` = 至少一项告警；`2` = 参数/环境错误。`notify_failure.sh` 恒为 `0`，避免「通知失败」递归触发 `OnFailure`。
