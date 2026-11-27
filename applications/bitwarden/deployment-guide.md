# Bitwarden Lite 部署指南 (EKS)

## 📋 部署概述

本指南介绍如何在 EKS 集群中部署 Bitwarden Lite（原 Bitwarden Unified，于2025年12月正式发布时改名）密码管理服务。

### 部署特点
- **单容器部署** - 所有服务打包在一个镜像中
- **资源优化** - 最低 256MB RAM 即可运行
- **数据库** - 使用 SQLite 存储在 EFS 上
- **ARM64 支持** - 运行在 Karpenter ARM64 节点上
- **配置简单** - 环境变量配置，无需复杂 Helm

## 📁 部署文件结构

采用 kustomize base + overlay，环境相关取值（namespace、域名、邮箱）不入库。

```
applications/bitwarden/
├── base/
│   ├── kustomization.yaml
│   ├── bitwarden-configmap.yaml      # 环境无关配置
│   ├── bitwarden-efs-pvc.yaml        # EFS 持久卷声明
│   ├── bitwarden-deployment.yaml     # 应用部署 + Service + Ingress
│   ├── bitwarden-backup.yaml         # 每日备份 CronJob + ServiceAccount/RBAC
│   └── backup.py                     # 备份脚本（以 ConfigMap 挂载）
├── overlays/
│   ├── example/                      # 入库：示例取值，供复制
│   └── <env-name>/                   # 不入库：真实取值
└── deployment-guide.md     # 本部署指南
```

## 🎯 前提条件

### 集群相关
- EKS 集群运行正常
- kubectl 已配置
- AWS Load Balancer Controller 已安装
- EFS CSI Driver 已安装
- EFS 存储类 (efs-sc) 可用

### 其它准备条件
- 域名 (例如: bitwarden.yourdomain.com)
- SMTP 服务器配置 (用于邮件通知)
- Bitwarden 安装 ID 和密钥

## 🔧 部署配置

### 配置方式说明
所有配置通过编辑 `bitwarden-configmap.yaml` 文件实现，例如：

### 1. 环境变量配置

| 变量 | 示例值 | 说明 |
|------|--------|----- |
| **BW_DOMAIN** | bitwarden.yourdomain.com | 访问域名 |
| **BW_DB_PROVIDER** | sqlite | 数据库类型 |
| **BW_INSTALLATION_ID** | your-installation-id-here | 安装 ID |
| **BW_INSTALLATION_KEY** | your-installation-key-here | 安装密钥 |

### 2. SMTP 配置

| 变量 | 示例值 | 说明 |
|------|--------|----- |
| **globalSettings__mail__replyToEmail** | no-reply@yourdomain.com | 回复邮箱 |
| **globalSettings__mail__smtp__host** | your-smtp-host | SMTP 服务器 |
| **globalSettings__mail__smtp__port** | 587 | SMTP 端口 |
| **globalSettings__mail__smtp__ssl** | true | SSL 启用 |
| **globalSettings__mail__smtp__username** | your-smtp-username | SMTP 用户名 |
| **globalSettings__mail__smtp__password** | your-smtp-password | SMTP 密码 |

### 3. 安全配置

| 变量 | 值 | 说明 |
|------|----|----- |
| **globalSettings__disableUserRegistration** | true | 禁用用户注册 |
| **globalSettings__enableEmailVerification** | true | 开放注册时要求邮箱验证；为 false 时注册接口直接返回 token，可被脚本批量注册 |
| **adminSettings__admins** | admin@yourdomain.com  | 管理员邮箱 |

## 🚀 部署步骤

### 步骤 1: 创建 Namespace
```bash
kubectl create namespace <namespace>
```

### 步骤 2: 准备 overlay
```bash
cp -r overlays/example overlays/<env-name>

# 编辑 namespace 与三项配置：
#   BW_DOMAIN                             访问域名
#   globalSettings__mail__replyToEmail    发信回复地址
#   adminSettings__admins                 管理员邮箱
vi overlays/<env-name>/kustomization.yaml
```

> `.gitignore` 默认忽略 `overlays/` 下全部目录、仅放行 `example/`，真实取值不会误提交。

### 步骤 3: 部署

一次性创建 EFS PVC、ConfigMap、Deployment、Service、Ingress：

```bash
kubectl config current-context          # 先确认目标集群
kubectl apply -k overlays/<env-name>
```

### 步骤 4: 获取安装凭据

首次部署需在 https://bitwarden.com/host/ 获取 installation id/key，
填入 overlay 后重新 apply。

### 步骤 5: 验证部署
```bash
kubectl get all -n bitwarden

# 检查 Pod 状态
kubectl get pods -n bitwarden -o wide
kubectl logs -n bitwarden deployment/bitwarden -f

# 检查服务状态
kubectl get svc -n bitwarden
kubectl get ingress -n bitwarden

# 检查存储状态
kubectl get pvc -n bitwarden
```

