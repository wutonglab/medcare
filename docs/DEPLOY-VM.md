# 高安全隔离生产部署手册（MedCare VM + Storage VM 只读 NFS + 受限 SSH）

当需要长期管理高度敏感的家庭或重点患者原片，且希望确保 AI 客户端仅能通过受限只读 MCP 通道取证、无法直接访问原盘或修改病历时，推荐采用「代码库 + 私有病历库 + 只读影像卷」三分离架构：

1. **代码仓库（本库 `wutonglab/medcare`）**：克隆于管理员目录（如 `~/medcare`），提供运行引擎与部署脚本；
2. **患者私有病历库（如 `owner/patient-records`）**：仅存放纯文本 `records/` 与 `imaging/*.md|csv`，克隆于 `~/patient-records`；
3. **只读影像存储（Storage VM）**：DICOM 原盘存放于独立存储卷 `raw/CD01/...`（顶层含 `GENERATION` 批次号文件），以 `NFSv4.1 ro,root_squash` 导出并挂载至 `MedCare VM` 的 `/mnt/medcare`。

## 1. 在 MedCare VM 安装受限服务运行环境

```bash
cd ~/medcare
bash scripts/setup.sh
WHEELS=$(mktemp -d)
.venv/bin/python -m pip download --only-binary=:all: -r requirements.txt -d "$WHEELS"

# 安装 /opt/medcare 运行时、mcview 无特权账户、只读挂载单元与受限 authorized_keys：
sudo MEDCARE_INSTALL_DEST=/opt/medcare \
     MEDCARE_STATE_DIR=/var/lib/medcare \
     MEDCARE_MOUNT=/mnt/medcare \
     MEDCARE_VM_CONFIG=/etc/medcare.json \
     bash scripts/vm-install.sh "$NFS_EXPORT" "$BOT_IPV4" "$BOT_PUBKEY_FILE" "$WHEELS"
```

## 2. 发布病历快照与审批影像索引

```bash
# 从外部私有病历 Git 库拉取最新 main 并原子发布至 /opt/medcare/records.json：
MEDCARE_PATIENT_DIR=~/patient-records \
MEDCARE_EXPECTED_REMOTE=owner/patient-records \
MEDCARE_INSTALL_DEST=/opt/medcare \
bash scripts/refresh.sh

# 逐盘审计只读 NFS 上的 DICOM 原片并人工核对单患者身份后批准：
bash scripts/admin.sh audit
read -r -p "确认审计结果无误后输入 64 位 token: " TOKEN
bash scripts/admin.sh approve "$TOKEN"
```

## 3. 生成 BOT 执行端受限 SSH MCP 配置并验收

```bash
./bin/medcare mcp-config --ssh-host "$VM_HOST" --ssh-key ~/.ssh/medcare_bot_id --known-hosts ~/.ssh/medcare_known_hosts --write ~/.orca/bots/my-bot/.devin/mcp_config.local.json
```

该 SSH 密钥在服务端受 `restrict,from="...",command="/opt/medcare/serve"` 强约束：任何附加 Shell 命令（如 `ssh ... id`）均以退出码 `126` 零输出拒绝，仅放行 23 个标准只读 MCP 工具。
