# Run inside a new agent shell image, as its default user in a login shell, before it is published.
set -eu
# The hub enters the container as user dev (uid 1000, home /home/dev) with passwordless sudo.
test "$(id -un)" = dev
test "$(id -u)" = 1000
test "$HOME" = /home/dev
test -w "$HOME/.logins"
test "$(sudo -n id -u)" = 0
for tool in claude codex opencode zellij node npm git curl; do
    echo "== $tool"
    "$tool" --version
done
ssh -V
command -v dirigentenstab-terminal