### 步骤 6: 启用公网访问

推荐通过 CloudFront 配置 VPC Origin 来安全访问 Internal ALB：

#### 6.1 为 Internal ALB 创建 VPC Origin
1. **CloudFront 控制台** → **VPC origins** → **Create VPC origin**
2. **Origin ARN**: 选择 Internal ALB 的 ARN
3. **等待部署完成** (最多15分钟)

#### 6.2 创建 CloudFront 分发
1. **CloudFront 控制台** → **Distributions** → **Create distribution**
2. **Origin domain**: 选择刚创建的 VPC Origin
3. **Viewer protocol policy**: Redirect HTTP to HTTPS
4. **Allowed HTTP methods**: GET, HEAD, OPTIONS, PUT, POST, PATCH, DELETE
5. **Origin request policy**: CORS-S3Origin 或 AllViewer
6. **Alternate domain name (CNAME)**: 添加你的域名 (如: bitwarden.yourdomain.com)
7. **SSL certificate**: 选择对应域名的 ACM 证书

#### 6.3 配置域名解析
```
在 Route 53 或你的 DNS 提供商中创建 CNAME 记录，例如:
bitwarden.yourdomain.com → d1234567890.cloudfront.net
```

**最终实现访问路径**:
```
用户 → CloudFront (HTTPS) → Internal ALB (HTTP:80) → Service (80) → Pod (8080)
```

**完成后，通过 CloudFront 域名访问：https://bitwarden.yourdomain.com**

## 🔧 管理操作

### 查看应用日志
```bash
kubectl logs -n bitwarden deployment/bitwarden -f
```

### 重启服务
```bash
kubectl rollout restart deployment/bitwarden -n bitwarden
```

### 更新配置
```bash
# 修改 base/bitwarden-configmap.yaml 或 overlays/<env-name>/kustomization.yaml 后
kubectl apply -k overlays/<env-name>
kubectl rollout restart deployment/bitwarden -n bitwarden
```

### 扩缩容
```bash
kubectl scale deployment bitwarden --replicas=2 -n bitwarden
```

## 🔄 备份和恢复

### 每日备份（CronJob）

`bitwarden-backup` CronJob 每天 02:00（时区由 overlay 设置）运行，与 Bitwarden Pod 调度到同一节点，对 `vault.db` 做 SQLite 在线备份并通过 `integrity_check` 后，连同 `identity.pfx`、`data-protection/` 与版本元数据打包上传 S3，保留最近 `BACKUP_KEEP` 份。失败时可经 SES 发邮件通知。

备份目标与通知地址在 overlay 的 `bitwarden-backup-config` 中设置；S3/SES 权限通过 Pod Identity 授予：

```bash
export CLUSTER_NAME=<cluster-name> AWS_ACCOUNT_ID=<account-id> AWS_DEFAULT_REGION=<region> PROFILE=<profile>
export NAMESPACE=<namespace> BUCKET=<backup-bucket> PREFIX=Backups/bitwarden/ \
       SES_REGION=<ses-region> NOTIFY_FROM=no-reply@yourdomain.com

# 信任策略：仅本集群的 Pod Identity 可代入
cat > /tmp/bw-backup-trust.json <<EOF
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Principal": { "Service": "pods.eks.amazonaws.com" },
    "Action": ["sts:AssumeRole", "sts:TagSession"],
    "Condition": {
      "StringEquals": { "aws:SourceAccount": "${AWS_ACCOUNT_ID}" },
      "ArnEquals": { "aws:SourceArn": "arn:aws:eks:${AWS_DEFAULT_REGION}:${AWS_ACCOUNT_ID}:cluster/${CLUSTER_NAME}" }
    }
  }]
}
EOF

aws iam create-role \
  --role-name BitwardenBackupRole-${CLUSTER_NAME} \
  --assume-role-policy-document file:///tmp/bw-backup-trust.json \
  --profile ${PROFILE}

# 权限策略：只写/删/列备份前缀；不需要读（恢复用人工凭据）。不配失败邮件可删去 FailureMail
cat > /tmp/bw-backup-policy.json <<EOF
{
  "Version": "2012-10-17",
  "Statement": [
    { "Sid": "WriteAndRotateBackups", "Effect": "Allow",
      "Action": ["s3:PutObject", "s3:DeleteObject"],
      "Resource": "arn:aws:s3:::${BUCKET}/${PREFIX}*" },
    { "Sid": "ListBackups", "Effect": "Allow", "Action": "s3:ListBucket",
      "Resource": "arn:aws:s3:::${BUCKET}",
      "Condition": { "StringLike": { "s3:prefix": "${PREFIX}*" } } },
    { "Sid": "FailureMail", "Effect": "Allow", "Action": "ses:SendEmail",
      "Resource": "arn:aws:ses:${SES_REGION}:${AWS_ACCOUNT_ID}:identity/*",
      "Condition": { "StringEquals": { "ses:FromAddress": "${NOTIFY_FROM}" } } }
  ]
}
EOF

aws iam put-role-policy \
  --role-name BitwardenBackupRole-${CLUSTER_NAME} \
  --policy-name BitwardenBackupAccess \
  --policy-document file:///tmp/bw-backup-policy.json \
  --profile ${PROFILE}

# Pod Identity 关联（serviceAccount 须与清单一致）
aws eks create-pod-identity-association \
  --cluster-name ${CLUSTER_NAME} \
  --namespace ${NAMESPACE} \
  --service-account bitwarden-backup \
  --role-arn arn:aws:iam::${AWS_ACCOUNT_ID}:role/BitwardenBackupRole-${CLUSTER_NAME} \
  --region ${AWS_DEFAULT_REGION} \
  --profile ${PROFILE}
```

