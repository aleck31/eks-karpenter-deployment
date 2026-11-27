# Karpenter 部署指南

**前置条件**：必须先完成 EKS 集群创建（参考 `eks/create-eks-cluster-guide.md`）

## 1. 验证前置条件

### 1.1 确认 EKS 集群状态

```bash
# 验证集群状态
kubectl get nodes
kubectl get pods -n kube-system

# 确认 Fargate Profile 已创建
aws eks describe-fargate-profile --cluster-name ${CLUSTER_NAME} --fargate-profile-name karpenter --profile ${AWS_PROFILE}

# 确认 OIDC Provider 已启用（IRSA 需要）
aws eks describe-cluster --name ${CLUSTER_NAME} --query "cluster.identity.oidc.issuer" --output text --profile ${AWS_PROFILE}
```

### 1.2 认证方式：Pod Identity（Fargate 上则必须用 IRSA）

Karpenter 运行在 EC2 节点上时使用 Pod Identity。**仅当 Karpenter 被调度到 Fargate 时**
才必须改用 IRSA，因为 Pod Identity 不支持 Fargate：

- Pod Identity Agent 以 DaemonSet 方式运行，Fargate 不支持 DaemonSet
- 当 Pod Identity Association 存在时，EKS 会优先注入 Pod Identity 凭证（`169.254.170.23`），覆盖 IRSA
- 但 Fargate 上 Pod Identity Agent 不可达，导致 Karpenter 无法获取 AWS 凭证，健康检查超时反复重启
- 参考：[GitHub Issue #2274 - Enable EKS Pod Identities on EKS Fargate](https://github.com/aws/containers-roadmap/issues/2274)

**因此**：
1. 系统组件跑在 EC2 节点组上（本项目各集群均如此）→ 用 Pod Identity，
   ServiceAccount 上**不要**保留 `eks.amazonaws.com/role-arn` 注解
2. 若因特殊原因 Karpenter 仍在 Fargate 上 → 用 IRSA 注解，且不能创建 Pod Identity Association
3. 判断当前用的是哪种：Pod 内有 `AWS_CONTAINER_CREDENTIALS_FULL_URI` 环境变量即为 Pod Identity

```bash
# 确认凭据方式
kubectl get pod -n karpenter -l app.kubernetes.io/name=karpenter \
  -o jsonpath='{.items[0].spec.containers[0].env[?(@.name=="AWS_CONTAINER_CREDENTIALS_FULL_URI")].name}'
```


### 1.3 设置环境变量

```bash
export CLUSTER_NAME=eks-karpenter-env
export AWS_DEFAULT_REGION=ap-southeast-1
export AWS_PROFILE=your-profile
export ROLE_SUFFIX=XXX

export AWS_ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text --profile ${AWS_PROFILE})
export CLUSTER_ENDPOINT=$(aws eks describe-cluster --name ${CLUSTER_NAME} --query "cluster.endpoint" --output text --profile ${AWS_PROFILE})

# Spot 中断队列，与 karpenter-interruption-handling-guide.md 中创建的同名
export QUEUE_NAME=karpenter-${CLUSTER_NAME}

echo "集群: ${CLUSTER_NAME}"
echo "区域: ${AWS_DEFAULT_REGION}"
echo "账户: ${AWS_ACCOUNT_ID}"
```

## 2. 安装 Karpenter

### 2.1 创建 Karpenter 节点 IAM 角色

```bash
# 创建节点角色（使用预配置的信任策略）
aws iam create-role --role-name "KarpenterNodeInstanceRole-${ROLE_SUFFIX}" \
    --assume-role-policy-document file://karpenter-node-role-trust-policy.json \
    --profile ${AWS_PROFILE}

# 附加必要策略
for policy in AmazonEKSWorkerNodePolicy AmazonEKS_CNI_Policy AmazonEC2ContainerRegistryReadOnly AmazonSSMManagedInstanceCore; do
  aws iam attach-role-policy --role-name "KarpenterNodeInstanceRole-${ROLE_SUFFIX}" \
    --policy-arn "arn:aws:iam::aws:policy/${policy}" --profile ${AWS_PROFILE}
done

# 创建实例 Profile
aws iam create-instance-profile --instance-profile-name "KarpenterNodeInstanceProfile-${ROLE_SUFFIX}" --profile ${AWS_PROFILE}
aws iam add-role-to-instance-profile --instance-profile-name "KarpenterNodeInstanceProfile-${ROLE_SUFFIX}" \
    --role-name "KarpenterNodeInstanceRole-${ROLE_SUFFIX}" --profile ${AWS_PROFILE}
```

### 2.2 创建 Karpenter IRSA 角色

```bash
# 获取 OIDC Provider ID
OIDC_ID=$(aws eks describe-cluster --name ${CLUSTER_NAME} --region ${AWS_DEFAULT_REGION} --profile ${AWS_PROFILE} \
  --query "cluster.identity.oidc.issuer" --output text | sed 's|https://||')

# 从模板生成信任策略
sed -e "s|<AWS_ACCOUNT_ID>|${AWS_ACCOUNT_ID}|g" -e "s|<OIDC_ID>|${OIDC_ID}|g" \
  karpenter-irsa-trust-policy.json > /tmp/karpenter-trust-policy.json

# 创建 IRSA role
aws iam create-role --role-name "KarpenterIRSA-${ROLE_SUFFIX}" \
  --assume-role-policy-document file:///tmp/karpenter-trust-policy.json \
  --profile ${AWS_PROFILE}

# 附加 Karpenter 控制器策略（inline policy）
aws iam put-role-policy --role-name "KarpenterIRSA-${ROLE_SUFFIX}" \
  --policy-name KarpenterControllerPolicy \
  --policy-document file://karpenter-policy.json \
  --profile ${AWS_PROFILE}
```

> **注意**：如果 eksctl 在 `cluster-config.yaml` 中为 karpenter 创建了 Pod Identity Association，必须删除：
> ```bash
> aws eks list-pod-identity-associations --cluster-name ${CLUSTER_NAME} --region ${AWS_DEFAULT_REGION} --profile ${AWS_PROFILE} \
>   --query "associations[?namespace=='karpenter'].associationId" --output text | \
>   xargs -I{} aws eks delete-pod-identity-association --cluster-name ${CLUSTER_NAME} --association-id {} \
>     --region ${AWS_DEFAULT_REGION} --profile ${AWS_PROFILE}
> ```

### 2.3 使用 Helm 安装 Karpenter

```bash
export KARPENTER_VERSION=1.15.3   # 对照上游兼容矩阵选择；K8s 1.37 需 ≥1.15

# Helm 只在首次安装时创建 CRD，升级不会更新，需先单独应用
helm pull oci://public.ecr.aws/karpenter/karpenter --version "${KARPENTER_VERSION}" --untar --untardir /tmp/karpenter-chart
kubectl apply --server-side --force-conflicts -f /tmp/karpenter-chart/karpenter/crds/

# 与集群无关的配置在 karpenter-values.yaml 里，只有集群身份用 --set 传入。
helm upgrade --install karpenter oci://public.ecr.aws/karpenter/karpenter \
  --version "${KARPENTER_VERSION}" \
  --namespace "karpenter" \
  --create-namespace \
  -f karpenter/karpenter-values.yaml \
  --set "settings.clusterName=${CLUSTER_NAME}" \
  --set "settings.clusterEndpoint=${CLUSTER_ENDPOINT}" \
  --set "settings.interruptionQueue=${QUEUE_NAME}"
```

> feature gate 只在 values 文件里声明。用 `--set` 逐项传会漂移：
> 曾出现 `spotToSpotConsolidation` 在一个集群始终未生效、
> 而 `nodeOverlay` 只在另一个集群开启，两边都无人察觉。
> 用 `helm get values karpenter -n karpenter` 可核对线上与文件是否一致。
>
> 不设 `serviceAccount.annotations`：认证走 Pod Identity，由 Pod Identity Association 提供凭据。
> 残留的 IRSA 注解不会报错（凭据链中 container credentials 优先于 web identity），
> 但会指向可能已删除的角色，属误导性配置，应清除。
>
> 不设 `podLabels.fargate`：系统组件已在 EC2 节点组上，该标签用于匹配 Fargate Profile。
>
> requests 取 `100m/512Mi` 为实测值（稳态约 38m / 190Mi）。

> **resources 说明**：上游默认 `cpu: 1 / memory: 1Gi` 根据集群规模进行调整。
>
> CPU 可压缩，request 仅决定争抢时的保底份额，突发可用至 limit；
> 内存不可压缩，超 request 会被优先驱逐、超 limit 会 OOMKill，且用量随集群规模增长。
>
> 集群规模增长后需重新核对：`kubectl top pod -n karpenter`。

# 验证安装（Fargate 调度需 30-60s）
sleep 60 && kubectl get pods -n karpenter
kubectl logs -n karpenter -l app.kubernetes.io/name=karpenter --tail=20
```

## 3. 配置 NodePool

### 3.1 应用 NodePool 配置

```bash
# 应用预配置的 NodePool
# NodePool/NodeClass 含集群专属值，须经 overlay 应用
kubectl apply -k karpenter/overlays/<集群名>

# GPU NodePool（可选）
kubectl apply -k ../gpu/overlays/<集群名>

# 验证配置
kubectl get nodepool
kubectl get ec2nodeclass
```

### 3.2 NodePool 配置说明

**ARM64 NodePool** (`base/nodepool-arm64.yaml`):
- 实例类型: m8g, c7g, r7g 系列
- 架构: ARM64 (Graviton)
- 优先级: 高 (weight: 100)
- 成本优化: 70% Spot + 30% On-Demand

**AMD64 NodePool** (`base/nodepool-amd64.yaml`):
- 实例类型: m7i, c7i, r7i 系列
- 架构: AMD64 (Intel)
- 优先级: 中 (weight: 50)
- 兼容性: 传统 x86 应用

## 4. 测试验证

```bash
# 部署测试应用
kubectl apply -f ../tests/test-karpenter-simple.yaml

# 观察节点创建
kubectl get nodes -w

# 查看 Karpenter 日志
kubectl logs -f -n karpenter -l app.kubernetes.io/name=karpenter

# 清理测试资源
kubectl delete -f ../tests/test-karpenter-simple.yaml
```

## 5. 卸载 Karpenter

```bash
kubectl delete nodepool --all
helm uninstall karpenter -n karpenter
kubectl delete namespace karpenter
```

## 故障排除

### Karpenter Pod 无法启动（健康检查超时）

最常见原因是 IAM 凭证问题：

```bash
# 1. 确认 SA 有 IRSA 注解
kubectl get sa karpenter -n karpenter -o jsonpath='{.metadata.annotations}'

# 2. 确认没有 Pod Identity Association 干扰（应返回空）
aws eks list-pod-identity-associations --cluster-name ${CLUSTER_NAME} --region ${AWS_DEFAULT_REGION} --profile ${AWS_PROFILE} \
  --query "associations[?namespace=='karpenter']"

# 3. 确认 Pod 注入的是 IRSA 凭证（应看到 AWS_WEB_IDENTITY_TOKEN_FILE 和 AWS_ROLE_ARN）
#    而不是 Pod Identity 凭证（AWS_CONTAINER_CREDENTIALS_FULL_URI=169.254.170.23）
kubectl describe pod -n karpenter -l app.kubernetes.io/name=karpenter | grep -A2 "AWS_"
```

### 节点无法创建

```bash
# 检查 NodePool 状态
kubectl describe nodepool

# 检查 Karpenter 日志
kubectl logs -n karpenter -l app.kubernetes.io/name=karpenter --tail=100
```
