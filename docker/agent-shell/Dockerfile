# Per-agent shell container for Dirigentenstab "Agent shells". On the shell host, either pull the published image
#   docker pull ghcr.io/candlelightner/dirigentenstab-shell:latest
#   docker tag ghcr.io/candlelightner/dirigentenstab-shell:latest dirigentenstab-shell:latest
# or build your own:
#   docker build -t dirigentenstab-shell:latest docker/agent-shell
FROM ubuntu:24.10
# A UTF-8 locale: without one readline and curses programs mangle typed and pasted non-ASCII text.
ENV DEBIAN_FRONTEND=noninteractive DISABLE_AUTOUPDATER=1 LANG=C.UTF-8
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl git sudo less vim-tiny openssh-client procps \
    && curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*
# zellij keeps an agent's terminal session alive between browser tabs: the official static build, pinned and verified.
RUN arch="$(uname -m)" && case "$arch" in \
        x86_64) sum=f3819946d8fd129b46c68890413168bf3abe13f797e620627d7d569b7565f0bf ;; \
        aarch64) sum=c0d303cc8a8af1ac3ffb41be5b96fecdb7658ac0131ea03902039bcc4a0fc7cd ;; \
        *) echo "Unsupported architecture: $arch" >&2; exit 1 ;; \
    esac \
    && curl -fsSL "https://github.com/zellij-org/zellij/releases/download/v0.46.1/zellij-no-web-$arch-unknown-linux-musl.tar.gz" -o /tmp/zellij.tar.gz \
    && echo "$sum  /tmp/zellij.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/zellij.tar.gz --no-same-owner -C /usr/local/bin zellij && chmod 755 /usr/local/bin/zellij && rm /tmp/zellij.tar.gz
# Harnesses live outside /home/dev (a persistent volume) so rebuilding the image updates them.
RUN npm install -g @openai/codex opencode-ai && npm cache clean --force
RUN HOME=/opt/claude curl -fsSL https://claude.ai/install.sh | HOME=/opt/claude bash \
    && ln -s /opt/claude/.local/bin/claude /usr/local/bin/claude && chmod -R a+rX /opt/claude
# Google Antigravity ("agy") has no public Linux installer to pin here; add it once one exists.
RUN userdel -r ubuntu 2>/dev/null; useradd -m -u 1000 -s /bin/bash dev && echo 'dev ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/dev && chmod 0440 /etc/sudoers.d/dev
# Mount point of the shared logins volume; Docker copies this ownership into the empty volume on first use.
RUN install -d -o dev -g dev -m 700 /home/dev/.logins
COPY dirigentenstab.sh /etc/profile.d/dirigentenstab.sh
COPY zellij.kdl zellij-layout.kdl /etc/dirigentenstab/
COPY dirigentenstab-terminal /usr/local/bin/
# The setup skill downloads these files one by one: set their modes here instead of trusting the download.
RUN chmod 644 /etc/dirigentenstab/*.kdl && chmod 755 /etc/dirigentenstab /usr/local/bin/dirigentenstab-terminal
USER dev
WORKDIR /home/dev
ENTRYPOINT ["sleep", "infinity"]
