#!/usr/bin/env bash
# 托管节点组有新 AMI 时滚动替换节点；已是最新则什么都不做。
#
# EKS 节点不在原机上打补丁（不重启），内核等补丁随新 AMI 生效。Karpenter 节点由
# alias al2023@latest 的 drift 自动替换，托管节点组没有这个机制，需定期执行本脚本。
# 滚动替换遵守 PDB。
#
# 用法：./upgrade-nodegroup-ami.sh <nodegroup-config.yaml> [--yes]
set -euo pipefail

[[ $# -lt 1 ]] && { echo "用法: $0 <nodegroup-config.yaml> [--yes]" >&2; exit 1; }
CONFIG=$1
ASSUME_YES=${2:-}

read -r CLUSTER REGION < <(python3 -c "
import yaml
m = yaml.safe_load(open('$CONFIG'))['metadata']
print(m['name'], m['region'])")
mapfile -t NODEGROUPS < <(python3 -c "
import yaml
for ng in yaml.safe_load(open('$CONFIG')).get('managedNodeGroups', []):
    print(ng['name'])")

for NG in "${NODEGROUPS[@]}"; do
  read -r AMI_TYPE K8S CUR < <(aws eks describe-nodegroup --cluster-name "$CLUSTER" --nodegroup-name "$NG" \
    --region "$REGION" --query 'nodegroup.[amiType,version,releaseVersion]' --output text)
  case "$AMI_TYPE" in
    AL2023_ARM_64_STANDARD)    P=arm64/standard ;;
    AL2023_x86_64_STANDARD)    P=x86_64/standard ;;
    AL2023_x86_64_NVIDIA)      P=x86_64/nvidia ;;
    AL2023_ARM_64_NVIDIA)      P=arm64/nvidia ;;
    *) echo "${NG}: 不支持的 amiType ${AMI_TYPE}" >&2; exit 1 ;;
  esac
  LATEST=$(aws ssm get-parameter --region "$REGION" \
    --name "/aws/service/eks/optimized-ami/${K8S}/amazon-linux-2023/${P}/recommended/release_version" \
    --query 'Parameter.Value' --output text)

  if [[ "$CUR" == "$LATEST" ]]; then
    echo "${CLUSTER}/${NG}: ${CUR} 已是最新"
    continue
  fi
  echo "${CLUSTER}/${NG}: ${CUR} → ${LATEST}"
  if [[ "$ASSUME_YES" != "--yes" ]]; then
    read -rp "滚动替换该节点组？(yes/no) " ans
    [[ "$ans" == "yes" ]] || { echo "已跳过"; continue; }
  fi
  # 不带 --kubernetes-version：保持当前版本，只换到该版本最新的 AMI
  eksctl upgrade nodegroup --cluster "$CLUSTER" --region "$REGION" --name "$NG" --wait
done
