#!/usr/bin/env bash
set -euo pipefail

if [[ -z ${VOLC_ACCESSKEY:-} || -z ${VOLC_SECRETKEY:-} ]]; then
  printf '%s\n' 'Worker needs VOLC_ACCESSKEY and VOLC_SECRETKEY.' >&2
  exit 2
fi

dest_arg=""
prev=""
for arg in "$@"; do
  if [[ $prev == --dest ]]; then
    dest_arg=$arg
    break
  fi
  prev=$arg
done

if [[ -z $dest_arg ]]; then
  printf '%s\n' 'Worker requires --dest <mounted_bucket_target_dir>.' >&2
  exit 2
fi

bucket_root=/horizon-bucket
if [[ ! -d "$bucket_root" ]]; then
  printf '%s\n' "Mounted bucket root not found: $bucket_root" >&2
  exit 3
fi

payload=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
runtime=$(mktemp -d /tmp/uranus-model-sync.XXXXXXXX)
venv="$runtime/venv"

unset UV_INDEX UV_DEFAULT_INDEX UV_INDEX_URL UV_EXTRA_INDEX_URL UV_FIND_LINKS UV_CONFIG_FILE
bypass=${no_proxy:-${NO_PROXY:-}}
export NO_PROXY="${bypass:+$bypass,}pypi.hobot.cc,horizon-devops-artifactory.cn-beijing-vpc.oss.aliyuncs.com"
export no_proxy="$NO_PROXY"

env -u VOLC_ACCESSKEY -u VOLC_SECRETKEY \
  uv --no-config venv "$venv" --python /usr/local/bin/python3.11
env -u VOLC_ACCESSKEY -u VOLC_SECRETKEY \
  uv --no-config pip install --python "$venv/bin/python" \
    --index https://pypi.hobot.cc/simple \
    --default-index https://pypi.hobot.cc/hobot-local/simple \
    'tos==2.9.3'

exec timeout 840s "$venv/bin/python" -u "$payload/aidi_tos_sync_models.py" "$@"
