#!/usr/bin/env bash
# 为集群 VPC 建 S3 网关端点，并关联 eksctl 创建的全部路由表；已存在时只补缺失的路由表。
#
# 网关端点免费；同区域 S3 流量（含 ECR 镜像层）不再经 NAT 计费。
# 经端点的请求不带公网源 IP，桶策略或 IAM 策略若用 aws:SourceIp 限制会被拒绝，执行前先排查。
#
# 用法：./ensure-s3-gateway-endpoint.sh <cluster-name> <region> [--yes]
set -euo pipefail

[[ $# -lt 2 ]] && { echo "用法: $0 <cluster-name> <region> [--yes]" >&2; exit 1; }
CLUSTER=$1
REGION=$2
ASSUME_YES=${3:-}
SERVICE=com.amazonaws.${REGION}.s3

VPC=$(aws eks describe-cluster --name "$CLUSTER" --region "$REGION" \
      --query 'cluster.resourcesVpcConfig.vpcId' --output text)
mapfile -t RTBS < <(aws ec2 describe-route-tables --region "$REGION" \
  --filters Name=vpc-id,Values="$VPC" Name=tag:alpha.eksctl.io/cluster-name,Values="$CLUSTER" \
  --query 'RouteTables[].RouteTableId' --output text | tr '\t' '\n' | sed '/^$/d')
[[ ${#RTBS[@]} -eq 0 ]] && { echo "VPC ${VPC} 中没有带 alpha.eksctl.io/cluster-name=${CLUSTER} 的路由表" >&2; exit 1; }

read -r EP CUR <<<"$(aws ec2 describe-vpc-endpoints --region "$REGION" \
  --filters Name=vpc-id,Values="$VPC" Name=service-name,Values="$SERVICE" Name=vpc-endpoint-type,Values=Gateway \
  --query 'VpcEndpoints[0].[VpcEndpointId,join(`,`,RouteTableIds)]' --output text)"

if [[ "$EP" == "None" || -z "$EP" ]]; then
  echo "VPC ${VPC}：新建 ${SERVICE} 网关端点，关联 ${RTBS[*]}"
  ACTION=create
else
  MISSING=()
  for r in "${RTBS[@]}"; do [[ ",${CUR}," == *",${r},"* ]] || MISSING+=("$r"); done
  [[ ${#MISSING[@]} -eq 0 ]] && { echo "端点 ${EP} 已关联全部路由表，无需变更"; exit 0; }
  echo "端点 ${EP}：补关联 ${MISSING[*]}"
  ACTION=modify
fi

if [[ "$ASSUME_YES" != "--yes" ]]; then
  read -rp "继续？(yes/no) " ans
  [[ "$ans" == "yes" ]] || { echo "已取消"; exit 0; }
fi

if [[ "$ACTION" == create ]]; then
  aws ec2 create-vpc-endpoint --region "$REGION" --vpc-id "$VPC" --service-name "$SERVICE" \
    --vpc-endpoint-type Gateway --route-table-ids "${RTBS[@]}" \
    --tag-specifications "ResourceType=vpc-endpoint,Tags=[{Key=Name,Value=${CLUSTER}-s3-gateway},{Key=alpha.eksctl.io/cluster-name,Value=${CLUSTER}}]" \
    --query 'VpcEndpoint.[VpcEndpointId,State]' --output text
else
  aws ec2 modify-vpc-endpoint --region "$REGION" --vpc-endpoint-id "$EP" \
    --add-route-table-ids "${MISSING[@]}" --output text
fi
