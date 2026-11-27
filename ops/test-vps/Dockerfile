# Disposable stand-in for a freshly purchased VPS: sshd with only a provider-installed key.
# Package installation, Docker installation, systemd and the firewall are skipped in tests
# (the image already has Python, cryptography and the Docker CLI; the host daemon is mounted).
ARG BASE=postgres:17-alpine
FROM ${BASE}
RUN apk add --no-cache openssh-server bash shadow python3 py3-cryptography docker-cli docker-cli-compose \
 && ssh-keygen -A \
 && sed -i 's/^root:!/root:*/' /etc/shadow \
 && mkdir -p /root/.ssh /etc/ssh/sshd_config.d && chmod 0700 /root/.ssh
EXPOSE 22
CMD ["/usr/sbin/sshd", "-D", "-e"]
