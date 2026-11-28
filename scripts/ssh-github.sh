#!/usr/bin/env bash
# ssh-github.sh —— 专用于 GitHub 的 SSH 调用包装
#
# 背景：本机 /etc/ssh/ssh_config.d/05-redhat.conf 属主为 nobody，OpenSSH 会因
#       “Bad owner or permissions” 拒绝加载系统配置而报错。这里用 -F /dev/null
#       跳过系统配置，并显式指定本项目专用密钥。
#
# 用法（git 会调用它）：
#   GIT_SSH_COMMAND="bash /path/to/scripts/ssh-github.sh" git push
# 或在仓库内设置一次：
#   git config core.sshCommand "bash $(pwd)/scripts/ssh-github.sh"

KEY="${GITHUB_SSH_KEY:-$HOME/.ssh/id_ed25519_github}"

if [ ! -f "$KEY" ]; then
    echo "未找到 GitHub SSH 私钥：$KEY" >&2
    exit 2
fi

exec /usr/bin/ssh -F /dev/null \
    -o IdentitiesOnly=yes \
    -o IdentityFile="$KEY" \
    -o StrictHostKeyChecking=accept-new \
    "$@"
