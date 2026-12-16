#!/bin/bash
# Sets up vLLM on the model instance. Safe to run more than once.
set -e
echo "== 1/5 Disk"
if [ -f /swapfile ] && [ "$(stat -c %s /swapfile)" -lt 8589934592 ]; then
  sudo swapoff /swapfile 2>/dev/null || true
  sudo rm -f /swapfile
fi
PART=$(findmnt -no SOURCE /)
DISK=/dev/$(lsblk -no PKNAME "$PART" | head -1)
NUM=$(cat "/sys/class/block/$(basename "$PART")/partition")
sudo growpart "$DISK" "$NUM" || true
sudo resize2fs "$PART" || true
SIZE=$(df --output=size -BG / | tail -1 | tr -dc 0-9)
if [ "$SIZE" -lt 25 ]; then
  echo "STOP: the disk is only ${SIZE}G. Change the volume to 30 GiB in the AWS console, wait a minute, then run this again."
  exit 1
fi
echo "== 2/5 Swap"
if [ ! -f /swapfile ]; then
  sudo fallocate -l 8G /swapfile
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile
fi
grep -q '^/swapfile ' /proc/swaps || sudo swapon /swapfile
grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
echo "== 3/5 Docker"
if ! command -v docker >/dev/null; then
  sudo rm -rf /var/lib/apt/lists/*
  sudo apt-get update
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y docker.io
fi
echo "== 4/5 vLLM"
if [ ! -s ~/vllm.env ]; then
  (umask 077; echo "VLLM_API_KEY=$(openssl rand -hex 32)" > ~/vllm.env)
fi
sudo docker rm -f vllm >/dev/null 2>&1 || true
sudo docker run -d --name vllm --restart unless-stopped \
  -p 8000:8000 --shm-size=4g \
  --cap-add SYS_NICE --security-opt seccomp=unconfined \
  --env-file ~/vllm.env \
  -e VLLM_CPU_OMP_THREADS_BIND=nobind -e OMP_NUM_THREADS=2 \
  -v ~/hf-cache:/root/.cache/huggingface \
  vllm/vllm-openai-cpu:v0.27.0-x86_64 \
  Qwen/Qwen2.5-1.5B-Instruct \
  --dtype bfloat16 --max-model-len 8192 --max-num-seqs 1 \
  --kv-cache-memory-bytes 512M --enforce-eager
echo "== 5/5 Waiting for the model (first time: several minutes)"
for i in $(seq 180); do
  if curl -sf http://localhost:8000/health >/dev/null; then
    echo "READY. vLLM is running on private IP $(hostname -I | awk '{print $1}'), port 8000."
    echo "To see the API key for the backend: cat ~/vllm.env"
    exit 0
  fi
  sleep 10
done
echo "NOT READY after 30 minutes. Last log lines:"
sudo docker logs --tail 40 vllm
exit 1