桶若使用 SSE-KMS，需另加该密钥的 `kms:GenerateDataKey`。

验证：手动触发一次并查看结果

```bash
kubectl -n <namespace> create job bitwarden-backup-manual-$(date +%s) --from=cronjob/bitwarden-backup
kubectl -n <namespace> logs -f job/<上一步的 job 名>
# 期望输出：uploaded vault-sqlite-<时间>-v<版本>.tar.gz (... bytes, N users, app <版本>)
```

归档内容：

| 文件 | 作用 |
|------|------|
| `vault-backup.db` | 一致性快照（WAL 已合并） |
| `identity.pfx` | 令牌签名证书；缺失则恢复后所有会话需重新登录 |
| `data-protection/` | ASP.NET Core 数据保护密钥；缺失则部分服务端受保护数据无法解开 |
| `backup-metadata.json` | 备份时的 appVersion、gitHash 与镜像 digest，用于恢复时匹配版本 |

### 数据恢复

1. 下载并解包归档，查看 `backup-metadata.json` 确认版本。
2. `kubectl -n <namespace> scale deploy/bitwarden --replicas=0`
3. 用一个挂载 `bitwarden-data` PVC 的临时 Pod，将 `vault-backup.db` 放到 `vault.db`，并删除旧的 `vault.db-wal`、`vault.db-shm`；文件属主为 uid 1001。`identity.pfx`、`data-protection/` 与当前不一致时一并替换。
4. 备份版本与当前镜像不同时，先把镜像固定为元数据中的 `imageID`，再 `scale --replicas=1`。

## 🐛 故障排除

### 常见问题

#### Pod 启动失败
```bash
kubectl describe pod -n bitwarden [pod-name]
kubectl logs -n bitwarden [pod-name]
```

#### 存储卷问题
```bash
kubectl describe pvc -n bitwarden bitwarden-data
kubectl get storageclass efs-sc
```

#### 网络连接问题
```bash
# 测试 Service 连接
kubectl run test-curl --image=curlimages/curl:latest --rm -it --restart=Never -- curl -I http://bitwarden-service.bitwarden.svc.cluster.local/alive

# 测试 Internal ALB 连接
kubectl run test-curl --image=curlimages/curl:latest --rm -it --restart=Never -- curl -I http://<internal-alb-dns>/alive
```

### 调试命令
```bash
# 进入容器调试
kubectl exec -it -n bitwarden deployment/bitwarden -- /bin/bash

# 查看配置文件
kubectl exec -n bitwarden deployment/bitwarden -- ls -la /etc/bitwarden/

# 查看环境变量
kubectl exec -n bitwarden deployment/bitwarden -- env | grep BW_
```

## 📝 更新升级

### 镜像更新
```bash
# 更新到最新版本
kubectl set image deployment/bitwarden -n bitwarden bitwarden=ghcr.io/bitwarden/self-host:beta

# 查看更新状态
kubectl rollout status deployment/bitwarden -n bitwarden
```

### 配置更新
```bash
# 更新配置后重启
kubectl apply -k overlays/<env-name>
kubectl rollout restart deployment/bitwarden -n bitwarden
```

## 📚 参考资料

- [Bitwarden 统一部署官方文档](https://bitwarden.com/help/install-and-deploy-unified-beta/)
- [Bitwarden GitHub 仓库](https://github.com/bitwarden/self-host/tree/main/docker-unified)
- [AWS Load Balancer Controller 文档](https://kubernetes-sigs.github.io/aws-load-balancer-controller/)
- [EFS CSI Driver 文档](https://github.com/kubernetes-sigs/aws-efs-csi-driver)
