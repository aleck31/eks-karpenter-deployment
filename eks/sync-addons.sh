#!/usr/bin/env bash
# 按 cluster-config 文件的 addons 声明同步 EKS add-on 版本。
#
# version: latest 解析为集群当前 K8s 版本下的默认版本，故升级控制平面后需再执行一次。
# 不传 podIdentityAssociations：UpdateAddon 未指定时保持原有关联，而 vpc-cni、
# aws-ebs-csi-driver 等的关联由 add-on 自身管理，不在配置文件中声明。
# configurationValues 与线上不一致时只报告、不覆盖，需人工确认后再改文件或线上。
#
# 用法：./sync-addons.sh <cluster-config.yaml> [--yes]
set -euo pipefail

[[ $# -lt 1 ]] && { echo "用法: $0 <cluster-config.yaml> [--yes]" >&2; exit 1; }
CONFIG=$1
ASSUME_YES=${2:-}

read -r CLUSTER REGION < <(python3 -c "
import yaml
m = yaml.safe_load(open('$CONFIG'))['metadata']
print(m['name'], m['region'])")
K8S=$(aws eks describe-cluster --name "$CLUSTER" --region "$REGION" --query 'cluster.version' --output text)
echo "集群 ${CLUSTER} (${REGION})  K8s ${K8S}"

mapfile -t ADDONS < <(python3 -c "
import yaml
for a in yaml.safe_load(open('$CONFIG')).get('addons', []):
    print(a['name'], a.get('version', 'latest'))")

PLAN=()
for line in "${ADDONS[@]}"; do
  read -r NAME WANT <<<"$line"
  CUR=$(aws eks describe-addon --cluster-name "$CLUSTER" --region "$REGION" --addon-name "$NAME" \
        --query 'addon.addonVersion' --output text 2>/dev/null) || { echo "  $NAME: 未安装，跳过"; continue; }
  if [[ "$WANT" == "latest" ]]; then
    WANT=$(aws eks describe-addon-versions --addon-name "$NAME" --kubernetes-version "$K8S" --region "$REGION" \
           --query 'addons[0].addonVersions[?compatibilities[?defaultVersion==`true`]] | [0].addonVersion' --output text)
    [[ "$WANT" == "None" || -z "$WANT" ]] && WANT=$(aws eks describe-addon-versions --addon-name "$NAME" \
           --kubernetes-version "$K8S" --region "$REGION" --query 'addons[0].addonVersions[0].addonVersion' --output text)
  fi
  if [[ "$CUR" == "$WANT" ]]; then
    printf "  %-30s %s 已一致\n" "$NAME" "$CUR"
  else
    printf "  %-30s %s → %s\n" "$NAME" "$CUR" "$WANT"
    PLAN+=("$NAME $WANT")
  fi
done

[[ ${#PLAN[@]} -eq 0 ]] && { echo "无需更新"; exit 0; }
if [[ "$ASSUME_YES" != "--yes" ]]; then
  read -rp "应用以上 ${#PLAN[@]} 项？(yes/no) " ans
  [[ "$ans" == "yes" ]] || { echo "已取消"; exit 0; }
fi

# 逐个更新并等待 ACTIVE，避免多个关键组件（CNI、CoreDNS）同时滚动
for item in "${PLAN[@]}"; do
  read -r NAME WANT <<<"$item"
  echo "== ${NAME} → ${WANT}"
  aws eks update-addon --cluster-name "$CLUSTER" --region "$REGION" --addon-name "$NAME" \
    --addon-version "$WANT" --resolve-conflicts PRESERVE --query 'update.id' --output text >/dev/null
  for _ in $(seq 1 60); do
    S=$(aws eks describe-addon --cluster-name "$CLUSTER" --region "$REGION" --addon-name "$NAME" \
        --query 'addon.status' --output text)
    [[ "$S" == "ACTIVE" || "$S" == "DEGRADED" || "$S" == "UPDATE_FAILED" ]] && break
    sleep 10
  done
  echo "   状态: ${S}"
  [[ "$S" != "ACTIVE" ]] && { echo "   ${NAME} 未达到 ACTIVE，停止后续更新" >&2; exit 1; }
done
